# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

import logging
import openai
from typing import Any, Dict, List, Optional
from iatoolkit.infra.llm_response import LLMResponse, ToolCall, Usage
from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.services.chat_stream import TurnCancelled
from iatoolkit.infra.llm_providers.attachment_mime import (
    is_image_mime,
    is_inline_image_mime,
    resolve_attachment_mime,
)
import mimetypes
import re
import base64
import time


class OpenAIAdapter:
    """Adaptador para la API de OpenAI"""

    #: Can report text and reasoning as they arrive (BL-023).
    supports_streaming = True

    #: The client is built with `max_retries=0` (`LLMProxy.DEFAULT_MAX_RETRIES`),
    #: so one bad answer from the provider, or from a gateway in front of it,
    #: failed the whole task. A connection that never opened and a 502/503 are
    #: asked again. A gateway can answer 503 after a minute of waiting, so the
    #: repeat may pay for a second generation: it is rare, and losing the task
    #: costs more. A timeout or a 504 is not repeated: it already took the whole
    #: wait, and the provider may still be generating.
    _TRANSIENT_STATUS_CODES = frozenset({502, 503})
    _TRANSIENT_RETRY_DELAYS_SECONDS = (1.0, 3.0)

    def __init__(self, openai_client):
        self.client = openai_client

    #: Reasoning models whose reasoning can travel between calls as encrypted
    #: items, for a model the catalogue does not describe: a model without
    #: reasoning answers the `include` with a 400. When the catalogue knows the
    #: model, the proxy says so (`carries_reasoning`) and this is not read.
    #: Every generation from gpt-5 on reasons.
    _ENCRYPTED_REASONING_MODELS = re.compile(r"o\d|gpt-(?:[5-9]|\d{2,})(?!\d)")

    def create_response(self,
                        model: str,
                        input: List[Dict],
                        context_history: Optional[List[Dict]] = None,
                        tools: Optional[List[Dict]] = None,
                        text: Optional[Dict] = None,
                        reasoning: Optional[Dict] = None,
                        tool_choice: str = "auto",
                        images: Optional[List[Dict]] = None,
                        attachments: Optional[List[Dict]] = None,
                        store: Optional[bool] = None,
                        metadata: Optional[Dict[str, str]] = None,
                        telemetry_execution: Any = None,
                        carries_reasoning: Optional[bool] = None,
                        stream_callbacks: Any = None) -> LLMResponse:
        """Llamada a la API de OpenAI y mapeo a estructura común.

        IAToolkit owns the history (BL-009): every call carries the whole
        conversation and nothing is kept at OpenAI. `store` is always False,
        whatever a prompt or company.yaml still declares; it is accepted only so
        configurations that set it keep loading.
        """
        _ = store
        try:
            input = self._normalize_input_items(
                input_items=input,
                context_history=context_history,
            )

            # Handle multimodal input if images are present
            if images or attachments:
                input = self._prepare_multimodal_input(input, images or [], attachments or [])

            # Preparar parámetros para OpenAI
            params = {
                'model': model,
                'input': input
            }

            # Nothing stays at OpenAI: the next call sends the history again.
            params['store'] = False
            if self._carries_encrypted_reasoning(model, carries_reasoning):
                # Without a stored response the model would lose its reasoning
                # between tool rounds; it comes back encrypted and is sent again.
                params['include'] = ["reasoning.encrypted_content"]
            if tools:
                params['tools'] = tools
            if text:
                params['text'] = text
            if reasoning:
                params['reasoning'] = reasoning
            if metadata:
                params['metadata'] = metadata
            tool_choice_payload = self._map_tool_choice(tool_choice, tools or [])
            if tool_choice_payload is not None:
                params['tool_choice'] = tool_choice_payload

            self._record_telemetry_input(telemetry_execution, params)

            # Llamar a la API de OpenAI
            if stream_callbacks is not None:
                self._request_reasoning_summary(params, model, carries_reasoning)
                openai_response = self._create_streamed_response(params, stream_callbacks)
            else:
                openai_response = self._create_with_retry(params)

            # Mapear la respuesta a estructura común
            return self._map_openai_response(openai_response)

        except TurnCancelled:
            raise
        except Exception as e:
            error_message = f"Error calling OpenAI API: {str(e)}"
            logging.error(error_message)

            raise IAToolkitException(IAToolkitException.ErrorType.LLM_ERROR, error_message)

    @classmethod
    def _is_transient(cls, error: Exception) -> bool:
        if isinstance(error, openai.APITimeoutError):  # a subclass of APIConnectionError
            return False
        if isinstance(error, openai.APIConnectionError):
            return True
        return isinstance(error, openai.APIStatusError) and error.status_code in cls._TRANSIENT_STATUS_CODES

    def _create_with_retry(self, params: Dict[str, Any]):
        """`responses.create`, asked again after a passing failure.

        With `stream=True` this covers only opening the stream: once text is
        arriving, a failure is never retried (BL-023).
        """
        for attempt, delay in enumerate(self._TRANSIENT_RETRY_DELAYS_SECONDS, start=1):
            try:
                return self.client.responses.create(**params)
            except Exception as e:
                if not self._is_transient(e):
                    raise
                logging.warning("OpenAI call failed (attempt %s); retrying in %ss: %s", attempt, delay, e)
                time.sleep(delay)
        return self.client.responses.create(**params)

    #: Clients whose organization OpenAI refused reasoning summaries to (it
    #: requires a verified organization): not asked again in this process.
    _summary_refused_clients: set = set()

    def _request_reasoning_summary(self, params: Dict[str, Any], model: str,
                                   carries_reasoning: Optional[bool]) -> None:
        """Asks a reasoning model for its reasoning summary, for the chat to show (BL-023).

        Without `reasoning.summary` the Responses API reasons but returns no
        summary, so `reasoning_content` stays empty. Only for streamed chat
        turns; a summary the caller already set is kept.
        """
        if id(self.client) in self._summary_refused_clients:
            return
        if not self._carries_encrypted_reasoning(model, carries_reasoning):
            return
        reasoning = dict(params.get("reasoning") or {})
        if str(reasoning.get("effort") or "").strip().lower() == "none" or reasoning.get("summary"):
            return
        reasoning["summary"] = "auto"
        params["reasoning"] = reasoning

    @staticmethod
    def _is_summary_refusal(error: Exception) -> bool:
        message = str(error).lower()
        return "summar" in message and ("verif" in message or "organization" in message or "not supported" in message)

    def _create_streamed_response(self, params: Dict[str, Any], stream_callbacks: Any):
        try:
            return self._read_stream(params, stream_callbacks)
        except openai.BadRequestError as e:
            if not (params.get("reasoning") or {}).get("summary") or not self._is_summary_refusal(e):
                raise
            # The organization cannot get summaries: answer without them.
            logging.warning("OpenAI refused reasoning summaries; streaming without them: %s", e)
            self._summary_refused_clients.add(id(self.client))
            params["reasoning"] = {k: v for k, v in params["reasoning"].items() if k != "summary"}
            return self._read_stream(params, stream_callbacks)

    def _read_stream(self, params: Dict[str, Any], stream_callbacks: Any):
        """The same `Response` as `responses.create`, read as a stream (BL-023).

        Text and reasoning-summary deltas go to `stream_callbacks` as they
        arrive; the `response.completed` event carries the whole response, so
        mapping, usage, tool calls and encrypted reasoning are exactly those of
        a call without streaming.
        """
        final_response = None
        failure = None
        summary_parts_seen = set()
        stream = self._create_with_retry({**params, "stream": True})
        try:
            for event in stream:
                stream_callbacks.raise_if_cancelled()
                event_type = getattr(event, "type", "") or ""
                if event_type == "response.output_text.delta":
                    stream_callbacks.on_text_delta(getattr(event, "delta", "") or "")
                elif event_type == "response.reasoning_summary_part.added":
                    # Summary parts read as paragraphs, like the final reasoning_content.
                    part_key = (getattr(event, "item_id", None), getattr(event, "summary_index", None))
                    if summary_parts_seen:
                        stream_callbacks.on_reasoning_delta("\n")
                    summary_parts_seen.add(part_key)
                elif event_type == "response.reasoning_summary_text.delta":
                    stream_callbacks.on_reasoning_delta(getattr(event, "delta", "") or "")
                elif event_type in ("response.completed", "response.incomplete"):
                    final_response = getattr(event, "response", None)
                elif event_type == "response.failed":
                    failed = getattr(event, "response", None)
                    failure = getattr(getattr(failed, "error", None), "message", None) or "response failed"
                elif event_type == "error":
                    failure = getattr(event, "message", None) or "stream error"
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()

        if failure:
            raise IAToolkitException(IAToolkitException.ErrorType.LLM_ERROR, f"Error calling OpenAI API: {failure}")
        if final_response is None:
            raise IAToolkitException(
                IAToolkitException.ErrorType.LLM_ERROR,
                "Error calling OpenAI API: the stream ended without a response.",
            )
        return final_response

    @classmethod
    def _carries_encrypted_reasoning(cls, model: str, carries_reasoning: Optional[bool] = None) -> bool:
        if carries_reasoning is not None:
            return carries_reasoning
        name = str(model or "").strip().lower()
        if "-chat" in name:
            return False  # gpt-5-chat-latest and the like do not reason
        return cls._ENCRYPTED_REASONING_MODELS.match(name) is not None

    def _normalize_input_items(
        self,
        input_items: Optional[List[Dict]],
        context_history: Optional[List[Dict]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Normalize our internal history format to the subset accepted by Responses API.

        The client-side history comes first, then the items of the current call.

        Important cases:
        - Assistant messages with `tool_calls` must become top-level `function_call` items.
        - An assistant message's encrypted reasoning items go back in front of its
          own message and calls, the order OpenAI produced them in.
        - `function_call_output` items must not include internal-only fields such as `status`.
        """
        combined_input: List[Dict[str, Any]] = []
        combined_input.extend(context_history or [])
        combined_input.extend(input_items or [])

        normalized_items: List[Dict[str, Any]] = []

        for item in combined_input:
            if not isinstance(item, dict):
                continue

            item_type = str(item.get("type") or "").strip().lower()
            if item_type == "function_call_output":
                call_id = str(item.get("call_id") or "").strip()
                if not call_id:
                    continue

                normalized_items.append({
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": item.get("output", ""),
                })
                continue

            if item_type == "reasoning":
                reasoning_item = self._normalize_reasoning_item(item)
                if reasoning_item:
                    normalized_items.append(reasoning_item)
                continue

            if item_type == "function_call":
                normalized_items.extend(self._normalize_tool_call_items([item]))
                continue

            role = str(item.get("role") or "").strip().lower()
            if role == "model":
                role = "assistant"

            content = item.get("content")
            if role == "assistant":
                normalized_items.extend(self._reasoning_items_from(item.get("reasoning_details")))
            tool_calls = self._normalize_tool_call_items(item.get("tool_calls"))
            if tool_calls:
                if role == "assistant" and content not in (None, "", []):
                    normalized_items.append({
                        "role": role,
                        "content": content,
                    })
                normalized_items.extend(tool_calls)
                continue

            if role:
                normalized_items.append({
                    "role": role,
                    "content": content,
                })

        return normalized_items

    @classmethod
    def _reasoning_items_from(cls, reasoning_details: Any) -> List[Dict[str, Any]]:
        """The OpenAI reasoning items stored with an assistant message, ready to resend.

        `reasoning_details` is shared with other adapters (OpenRouter writes
        `reasoning.text` blocks there); only items of type `reasoning` carrying
        encrypted content are OpenAI's and make sense to send back.
        """
        if not isinstance(reasoning_details, list):
            return []
        items = []
        for detail in reasoning_details:
            item = cls._normalize_reasoning_item(detail)
            if item:
                items.append(item)
        return items

    @staticmethod
    def _normalize_reasoning_item(detail: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(detail, dict) or detail.get("type") != "reasoning":
            return None
        encrypted = detail.get("encrypted_content")
        if not encrypted:
            return None
        item = {
            "type": "reasoning",
            "summary": detail.get("summary") if isinstance(detail.get("summary"), list) else [],
            "encrypted_content": encrypted,
        }
        if detail.get("id"):
            item["id"] = detail["id"]
        return item

    @staticmethod
    def _normalize_tool_call_items(tool_calls: Any) -> List[Dict[str, Any]]:
        normalized_tool_calls: List[Dict[str, Any]] = []
        if not isinstance(tool_calls, list):
            return normalized_tool_calls

        for tool_call in tool_calls:
            if isinstance(tool_call, dict):
                function = tool_call.get("function") or {}
                call_id = str(
                    tool_call.get("call_id")
                    or tool_call.get("id")
                    or ""
                ).strip()
                name = str(function.get("name") or tool_call.get("name") or "").strip()
                arguments = str(function.get("arguments") or tool_call.get("arguments") or "{}")
            else:
                function = getattr(tool_call, "function", None)
                call_id = str(
                    getattr(tool_call, "call_id", None)
                    or getattr(tool_call, "id", None)
                    or ""
                ).strip()
                name = str(
                    getattr(function, "name", None)
                    or getattr(tool_call, "name", None)
                    or ""
                ).strip()
                arguments = str(
                    getattr(function, "arguments", None)
                    or getattr(tool_call, "arguments", None)
                    or "{}"
                )

            if not call_id or not name:
                continue

            normalized_tool_calls.append({
                "type": "function_call",
                "call_id": call_id,
                "name": name,
                "arguments": arguments,
            })

        return normalized_tool_calls

    @staticmethod
    def _record_telemetry_input(telemetry_execution: Any, payload: Dict[str, Any]) -> None:
        record_input = getattr(telemetry_execution, "record_input", None)
        if callable(record_input):
            record_input(payload)

    @staticmethod
    def _map_tool_choice(tool_choice: str, tools_payload: List[Dict]) -> Optional[Dict | str]:
        if tool_choice in ("", None, "auto"):
            return None

        if tool_choice in {"none", "required"}:
            return tool_choice

        tool_names = {
            tool.get("name")
            for tool in (tools_payload or [])
            if isinstance(tool, dict) and tool.get("type") == "function" and tool.get("name")
        }
        if tool_choice in tool_names:
            return {"type": "function", "name": tool_choice}

        return tool_choice

    def _prepare_multimodal_input(
        self,
        messages: List[Dict],
        images: List[Dict],
        attachments: List[Dict],
    ) -> List[Dict]:
        """
        Transforma el mensaje del usuario de texto simple a contenido multimodal (texto + imágenes)
        usando el formato de Responses API (input_text/input_image).
        """
        # Encontrar el último mensaje del usuario
        target_message = None
        for msg in reversed(messages):
            if msg.get('role') == 'user':
                target_message = msg
                break

        if not target_message:
            return messages

        text_content = target_message.get('content', '')
        content_parts = []

        # Agregar parte de texto (Responses API)
        if text_content:
            content_parts.append({"type": "input_text", "text": text_content})

        # Agregar partes de imagen (Responses API)
        for img in images:
            filename = str(img.get('name') or img.get('filename') or '').strip()
            mime_type = str(img.get("mime_type") or img.get("type") or "").strip().lower()
            if not mime_type:
                mime_type = mimetypes.guess_type(filename)[0] or 'image/jpeg'

            raw_url = str(img.get("url") or img.get("image_url") or "").strip()
            if raw_url:
                url = raw_url
            else:
                base64_data = str(img.get('base64') or img.get('content') or '').strip()
                if not base64_data:
                    continue
                url = self._to_data_url(base64_data, mime_type)

            content_parts.append({
                "type": "input_image",
                "image_url": url
            })

        # Agregar archivos nativos (Responses API)
        for attachment in attachments:
            filename = attachment.get("name") or attachment.get("filename") or "attachment"
            mime_type = resolve_attachment_mime(attachment)
            base64_data = str(attachment.get("base64") or attachment.get("content") or "").strip()
            if not base64_data:
                continue

            # OpenAI rejects images as input_file: send them as input_image.
            if is_image_mime(mime_type):
                if not is_inline_image_mime(mime_type):
                    logging.warning(
                        "Skipping image attachment '%s': %s is not supported by OpenAI image input.",
                        filename,
                        mime_type,
                    )
                    continue
                content_parts.append({
                    "type": "input_image",
                    "image_url": self._to_data_url(base64_data, mime_type),
                })
                continue

            file_data = self._to_data_url(base64_data, mime_type)
            content_parts.append({
                "type": "input_file",
                "filename": filename,
                "file_data": file_data,
            })

        # Construir nueva lista de mensajes con el contenido actualizado
        final_messages = []
        for msg in messages:
            if msg is target_message:
                new_msg = msg.copy()
                new_msg['content'] = content_parts
                final_messages.append(new_msg)
            else:
                final_messages.append(msg)

        return final_messages

    @staticmethod
    def _to_data_url(base64_data: str, mime_type: str) -> str:
        payload = str(base64_data or "").strip()
        if payload.lower().startswith("data:") and "," in payload:
            return payload
        try:
            # Validate base64 quickly; preserve original payload if valid.
            base64.b64decode(payload, validate=True)
            return f"data:{mime_type};base64,{payload}"
        except Exception:
            # If it already includes non-standard wrapping, pass as-is.
            return payload

    def _map_openai_response(self, openai_response) -> LLMResponse:
        """Mapear respuesta de OpenAI (Responses API) a estructura común."""
        tool_calls: List[ToolCall] = []
        content_parts: List[Dict] = []
        output_text = ""

        output_items = getattr(openai_response, "output", None) or []

        for item in output_items:
            item_type = getattr(item, "type", "") or ""

            # 1) Tool calls: function_call
            if item_type == "function_call":
                tool_calls.append(ToolCall(
                    call_id=getattr(item, "call_id", "") or "",
                    type=item_type,
                    name=getattr(item, "name", "") or "",
                    arguments=getattr(item, "arguments", "{}") or "{}",
                ))
                continue

            # 2) Tool calls: image_generation_call -> base64 en item.result
            if item_type == "image_generation_call":
                b64 = getattr(item, "result", None) or ""
                if b64:
                    content_parts.append({
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": b64
                        }
                    })
                    content_parts.append({
                        "type": "text",
                        "text": f"![Imagen Generada](data:image/png;base64,{b64})"
                    })
                continue

            # 3) Mensajes: solo texto
            if item_type == "message":
                msg_content = getattr(item, "content", None) or []
                for part in msg_content:
                    part_type = getattr(part, "type", "") or ""
                    if part_type in ("output_text", "text"):
                        text_content = getattr(part, "text", "") or ""
                        if text_content:
                            output_text += text_content
                            content_parts.append({"type": "text", "text": text_content})
                continue

        # Fallback: si la API rellenó output_text directo
        if not output_text:
            output_text = getattr(openai_response, "output_text", "") or ""
            if output_text and not content_parts:
                content_parts.append({"type": "text", "text": output_text})

        usage = Usage(
            input_tokens=openai_response.usage.input_tokens if openai_response.usage else 0,
            output_tokens=openai_response.usage.output_tokens if openai_response.usage else 0,
            total_tokens=openai_response.usage.total_tokens if openai_response.usage else 0,
            **Usage.cache_details(getattr(openai_response.usage, "input_tokens_details", None)),
        )

        status = openai_response.status
        reasoning_details = self._extract_encrypted_reasoning_items(openai_response) or None
        if status == "incomplete":
            details = getattr(openai_response, "incomplete_details", None)
            reason = getattr(details, "reason", None)
            logging.warning("[OpenAIAdapter] Unfinished response from %s: %s", openai_response.model, reason)
            if reason == "content_filter":
                status = "refusal"
            # The arguments of its calls may be cut, and OpenAI refuses reasoning
            # sent back without what followed it.
            tool_calls = []
            reasoning_details = None

        reasoning_list = self._extract_reasoning_content(openai_response)
        reasoning_str = "\n".join(reasoning_list)

        return LLMResponse(
            id=openai_response.id,
            model=openai_response.model,
            status=status,
            output_text=output_text,
            output=tool_calls,
            usage=usage,
            reasoning_content=reasoning_str,
            reasoning_details=reasoning_details,
            content_parts=content_parts
        )

    @staticmethod
    def _extract_encrypted_reasoning_items(openai_response) -> List[Dict[str, Any]]:
        """The response's reasoning items that can be sent back on the next call."""
        items: List[Dict[str, Any]] = []
        for item in getattr(openai_response, "output", None) or []:
            if getattr(item, "type", None) != "reasoning":
                continue
            encrypted = getattr(item, "encrypted_content", None)
            if not encrypted:
                continue
            summary = []
            for part in getattr(item, "summary", None) or []:
                text = getattr(part, "text", None)
                if text:
                    summary.append({"type": "summary_text", "text": str(text)})
            reasoning_item = {"type": "reasoning", "summary": summary, "encrypted_content": encrypted}
            item_id = getattr(item, "id", None)
            if item_id:
                reasoning_item["id"] = item_id
            items.append(reasoning_item)
        return items

    def _extract_reasoning_content(self, openai_response) -> List[str]:
        """
        Extract reasoning summaries (preferred) or reasoning content fragments from Responses API output.

        Format required by caller:
          1. reason is ...
          2. reason is ...
        """
        reasons: List[str] = []

        output_items = getattr(openai_response, "output", None) or []
        for item in output_items:
            if getattr(item, "type", None) != "reasoning":
                continue

            # 1) Preferred: reasoning summaries (requires reasoning={"summary":"auto"} or similar)
            summary = getattr(item, "summary", None) or []
            for s in summary:
                text = getattr(s, "text", None)
                if text:
                    reasons.append(str(text).strip())

            # 2) Fallback: some responses may carry reasoning content in "content"
            # (e.g., content parts like {"type":"reasoning_text","text":"..."}).
            content = getattr(item, "content", None) or []
            for c in content:
                text = getattr(c, "text", None)
                if text:
                    reasons.append(str(text).strip())

        return reasons
