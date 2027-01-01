# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

import base64
import json
import logging
import re
import time
import uuid
from typing import Any, Dict, List, Optional

import httpx
from google.genai import errors, types

from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.infra.llm_providers.attachment_mime import is_image_mime, resolve_attachment_mime
from iatoolkit.infra.llm_response import LLMResponse, ToolCall, Usage
from iatoolkit.services.chat_stream import TurnCancelled


class GeminiAdapter:
    """Adapter for the Gemini API (`generateContent`).

    Stateless: one instance is shared by every company that uses the same key,
    and every request is built only from the history it receives. The calls of a
    tool round come back in the assistant message's `tool_calls`, and the
    signatures Gemini put on them in its `reasoning_details`.
    """

    #: Reports text and reasoning as they arrive (BL-023).
    supports_streaming = True

    #: Waits before asking again after a failure that usually passes. A timeout
    #: is not repeated: the model may already have done, and billed, the work.
    _TRANSIENT_RETRY_DELAYS_SECONDS = (0.75, 2.0)
    _TRANSIENT_STATUS_CODES = frozenset({500, 502, 503})

    _VERSION_PATTERN = re.compile(r"gemini-(\d{1,2})(?:\.(\d{1,2}))?(?!\d)")
    #: A name without a version (an alias) is taken as a current model.
    _CURRENT_VERSION = (99, 0)

    #: 2.5 models take a number of tokens; the later ones, a level by name.
    _THINKING_BUDGETS = {"minimal": 1024, "low": 1024, "medium": 8192, "high": 24576, "xhigh": 24576}
    #: The only models that take XHIGH.
    _XHIGH_FAMILIES = ("neon", "hydrogen", "helium")

    _SIGNATURE_TYPE = "gemini.thought_signature"
    #: What Google documents for a call that has no signature of its own. The SDK
    #: encodes the bytes, so these are the ones that travel as that very text.
    _NO_SIGNATURE = base64.urlsafe_b64decode("skip_thought_signature_validator")

    _IMAGE_MIME_TYPES = frozenset({
        "image/png", "image/jpeg", "image/webp", "image/heic", "image/heif", "image/gif", "image/avif",
    })

    #: `finish_reason` values other than STOP and the status they get; the ones
    #: not listed are "failed". Tool calls in such a response are never run.
    _UNFINISHED_STATUS = {
        "MAX_TOKENS": "incomplete",
        "CONTINUATION": "incomplete",
        "SAFETY": "refusal",
        "RECITATION": "refusal",
        "LANGUAGE": "refusal",
        "BLOCKLIST": "refusal",
        "PROHIBITED_CONTENT": "refusal",
        "SPII": "refusal",
        "IMAGE_SAFETY": "refusal",
        "IMAGE_PROHIBITED_CONTENT": "refusal",
        "IMAGE_RECITATION": "refusal",
    }

    _SAFETY_SETTINGS = tuple(
        types.SafetySetting(category=category, threshold="BLOCK_NONE")
        for category in (
            "HARM_CATEGORY_HATE_SPEECH",
            "HARM_CATEGORY_HARASSMENT",
            "HARM_CATEGORY_SEXUALLY_EXPLICIT",
            "HARM_CATEGORY_DANGEROUS_CONTENT",
        )
    )

    def __init__(self, gemini_client):
        self.client = gemini_client

    def create_response(self,
                        model: str,
                        input: List[Dict],
                        context_history: Optional[List[Dict]] = None,
                        tools: Optional[List[Dict]] = None,
                        text: Optional[Dict] = None,
                        reasoning: Optional[Dict] = None,
                        tool_choice: Optional[str] = "auto",
                        images: Optional[List[Dict]] = None,
                        attachments: Optional[List[Dict]] = None,
                        store: Optional[bool] = None,
                        metadata: Optional[Dict[str, str]] = None,
                        telemetry_execution: Any = None,
                        reasoning_effort: Optional[str] = None,
                        stream_callbacks: Any = None) -> LLMResponse:
        """
        Calls the Gemini API and maps the response to common LLMResponse.

        Gemini receives the whole client-side history on every call. `store` and
        `metadata` are not sent.
        """
        _ = store
        _ = metadata

        try:
            system_instruction, contents = self._prepare_contents(
                model, (context_history or []) + input, images or [], attachments or [])
            config = self._build_config(
                model=model,
                system_instruction=system_instruction,
                tools=tools or [],
                text=text or {},
                effort=str(reasoning_effort or (reasoning or {}).get("effort") or "").strip().lower(),
                tool_choice=tool_choice,
            )
            self._record_telemetry_input(
                telemetry_execution, {"model": model, "contents": contents, "config": dict(config)})

            chunks = self._send(model, contents, config, stream_callbacks)
            response = self._map_gemini_response(chunks, model)
        except TurnCancelled:
            raise
        except Exception as e:
            error_message = f"Error calling Gemini API: {str(e)}"
            if getattr(e, "code", None) == 429:
                error_message = f"Se ha excedido la cuota de la API de Gemini: {str(e)}"
            elif "input token count" in str(e).lower():
                # The name the rest of the application knows this failure by.
                error_message = f"{error_message} (context_length_exceeded)"
            logging.error(error_message)
            raise IAToolkitException(IAToolkitException.ErrorType.LLM_ERROR, error_message) from e

        if response.status == "incomplete" and config.get("response_json_schema") is not None:
            raise IAToolkitException(
                IAToolkitException.ErrorType.LLM_ERROR,
                "Gemini truncó la respuesta JSON por límite de salida (MAX_TOKENS). "
                "Aumenta max_output_tokens o divide la extracción en varias llamadas.",
            )
        return response

    @staticmethod
    def _record_telemetry_input(telemetry_execution: Any, payload: Dict[str, Any]) -> None:
        record_input = getattr(telemetry_execution, "record_input", None)
        if callable(record_input):
            record_input(payload)

    # ------------------------------------------------------------------
    # What each model accepts
    # ------------------------------------------------------------------

    @classmethod
    def _model_version(cls, model: str) -> tuple[int, int]:
        match = cls._VERSION_PATTERN.search(str(model or "").lower())
        return (int(match[1]), int(match[2] or 0)) if match else cls._CURRENT_VERSION

    @classmethod
    def _build_thinking(cls, model: str, effort: str) -> Optional[Dict[str, Any]]:
        """Our reasoning levels in Gemini's terms, plus a readable summary.

        An unsupported level is a 400, so each one goes to the nearest the model
        takes. Without a configured level the model keeps its own.
        """
        name = str(model or "").lower()
        version = cls._model_version(model)
        if version < (2, 5):
            return None
        thinking: Dict[str, Any] = {"include_thoughts": True}
        if effort not in cls._THINKING_BUDGETS:
            return thinking
        if version < (3, 0):
            thinking["thinking_budget"] = cls._THINKING_BUDGETS[effort]
            return thinking
        if effort == "minimal" and not (("flash" in name and version < (3, 7)) or "helium" in name):
            effort = "low"
        elif effort == "xhigh" and not any(family in name for family in cls._XHIGH_FAMILIES):
            effort = "high"
        thinking["thinking_level"] = effort.upper()
        return thinking

    # ------------------------------------------------------------------
    # Request
    # ------------------------------------------------------------------

    def _build_config(self, model: str, system_instruction: Optional[str], tools: List[Dict], text: Dict,
                      effort: str, tool_choice: Optional[str]) -> Dict[str, Any]:
        version = self._model_version(model)
        config: Dict[str, Any] = {"safety_settings": list(self._SAFETY_SETTINGS)}
        if system_instruction:
            config["system_instruction"] = system_instruction
        if text.get("max_tokens"):
            # Without it, the limit is the model's own: thinking counts against it.
            config["max_output_tokens"] = int(text["max_tokens"])
        if version < (4, 0):  # from 4 on they have no effect
            for key in ("temperature", "top_p"):
                if text.get(key) is not None:
                    config[key] = float(text[key])

        thinking = self._build_thinking(model, effort)
        if thinking:
            config["thinking_config"] = thinking

        declarations = self._prepare_tools(tools)
        mode = None
        if declarations:
            mode, allowed = self._map_tool_choice(tool_choice, declarations)
            config["tools"] = [types.Tool(function_declarations=declarations)]
            config["tool_config"] = types.ToolConfig(function_calling_config=types.FunctionCallingConfig(
                mode=mode, allowed_function_names=allowed))
            config["automatic_function_calling"] = {"disable": True}

        schema = text.get("response_schema")
        # JSON output is refused next to tools before Gemini 3, and next to a
        # forced call in any model. The prompt carries the schema too.
        if schema is not None and (not declarations or (version >= (3, 0) and mode != "ANY")):
            config["response_mime_type"] = str(text.get("response_mime_type") or "application/json")
            config["response_json_schema"] = self._clean_json_schema(schema)
        return config

    @classmethod
    def _prepare_tools(cls, tools: List[Dict]) -> List[types.FunctionDeclaration]:
        declarations = []
        for tool in tools:
            function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            if tool.get("type") != "function" or not function.get("name"):
                continue
            declarations.append(types.FunctionDeclaration(
                name=function["name"],
                description=function.get("description") or "",
                parameters_json_schema=cls._clean_json_schema(
                    function.get("parameters") or {"type": "object", "properties": {}}),
            ))
        return declarations

    @classmethod
    def _clean_json_schema(cls, schema: Any) -> Any:
        """Gemini reads JSON Schema, except that nothing may go next to a `$ref`."""
        if isinstance(schema, list):
            return [cls._clean_json_schema(item) for item in schema]
        if not isinstance(schema, dict):
            return schema
        if isinstance(schema.get("$ref"), str):
            schema = {key: value for key, value in schema.items() if key.startswith("$")}
        return {key: cls._clean_json_schema(value) for key, value in schema.items()}

    @staticmethod
    def _map_tool_choice(tool_choice: Optional[str],
                         declarations: List[types.FunctionDeclaration]) -> tuple[str, Optional[List[str]]]:
        if tool_choice == "none":
            return "NONE", None
        if tool_choice == "required":
            return "ANY", None
        if tool_choice in {declaration.name for declaration in declarations}:
            return "ANY", [tool_choice]
        return "AUTO", None

    def _prepare_contents(self, model: str, input_items: List[Dict], images: List[Dict],
                          attachments: List[Dict]) -> tuple[Optional[str], List[types.Content]]:
        """The history as Gemini wants it.

        The results of a tool round travel together in one content, right after
        the model's content with their calls: as many as calls, or it is a 400.
        A call without a result and a result without its call are both repaired.
        """
        takes_ids = self._model_version(model) >= (3, 0)
        system_parts: List[str] = []
        contents: List[types.Content] = []
        files_attached = False
        #: Calls of the last model content still waiting for their result, id -> name.
        pending_calls: Dict[str, str] = {}
        results: Dict[str, types.Part] = {}
        call_order: List[str] = []

        def close_round() -> None:
            """Adds the results of the open round, in the order of its calls."""
            for call_id, name in pending_calls.items():
                results[call_id] = self._function_response(
                    call_id if takes_ids else None, name, {"error": "This call has no recorded result."})
            if call_order:
                contents.append(types.Content(role="user", parts=[results[call_id] for call_id in call_order]))
            pending_calls.clear()
            results.clear()
            call_order.clear()

        last_question = max(
            (i for i, item in enumerate(input_items)
             if item.get("role") == "user" and item.get("type") != "function_call_output"),
            default=-1,
        )

        for index, item in enumerate(input_items):
            if item.get("type") == "function_call_output":
                call_id = str(item.get("call_id") or "")
                name = pending_calls.pop(call_id, None)
                if name:
                    results[call_id] = self._function_response(
                        call_id if takes_ids else None, name, self._tool_output_object(item.get("output", "")))
                else:
                    logging.warning("[GeminiAdapter] Tool output without its call (call_id=%s): sent as text.", call_id)
                    close_round()
                    contents.append(types.Content(
                        role="user", parts=[types.Part(text=f"Tool result:\n{item.get('output', '')}")]))
                continue

            role = item.get("role")
            content = self._normalize_content_to_text(item.get("content", ""))

            if role == "system":
                if content:
                    system_parts.append(content)
                continue

            if role == "user":
                close_round()
                parts = []
                if index == last_question:
                    parts.extend(self._file_parts(images, attachments))
                    files_attached = True
                if content.strip():
                    parts.append(types.Part(text=content))
                if parts:
                    contents.append(types.Content(role="user", parts=parts))
                continue

            if role not in ("assistant", "model"):
                logging.debug("[GeminiAdapter] Skipping unsupported role: %s", role)
                continue

            close_round()
            calls = self._history_calls(item.get("tool_calls"))
            parts = self._model_parts(
                content, calls, item.get("reasoning_details"), takes_ids=takes_ids,
                # Gemini 3 and later refuse the current turn when its calls are not signed.
                needs_signature=takes_ids and index > last_question,
            )
            if parts:
                contents.append(types.Content(role="model", parts=parts))
            for call_id, name, _ in calls:
                pending_calls[call_id] = name
                call_order.append(call_id)

        close_round()
        if not files_attached:
            parts = self._file_parts(images, attachments)
            if parts:
                contents.append(types.Content(role="user", parts=parts))

        return "\n".join(system_parts) or None, contents

    def _model_parts(self, content: str, calls: List[tuple], reasoning_details: Any, *,
                     takes_ids: bool, needs_signature: bool) -> List[types.Part]:
        signatures: Dict[Any, bytes] = {
            detail.get("call_id"): base64.b64decode(detail["signature"])
            for detail in (reasoning_details if isinstance(reasoning_details, list) else [])
            if isinstance(detail, dict) and detail.get("type") == self._SIGNATURE_TYPE and detail.get("signature")
        }
        parts: List[types.Part] = []
        if content.strip():
            parts.append(types.Part(text=content))
            if None in signatures:
                # As it arrives in a stream: in an empty text of its own.
                parts.append(types.Part(text="", thought_signature=signatures[None]))
        for position, (call_id, name, arguments) in enumerate(calls):
            signature = signatures.get(call_id)
            # Of several parallel calls, only the first one is signed.
            if signature is None and needs_signature and position == 0:
                signature = self._NO_SIGNATURE
            parts.append(types.Part(
                function_call=types.FunctionCall(id=call_id if takes_ids else None, name=name, args=arguments),
                thought_signature=signature,
            ))
        return parts

    @classmethod
    def _history_calls(cls, tool_calls: Any) -> List[tuple[str, str, Dict[str, Any]]]:
        calls: Dict[str, tuple] = {}
        for call in tool_calls if isinstance(tool_calls, list) else []:
            if not isinstance(call, dict):
                continue
            function = call.get("function") or {}
            call_id, name = str(call.get("id") or ""), str(function.get("name") or "")
            if call_id and name:
                calls[call_id] = (call_id, name, cls._normalize_tool_input(function.get("arguments")))
        return list(calls.values())

    @staticmethod
    def _function_response(call_id: Optional[str], name: str, response: Dict[str, Any]) -> types.Part:
        return types.Part(function_response=types.FunctionResponse(id=call_id, name=name, response=response))

    @staticmethod
    def _tool_output_object(output: Any) -> Dict[str, Any]:
        if isinstance(output, str):
            try:
                output = json.loads(output)
            except ValueError:
                pass
        return output if isinstance(output, dict) else {"result": output}

    @classmethod
    def _file_parts(cls, images: List[Dict], attachments: List[Dict]) -> List[types.Part]:
        """The turn's files, which go before the text that asks about them."""
        parts: List[types.Part] = []
        files = [(image, resolve_attachment_mime(image, default="image/jpeg")) for image in images]
        files += [(attachment, resolve_attachment_mime(attachment)) for attachment in attachments]
        for file, mime_type in files:
            name = str(file.get("name") or file.get("filename") or "attachment")
            mime_type = {"image/jpg": "image/jpeg", "application/xml": "text/xml"}.get(mime_type, mime_type)
            data = cls._decode_base64(file.get("base64") or file.get("content"))
            if not data or not cls._accepts_file(mime_type):
                logging.warning("[GeminiAdapter] Skipping file '%s' (%s): empty or not supported.", name, mime_type)
                continue
            if not is_image_mime(mime_type):
                # The API takes no name with the file, and the person may refer to it by name.
                parts.append(types.Part(text=f"File: {name}"))
            parts.append(types.Part.from_bytes(data=data, mime_type=mime_type))
        return parts

    @classmethod
    def _accepts_file(cls, mime_type: str) -> bool:
        return (
            mime_type in cls._IMAGE_MIME_TYPES
            or mime_type in ("application/pdf", "application/json", "application/rtf")
            or mime_type.startswith(("text/", "audio/", "video/"))
        )

    @staticmethod
    def _decode_base64(payload: Any) -> bytes:
        if isinstance(payload, bytes):
            return payload
        payload = str(payload or "").strip()
        if payload.lower().startswith("data:") and "," in payload:
            payload = payload.split(",", 1)[1]
        try:
            return base64.b64decode(payload)
        except ValueError:
            return b""

    @staticmethod
    def _normalize_content_to_text(content: Any) -> str:
        if isinstance(content, list):
            return "\n".join(
                str(part["text"]) for part in content
                if isinstance(part, dict) and part.get("type") in ("text", "output_text", "input_text")
                and part.get("text")
            )
        return "" if content is None else str(content)

    # ------------------------------------------------------------------
    # Call
    # ------------------------------------------------------------------

    def _send(self, model: str, contents: List[types.Content], config: Dict[str, Any],
              stream_callbacks: Any) -> List[Any]:
        try:
            return self._stream_with_retry(model, contents, config, stream_callbacks)
        except errors.ClientError as e:
            # A model whose levels are not the ones we know, or that does not think.
            if e.code != 400 or "thinking" not in str(e).lower() or "thinking_config" not in config:
                raise
            logging.warning("[GeminiAdapter] %s refused the reasoning settings; asking again without them: %s",
                            model, e)
            config.pop("thinking_config")
            return self._stream_with_retry(model, contents, config, stream_callbacks)

    @classmethod
    def _is_transient(cls, error: Exception) -> bool:
        if isinstance(error, httpx.TransportError):
            return not isinstance(error, httpx.TimeoutException)
        return isinstance(error, errors.APIError) and error.code in cls._TRANSIENT_STATUS_CODES

    def _stream_with_retry(self, model: str, contents: List[types.Content], config: Dict[str, Any],
                           stream_callbacks: Any) -> List[Any]:
        """Every chunk of the answer, always read as a stream.

        Also without anyone watching: a long answer in one piece would hit the
        read timeout. Only opening the stream is retried; once chunks arrive, a
        failure is final (BL-023).
        """
        delays = iter(self._TRANSIENT_RETRY_DELAYS_SECONDS)
        while True:
            chunks: List[Any] = []
            stream = None
            try:
                stream = self.client.models.generate_content_stream(
                    model=model, contents=contents, config=types.GenerateContentConfig(**config))
                for chunk in stream:
                    chunks.append(chunk)
                    if stream_callbacks is not None:
                        self._report_chunk(chunk, stream_callbacks)
                return chunks
            except Exception as e:
                delay = next(delays, None)
                if chunks or delay is None or not self._is_transient(e):
                    raise
                logging.warning("Gemini call failed; retrying in %ss: %s", delay, e)
                time.sleep(delay)
            finally:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()

    @classmethod
    def _report_chunk(cls, chunk: Any, stream_callbacks: Any) -> None:
        stream_callbacks.raise_if_cancelled()
        for part in cls._chunk_parts(chunk):
            if part.text:
                if part.thought:
                    stream_callbacks.on_reasoning_delta(part.text)
                else:
                    stream_callbacks.on_text_delta(part.text)

    # ------------------------------------------------------------------
    # Response
    # ------------------------------------------------------------------

    @staticmethod
    def _chunk_parts(chunk: Any) -> List[Any]:
        candidate = chunk.candidates[0] if chunk.candidates else None
        return (candidate.content.parts or []) if candidate and candidate.content else []

    def _map_gemini_response(self, chunks: List[Any], model: str) -> LLMResponse:
        output_text = ""
        reasoning_content = ""
        tool_calls: List[ToolCall] = []
        content_parts: List[Dict] = []
        reasoning_details: List[Dict] = []

        for part in (part for chunk in chunks for part in self._chunk_parts(chunk)):
            call_id = None
            if part.function_call:
                # Older models send no id; two calls to one tool still need their own.
                call_id = part.function_call.id or f"call_{uuid.uuid4().hex}"
                tool_calls.append(ToolCall(
                    call_id=call_id,
                    type="function_call",
                    name=part.function_call.name,
                    arguments=json.dumps(part.function_call.args or {}, ensure_ascii=False),
                ))
            elif part.thought:
                reasoning_content += part.text or ""
            elif part.text:
                output_text += part.text
                if content_parts and content_parts[-1]["type"] == "text":
                    content_parts[-1]["text"] += part.text
                else:
                    content_parts.append({"type": "text", "text": part.text})
            elif part.inline_data and part.inline_data.data:
                content_parts.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": part.inline_data.mime_type,
                        "data": base64.b64encode(part.inline_data.data).decode("ascii"),
                    },
                })
                output_text += "\n[Imagen Generada]\n"

            if part.thought_signature:
                reasoning_details.append({
                    "type": self._SIGNATURE_TYPE,
                    "call_id": call_id,
                    "signature": base64.b64encode(part.thought_signature).decode("ascii"),
                })

        reason = self._finish_reason(chunks)
        if reason == "STOP":
            status = "tool_calls" if tool_calls else "completed"
        else:
            status = self._UNFINISHED_STATUS.get(reason, "failed")
            logging.warning("[GeminiAdapter] Unfinished response from %s: finish_reason=%s", model, reason)
            tool_calls = []  # their arguments may be cut

        return LLMResponse(
            id=next((chunk.response_id for chunk in chunks if chunk.response_id), None) or str(uuid.uuid4()),
            model=model,
            status=status,
            output_text=output_text,
            output=tool_calls,
            usage=self._map_usage(chunks),
            reasoning_content=reasoning_content,
            reasoning_details=reasoning_details or None,
            content_parts=content_parts,
        )

    @staticmethod
    def _finish_reason(chunks: List[Any]) -> str:
        """Why the answer ended; SAFETY and the like also when the prompt itself was blocked."""
        for chunk in reversed(chunks):
            reason = chunk.candidates[0].finish_reason if chunk.candidates else None
            if reason is None and chunk.prompt_feedback:
                reason = chunk.prompt_feedback.block_reason
            if reason is not None:
                return str(getattr(reason, "value", reason)).upper()
        return ""

    @staticmethod
    def _map_usage(chunks: List[Any]) -> Usage:
        """The tokens Gemini bills, from the last count of the stream.

        `candidates_token_count` excludes the model's reasoning, billed as output,
        and `prompt_token_count` excludes the results of Gemini's built-in tools,
        billed as input. Input read from the cache is already in the prompt's.
        """
        usage = next((chunk.usage_metadata for chunk in reversed(chunks) if chunk.usage_metadata), None)
        if usage is None:
            return Usage(input_tokens=0, output_tokens=0, total_tokens=0)
        input_tokens = (usage.prompt_token_count or 0) + (usage.tool_use_prompt_token_count or 0)
        output_tokens = (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)
        return Usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=usage.total_token_count or input_tokens + output_tokens,
            cached_input_tokens=usage.cached_content_token_count or 0,
        )

    @staticmethod
    def _normalize_tool_input(args: Any) -> Dict[str, Any]:
        if isinstance(args, str):
            try:
                args = json.loads(args or "{}")
            except ValueError:
                return {"value": args}
        if args is None:
            return {}
        return args if isinstance(args, dict) else {"value": args}
