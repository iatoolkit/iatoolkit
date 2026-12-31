# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

import base64
import json
import logging
import mimetypes
import time
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import openai

from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.infra.llm_providers.attachment_mime import (
    is_image_mime,
    is_inline_image_mime,
    resolve_attachment_mime,
)
from iatoolkit.infra.llm_response import LLMResponse, ToolCall, Usage
from iatoolkit.services.chat_stream import TurnCancelled


class _ThinkTagSplitter:
    """Separates the reasoning a model writes as `<think>…</think>` before its answer.

    A server without a reasoning parser (vLLM, llama.cpp, Ollama) leaves it in
    the content, where it would be shown as the answer. Text is fed as it
    arrives, so a tag may come split in pieces. Only an opening tag at the very
    start counts: later on it is part of the answer.
    """

    _OPEN, _CLOSE = "<think>", "</think>"

    def __init__(self):
        self._state = "start"
        self._held = ""

    def feed(self, text: str, last: bool = False) -> tuple[str, str]:
        """The (reasoning, answer) that can already be told apart; `last` gives all that is left."""
        self._held += text
        reasoning = ""

        if self._state == "start":
            seen = self._held.lstrip()
            if seen.startswith(self._OPEN):
                self._state = "thinking"
                self._held = seen[len(self._OPEN):]
            elif self._OPEN.startswith(seen) and not last:
                return "", ""
            else:
                self._state = "answer"

        if self._state == "thinking":
            reasoning, closed, rest = self._held.partition(self._CLOSE)
            if closed:
                self._state = "gap"
                self._held = rest
            else:
                # The end may be the beginning of the closing tag.
                kept = 0 if last else next(
                    (size for size in range(len(self._CLOSE) - 1, 0, -1)
                     if reasoning.endswith(self._CLOSE[:size])), 0)
                self._held = reasoning[len(reasoning) - kept:]
                return reasoning[:len(reasoning) - kept], ""

        if self._state == "gap":
            self._held = self._held.lstrip()
            if self._held:
                self._state = "answer"

        answer, self._held = self._held, ""
        return reasoning, answer


class OpenAICompatibleChatAdapter:
    """
    Adapter for Chat Completions-style providers.

    This adapter targets providers that expose a `chat.completions` compatible
    endpoint with `messages`, `tools`, `tool_calls`, and `response_format`.
    """

    #: Images go as `image_url` and files as `file` parts. Whether the server
    #: takes them is declared in llm_capabilities.yaml (off by default for
    #: `openai_compatible`) and its company overrides: what is not declared is
    #: turned into text before it gets here.
    supports_multimodal = True
    #: `reasoning` is a **Responses API** parameter. This class calls
    #: `chat.completions.create`, whose signature has no such argument, so the
    #: OpenAI SDK raises a TypeError before any request leaves the process:
    #: "Completions.create() got an unexpected keyword argument 'reasoning'".
    #:
    #: It was True here, and both subclasses overrode it to False — DeepSeek and
    #: OpenRouter each had to correct the base. Nothing was served by this class
    #: directly until a model with provider `openai_compatible` was added from the
    #: catalogue, and that first request crashed.
    supports_reasoning = False
    #: The Chat Completions equivalent is the plain string `reasoning_effort`, and
    #: it stays off *here*: this class targets any OpenAI-compatible server —
    #: llama.cpp, vLLM, a private gateway — and a server that does not know the
    #: field answers 400. A provider whose API does accept it opts in, which is
    #: what DeepseekAdapter does.
    supports_reasoning_effort = False
    supports_reasoning_content_messages = False
    supports_reasoning_details_messages = False
    reasoning_content_message_field = "reasoning_content"
    supports_metadata = False
    supports_parallel_tool_calls = False
    supports_thinking = False
    allow_follow_up_tool_calls = True
    #: Can report text and reasoning as they arrive (BL-023). A server that
    #: refuses to stream is asked again for the whole answer.
    supports_streaming = True

    #: `finish_reason` values that mean the answer is not whole, and the status
    #: they get. Tool calls in such a response are never run. Any other value, or
    #: none, is a finished answer: not every compatible server sends the field.
    _UNFINISHED_STATUS = {
        "length": "incomplete",
        "content_filter": "refusal",
        "error": "failed",
    }

    #: `LLMProxy` builds every client with `max_retries=0` by default (see
    #: `LLMProxy.DEFAULT_MAX_RETRIES`), so a bare transport failure - DNS,
    #: TCP reset, TLS handshake - was previously only recovered by the RQ-level
    #: task retry: 10s+ of wait, a full job re-run, and the earlier attempt's
    #: error dropped (see `TaskService._record_task_retry_attempt`). Retrying a
    #: handful of times here, right where the failure happens, recovers the
    #: common "connection error, works on the 2nd try" case in ~1-2s instead.
    _CONNECTION_ERROR_MAX_ATTEMPTS = 3
    _CONNECTION_ERROR_RETRY_DELAY_SECONDS = 0.75

    def __init__(self, openai_compatible_client, provider_label: str = "OpenAI-compatible"):
        self.client = openai_compatible_client
        self.provider_label = provider_label

    def create_response(self, model: str, input: List[Dict], **kwargs) -> LLMResponse:
        """
        Entry point called by LLMProxy.

        :param model: Model name exposed by the compatible endpoint.
        :param input: Common IAToolkit input list. It may contain:
                      - normal messages: {"role": "...", "content": "..."}
                      - function outputs: {"type": "function_call_output",
                                           "call_id": "...", "output": "..."}
        :param kwargs: extra options (tools, tool_choice, context_history, etc.).
        """
        tools = kwargs.get("tools") or []
        tool_choice = kwargs.get("tool_choice", "auto")
        context_history = kwargs.get("context_history") or []
        images = kwargs.get("images") or []
        attachments = kwargs.get("attachments") or []
        text = kwargs.get("text") or {}
        reasoning = kwargs.get("reasoning")
        metadata = kwargs.get("metadata")
        telemetry_execution = kwargs.get("telemetry_execution")

        try:
            messages: List[Dict[str, Any]] = []
            if context_history:
                history_messages = self._build_messages_from_input(context_history)
                messages.extend(history_messages)

            current_messages = self._build_messages_from_input(input)
            messages.extend(current_messages)

            if images or attachments:
                if self.supports_multimodal:
                    messages = self._prepare_multimodal_messages(messages, images, attachments)
                else:
                    logging.warning(
                        "[%sAdapter] Multimodal content provided but this provider is configured as text-only. "
                        "Ignoring %s images and %s attachments.",
                        self.provider_label,
                        len(images),
                        len(attachments),
                    )

            tools_payload = self._build_tools_payload(tools)
            if not tools_payload:
                tool_choice = None
            elif not self.allow_follow_up_tool_calls:
                has_function_outputs = any(
                    item.get("type") == "function_call_output" for item in input
                )
                if has_function_outputs and tool_choice == "auto":
                    logging.debug(
                        "[%sAdapter] Detected function_call_output in input; disabling tools/tool_choice for this provider.",
                        self.provider_label,
                    )
                    tools_payload = None
                    tool_choice = None

            call_kwargs: Dict[str, Any] = {
                "model": model,
                "messages": messages,
            }
            if tools_payload:
                call_kwargs["tools"] = tools_payload

            tool_choice_payload = self._map_tool_choice(tool_choice, tools_payload or [])
            if tool_choice_payload is not None:
                call_kwargs["tool_choice"] = tool_choice_payload

            response_format = self._extract_response_format(text)
            if response_format:
                call_kwargs["response_format"] = response_format

            self._apply_reasoning_request_options(
                call_kwargs=call_kwargs,
                model=model,
                reasoning=reasoning,
                kwargs=kwargs,
            )

            if self.supports_metadata and metadata:
                call_kwargs["metadata"] = metadata

            if self.supports_parallel_tool_calls and kwargs.get("parallel_tool_calls") is not None:
                call_kwargs["parallel_tool_calls"] = bool(kwargs.get("parallel_tool_calls"))

            self._extend_call_kwargs(call_kwargs, kwargs)
            stream_callbacks = kwargs.get("stream_callbacks") if self.supports_streaming else None
            if stream_callbacks is not None:
                call_kwargs["stream"] = True
                call_kwargs["stream_options"] = {"include_usage": True}
            self._record_telemetry_input(telemetry_execution, call_kwargs)

            logging.debug(
                "[%sAdapter] Calling chat.completions API with %s messages.",
                self.provider_label,
                len(messages),
            )
            response = self._create_chat_completion(call_kwargs)
            if call_kwargs.get("stream") and stream_callbacks is not None:
                response = self._consume_chat_stream(response, stream_callbacks)

            return self._map_chat_completion_response(response)

        except (IAToolkitException, TurnCancelled):
            raise
        except Exception as ex:
            logging.exception("Unexpected error calling %s provider", self.provider_label)
            raise IAToolkitException(
                IAToolkitException.ErrorType.LLM_ERROR,
                f"{self.provider_label} error: {ex}"
            ) from ex

    # ------------------------------------------------------------------
    # Streaming (BL-023)
    # ------------------------------------------------------------------

    #: Pieces of a reasoning detail that arrive split across chunks.
    _REASONING_DETAIL_TEXT_KEYS = ("text", "summary", "data")

    def _consume_chat_stream(self, stream: Any, stream_callbacks: Any) -> Any:
        """Reads a `chat.completions` stream into the shape of a whole response.

        Content and reasoning go to `stream_callbacks` as they arrive. Tool
        calls are put together from their per-index fragments, reasoning
        details from theirs, and usage comes from the last chunk. The result
        is what `chat.completions.create` would have returned, so
        `_map_chat_completion_response` maps it unchanged.
        """
        response_id = ""
        model = ""
        finish_reason = None
        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        reasoning_details: Dict[Any, Dict[str, Any]] = {}
        tool_calls: List[Dict[str, Any]] = []
        think_tags = _ThinkTagSplitter()
        usage = None
        extras: Dict[str, Any] = {}

        try:
            for chunk in stream:
                stream_callbacks.raise_if_cancelled()

                error = self._get_message_value(chunk, "error")
                if error:
                    reason = self._extract_error_reason(error) or str(error)
                    raise IAToolkitException(
                        IAToolkitException.ErrorType.LLM_ERROR,
                        f"{self.provider_label} stream error: {reason}",
                    )

                response_id = response_id or str(self._get_message_value(chunk, "id") or "")
                model = model or str(self._get_message_value(chunk, "model") or "")
                for key in ("openrouter_metadata", "provider_name", "provider"):
                    value = self._get_message_value(chunk, key)
                    if value is not None:
                        extras[key] = value
                chunk_usage = self._get_message_value(chunk, "usage")
                if chunk_usage is not None:
                    usage = chunk_usage

                for choice in self._get_message_value(chunk, "choices") or []:
                    if (self._get_message_value(choice, "index") or 0) != 0:
                        continue
                    finish_reason = self._get_message_value(choice, "finish_reason") or finish_reason
                    if finish_reason == "error":
                        raise IAToolkitException(
                            IAToolkitException.ErrorType.LLM_ERROR,
                            f"{self.provider_label} stream ended with an error.",
                        )
                    delta = self._get_message_value(choice, "delta")
                    if delta is None:
                        continue

                    # Raw, never stripped: a delta's leading space is part of the text.
                    reasoning_text = (
                        self._get_message_value(delta, "reasoning_content")
                        or self._get_message_value(delta, "reasoning")
                    )
                    if isinstance(reasoning_text, str) and reasoning_text:
                        reasoning_parts.append(reasoning_text)
                        stream_callbacks.on_reasoning_delta(reasoning_text)
                    self._merge_reasoning_details(
                        reasoning_details, self._get_message_value(delta, "reasoning_details")
                    )

                    text = self._content_text(self._get_message_value(delta, "content"))
                    if text:
                        content_parts.append(text)
                        self._report_text(think_tags.feed(text), stream_callbacks)

                    self._merge_tool_call_deltas(tool_calls, self._get_message_value(delta, "tool_calls"))
            self._report_text(think_tags.feed("", last=True), stream_callbacks)
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()

        if isinstance(usage, dict):
            usage = SimpleNamespace(**usage)
        message = SimpleNamespace(
            role="assistant",
            content="".join(content_parts) or None,
            tool_calls=[
                SimpleNamespace(
                    id=call["id"],
                    type=call["type"] or "function",
                    function=SimpleNamespace(name=call["name"], arguments=call["arguments"] or "{}"),
                )
                for call in sorted(tool_calls, key=lambda call: call["index"])
            ] or None,
            reasoning="".join(reasoning_parts) or None,
            reasoning_details=[
                detail for _, detail in sorted(
                    reasoning_details.items(),
                    key=lambda item: (0, item[0], "") if isinstance(item[0], int) else (1, 0, str(item[0])),
                )
            ] or None,
        )
        return SimpleNamespace(
            id=response_id,
            model=model,
            choices=[SimpleNamespace(index=0, finish_reason=finish_reason, message=message)],
            usage=usage,
            error=None,
            **extras,
        )

    @staticmethod
    def _report_text(pieces: tuple[str, str], stream_callbacks: Any) -> None:
        reasoning, answer = pieces
        if reasoning:
            stream_callbacks.on_reasoning_delta(reasoning)
        if answer:
            stream_callbacks.on_text_delta(answer)

    def _merge_tool_call_deltas(self, tool_calls: List[Dict[str, Any]], deltas: Any) -> None:
        for position, delta in enumerate(deltas or []):
            index = self._get_message_value(delta, "index")
            index = position if index is None else int(index)
            call_id = str(self._get_message_value(delta, "id") or "")
            call = next((known for known in reversed(tool_calls) if known["index"] == index), None)
            # Some servers send every call whole and under the same index, or
            # under none: another id is another call.
            if call is None or (call_id and call["id"] and call_id != call["id"]):
                call = {"index": index, "id": "", "type": "", "name": "", "arguments": ""}
                tool_calls.append(call)
            call["id"] = call["id"] or call_id
            call["type"] = call["type"] or str(self._get_message_value(delta, "type") or "")
            function = self._get_message_value(delta, "function")
            if function is not None:
                call["name"] += str(self._get_message_value(function, "name") or "")
                call["arguments"] += str(self._get_message_value(function, "arguments") or "")

    def _merge_reasoning_details(self, details: Dict[Any, Dict[str, Any]], deltas: Any) -> None:
        if not isinstance(deltas, list):
            return
        for position, delta in enumerate(deltas):
            if not isinstance(delta, dict):
                model_dump = getattr(delta, "model_dump", None)
                delta = model_dump() if callable(model_dump) else dict(getattr(delta, "__dict__", {}) or {})
            if not isinstance(delta, dict):
                continue
            key = delta.get("index", position)
            detail = details.setdefault(key, {})
            for field, value in delta.items():
                if value is None:
                    continue
                if field in self._REASONING_DETAIL_TEXT_KEYS and isinstance(value, str):
                    detail[field] = str(detail.get(field) or "") + value
                else:
                    detail[field] = value

    @staticmethod
    def _record_telemetry_input(telemetry_execution: Any, payload: Dict[str, Any]) -> None:
        record_input = getattr(telemetry_execution, "record_input", None)
        if callable(record_input):
            record_input(payload)

    def _extend_call_kwargs(self, call_kwargs: Dict[str, Any], kwargs: Dict[str, Any]) -> None:
        _ = call_kwargs
        _ = kwargs

    def _create_chat_completion(self, call_kwargs: Dict[str, Any]) -> Any:
        attempt = 1
        while True:
            try:
                return self.client.chat.completions.create(**call_kwargs)
            except openai.APITimeoutError:
                # A read/write timeout means the request may already be running
                # upstream (a long generation just took its time) - resending it
                # would risk paying for the same generation twice with no
                # guarantee the retry is any faster. Let the RQ-level task retry
                # handle this one instead of looping on it here.
                raise
            except openai.APIConnectionError as ex:
                # A transport-level failure (DNS, TCP reset, TLS handshake) happens
                # before the request reaches the provider, so retrying is safe and
                # cheap - unlike APITimeoutError above, there's no ambiguity about
                # whether the provider already started working on this request.
                if attempt >= self._CONNECTION_ERROR_MAX_ATTEMPTS:
                    raise
                logging.warning(
                    "[%sAdapter] Connection error calling provider (attempt %s/%s); retrying: %s",
                    self.provider_label,
                    attempt,
                    self._CONNECTION_ERROR_MAX_ATTEMPTS,
                    ex,
                )
                time.sleep(self._CONNECTION_ERROR_RETRY_DELAY_SECONDS)
                attempt += 1
            except Exception as ex:
                rejected = self._rejected_options(call_kwargs, ex)
                if not rejected:
                    raise

                logging.warning(
                    "[%sAdapter] Provider rejected %s for model '%s'; retrying without it.",
                    self.provider_label,
                    rejected[0],
                    call_kwargs.get("model"),
                )
                # Taken out for good: the caller looks at what was finally sent.
                for option in rejected:
                    call_kwargs.pop(option, None)

    @staticmethod
    def _rejected_options(call_kwargs: Dict[str, Any], ex: Exception) -> List[str]:
        """The options the server refused that the call can go without."""
        error_message = str(ex or "").lower()
        if "tool_choice" in call_kwargs and "does not support this tool_choice" in error_message:
            return ["tool_choice"]

        if not isinstance(ex, (openai.BadRequestError, openai.UnprocessableEntityError)):
            return []

        # JSON mode only: that schema is also in the prompt and checked on return.
        response_format = call_kwargs.get("response_format") or {}
        if response_format.get("type") == "json_object" and "response_format" in error_message:
            return ["response_format"]
        if "stream_options" in call_kwargs and "stream_options" in error_message:
            return ["stream_options"]
        if call_kwargs.get("stream") and "stream" in error_message:
            return ["stream", "stream_options"]
        return []

    def _apply_reasoning_request_options(
        self,
        call_kwargs: Dict[str, Any],
        model: str,
        reasoning: Optional[Dict[str, Any]],
        kwargs: Dict[str, Any],
    ) -> None:
        reasoning_payload = self._build_reasoning_payload(reasoning, kwargs)
        if self.supports_reasoning and reasoning_payload:
            call_kwargs["reasoning"] = reasoning_payload

        reasoning_effort = self._extract_reasoning_effort(reasoning, kwargs)
        if self.supports_reasoning_effort:
            mapped_effort = self._map_reasoning_effort(model, reasoning_effort, kwargs)
            if mapped_effort:
                call_kwargs["reasoning_effort"] = mapped_effort

        if self.supports_thinking:
            thinking_payload = self._build_thinking_payload(model, reasoning, kwargs)
            if thinking_payload is not None:
                extra_body = dict(call_kwargs.get("extra_body") or {})
                extra_body["thinking"] = thinking_payload
                call_kwargs["extra_body"] = extra_body

    @staticmethod
    def _extract_reasoning_effort(reasoning: Optional[Dict[str, Any]], kwargs: Dict[str, Any]) -> str:
        explicit_effort = kwargs.get("reasoning_effort")
        if explicit_effort is not None:
            return str(explicit_effort or "").strip().lower()

        if isinstance(reasoning, dict):
            return str(reasoning.get("effort") or "").strip().lower()

        return ""

    def _build_reasoning_payload(
        self,
        reasoning: Optional[Dict[str, Any]],
        kwargs: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        if isinstance(reasoning, dict):
            normalized_reasoning = dict(reasoning)
            normalized_effort = self._extract_reasoning_effort(reasoning, kwargs)
            if normalized_effort:
                normalized_reasoning["effort"] = normalized_effort
            if normalized_reasoning:
                return normalized_reasoning

        reasoning_effort = self._extract_reasoning_effort(reasoning, kwargs)
        if reasoning_effort:
            return {"effort": reasoning_effort}

        return None

    def _map_reasoning_effort(self, model: str, effort: str, kwargs: Dict[str, Any]) -> Optional[str]:
        _ = model
        _ = kwargs
        return effort or None

    def _build_thinking_payload(
        self,
        model: str,
        reasoning: Optional[Dict[str, Any]],
        kwargs: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        _ = model
        _ = reasoning
        return self._normalize_thinking_payload(kwargs.get("thinking"))

    @staticmethod
    def _normalize_thinking_payload(raw_thinking: Any) -> Optional[Dict[str, Any]]:
        if raw_thinking is None:
            return None

        if isinstance(raw_thinking, dict):
            normalized = dict(raw_thinking)
            thinking_type = str(normalized.get("type") or "").strip().lower()
            if thinking_type:
                normalized["type"] = thinking_type
            return normalized

        if isinstance(raw_thinking, bool):
            return {"type": "enabled" if raw_thinking else "disabled"}

        thinking_type = str(raw_thinking or "").strip().lower()
        if not thinking_type:
            return None

        return {"type": thinking_type}

    def _build_messages_from_input(self, input_items: List[Dict]) -> List[Dict]:
        messages: List[Dict[str, Any]] = []

        for item in input_items:
            if item.get("type") == "function_call_output":
                # Also when it is empty: a call without its result is refused.
                output = item.get("output") or ""

                call_id = str(item.get("call_id") or "").strip()
                tool_message: Dict[str, Any] = {
                    "role": "tool",
                    "content": output,
                }
                if call_id:
                    tool_message["tool_call_id"] = call_id
                messages.append(tool_message)
                continue

            role = str(item.get("role") or "").strip().lower()
            content = item.get("content")

            if not role:
                logging.warning("[%sAdapter] Skipping message without role: %s", self.provider_label, item)
                continue

            if role == "model":
                role = "assistant"

            message: Dict[str, Any] = {"role": role, "content": content}
            tool_calls = self._normalize_tool_calls(item.get("tool_calls"))
            if tool_calls:
                message["tool_calls"] = tool_calls

            self._attach_reasoning_to_message(
                message,
                reasoning_content=item.get("reasoning_content"),
                reasoning_details=item.get("reasoning_details"),
            )

            tool_call_id = str(item.get("tool_call_id") or "").strip()
            if role == "tool" and tool_call_id:
                message["tool_call_id"] = tool_call_id

            annotations = item.get("annotations")
            if annotations is not None:
                message["annotations"] = annotations

            messages.append(message)

        return messages

    def _normalize_tool_calls(self, tool_calls: Any) -> List[Dict[str, Any]]:
        normalized_tool_calls: List[Dict[str, Any]] = []
        if not isinstance(tool_calls, list):
            return normalized_tool_calls

        for tool_call in tool_calls:
            if isinstance(tool_call, dict):
                function = tool_call.get("function") or {}
                normalized_tool_call = {
                    "id": str(tool_call.get("id") or "").strip(),
                    "type": str(tool_call.get("type") or "function").strip() or "function",
                    "function": {
                        "name": str(function.get("name") or "").strip(),
                        "arguments": str(function.get("arguments") or "{}"),
                    },
                }
            else:
                function = getattr(tool_call, "function", None)
                normalized_tool_call = {
                    "id": str(getattr(tool_call, "id", "") or "").strip(),
                    "type": str(getattr(tool_call, "type", "function") or "function").strip() or "function",
                    "function": {
                        "name": str(getattr(function, "name", "") or "").strip(),
                        "arguments": str(getattr(function, "arguments", "{}") or "{}"),
                    },
                }

            if normalized_tool_call["id"] and normalized_tool_call["function"]["name"]:
                normalized_tool_calls.append(normalized_tool_call)

        return normalized_tool_calls

    def _prepare_multimodal_messages(
        self,
        messages: List[Dict[str, Any]],
        images: List[Dict],
        attachments: List[Dict],
    ) -> List[Dict[str, Any]]:
        target_index = None
        for index in range(len(messages) - 1, -1, -1):
            if messages[index].get("role") == "user":
                target_index = index
                break

        if target_index is None:
            return messages

        target_message = dict(messages[target_index])
        content_parts = self._coerce_content_to_parts(target_message.get("content"))

        for img in images:
            image_part = self._build_image_part(img)
            if image_part is not None:
                content_parts.append(image_part)

        for attachment in attachments:
            # Images are rejected as file parts: send them as image parts.
            mime_type = resolve_attachment_mime(attachment) if isinstance(attachment, dict) else ""
            if is_image_mime(mime_type):
                if not is_inline_image_mime(mime_type):
                    logging.warning(
                        "Skipping image attachment '%s': %s is not supported as image input.",
                        attachment.get("name") or attachment.get("filename") or "attachment",
                        mime_type,
                    )
                    continue
                part = self._build_image_part({**attachment, "mime_type": mime_type})
            else:
                part = self._build_file_part(attachment)
            if part is not None:
                content_parts.append(part)

        target_message["content"] = content_parts
        updated_messages = list(messages)
        updated_messages[target_index] = target_message
        return updated_messages

    @staticmethod
    def _coerce_content_to_parts(content: Any) -> List[Dict[str, Any]]:
        if isinstance(content, list):
            return list(content)
        if content in (None, ""):
            return []
        return [{"type": "text", "text": str(content)}]

    def _build_image_part(self, image: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(image, dict):
            return None

        filename = str(image.get("name") or image.get("filename") or "").strip()
        mime_type = str(image.get("mime_type") or image.get("type") or "").strip().lower()
        if not mime_type:
            mime_type = mimetypes.guess_type(filename)[0] or "image/jpeg"

        raw_url = str(image.get("url") or image.get("image_url") or "").strip()
        if raw_url:
            data_url = raw_url
        else:
            base64_data = str(image.get("base64") or image.get("content") or "").strip()
            if not base64_data:
                return None
            data_url = self._to_data_url(base64_data, mime_type)

        return {
            "type": "image_url",
            "image_url": {
                "url": data_url,
            },
        }

    def _build_file_part(self, attachment: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(attachment, dict):
            return None

        filename = str(attachment.get("name") or attachment.get("filename") or "attachment").strip()
        mime_type = str(
            attachment.get("mime_type")
            or attachment.get("type")
            or mimetypes.guess_type(filename)[0]
            or "application/octet-stream"
        ).strip().lower()

        raw_file_data = str(attachment.get("file_data") or attachment.get("url") or "").strip()
        if raw_file_data:
            file_data = raw_file_data
        else:
            base64_data = str(attachment.get("base64") or attachment.get("content") or "").strip()
            if not base64_data:
                return None
            file_data = self._to_data_url(base64_data, mime_type)

        return {
            "type": "file",
            "file": {
                "filename": filename,
                "file_data": file_data,
            },
        }

    @staticmethod
    def _to_data_url(base64_data: str, mime_type: str) -> str:
        payload = str(base64_data or "").strip()
        if payload.lower().startswith("data:") and "," in payload:
            return payload
        try:
            base64.b64decode(payload, validate=True)
            return f"data:{mime_type};base64,{payload}"
        except Exception:
            return payload

    @classmethod
    def _has_schema_map(cls, node: Any) -> bool:
        """Whether a JSON schema has an `additionalProperties` that is a schema."""
        if isinstance(node, dict):
            if isinstance(node.get("additionalProperties"), dict):
                return True
            return any(cls._has_schema_map(value) for value in node.values())
        if isinstance(node, list):
            return any(cls._has_schema_map(value) for value in node)
        return False

    def _build_tools_payload(self, tools: List[Dict]) -> Optional[List[Dict]]:
        if not tools:
            return None

        tools_payload: List[Dict[str, Any]] = []

        for tool in tools:
            if "function" in tool:
                func_def = dict(tool["function"] or {})
            else:
                func_def = {
                    "name": tool.get("name"),
                    "description": tool.get("description", ""),
                    "parameters": tool.get("parameters", {}) or {},
                }

            if "parameters" in func_def and not isinstance(func_def["parameters"], dict):
                logging.warning(
                    "Tool parameters must be a dict; got %s",
                    type(func_def["parameters"])
                )
                func_def["parameters"] = {}

            if tool.get("strict") is True and "strict" not in func_def:
                func_def["strict"] = True

            # A map (additionalProperties as a schema, iat_generate_excel's rows) is
            # fine for OpenAI's strict mode, but providers behind these APIs reject
            # it under strict (OpenRouter -> Azure: "Invalid tool parameters schema:
            # invalid type: map, expected a boolean"). Such a tool goes without it.
            if func_def.get("strict") is True and self._has_schema_map(func_def.get("parameters")):
                func_def.pop("strict", None)

            compat_tool: Dict[str, Any] = {
                "type": tool.get("type", "function"),
                "function": func_def,
            }

            tools_payload.append(compat_tool)

        # The same providers refuse strict and non-strict tools in one request
        # ("Cannot use strict tool with non-strict tool in the same request"):
        # when some tool cannot be strict, none is.
        strict_flags = {tool["function"].get("strict") is True for tool in tools_payload}
        if len(strict_flags) > 1:
            for tool in tools_payload:
                tool["function"].pop("strict", None)

        return tools_payload or None

    @staticmethod
    def _map_tool_choice(
        tool_choice: Any,
        tools_payload: List[Dict[str, Any]],
    ) -> Optional[Dict[str, Any] | str]:
        if tool_choice in ("", None, "auto"):
            return None

        if isinstance(tool_choice, dict):
            return tool_choice

        if tool_choice in {"none", "required"}:
            return tool_choice

        tool_names = {
            str((tool.get("function") or {}).get("name") or "").strip()
            for tool in (tools_payload or [])
            if isinstance(tool, dict)
        }
        if str(tool_choice).strip() in tool_names:
            return {
                "type": "function",
                "function": {
                    "name": str(tool_choice).strip(),
                },
            }

        return str(tool_choice)

    @staticmethod
    def _extract_response_format(text: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if isinstance(text, dict) and isinstance(text.get("response_format"), dict):
            return dict(text["response_format"])
        return None

    @staticmethod
    def _safe_dump_response(response: Any) -> str:
        try:
            if hasattr(response, "model_dump"):
                return json.dumps(response.model_dump(), default=str)
        except Exception:
            pass
        return str(response)

    @staticmethod
    def _extract_error_reason(raw_error: Any) -> Optional[str]:
        if not raw_error:
            return None
        if isinstance(raw_error, dict):
            message = raw_error.get("message")
        else:
            message = getattr(raw_error, "message", None)
        return str(message) if message else str(raw_error)

    def _map_chat_completion_response(self, response: Any) -> LLMResponse:
        if not response.choices:
            raw_error = getattr(response, "error", None)
            logging.error(
                "[%sAdapter] Response has no choices. error=%s raw_response=%s",
                self.provider_label,
                raw_error,
                self._safe_dump_response(response),
            )
            reason = self._extract_error_reason(raw_error)
            message = f"{self.provider_label} response has no choices."
            if reason:
                message = f"{message} Reason: {reason}"
            raise IAToolkitException(
                IAToolkitException.ErrorType.LLM_ERROR,
                message,
            )

        choice = response.choices[0]
        message = choice.message

        usage = Usage(
            input_tokens=getattr(getattr(response, "usage", None), "prompt_tokens", 0) or 0,
            output_tokens=getattr(getattr(response, "usage", None), "completion_tokens", 0) or 0,
            total_tokens=getattr(getattr(response, "usage", None), "total_tokens", 0) or 0,
        )

        reasoning_content, reasoning_details = self._extract_reasoning_from_message(message)

        tool_calls_out: List[ToolCall] = []
        content_parts: List[Dict] = []

        thought, output_text = _ThinkTagSplitter().feed(
            self._content_text(self._get_message_value(message, "content")), last=True
        )
        reasoning_content = reasoning_content or thought.strip()
        if output_text:
            content_parts.append({"type": "text", "text": output_text})

        finish_reason = self._get_message_value(choice, "finish_reason")
        tool_calls = getattr(message, "tool_calls", None) or []
        status = self._UNFINISHED_STATUS.get(finish_reason) if isinstance(finish_reason, str) else None
        if status:
            logging.warning(
                "[%sAdapter] Unfinished response from %s: finish_reason=%s",
                self.provider_label,
                getattr(response, "model", ""),
                finish_reason,
            )
            tool_calls = []  # their arguments may be cut
        else:
            status = "tool_calls" if tool_calls else "completed"

        if tool_calls:
            logging.debug("[%s] RAW tool_calls: %s", self.provider_label, tool_calls)
            used_ids: set[str] = set()
            for tc in tool_calls:
                func = getattr(tc, "function", None)
                if not func:
                    continue

                name = getattr(func, "name", "")
                arguments = getattr(func, "arguments", "") or "{}"
                # Without an id of its own, its result could not be told from another's.
                call_id = str(getattr(tc, "id", "") or "").strip()
                if not call_id or call_id in used_ids:
                    call_id = f"call_{uuid.uuid4().hex}"
                used_ids.add(call_id)

                logging.debug(
                    "[%s] ToolCall generated -> id=%s name=%s arguments_raw=%s",
                    self.provider_label,
                    call_id,
                    name,
                    arguments,
                )
                tool_calls_out.append(
                    ToolCall(
                        call_id=call_id,
                        type="function_call",
                        name=name,
                        arguments=arguments,
                    )
                )

        return LLMResponse(
            id=getattr(response, "id", ""),
            model=getattr(response, "model", ""),
            status=status,
            output_text=output_text,
            output=tool_calls_out,
            usage=usage,
            reasoning_content=reasoning_content,
            reasoning_details=reasoning_details,
            content_parts=content_parts,
            provider_metadata=self._extract_provider_metadata(response),
        )

    # Backward-compatible alias retained while the old DeepSeek-specific name
    # is still referenced by a few tests/imports.
    def _map_deepseek_chat_response(self, response: Any) -> LLMResponse:
        return self._map_chat_completion_response(response)

    def _content_text(self, content: Any) -> str:
        """The text of a message, also from the servers that send it in parts."""
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return ""
        parts = (self._get_message_value(part, "text") for part in content
                 if self._get_message_value(part, "type") == "text")
        return "".join(part for part in parts if isinstance(part, str))

    def _extract_reasoning_from_message(self, message: Any) -> tuple[str, Any]:
        reasoning_content = self._coerce_optional_text(
            self._get_message_value(message, "reasoning_content")
        )
        reasoning_details = self._get_message_value(message, "reasoning_details")

        if not reasoning_content:
            reasoning_content = self._coerce_optional_text(
                self._get_message_value(message, "reasoning")
            )

        return reasoning_content, reasoning_details

    def _attach_reasoning_to_message(
        self,
        message: Dict[str, Any],
        reasoning_content: Any = None,
        reasoning_details: Any = None,
    ) -> None:
        if self.supports_reasoning_details_messages and reasoning_details:
            message["reasoning_details"] = reasoning_details
            return

        if not self.supports_reasoning_content_messages:
            return

        normalized_reasoning = self._coerce_optional_text(reasoning_content)
        if normalized_reasoning:
            message[self.reasoning_content_message_field] = normalized_reasoning

    @staticmethod
    def _get_message_value(message: Any, key: str) -> Any:
        if isinstance(message, dict):
            return message.get(key)

        value = getattr(message, key, None)
        if type(value).__module__.startswith("unittest.mock"):
            return None
        return value

    @staticmethod
    def _coerce_optional_text(value: Any) -> str:
        if value is None:
            return ""
        if type(value).__module__.startswith("unittest.mock"):
            return ""
        return str(value or "").strip()

    def _extract_provider_metadata(self, response: Any) -> Dict[str, Any]:
        _ = response
        return {}
