# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

"""The adapter against the real Gemini SDK, with only the network replaced."""

import base64
import json

import httpx
import pytest
from google.genai import Client

from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.infra.llm_providers import gemini_adapter
from iatoolkit.infra.llm_providers.gemini_adapter import GeminiAdapter
from iatoolkit.services.chat_stream import TurnCancelled
from iatoolkit.services.llm_client_service import llmClient

MODEL = "gemini-3.8-flash"
SQL = "iat_sql_query"
TOOLS = [{"type": "function", "name": SQL, "parameters": {"type": "object"}}]
PNG, PDF = b"\x89PNG", b"%PDF-1.7"


def b64(value):
    return base64.b64encode(value).decode()


def text(value, **extra):
    return {"text": value, **extra}


def thought(value):
    return {"text": value, "thought": True}


def call(call_id=None, signature=None, **arguments):
    function_call = {"name": SQL, "args": arguments, **({"id": call_id} if call_id else {})}
    return {"functionCall": function_call, **({"thoughtSignature": b64(signature)} if signature else {})}


def result(call_id, output, name=SQL):
    return {"functionResponse": {"id": call_id, "name": name, "response": output}}


def answer(*parts, finish="STOP", usage=None, **extra):
    """A streamed answer: a chunk for each part, and the reason to end in the last one."""
    chunks = [{"candidates": [{"content": {"role": "model", "parts": [part]}}]} for part in parts]
    last = {"usageMetadata": usage or {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15},
            **extra}
    if finish:
        last["candidates"] = [{"content": {"role": "model", "parts": []}, "finishReason": finish}]
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks + [last])
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def error(status, message):
    return httpx.Response(status, json={"error": {"code": status, "message": message, "status": "X"}})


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


class FakeApi:
    def __init__(self):
        self.replies, self.requests = [], []

    def _handle(self, request):
        self.requests.append(json.loads(request.content))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def ask(self, *replies, model=MODEL, input=None, **kwargs):
        self.replies.extend(replies)
        client = Client(api_key="test", http_options={
            "client_args": {"transport": httpx.MockTransport(self._handle)}})
        return GeminiAdapter(client).create_response(
            model=model, input=input or [{"role": "user", "content": "Hola"}], **kwargs)

    @property
    def contents(self):
        return [(content["role"], content["parts"]) for content in self.requests[-1]["contents"]]

    @property
    def config(self):
        return self.requests[-1].get("generationConfig", {})


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(gemini_adapter.time, "sleep", lambda _: None)
    return FakeApi()


def tool_output(call_id, output="{}"):
    return {"type": "function_call_output", "call_id": call_id, "output": output}


def assistant(*call_ids, content=""):
    return {"role": "assistant", "content": content, "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": SQL, "arguments": "{}"}} for call_id in call_ids]}


def run_rounds(api, rounds, **kwargs):
    """As llmClient does it: the message goes back with its calls, then their outputs."""
    items = [{"role": "user", "content": "Pregunta"}]
    for reply in rounds:
        response = api.ask(reply, input=items, tools=TOOLS, **kwargs)
        items.extend(llmClient._build_history_messages_from_response(response))
        items.extend(tool_output(c.call_id, json.dumps({"q": json.loads(c.arguments)["q"]}))
                     for c in response.output)
    return response


class TestToolRounds:
    def test_every_round_keeps_calls_signatures_and_results_of_the_ones_before(self, api):
        history = [{"role": "user", "content": "Contexto"}]
        response = run_rounds(api, [
            answer(thought("a"), call("t1", b"s1", q=1), call("t2", q=2)),
            answer(text("sigo"), text("", thoughtSignature=b64(b"st")), call("t3", b"s3", q=3)),
            answer(text("listo")),
        ], context_history=history)

        assert (response.status, response.output_text) == ("completed", "listo")
        assert api.contents == [
            ("user", [text("Contexto")]),
            ("user", [text("Pregunta")]),
            ("model", [call("t1", b"s1", q=1), call("t2", q=2)]),
            ("user", [result("t1", {"q": 1}), result("t2", {"q": 2})]),
            ("model", [text("sigo"), text("", thoughtSignature=b64(b"st")), call("t3", b"s3", q=3)]),
            ("user", [result("t3", {"q": 3})]),
        ]
        assert history == [{"role": "user", "content": "Contexto"}]

    def test_models_without_call_ids_still_tell_two_calls_to_one_tool_apart(self, api):
        run_rounds(api, [answer(call(q=1), call(q=2)), answer(text("ok"))], model="gemini-2.5-flash")

        assert api.contents[1:] == [
            ("model", [call(q=1), call(q=2)]),
            ("user", [{"functionResponse": {"name": SQL, "response": {"q": n}}} for n in (1, 2)]),
        ]

    def test_an_unsigned_call_of_the_current_turn_carries_the_documented_mark(self, api):
        api.ask(answer(text("ok")), tools=TOOLS,
                context_history=[{"role": "user", "content": "Uno"}, assistant("t1"), tool_output("t1")],
                input=[{"role": "user", "content": "Dos"}, assistant("t2", "t3"), tool_output("t2"),
                       tool_output("t3")])

        signatures = [part.get("thoughtSignature") for _, parts in api.contents for part in parts
                      if "functionCall" in part]
        assert signatures == [None, "skip_thought_signature_validator", None]

    def test_calls_and_results_without_their_pair_are_repaired(self, api):
        api.ask(answer(text("ok")), input=[
            {"role": "user", "content": "Uno"}, assistant("t1", "t2"), tool_output("t2", "R"),
            {"role": "user", "content": "Dos"}, tool_output("lost", "R")])

        assert api.contents[2:] == [
            ("user", [result("t1", {"error": "This call has no recorded result."}), result("t2", {"result": "R"})]),
            ("user", [text("Dos")]),
            ("user", [text("Tool result:\nR")]),
        ]

    def test_messages_without_content_are_left_out(self, api):
        api.ask(answer(text("ok")), input=[
            {"role": "system", "content": "Sistema"}, {"role": "user", "content": "Uno"},
            {"role": "assistant", "content": ""}, {"role": "user", "content": "Dos"}])

        assert api.contents == [("user", [text("Uno")]), ("user", [text("Dos")])]
        assert api.requests[0]["systemInstruction"]["parts"] == [text("Sistema")]


class TestTools:
    @pytest.mark.parametrize("choice, expected", [
        ("auto", {"mode": "AUTO"}),
        (None, {"mode": "AUTO"}),
        ("none", {"mode": "NONE"}),
        ("required", {"mode": "ANY"}),
        ("Mi_Tool", {"mode": "ANY", "allowedFunctionNames": ["Mi_Tool"]}),
    ])
    def test_tool_choice(self, api, choice, expected):
        api.ask(answer(text("ok")), tools=[{"type": "function", "name": "Mi_Tool"}], tool_choice=choice)
        assert api.requests[0]["toolConfig"]["functionCallingConfig"] == expected

    def test_schemas_travel_whole(self, api):
        schema = {
            "type": "object",
            "properties": {
                "filter": {"$ref": "#/$defs/F", "description": "not allowed next to a $ref"},
                "level": {"type": "integer", "enum": [1, 2]},
                "when": {"oneOf": [{"type": "string"}, {"type": "null"}]},
            },
            "additionalProperties": False,
            "$defs": {"F": {"type": "string"}},
        }
        api.ask(answer(text("ok")), tools=[{"type": "function", "name": "t", "parameters": schema}])

        sent = api.requests[0]["tools"][0]["functionDeclarations"][0]["parameters_json_schema"]
        assert sent["properties"].pop("filter") == {"$ref": "#/$defs/F"}
        assert sent["properties"] == {key: schema["properties"][key] for key in ("level", "when")}
        assert (sent["additionalProperties"], sent["$defs"]) == (False, schema["$defs"])


class TestModelSettings:
    @pytest.mark.parametrize("model, effort, expected", [
        ("gemini-2.0-flash", "high", None),
        ("gemini-2.5-pro", "medium", {"thinking_budget": 8192}),
        ("gemini-3.6-flash", "minimal", {"thinking_level": "MINIMAL"}),
        ("gemini-3.8-flash", "minimal", {"thinking_level": "LOW"}),
        ("gemini-3.1-pro-preview", "minimal", {"thinking_level": "LOW"}),
        ("gemini-3.1-pro-preview", "xhigh", {"thinking_level": "HIGH"}),
        ("gemini-4-carbon", "xhigh", {"thinking_level": "HIGH"}),
        ("gemini-4-neon", "xhigh", {"thinking_level": "XHIGH"}),
        ("gemini-flash-latest", "medium", {"thinking_level": "MEDIUM"}),
        ("gemini-4-neon", "", {}),
    ])
    @pytest.mark.filterwarnings("ignore:XHIGH is not a valid ThinkingLevel")
    def test_reasoning_level(self, api, model, effort, expected):
        api.ask(answer(text("ok")), model=model, reasoning={"effort": effort})
        thinking = api.config.get("thinkingConfig")
        assert thinking == (None if expected is None else {"include_thoughts": True, **expected})

    def test_a_model_that_refuses_the_level_is_asked_without_it(self, api):
        refused = error(400, "Thinking level is unsupported: THINKING_LEVEL_LOW")
        assert api.ask(refused, answer(text("ok")), reasoning={"effort": "low"}).output_text == "ok"
        assert ["thinkingConfig" in r.get("generationConfig", {}) for r in api.requests] == [True, False]

    def test_limits_and_sampling_are_the_models_own_unless_configured(self, api):
        api.ask(answer(text("ok")), model="gemini-2.0-flash")
        assert api.config == {}
        api.ask(answer(text("ok")), model="gemini-2.0-flash", text={"temperature": 0.2, "max_tokens": 99})
        assert api.config == {"temperature": 0.2, "maxOutputTokens": 99}
        api.ask(answer(text("ok")), model="gemini-4-neon", text={"temperature": 0.2})
        assert "temperature" not in api.config

    @pytest.mark.parametrize("model, extra, sent", [
        ("gemini-2.5-flash", {}, True),
        ("gemini-2.5-flash", {"tools": TOOLS}, False),
        (MODEL, {"tools": TOOLS}, True),
        (MODEL, {"tools": TOOLS, "tool_choice": "required"}, False),
    ])
    def test_json_output_only_where_it_is_accepted(self, api, model, extra, sent):
        schema = {"type": "object", "properties": {"a": {"type": ["string", "null"]}}}
        api.ask(answer(text("{}")), model=model, text={"response_schema": schema}, **extra)
        assert api.config.get("responseMimeType") == ("application/json" if sent else None)
        assert api.config.get("responseJsonSchema") == (schema if sent else None)


class TestFiles:
    def test_files_go_before_the_question_also_in_later_rounds(self, api):
        api.ask(
            answer(text("ok")),
            input=[{"role": "user", "content": "Mira"}, assistant("t1"), tool_output("t1")],
            images=[{"name": "a.png", "base64": f"data:image/png;base64,{b64(PNG)}"}],
            attachments=[
                {"name": "b.pdf", "mime_type": "application/pdf", "base64": b64(PDF)},
                {"name": "c.xml", "mime_type": "application/xml", "base64": b64(b"<a/>")},
                {"name": "d.docx", "base64": b64(b"PK")},
                {"name": "e.png", "base64": ""},
            ],
        )
        assert api.contents[0] == ("user", [
            {"inlineData": {"data": b64(PNG), "mimeType": "image/png"}},
            text("File: b.pdf"), {"inlineData": {"data": b64(PDF), "mimeType": "application/pdf"}},
            text("File: c.xml"), {"inlineData": {"data": b64(b"<a/>"), "mimeType": "text/xml"}},
            text("Mira"),
        ])


class TestResponse:
    def test_a_whole_answer(self, api):
        response = api.ask(answer(thought("pienso "), thought("más"), text("Ho"), text("la"), responseId="r1", usage={
            "promptTokenCount": 100, "cachedContentTokenCount": 80, "toolUsePromptTokenCount": 7,
            "candidatesTokenCount": 20, "thoughtsTokenCount": 30, "totalTokenCount": 157}))

        assert (response.id, response.status, response.output_text) == ("r1", "completed", "Hola")
        assert response.content_parts == [{"type": "text", "text": "Hola"}]
        assert response.reasoning_content == "pienso más"
        usage = response.usage
        assert (usage.input_tokens, usage.output_tokens, usage.total_tokens) == (107, 50, 157)

    @pytest.mark.parametrize("finish, extra, status", [
        ("MAX_TOKENS", {}, "incomplete"),
        ("SAFETY", {}, "refusal"),
        ("MALFORMED_FUNCTION_CALL", {}, "failed"),
        (None, {}, "failed"),
        (None, {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}, "refusal"),
    ])
    def test_an_unfinished_answer_is_not_completed_and_runs_no_tools(self, api, finish, extra, status):
        response = api.ask(answer(text("a med"), call("t1"), finish=finish, **extra), tools=TOOLS)
        assert (response.status, response.output_text, response.output) == (status, "a med", [])

    def test_an_empty_answer_is_not_completed(self, api):
        assert api.ask(answer()).status == "failed"

    def test_a_cut_json_answer_says_what_to_do(self, api):
        with pytest.raises(IAToolkitException, match="max_output_tokens"):
            api.ask(answer(text('{"a'), finish="MAX_TOKENS"), text={"response_schema": {"type": "object"}})

    def test_a_generated_image_is_base64_text_as_the_storage_expects(self, api):
        response = api.ask(answer({"inlineData": {"mimeType": "image/png", "data": b64(PNG)}}))
        assert response.content_parts == [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b64(PNG)}}]

    def test_streams_text_and_reasoning(self, api):
        callbacks = Callbacks()
        api.ask(answer(thought("pienso"), text("Ho"), text("la")), stream_callbacks=callbacks)
        assert (callbacks.text, callbacks.reasoning) == (["Ho", "la"], ["pienso"])

    def test_a_cancelled_turn_is_not_an_error_of_the_provider(self, api):
        with pytest.raises(TurnCancelled):
            api.ask(answer(text("Hola")), stream_callbacks=Callbacks(cancel=True))


class TestFailures:
    @pytest.mark.parametrize("failure", [error(503, "overloaded"), httpx.ConnectError("reset")])
    def test_a_passing_failure_is_retried(self, api, failure):
        assert api.ask(failure, answer(text("ok"))).output_text == "ok"

    @pytest.mark.parametrize("failure, message", [
        (error(400, "bad token in request"), "Error calling Gemini API"),
        (httpx.ReadTimeout("slow"), "Error calling Gemini API"),
        (error(429, "Quota exceeded"), "Se ha excedido la cuota"),
        (error(400, "The input token count (2000000) exceeds the maximum"), "context_length_exceeded"),
    ])
    def test_the_others_are_not(self, api, failure, message):
        with pytest.raises(IAToolkitException, match=message) as excinfo:
            api.ask(failure)
        assert excinfo.value.error_type == IAToolkitException.ErrorType.LLM_ERROR
        assert len(api.requests) == 1
