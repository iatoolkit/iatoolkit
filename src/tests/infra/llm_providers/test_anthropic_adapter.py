# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

"""The adapter against the real Anthropic SDK, with only the network replaced."""

import base64
import json

import httpx
import pytest
from anthropic import Anthropic

from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.infra.llm_providers import anthropic_adapter
from iatoolkit.infra.llm_providers.anthropic_adapter import AnthropicAdapter
from iatoolkit.services.chat_stream import TurnCancelled
from iatoolkit.services.llm_client_service import llmClient

MODEL = "claude-opus-5-6"
TOOLS = [{"type": "function", "name": "iat_sql_query", "parameters": {"type": "object"}}]


def text(value):
    return {"type": "text", "text": value}


def thinking(value="", signature="sig"):
    return {"type": "thinking", "thinking": value, "signature": signature}


def tool_use(call_id, **arguments):
    return {"type": "tool_use", "id": call_id, "name": "iat_sql_query", "input": arguments}


def answer(*blocks, stop_reason="end_turn", usage=None):
    """The server-sent events of one whole message."""
    usage = {"input_tokens": 10, "output_tokens": 5, **(usage or {})}
    events = [{"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": MODEL, "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {**usage, "output_tokens": 0}}}]
    for index, block in enumerate(blocks):
        start, deltas = dict(block), []
        if block["type"] == "text":
            start["text"] = ""
            deltas = [{"type": "text_delta", "text": part} for part in (block["text"][:2], block["text"][2:])]
        elif block["type"] == "thinking":
            start.update(thinking="", signature="")
            deltas = [{"type": "thinking_delta", "thinking": block["thinking"]},
                      {"type": "signature_delta", "signature": block["signature"]}]
        elif block["type"] == "tool_use":
            start["input"] = {}
            deltas = [{"type": "input_json_delta", "partial_json": json.dumps(block["input"])}]
        events.append({"type": "content_block_start", "index": index, "content_block": start})
        events.extend({"type": "content_block_delta", "index": index, "delta": delta} for delta in deltas)
        events.append({"type": "content_block_stop", "index": index})
    events.append({"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                   "usage": {"output_tokens": usage["output_tokens"]}})
    events.append({"type": "message_stop"})
    body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def error(status, message):
    return httpx.Response(status, json={"type": "error", "error": {"type": "api_error", "message": message}})


class Callbacks:
    def __init__(self, cancel=False):
        self.cancel, self.text, self.reasoning = cancel, [], []

    def raise_if_cancelled(self):
        if self.cancel:
            raise TurnCancelled("stop")

    def on_text_delta(self, value):
        self.text.append(value)

    def on_reasoning_delta(self, value):
        self.reasoning.append(value)


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(anthropic_adapter.time, "sleep", lambda _: None)
    return FakeApi()


class FakeApi:
    def __init__(self):
        self.replies, self.requests = [], []

    def _handle(self, request):
        self.requests.append(json.loads(request.content))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def adapter(self):
        transport = httpx.MockTransport(self._handle)
        return AnthropicAdapter(Anthropic(
            api_key="test", base_url="http://anthropic.test", max_retries=0,
            http_client=httpx.Client(transport=transport)))

    def ask(self, *replies, model=MODEL, input=None, **kwargs):
        self.replies.extend(replies)
        return self.adapter().create_response(
            model=model, input=input or [{"role": "user", "content": "Hola"}], **kwargs)


def without_cache_marks(messages):
    return [{**message, "content": [{k: v for k, v in block.items() if k != "cache_control"}
                                    for block in message["content"]]} for message in messages]


def tool_output(call_id, output="ok"):
    return {"type": "function_call_output", "call_id": call_id, "output": output}


def assistant(*call_ids, content="", details=None):
    message = {"role": "assistant", "content": content, "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": "iat_sql_query", "arguments": "{}"}}
        for call_id in call_ids]}
    if details:
        message["reasoning_details"] = details
    return message


class TestToolRounds:
    def test_every_round_keeps_the_calls_and_the_results_of_the_ones_before(self, api):
        rounds = [
            answer(thinking("a", "s1"), tool_use("t1", q=1), tool_use("t2", q=2), stop_reason="tool_use"),
            answer(thinking("b", "s2"), text("sigo"), tool_use("t3", q=3), stop_reason="tool_use"),
            answer(text("listo")),
        ]
        # As llmClient does it: the message goes back with its calls, then their outputs.
        items = [{"role": "user", "content": "Pregunta"}]
        for reply in rounds:
            response = api.ask(reply, input=items, tools=TOOLS)
            items.extend(llmClient._build_history_messages_from_response(response))
            items.extend(tool_output(call.call_id, f"R{call.call_id}") for call in response.output)

        assert response.output_text == "listo"

        def result(call_id):
            return {"type": "tool_result", "tool_use_id": call_id, "content": f"R{call_id}"}

        expected = [
            {"role": "user", "content": [text("Pregunta")]},
            {"role": "assistant", "content": [thinking("a", "s1"), tool_use("t1", q=1), tool_use("t2", q=2)]},
            {"role": "user", "content": [result("t1"), result("t2")]},
            {"role": "assistant", "content": [thinking("b", "s2"), text("sigo"), tool_use("t3", q=3)]},
            {"role": "user", "content": [result("t3")]},
        ]
        assert without_cache_marks(api.requests[1]["messages"]) == expected[:3]
        assert without_cache_marks(api.requests[2]["messages"]) == expected

    def test_reasoning_of_earlier_turns_and_other_providers_is_left_out(self, api):
        api.ask(
            answer(text("ok")),
            context_history=[
                {"role": "user", "content": "Uno"},
                assistant("t1", details=[thinking("viejo")]), tool_output("t1"),
                {"role": "assistant", "content": "Respuesta"},
            ],
            input=[{"role": "user", "content": "Dos"},
                   assistant("t2", details=[{"type": "reasoning.encrypted", "data": "x"}]), tool_output("t2")],
            tools=TOOLS,
        )
        blocks = [block["type"] for message in api.requests[0]["messages"] for block in message["content"]]
        assert blocks == ["text", "tool_use", "tool_result", "text", "text", "tool_use", "tool_result"]

    def test_a_call_without_a_result_gets_an_error_result(self, api):
        api.ask(answer(text("ok")), input=[
            {"role": "user", "content": "Uno"}, assistant("t1", "t2"), tool_output("t1"),
            {"role": "user", "content": "Dos"}])

        last = api.requests[0]["messages"][-1]["content"]
        assert [(b["type"], b.get("tool_use_id"), b.get("is_error")) for b in last] == [
            ("tool_result", "t1", None), ("tool_result", "t2", True), ("text", None, None)]

    def test_a_result_without_its_call_travels_as_text(self, api):
        api.ask(answer(text("ok")), input=[{"role": "user", "content": "Uno"}, tool_output("lost", "dato")])

        assert api.requests[0]["messages"][-1]["content"][-1]["text"] == "Tool result:\ndato"

    def test_empty_messages_are_not_sent(self, api):
        api.ask(answer(text("ok")), input=[
            {"role": "user", "content": "Uno"}, {"role": "assistant", "content": ""}, {"role": "user", "content": "Dos"}])

        assert without_cache_marks(api.requests[0]["messages"]) == [
            {"role": "user", "content": [text("Uno"), text("Dos")]}]

    def test_refused_reasoning_blocks_are_dropped_and_the_call_repeated(self, api):
        response = api.ask(
            error(400, "messages.1.content.0: Invalid `signature` in `thinking` block."),
            answer(text("ok")),
            input=[{"role": "user", "content": "Uno"}, assistant("t1", details=[thinking("x")]), tool_output("t1")],
            tools=TOOLS,
        )
        assert response.output_text == "ok"
        first, second = [[b["type"] for b in r["messages"][1]["content"]] for r in api.requests]
        assert (first, second) == (["thinking", "tool_use"], ["tool_use"])


class TestModelParameters:
    @pytest.mark.parametrize("model, effort, sent, thinks", [
        ("claude-opus-5-6", "xhigh", "xhigh", True),
        ("claude-haiku-5-5", "minimal", "low", True),
        ("claude-sonnet-5", None, None, True),
        ("claude-opus-4-8", "medium", "medium", True),
        ("claude-opus-4-8", None, None, False),
        ("claude-sonnet-4-6", "xhigh", "high", True),
        ("claude-opus-4-5-20251101", "high", "high", False),
        ("claude-haiku-4-5-20251001", "high", None, False),
        ("claude-sonnet-4-20250514", "high", None, False),
        ("claude-3-5-sonnet-latest", "high", None, False),
    ])
    def test_reasoning_level(self, api, model, effort, sent, thinks):
        api.ask(answer(text("ok")), model=model, reasoning={"effort": effort} if effort else None)

        request = api.requests[0]
        assert (request.get("output_config") or {}).get("effort") == sent
        assert request.get("thinking") == ({"type": "adaptive", "display": "summarized"} if thinks else None)

    @pytest.mark.parametrize("model, choice, sent", [
        ("claude-opus-5", "required", {"type": "any"}),
        ("claude-haiku-5-5", "iat_sql_query", {"type": "tool", "name": "iat_sql_query"}),
        ("claude-opus-5-5", "required", {"type": "auto"}),
        ("claude-sonnet-5-6", "iat_sql_query", {"type": "auto"}),
        ("claude-fable-5-1", "required", {"type": "auto"}),
        ("claude-fable-5", "required", {"type": "any"}),
        ("claude-opus-latest", "required", {"type": "auto"}),
        ("claude-opus-5-6", "none", {"type": "none"}),
        ("claude-opus-5", "unknown_tool", {"type": "auto"}),
        ("claude-opus-5", None, {"type": "auto"}),
    ])
    def test_tool_choice(self, api, model, choice, sent):
        api.ask(answer(text("ok")), model=model, tools=TOOLS, tool_choice=choice)

        assert api.requests[0]["tool_choice"] == sent

    def test_max_tokens_leaves_room_and_can_be_set(self, api):
        api.ask(answer(text("ok")))
        api.ask(answer(text("ok")), text={"max_tokens": 300})

        assert [request["max_tokens"] for request in api.requests] == [64000, 300]

    def test_sampling_goes_only_to_the_models_that_take_it(self, api):
        for model in ("claude-haiku-4-5", "claude-opus-5-6", "claude-opus-4-7"):
            api.ask(answer(text("ok")), model=model, text={"temperature": 0.2})

        assert [request.get("temperature") for request in api.requests] == [0.2, None, None]

    def test_cache_marks(self, api):
        def marked(request):
            return [(i, j) for i, message in enumerate(request["messages"])
                    for j, block in enumerate(message["content"]) if "cache_control" in block]

        history = [{"role": "user", "content": "Contexto"}, {"role": "assistant", "content": "ok"}]
        api.ask(answer(text("ok")))
        api.ask(answer(text("ok")), tools=TOOLS)
        api.ask(answer(text("ok")), context_history=history)

        assert [marked(request) for request in api.requests] == [[], [(0, 0)], [(0, 0), (2, 0)]]

    def test_cache_mark_moves_to_the_system_prompt(self, api):
        history = [{"role": "system", "content": "Contexto"}, {"role": "user", "content": "antes"},
                   {"role": "assistant", "content": "ok"}]
        api.ask(answer(text("ok")), context_history=history)

        request = api.requests[0]
        assert request["system"] == [{"type": "text", "text": "Contexto", "cache_control": {"type": "ephemeral"}}]
        assert ["cache_control" in message["content"][-1] for message in request["messages"]] == [False, False, True]


class TestFiles:
    def test_files_go_before_the_question(self, api):
        api.ask(
            answer(text("ok")),
            images=[{"name": "foto.jpg", "base64": "AAAA"}],
            attachments=[
                {"name": "informe.pdf", "mime_type": "application/pdf", "base64": "JVBE"},
                {"name": "datos.csv", "mime_type": "text/csv", "base64": base64.b64encode("año,1".encode()).decode()},
                {"name": "logo.png", "mime_type": "image/png", "base64": "data:image/png;base64,BBBB"},
                {"name": "plano.dwg", "mime_type": "application/acad", "base64": "CCCC"},
            ],
        )
        assert api.requests[0]["messages"][0]["content"] == [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "AAAA"}},
            {"type": "document", "title": "informe.pdf",
             "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBE"}},
            {"type": "document", "title": "datos.csv",
             "source": {"type": "text", "media_type": "text/plain", "data": "año,1"}},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "BBBB"}},
            text("Hola"),
        ]

    def test_files_stay_in_the_question_during_the_tool_rounds(self, api):
        api.ask(
            answer(text("ok")), tools=TOOLS, images=[{"name": "foto.png", "base64": "AAAA"}],
            input=[{"role": "user", "content": "Hola"}, assistant("t1"), tool_output("t1")],
        )
        assert [[b["type"] for b in m["content"]] for m in api.requests[0]["messages"]] == [
            ["image", "text"], ["tool_use"], ["tool_result"]]


class TestResponse:
    def test_text_reasoning_and_usage(self, api):
        response = api.ask(answer(
            thinking("pienso"), text("Hola desde Claude"),
            usage={"input_tokens": 10, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 50}))

        assert response.status == "completed"
        assert response.output_text == "Hola desde Claude"
        assert response.reasoning_content == "pienso"
        assert response.reasoning_details == [thinking("pienso")]
        assert (response.usage.input_tokens, response.usage.total_tokens) == (960, 965)
        assert (response.usage.cached_input_tokens, response.usage.cache_write_tokens) == (900, 50)

    @pytest.mark.parametrize("stop_reason, status", [
        ("max_tokens", "incomplete"), ("model_context_window_exceeded", "incomplete"), ("refusal", "refusal")])
    def test_an_unfinished_answer_is_not_completed_and_runs_no_tool(self, api, stop_reason, status):
        response = api.ask(answer(text("cort"), tool_use("t1"), stop_reason=stop_reason), tools=TOOLS)

        assert (response.status, response.output) == (status, [])

    def test_streams_text_and_reasoning(self, api):
        callbacks = Callbacks()
        response = api.ask(answer(thinking("pienso"), text("Hola")), stream_callbacks=callbacks)

        assert (callbacks.text, callbacks.reasoning) == (["Ho", "la"], ["pienso"])
        assert response.output_text == "Hola"

    def test_a_cancelled_turn_is_not_an_error_of_the_provider(self, api):
        with pytest.raises(TurnCancelled):
            api.ask(answer(text("Hola")), stream_callbacks=Callbacks(cancel=True))


class TestFailures:
    @pytest.mark.parametrize("failure", [error(529, "Overloaded"), httpx.ConnectError("reset")])
    def test_a_passing_failure_is_retried(self, api, failure):
        assert api.ask(failure, answer(text("ok"))).output_text == "ok"

    @pytest.mark.parametrize("failure", [error(400, "bad request"), httpx.ReadTimeout("slow")])
    def test_the_others_are_not(self, api, failure):
        with pytest.raises(IAToolkitException) as excinfo:
            api.ask(failure)

        assert excinfo.value.error_type == IAToolkitException.ErrorType.LLM_ERROR
        assert "Error calling Anthropic API" in str(excinfo.value)
        assert len(api.requests) == 1

    def test_too_much_context_is_named_as_the_application_expects(self, api):
        with pytest.raises(IAToolkitException, match="context_length_exceeded"):
            api.ask(error(400, "prompt is too long: 1200000 tokens > 1000000 maximum"))
