# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

import json
import logging
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.infra.llm_providers.openai_compatible_chat_adapter import OpenAICompatibleChatAdapter
from src.tests.infra.llm_providers.provider_wires import sse


def _connection_error() -> openai.APIConnectionError:
    return openai.APIConnectionError(request=httpx.Request("POST", "https://example.com"))


def _timeout_error() -> openai.APITimeoutError:
    return openai.APITimeoutError(request=httpx.Request("POST", "https://example.com"))


class TestOpenAICompatibleChatAdapter:
    def setup_method(self):
        self.mock_client = MagicMock()
        self.adapter = OpenAICompatibleChatAdapter(self.mock_client)

    @staticmethod
    def _create_mock_response(content="ok"):
        mock_response = MagicMock()
        mock_response.id = "chatcmpl-oss-123"
        mock_response.model = "oss-model"

        mock_message = MagicMock()
        mock_message.content = content
        mock_message.tool_calls = None
        mock_message.reasoning_content = ""

        mock_choice = MagicMock()
        mock_choice.message = mock_message
        mock_response.choices = [mock_choice]

        mock_response.usage.prompt_tokens = 5
        mock_response.usage.completion_tokens = 3
        mock_response.usage.total_tokens = 8
        return mock_response

    def _client_with_the_real_signature(self):
        """
        A client whose `create` accepts exactly what chat.completions accepts.

        The two tests below used to assert that `reasoning` WAS forwarded, and they
        passed: a bare MagicMock swallows any keyword. Production does not — the
        OpenAI SDK raised `TypeError: Completions.create() got an unexpected keyword
        argument 'reasoning'` before any request left the process. Binding the real
        parameter list is what stops a mock from hiding that again.
        """
        response = self._create_mock_response()

        def create(*, model, messages, reasoning_effort=None, **rest):
            create.seen = {"model": model, "messages": messages, "reasoning_effort": reasoning_effort, **rest}
            return response

        client = MagicMock()
        client.chat.completions.create = create
        return client, create

    def test_map_chat_completion_response_logs_raw_response_when_no_choices(self, caplog):
        mock_response = MagicMock()
        mock_response.choices = []
        mock_response.error = {"message": "upstream rejected the file", "code": 400}
        mock_response.model_dump.return_value = {
            "choices": [],
            "error": {"message": "upstream rejected the file", "code": 400},
        }

        with caplog.at_level(logging.ERROR):
            with pytest.raises(IAToolkitException) as excinfo:
                self.adapter._map_chat_completion_response(mock_response)

        assert "no choices" in str(excinfo.value).lower()
        assert "upstream rejected the file" in str(excinfo.value)
        assert "upstream rejected the file" in caplog.text

    def test_map_chat_completion_response_omits_reason_when_no_error_field(self):
        mock_response = MagicMock()
        mock_response.choices = []
        mock_response.error = None
        mock_response.model_dump.return_value = {"choices": []}

        with pytest.raises(IAToolkitException) as excinfo:
            self.adapter._map_chat_completion_response(mock_response)

        assert str(excinfo.value) == "OpenAI-compatible response has no choices."

    def test_create_response_never_sends_the_responses_api_reasoning_argument(self):
        client, create = self._client_with_the_real_signature()
        adapter = OpenAICompatibleChatAdapter(client)

        # A company-level `llm.reasoning_effort` reaches the proxy as this payload.
        adapter.create_response(
            model="meta-llama/llama-3.1-8b-instruct",
            input=[{"role": "user", "content": "Hello"}],
            reasoning={"effort": "medium"},
        )

        assert "reasoning" not in create.seen

    def test_create_response_sends_no_reasoning_field_at_all_for_a_generic_endpoint(self):
        client, create = self._client_with_the_real_signature()
        adapter = OpenAICompatibleChatAdapter(client)

        adapter.create_response(
            model="oss-model",
            input=[{"role": "user", "content": "Hello"}],
            reasoning_effort="medium",
        )

        # An arbitrary OpenAI-compatible server answers 400 to a field it does not
        # know, so this adapter forwards neither form. A provider whose API does
        # accept it opts in, as DeepseekAdapter does.
        assert create.seen["reasoning_effort"] is None
        assert "reasoning" not in create.seen

    def test_the_reasoning_flags_stay_off_so_subclasses_do_not_have_to_correct_them(self):
        assert OpenAICompatibleChatAdapter.supports_reasoning is False
        assert OpenAICompatibleChatAdapter.supports_reasoning_effort is False

    def test_create_response_retries_without_tool_choice_when_provider_rejects_it(self):
        self.mock_client.chat.completions.create.side_effect = [
            Exception("Error code: 400 - deepseek-reasoner does not support this tool_choice"),
            self._create_mock_response(),
        ]

        self.adapter.create_response(
            model="oss-model",
            input=[{"role": "user", "content": "Hello"}],
            tools=[{"type": "function", "function": {"name": "search_web"}}],
            tool_choice="required",
        )

        assert self.mock_client.chat.completions.create.call_count == 2
        first_call_kwargs = self.mock_client.chat.completions.create.call_args_list[0].kwargs
        second_call_kwargs = self.mock_client.chat.completions.create.call_args_list[1].kwargs

        assert first_call_kwargs["tool_choice"] == "required"
        assert first_call_kwargs["tools"] == second_call_kwargs["tools"]
        assert "tool_choice" not in second_call_kwargs

    @patch("iatoolkit.infra.llm_providers.openai_compatible_chat_adapter.time.sleep")
    def test_create_response_retries_on_connection_error_and_succeeds(self, mock_sleep):
        self.mock_client.chat.completions.create.side_effect = [
            _connection_error(),
            self._create_mock_response(),
        ]

        result = self.adapter.create_response(
            model="oss-model",
            input=[{"role": "user", "content": "Hello"}],
        )

        assert result.output_text == "ok"
        assert self.mock_client.chat.completions.create.call_count == 2
        mock_sleep.assert_called_once_with(self.adapter._CONNECTION_ERROR_RETRY_DELAY_SECONDS)

    @patch("iatoolkit.infra.llm_providers.openai_compatible_chat_adapter.time.sleep")
    def test_create_response_gives_up_after_max_connection_error_attempts(self, mock_sleep):
        max_attempts = self.adapter._CONNECTION_ERROR_MAX_ATTEMPTS
        self.mock_client.chat.completions.create.side_effect = [
            _connection_error() for _ in range(max_attempts)
        ]

        with pytest.raises(IAToolkitException) as excinfo:
            self.adapter.create_response(
                model="oss-model",
                input=[{"role": "user", "content": "Hello"}],
            )

        assert "connection error" in str(excinfo.value).lower()
        assert self.mock_client.chat.completions.create.call_count == max_attempts
        assert mock_sleep.call_count == max_attempts - 1

    @patch("iatoolkit.infra.llm_providers.openai_compatible_chat_adapter.time.sleep")
    def test_create_response_does_not_retry_on_timeout_even_though_it_is_a_connection_error_subclass(
        self, mock_sleep
    ):
        # APITimeoutError IS-A APIConnectionError in the openai SDK. A slow-but-
        # working long generation must not be blindly resent, so this must raise
        # on the first attempt rather than fall into the connection-error retry loop.
        self.mock_client.chat.completions.create.side_effect = _timeout_error()

        with pytest.raises(IAToolkitException) as excinfo:
            self.adapter.create_response(
                model="oss-model",
                input=[{"role": "user", "content": "Hello"}],
            )

        assert "timed out" in str(excinfo.value).lower()
        assert self.mock_client.chat.completions.create.call_count == 1
        mock_sleep.assert_not_called()

    def test_prepare_multimodal_messages_sends_image_attachments_as_image_parts(self):
        messages = [{"role": "user", "content": "Revisa los documentos"}]
        attachments = [
            {"name": "contrato.pdf", "mime_type": "application/pdf", "base64": "UERG"},
            {"name": "cedula.jpg", "mime_type": "image/jpeg", "base64": "AAAA"},
            {"name": "foto.tiff", "mime_type": "image/tiff", "base64": "CCCC"},
        ]

        result = self.adapter._prepare_multimodal_messages(messages, [], attachments)

        content = result[0]["content"]
        assert content[0] == {"type": "text", "text": "Revisa los documentos"}
        assert content[1] == {
            "type": "file",
            "file": {"filename": "contrato.pdf", "file_data": "data:application/pdf;base64,UERG"},
        }
        assert content[2] == {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}
        assert len(content) == 3


class TestStrictToolsWithAMap:
    """OpenRouter -> Azure rejects strict with a map ("invalid type: map, expected a boolean")."""

    ROWS = {"type": "object", "properties": {},
            "additionalProperties": {"anyOf": [{"type": "string"}, {"type": "number"}]}}

    def _payload(self, parameters):
        adapter = OpenAICompatibleChatAdapter(MagicMock())
        tool = {"type": "function", "name": "t", "description": "d", "parameters": parameters, "strict": True}
        return adapter._build_tools_payload([tool])[0]["function"]

    def test_a_tool_with_a_map_goes_without_strict(self):
        parameters = {"type": "object", "properties": {"data": {"type": "array", "items": self.ROWS}},
                      "required": ["data"], "additionalProperties": False}
        assert "strict" not in self._payload(parameters)

    def test_other_strict_tools_keep_it(self):
        parameters = {"type": "object", "properties": {"q": {"type": "string"}},
                      "required": ["q"], "additionalProperties": False}
        assert self._payload(parameters)["strict"] is True

    def test_strict_and_non_strict_are_never_mixed(self):
        adapter = OpenAICompatibleChatAdapter(MagicMock())
        plain = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"],
                 "additionalProperties": False}
        with_map = {"type": "object", "properties": {"data": {"type": "array", "items": self.ROWS}},
                    "required": ["data"], "additionalProperties": False}
        tools = [{"type": "function", "name": "a", "parameters": plain, "strict": True},
                 {"type": "function", "name": "b", "parameters": with_map, "strict": True}]
        payload = adapter._build_tools_payload(tools)
        assert all("strict" not in tool["function"] for tool in payload)

        # All strict stays strict.
        payload = adapter._build_tools_payload([tools[0], {**tools[0], "name": "c"}])
        assert all(tool["function"]["strict"] is True for tool in payload)



class _Callbacks:
    def __init__(self):
        self.text, self.reasoning = [], []

    def raise_if_cancelled(self):
        pass

    def on_text_delta(self, value):
        self.text.append(value)

    def on_reasoning_delta(self, value):
        self.reasoning.append(value)


class TestAnyServer:
    """What servers that speak chat.completions do differently, through the real SDK."""

    ASK = [{"role": "user", "content": "Hola"}]
    TOOLS = [{"type": "function", "name": "sumar", "description": "", "parameters": {"type": "object"}}]

    def setup_method(self):
        self.answers, self.bodies = [], []
        client = openai.OpenAI(api_key="test", base_url="http://server.test/v1", max_retries=0,
                               http_client=httpx.Client(transport=httpx.MockTransport(self._handle)))
        self.adapter = OpenAICompatibleChatAdapter(client)

    def _handle(self, request):
        self.bodies.append(json.loads(request.content))
        return self.answers.pop(0)

    @staticmethod
    def _whole(**message):
        return httpx.Response(200, json={"id": "1", "object": "chat.completion", "created": 1, "model": "m", "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": None, **message}}]})

    @staticmethod
    def _stream(*deltas):
        return sse([{"id": "1", "object": "chat.completion.chunk", "created": 1, "model": "m",
                     "choices": [{"index": 0, "finish_reason": None, "delta": delta}]} for delta in deltas], done=True)

    @staticmethod
    def _refusal(message, status=400):
        return httpx.Response(status, json={"error": {"message": message}})

    def _ask(self, *answers, **kwargs):
        self.answers = list(answers)
        return self.adapter.create_response(model="m", input=self.ASK, **kwargs)

    @pytest.mark.parametrize("content, reasoning, answer", [
        ("<think>\nSumo.\n</think>\n\nSon 4", "Sumo.", "Son 4"),
        ("\n<think></think>Son 4", "", "Son 4"),
        ("<think>Sumo y me cort", "Sumo y me cort", ""),
        ("Uso <think>x</think> aquí", "", "Uso <think>x</think> aquí"),
        ("<thinking> es otra cosa", "", "<thinking> es otra cosa"),
        ("<thi", "", "<thi"),
        (" Son 4\n", "", " Son 4\n"),
    ])
    def test_reasoning_written_in_the_answer_is_taken_out(self, content, reasoning, answer):
        whole = self._ask(self._whole(content=content))
        callbacks = _Callbacks()
        streamed = self._ask(self._stream(*({"content": char} for char in content)), stream_callbacks=callbacks)

        for response in (whole, streamed):
            assert (response.reasoning_content, response.output_text) == (reasoning, answer)
        assert "".join(callbacks.text) == answer
        assert "".join(callbacks.reasoning).strip() == reasoning

    def test_a_long_answer_is_not_held_back(self):
        callbacks = _Callbacks()
        self._ask(self._stream({"content": "Son "}, {"content": "4"}), stream_callbacks=callbacks)
        assert callbacks.text == ["Son ", "4"]

    def test_content_in_parts(self):
        parts = [{"type": "thinking", "thinking": []}, {"type": "text", "text": "Son "}, {"type": "text", "text": "4"}]
        assert self._ask(self._whole(content=parts)).output_text == "Son 4"
        assert self._ask(self._stream({"content": parts}), stream_callbacks=_Callbacks()).output_text == "Son 4"

    @pytest.mark.parametrize("ids", [("", ""), ("same", "same")])
    def test_calls_without_an_id_of_their_own_get_one(self, ids):
        calls = [{"id": call_id, "type": "function", "function": {"name": "sumar", "arguments": "{}"}} for call_id in ids]
        output = self._ask(self._whole(tool_calls=calls), tools=self.TOOLS).output
        assert len({call.call_id for call in output if call.call_id}) == 2

    @pytest.mark.parametrize("index", [{}, {"index": 0}])
    def test_whole_calls_streamed_under_one_index_are_not_mixed(self, index):
        deltas = [{"tool_calls": [{**index, "id": call_id, "type": "function",
                                   "function": {"name": "sumar", "arguments": json.dumps({"a": call_id})}}]}
                  for call_id in ("c1", "c2")]
        output = self._ask(self._stream(*deltas), tools=self.TOOLS, stream_callbacks=_Callbacks()).output
        assert [(call.call_id, call.name, json.loads(call.arguments)) for call in output] == [
            ("c1", "sumar", {"a": "c1"}), ("c2", "sumar", {"a": "c2"})]

    @pytest.mark.parametrize("status", [400, 422])
    def test_json_mode_that_is_refused_is_left_out(self, status):
        response = self._ask(
            self._refusal("'response_format.type' must be 'json_schema' or 'text'", status), self._whole(content="{}"),
            text={"response_format": {"type": "json_object"}})
        assert response.output_text == "{}"
        assert ["response_format" in body for body in self.bodies] == [True, False]

    def test_a_refused_schema_is_an_error(self):
        """Nothing else would tell that the server is not enforcing it."""
        with pytest.raises(IAToolkitException):
            self._ask(self._refusal("Invalid schema for response_format"),
                      text={"response_format": {"type": "json_schema", "json_schema": {}}})

    def test_a_server_that_does_not_report_usage_while_streaming(self):
        callbacks = _Callbacks()
        self._ask(self._refusal("Unknown field: stream_options"), self._stream({"content": "ok"}),
                  stream_callbacks=callbacks)
        assert callbacks.text == ["ok"]
        assert (self.bodies[-1]["stream"], "stream_options" in self.bodies[-1]) == (True, False)

    def test_a_server_that_does_not_stream_is_asked_for_the_whole_answer(self):
        callbacks = _Callbacks()
        response = self._ask(self._refusal("Cannot use tools with stream"), self._whole(content="ok"),
                             tools=self.TOOLS, stream_callbacks=callbacks)
        assert response.output_text == "ok"
        assert "stream" not in self.bodies[-1]

    def test_any_other_refusal_is_not_repeated(self):
        with pytest.raises(IAToolkitException):
            self._ask(self._refusal("context_length_exceeded"), stream_callbacks=_Callbacks(),
                      text={"response_format": {"type": "json_object"}})
        assert len(self.bodies) == 1
