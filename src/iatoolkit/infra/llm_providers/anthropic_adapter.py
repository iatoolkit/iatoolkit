# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

import base64
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional

import anthropic

from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.infra.llm_providers.attachment_mime import (
    is_image_mime,
    is_inline_image_mime,
    resolve_attachment_mime,
)
from iatoolkit.infra.llm_response import LLMResponse, ToolCall, Usage
from iatoolkit.services.chat_stream import TurnCancelled


class AnthropicAdapter:
    """Adapter for the Anthropic Messages API.

    Stateless: one instance is shared by every company that uses the same key,
    and every request is built only from the history it receives. The calls of a
    tool round come back in the assistant message's `tool_calls`.
    """

    #: Reports text and reasoning as they arrive (BL-023).
    supports_streaming = True

    #: Waits before asking again after a failure that usually passes. A timeout
    #: is not repeated: the model may already have done, and billed, the work.
    _TRANSIENT_RETRY_DELAYS_SECONDS = (0.75, 2.0)
    _TRANSIENT_STATUS_CODES = frozenset({500, 502, 503, 529})

    #: Model names carry the version after the family (claude-opus-5-6), or before
    #: it in the oldest ones (claude-3-5-sonnet-latest). A release date is not a version.
    _VERSION_PATTERNS = (
        re.compile(r"claude-(?P<family>[a-z]+)-(?P<major>\d{1,2})(?:[-.](?P<minor>\d{1,2}))?(?!\d)"),
        re.compile(r"claude-(?P<major>\d{1,2})(?:[-.](?P<minor>\d{1,2}))?-(?P<family>[a-z]+)"),
    )
    #: A name without a version (an alias) is taken as a current model.
    _CURRENT_VERSION = (99, 0)

    #: From these versions on, `tool_choice` `any` and `tool` answer 400.
    _FORCED_TOOL_REJECTED_FROM = {
        "opus": (5, 5),
        "sonnet": (5, 5),
        "fable": (5, 1),
        "mythos": (5, 1),
    }

    _THINKING_BLOCK_TYPES = ("thinking", "redacted_thinking")

    #: `stop_reason` values that mean the answer is not whole, and the status
    #: they get. Tool calls in such a response are never run.
    _UNFINISHED_STATUS = {
        "max_tokens": "incomplete",
        "model_context_window_exceeded": "incomplete",
        "refusal": "refusal",
    }

    def __init__(self, anthropic_client):
        self.client = anthropic_client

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
        Calls Anthropic Messages API and maps the response to common LLMResponse.

        Anthropic receives the whole client-side history on every call. `store`
        and `metadata` have no equivalent there and are not sent.
        """
        _ = store
        _ = metadata

        try:
            params = self._build_params(
                model=model,
                input_items=(context_history or []) + input,
                has_history=bool(context_history),
                tools=tools or [],
                text=text or {},
                effort=str(reasoning_effort or (reasoning or {}).get("effort") or "").strip().lower(),
                tool_choice=tool_choice,
                images=images or [],
                attachments=attachments or [],
            )
            self._record_telemetry_input(telemetry_execution, params)
            return self._map_anthropic_response(self._send(params, stream_callbacks), model)

        except TurnCancelled:
            raise
        except Exception as e:
            error_message = f"Error calling Anthropic API: {str(e)}"
            if "prompt is too long" in str(e).lower():
                # The name the rest of the application knows this failure by.
                error_message = f"{error_message} (context_length_exceeded)"
            logging.error(error_message)
            raise IAToolkitException(
                IAToolkitException.ErrorType.LLM_ERROR,
                error_message
            ) from e

    # ------------------------------------------------------------------
    # What each model accepts
    # ------------------------------------------------------------------

    @classmethod
    def _model_version(cls, model: str) -> tuple[str, tuple[int, int]]:
        name = str(model or "").strip().lower()
        for pattern in cls._VERSION_PATTERNS:
            match = pattern.search(name)
            if match:
                return match["family"], (int(match["major"]), int(match["minor"] or 0))
        return "", cls._CURRENT_VERSION

    @classmethod
    def _accepts_forced_tool(cls, model: str) -> bool:
        family, version = cls._model_version(model)
        rejected_from = cls._FORCED_TOOL_REJECTED_FROM.get(family)
        if rejected_from is None:
            return version != cls._CURRENT_VERSION
        return version < rejected_from

    @classmethod
    def _default_max_tokens(cls, model: str) -> int:
        """Room for the answer and, on the models that think, for the thinking too."""
        _, version = cls._model_version(model)
        if version >= (4, 5):
            return 64000
        if version >= (4, 0):
            return 32000
        return 4096

    @classmethod
    def _map_effort(cls, model: str, effort: str) -> Optional[str]:
        """Our reasoning levels in Anthropic's terms; None when the model takes no effort."""
        family, version = cls._model_version(model)
        if not effort or effort == "none":
            return None
        if version < (4, 6) and not (family == "opus" and version == (4, 5)):
            return None
        if effort == "minimal":
            return "low"
        if effort == "xhigh" and version < (4, 7):
            return "high"
        return effort

    @classmethod
    def _build_thinking(cls, model: str, effort: Optional[str]) -> Optional[Dict[str, Any]]:
        """Adaptive thinking with a readable summary, which these models omit by default.

        Models from 5 on think unless told otherwise. The 4.6 to 4.8 ones do it
        only when asked, so they are asked when a reasoning level was configured.
        """
        _, version = cls._model_version(model)
        if version >= (5, 0) or (version >= (4, 6) and effort):
            return {"type": "adaptive", "display": "summarized"}
        return None

    # ------------------------------------------------------------------
    # Request
    # ------------------------------------------------------------------

    def _build_params(self, model: str, input_items: List[Dict], has_history: bool, tools: List[Dict],
                      text: Dict, effort: str, tool_choice: Optional[str], images: List[Dict],
                      attachments: List[Dict]) -> Dict[str, Any]:
        system_prompt, messages = self._prepare_messages(input_items, images, attachments)
        tools_payload = self._prepare_tools_payload(tools)

        params: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": int(text.get("max_tokens") or self._default_max_tokens(model)),
        }
        if system_prompt:
            params["system"] = system_prompt

        mapped_effort = self._map_effort(model, effort)
        if mapped_effort:
            params["output_config"] = {"effort": mapped_effort}
        thinking = self._build_thinking(model, mapped_effort)
        if thinking:
            params["thinking"] = thinking
        elif self._model_version(model)[1] < (4, 7):
            # Later models, and any model while it thinks, refuse sampling values.
            for key in ("temperature", "top_p"):
                value = self._safe_float(text.get(key))
                if value is not None:
                    params[key] = value

        if tools_payload:
            params["tools"] = tools_payload
            params["tool_choice"] = self._map_tool_choice(model, tool_choice, tools_payload)

        self._mark_cacheable_prefix(params, has_history=has_history, will_continue=bool(tools_payload))
        return params

    @staticmethod
    def _mark_cacheable_prefix(params: Dict[str, Any], has_history: bool, will_continue: bool) -> None:
        """Marks what the next call will send again, so it is read from the prompt cache.

        Two marks: the prepared context, equal in every turn of a conversation
        (the system prompt when it travels there, else the first message),
        and the end of the request, equal in the next tool round. A single call
        with neither history nor tools is not marked: writing the cache costs
        more than plain input and nobody would read it.
        """
        messages = params["messages"]
        if not messages or not (has_history or will_continue):
            return
        targets = [messages[-1]]
        if params.get("system"):
            params["system"] = [{"type": "text", "text": params["system"],
                                 "cache_control": {"type": "ephemeral"}}]
        elif has_history and len(messages) > 1:
            targets.append(messages[0])
        for message in targets:
            block = message["content"][-1]
            if block.get("type") not in AnthropicAdapter._THINKING_BLOCK_TYPES:
                block["cache_control"] = {"type": "ephemeral"}

    @staticmethod
    def _record_telemetry_input(telemetry_execution: Any, payload: Dict[str, Any]) -> None:
        record_input = getattr(telemetry_execution, "record_input", None)
        if callable(record_input):
            record_input(payload)

    def _prepare_messages(self, input_items: List[Dict], images: List[Dict],
                          attachments: List[Dict]) -> tuple[Optional[str], List[Dict]]:
        """The history as Anthropic wants it: alternating messages made of blocks.

        The results of a tool round travel together in one user message, right
        after the assistant message with their calls. A call without a result or
        a result without its call, which the API refuses, are both repaired.
        """
        system_parts: List[str] = []
        messages: List[Dict] = []
        attachment_target: Optional[Dict] = None
        #: Calls of the last assistant message still waiting for their result.
        pending_calls: List[str] = []

        last_question = max(
            (i for i, item in enumerate(input_items)
             if item.get("role") == "user" and item.get("type") != "function_call_output"),
            default=-1,
        )

        for index, item in enumerate(input_items):
            if item.get("type") == "function_call_output":
                output_text = self._serialize_tool_output(item.get("output", ""))
                call_id = str(item.get("call_id") or "")
                if call_id in pending_calls:
                    pending_calls.remove(call_id)
                    self._append_blocks(messages, "user", [
                        {"type": "tool_result", "tool_use_id": call_id, "content": output_text}
                    ])
                else:
                    logging.warning("[AnthropicAdapter] Tool output without its call (call_id=%s): sent as text.",
                                    call_id)
                    self._close_pending_calls(messages, pending_calls)
                    self._append_blocks(messages, "user", self._text_blocks(f"Tool result:\n{output_text}"))
                continue

            role = item.get("role")
            content = self._normalize_content_to_text(item.get("content", ""))

            if role == "system":
                if content:
                    system_parts.append(content)
                continue

            if role == "user":
                self._close_pending_calls(messages, pending_calls)
                if not content.strip() and index != last_question:
                    continue
                self._append_blocks(messages, "user", self._text_blocks(content))
                if index == last_question:
                    attachment_target = self._attach_files(messages, images, attachments)
                continue

            if role not in ("assistant", "model"):
                logging.debug(f"[AnthropicAdapter] Skipping unsupported role: {item}")
                continue

            self._close_pending_calls(messages, pending_calls)
            tool_uses = self._tool_use_blocks(item.get("tool_calls"))
            blocks: List[Dict] = []
            if index > last_question and tool_uses:
                # Claude needs its reasoning back only within the turn that produced it.
                blocks.extend(self._thinking_blocks(item.get("reasoning_details")))
            blocks.extend(self._text_blocks(content))
            blocks.extend(tool_uses)
            self._append_blocks(messages, "assistant", blocks)
            pending_calls.extend(block["id"] for block in tool_uses)

        self._close_pending_calls(messages, pending_calls)
        if attachment_target is None and (images or attachments):
            self._attach_files(messages, images, attachments)

        system_prompt = "\n".join(system_parts) if system_parts else None
        return system_prompt, messages

    @staticmethod
    def _append_blocks(messages: List[Dict], role: str, blocks: List[Dict]) -> None:
        if not blocks:
            return  # the API refuses a message without content
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": list(blocks)})

    def _close_pending_calls(self, messages: List[Dict], pending_calls: List[str]) -> None:
        for call_id in pending_calls:
            self._append_blocks(messages, "user", [{
                "type": "tool_result",
                "tool_use_id": call_id,
                "content": "This call has no recorded result.",
                "is_error": True,
            }])
        pending_calls.clear()

    @staticmethod
    def _text_blocks(text: str) -> List[Dict]:
        return [{"type": "text", "text": text}] if text and text.strip() else []

    def _tool_use_blocks(self, tool_calls: Any) -> List[Dict]:
        blocks: List[Dict] = []
        for call in tool_calls if isinstance(tool_calls, list) else []:
            function = (call.get("function") or {}) if isinstance(call, dict) else {}
            call_id = str(call.get("id") or "") if isinstance(call, dict) else ""
            name = str(function.get("name") or "")
            if call_id and name:
                blocks.append({
                    "type": "tool_use",
                    "id": call_id,
                    "name": name,
                    "input": self._normalize_tool_input(function.get("arguments")),
                })
        return blocks

    @classmethod
    def _thinking_blocks(cls, reasoning_details: Any) -> List[Dict]:
        """The signed blocks as Claude sent them; another provider's details are left out."""
        if not isinstance(reasoning_details, list):
            return []
        return [
            dict(block) for block in reasoning_details
            if isinstance(block, dict) and block.get("type") in cls._THINKING_BLOCK_TYPES
        ]

    def _attach_files(self, messages: List[Dict], images: List[Dict], attachments: List[Dict]) -> Optional[Dict]:
        """Puts the turn's files in the person's message, before its text."""
        blocks = [self._image_block(image, "image/jpeg") for image in images]
        for attachment in attachments:
            mime_type = resolve_attachment_mime(attachment)
            if is_image_mime(mime_type):
                blocks.append(self._image_block(attachment, mime_type))
            else:
                blocks.append(self._document_block(attachment, mime_type))
        blocks = [block for block in blocks if block]
        if not blocks:
            return messages[-1] if messages else None
        if not messages or messages[-1]["role"] != "user":
            messages.append({"role": "user", "content": blocks})
        else:
            content = messages[-1]["content"]
            position = len(content) - 1 if content and content[-1].get("type") == "text" else len(content)
            content[position:position] = blocks
        return messages[-1]

    @staticmethod
    def _base64_payload(file: Dict) -> str:
        payload = str(file.get("base64") or file.get("content") or "").strip()
        if payload.lower().startswith("data:") and "," in payload:
            payload = payload.split(",", 1)[1]
        return payload

    def _image_block(self, image: Dict, default_mime: str) -> Optional[Dict]:
        mime_type = resolve_attachment_mime(image, default=default_mime)
        data = self._base64_payload(image)
        if not data or not is_inline_image_mime(mime_type):
            logging.warning("[AnthropicAdapter] Skipping image '%s' (%s): empty or not supported.",
                            image.get("name") or "image", mime_type)
            return None
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/jpeg" if mime_type == "image/jpg" else mime_type,
                "data": data,
            },
        }

    def _document_block(self, attachment: Dict, mime_type: str) -> Optional[Dict]:
        name = str(attachment.get("name") or attachment.get("filename") or "attachment")
        data = self._base64_payload(attachment)
        if not data:
            logging.warning("[AnthropicAdapter] Skipping attachment '%s': it is empty.", name)
            return None
        if mime_type == "application/pdf":
            source = {"type": "base64", "media_type": mime_type, "data": data}
        elif mime_type.startswith("text/") or mime_type in ("application/json", "application/xml"):
            # Every text format travels as plain text, the only one the API names.
            content = base64.b64decode(data).decode("utf-8", errors="replace")
            source = {"type": "text", "media_type": "text/plain", "data": content}
        else:
            logging.warning("[AnthropicAdapter] Skipping attachment '%s': %s is not supported.", name, mime_type)
            return None
        return {"type": "document", "source": source, "title": name}

    @staticmethod
    def _normalize_content_to_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: List[str] = []
            for part in content:
                if isinstance(part, dict):
                    ptype = part.get("type")
                    if ptype in ("text", "output_text", "input_text"):
                        text = part.get("text")
                        if text:
                            parts.append(str(text))
            return "\n".join(parts)
        if content is None:
            return ""
        return str(content)

    @staticmethod
    def _prepare_tools_payload(tools: List[Dict]) -> Optional[List[Dict]]:
        payload: List[Dict] = []
        for tool in tools:
            if tool.get("type") != "function" and "function" not in tool and "name" not in tool:
                continue

            function_data = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            name = function_data.get("name")
            if not name:
                continue

            payload.append(
                {
                    "name": name,
                    "description": function_data.get("description", "") or "",
                    "input_schema": function_data.get("parameters") or {"type": "object", "properties": {}},
                }
            )

        return payload or None

    @classmethod
    def _map_tool_choice(cls, model: str, tool_choice: Optional[str], tools_payload: List[Dict]) -> Dict:
        if tool_choice == "none":
            return {"type": "none"}

        forced = None
        if tool_choice == "required":
            forced = {"type": "any"}
        elif tool_choice in {tool["name"] for tool in tools_payload}:
            forced = {"type": "tool", "name": tool_choice}

        if forced and cls._accepts_forced_tool(model):
            return forced
        # Where forcing is refused, the prompt already asks for the tool: both
        # callers that force one (Memory search, SQL retry) say so in their text.
        return {"type": "auto"}

    # ------------------------------------------------------------------
    # Call
    # ------------------------------------------------------------------

    def _send(self, params: Dict[str, Any], stream_callbacks: Any) -> Any:
        try:
            return self._stream_with_retry(params, stream_callbacks)
        except anthropic.BadRequestError as e:
            # A thinking block is valid only after the exact messages that preceded
            # it. When a tool added a file to the turn those changed: go on without it.
            message = str(e).lower()
            if not ("thinking" in message and ("signature" in message or "bound to" in message)):
                raise
            if not self._drop_thinking(params["messages"]):
                raise
            logging.warning("[AnthropicAdapter] Reasoning blocks refused; asking again without them: %s", e)
            return self._stream_with_retry(params, stream_callbacks)

    @classmethod
    def _drop_thinking(cls, messages: List[Dict]) -> bool:
        dropped = False
        for message in messages:
            kept = [block for block in message["content"] if block.get("type") not in cls._THINKING_BLOCK_TYPES]
            dropped = dropped or len(kept) != len(message["content"])
            message["content"] = kept
        return dropped

    @classmethod
    def _is_transient(cls, error: Exception) -> bool:
        if isinstance(error, anthropic.APITimeoutError):  # a subclass of APIConnectionError
            return False
        if isinstance(error, anthropic.APIConnectionError):
            return True
        return isinstance(error, anthropic.APIStatusError) and error.status_code in cls._TRANSIENT_STATUS_CODES

    def _stream_with_retry(self, params: Dict[str, Any], stream_callbacks: Any) -> Any:
        """The whole `Message`, always read as a stream.

        Also without anyone watching: a long answer in one piece would hit the
        read timeout. Only opening the stream is retried; once events arrive, a
        failure is final (BL-023).
        """
        delays = iter(self._TRANSIENT_RETRY_DELAYS_SECONDS)
        while True:
            opened = False
            try:
                with self.client.messages.stream(**params) as stream:
                    for event in stream:
                        opened = True
                        if stream_callbacks is not None:
                            self._report_event(event, stream_callbacks)
                    return stream.get_final_message()
            except Exception as e:
                delay = next(delays, None)
                if opened or delay is None or not self._is_transient(e):
                    raise
                logging.warning("Anthropic call failed; retrying in %ss: %s", delay, e)
                time.sleep(delay)

    @staticmethod
    def _report_event(event: Any, stream_callbacks: Any) -> None:
        stream_callbacks.raise_if_cancelled()
        if getattr(event, "type", "") != "content_block_delta":
            return
        delta = event.delta
        if delta.type == "text_delta":
            stream_callbacks.on_text_delta(delta.text)
        elif delta.type == "thinking_delta":
            stream_callbacks.on_reasoning_delta(delta.thinking)

    # ------------------------------------------------------------------
    # Response
    # ------------------------------------------------------------------

    def _map_anthropic_response(self, response: Any, fallback_model: str) -> LLMResponse:
        output_text = ""
        tool_calls: List[ToolCall] = []
        content_parts: List[Dict] = []
        reasoning_fragments: List[str] = []
        reasoning_details: List[Dict] = []

        for block in response.content or []:
            if block.type == "text":
                if block.text:
                    output_text += block.text
                    content_parts.append({"type": "text", "text": block.text})
            elif block.type == "thinking":
                if block.thinking:
                    reasoning_fragments.append(block.thinking)
                reasoning_details.append(
                    {"type": "thinking", "thinking": block.thinking, "signature": block.signature})
            elif block.type == "redacted_thinking":
                reasoning_details.append({"type": "redacted_thinking", "data": block.data})
            elif block.type == "tool_use":
                tool_calls.append(
                    ToolCall(
                        call_id=block.id,
                        type="function_call",
                        name=block.name,
                        arguments=json.dumps(self._normalize_tool_input(block.input), ensure_ascii=False),
                    )
                )

        status = self._UNFINISHED_STATUS.get(response.stop_reason or "")
        if status:
            logging.warning("[AnthropicAdapter] Unfinished response from %s: stop_reason=%s",
                            fallback_model, response.stop_reason)
            tool_calls = []  # their arguments may be cut
        else:
            status = "tool_calls" if tool_calls else "completed"

        # Anthropic counts cached input apart; the other providers include it.
        usage = response.usage
        input_tokens = (
            (usage.input_tokens or 0)
            + (usage.cache_read_input_tokens or 0)
            + (usage.cache_creation_input_tokens or 0)
        )
        output_tokens = usage.output_tokens or 0

        return LLMResponse(
            id=response.id or "anthropic-unknown",
            model=response.model or fallback_model,
            status=status,
            output_text=output_text,
            output=tool_calls,
            usage=Usage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens,
                cached_input_tokens=usage.cache_read_input_tokens or 0,
                cache_write_tokens=usage.cache_creation_input_tokens or 0,
            ),
            reasoning_content="\n".join(reasoning_fragments),
            reasoning_details=reasoning_details or None,
            content_parts=content_parts,
        )

    @staticmethod
    def _serialize_tool_output(output: Any) -> str:
        if isinstance(output, str):
            return output
        try:
            return json.dumps(output, ensure_ascii=False, default=str)
        except Exception:
            return str(output)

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

    @staticmethod
    def _safe_float(value: Any) -> Optional[float]:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
