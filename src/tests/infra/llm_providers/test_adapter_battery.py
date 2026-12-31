# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

"""What every provider must do, asked of all of them in the same words.

A provider that can be chosen has to be here: `test_every_provider_is_here` fails
for a new one until it has a wire in `provider_wires.py`, and then it has to pass
the rest. What only one provider does is tested in that provider's own file.
"""

import base64
import json
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import yaml

import iatoolkit
from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.common.model_registry import SERVABLE_PROVIDERS, ModelRegistry
from iatoolkit.infra.llm_proxy import LLMProxy
from iatoolkit.services.chat_stream import TurnCancelled
from iatoolkit.services.llm_client_service import llmClient
from src.tests.infra.llm_providers.provider_wires import (
    BLOCKED, CUT, INPUT_TOKENS, OUTPUT_TOKENS, TOOL, WIRES, Reply,
)

TOOLS = [{"type": "function", "name": TOOL, "description": "", "parameters": {"type": "object", "properties": {}}}]
QUESTION = [{"role": "user", "content": "Pregunta"}]
CAPABILITIES = yaml.safe_load(
    (Path(iatoolkit.__file__).parent / "config" / "llm_capabilities.yaml").read_text())


class Callbacks:
    def __init__(self, cancel=False):
        self.cancel, self.text, self.reasoning = cancel, "", ""

    def raise_if_cancelled(self):
        if self.cancel:
            raise TurnCancelled("stop")

    def on_text_delta(self, value):
        self.text += value

    def on_reasoning_delta(self, value):
        self.reasoning += value


class Api:
    """One provider: its adapter, as the proxy builds it, over a network that is not there."""

    def __init__(self, provider):
        self.provider, self.wire = provider, WIRES[provider]
        self.replies, self.bodies = [], []
        proxy = LLMProxy(MagicMock(), MagicMock(), MagicMock(), MagicMock(), telemetry_service=MagicMock())
        self.adapter = proxy._build_adapter(provider, self.wire.client(httpx.MockTransport(self._handle)))

    def _handle(self, request):
        body = json.loads(request.content)
        self.bodies.append(body)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return self.wire.write(reply, body)

    def ask(self, *replies, input=QUESTION, **kwargs):
        self.replies.extend(replies)
        return self.adapter.create_response(model=self.wire.model, input=input, **kwargs)

    @property
    def turns(self):
        return self.wire.turns(self.bodies[-1])


@pytest.fixture(params=sorted(WIRES))
def api(request, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _: None)
    return Api(request.param)


@pytest.fixture(params=["whole", "streamed"])
def mode(request, api):
    """The arguments of a call read in one piece, and of one read as it arrives."""
    if request.param == "whole":
        return {}
    if not getattr(api.adapter, "supports_streaming", False):
        pytest.skip(f"{api.provider} does not stream")
    return {"stream_callbacks": Callbacks()}


def result(call_id, output):
    return {"type": "function_call_output", "call_id": call_id, "output": output}


def test_every_provider_is_here():
    assert set(WIRES) == set(SERVABLE_PROVIDERS)


class TestToolRounds:
    def test_three_rounds_keep_every_text_call_and_result(self, api, mode):
        items = list(QUESTION)
        for reply in (
            Reply(reasoning="a", calls=[("t1", {"q": 1}), ("t2", {"q": 2})]),
            Reply(text="Sigo", calls=[("t3", {"q": 3})]),
            Reply(text="Listo"),
        ):
            response = api.ask(reply, input=items, tools=TOOLS, **mode)
            # As llmClient does it: the message goes back with its calls, then their outputs.
            items.extend(llmClient._build_history_messages_from_response(response))
            items.extend(result(call.call_id, f"R {call.call_id}") for call in response.output)

        assert (response.status, response.output_text) == ("completed", "Listo")
        assert api.turns == [
            ("user", "Pregunta"),
            ("assistant", "", [("t1", {"q": 1}), ("t2", {"q": 2})]),
            ("result", "t1", "R t1"),
            ("result", "t2", "R t2"),
            ("assistant", "Sigo", [("t3", {"q": 3})]),
            ("result", "t3", "R t3"),
        ]

    def test_an_empty_result_still_answers_its_call(self, api):
        call = {"id": "t1", "type": "function", "function": {"name": TOOL, "arguments": "{}"}}
        api.ask(Reply(text="ok"), tools=TOOLS,
                input=[*QUESTION, {"role": "assistant", "content": "", "tool_calls": [call]}, result("t1", "")])
        assert api.turns[-1] == ("result", "t1", "")

    def test_the_conversation_goes_before_the_question_and_is_not_changed(self, api):
        history = [{"role": "user", "content": "Antes"}, {"role": "assistant", "content": "Respuesta"}]
        before = json.dumps(history)
        api.ask(Reply(text="ok"), context_history=history)
        assert api.turns == [("user", "Antes"), ("assistant", "Respuesta", []), ("user", "Pregunta")]
        assert json.dumps(history) == before

    @pytest.mark.parametrize("choice", ["auto", "none", "required"])
    def test_tool_choice(self, api, choice):
        api.ask(Reply(text="ok"), tools=TOOLS, tool_choice=choice)
        assert api.wire.tool_choice(api.bodies[-1]) == choice


class TestResponse:
    def test_a_whole_answer(self, api, mode):
        response = api.ask(Reply(text="Hola", reasoning="Pienso"), **mode)

        assert (response.status, response.output_text, response.output) == ("completed", "Hola", [])
        assert response.content_parts == [{"type": "text", "text": "Hola"}]
        assert response.reasoning_content == "Pienso"
        usage = response.usage
        assert (usage.input_tokens, usage.output_tokens) == (INPUT_TOKENS, OUTPUT_TOKENS)
        assert usage.total_tokens == INPUT_TOKENS + OUTPUT_TOKENS

    @pytest.mark.parametrize("end, status", [(CUT, "incomplete"), (BLOCKED, "refusal")])
    @pytest.mark.parametrize("reply", [
        {"text": "a med"}, {}, {"text": "a med", "calls": [("t1", {"q": 1})]},
    ], ids=["text", "empty", "call"])
    def test_an_unfinished_answer_says_so_and_runs_no_tools(self, api, mode, reply, end, status):
        response = api.ask(Reply(**reply, end=end), tools=TOOLS, **mode)
        assert (response.status, response.output) == (status, [])
        assert response.output_text == reply.get("text", "")

    def test_an_empty_answer_is_finished_and_empty(self, api, mode):
        """Whether an empty answer is a failure depends on the turn: llmClient decides."""
        response = api.ask(Reply(), **mode)
        assert (response.status, response.output_text, response.content_parts) == ("completed", "", [])


class TestReasoningLevel:
    def test_the_level_is_sent_wherever_it_is_offered(self, api):
        api.ask(Reply(text="ok"), reasoning={"effort": "high"})
        offered = ModelRegistry().get_capabilities(api.wire.model, provider=api.provider)["supports_reasoning_effort"]
        assert api.wire.effort(api.bodies[-1]) == ("high" if offered else None)


class TestFiles:
    @pytest.mark.parametrize("name, mime_type", [("a.pdf", "application/pdf"), ("b.png", "image/png")])
    def test_a_file_is_sent_wherever_it_is_offered_in_every_round(self, api, name, mime_type):
        data = base64.b64encode(f"contenido de {name}".encode()).decode()
        kind = "images" if mime_type.startswith("image/") else "files"
        call = {"id": "t1", "type": "function", "function": {"name": TOOL, "arguments": "{}"}}
        items = [*QUESTION, {"role": "assistant", "content": "", "tool_calls": [call]}, result("t1", "R")]
        try:
            api.ask(Reply(text="ok"), input=items, tools=TOOLS,
                    attachments=[{"name": name, "mime_type": mime_type, "base64": data}])
            sent = data in json.dumps(api.bodies[-1])
        except IAToolkitException:
            sent = False  # refusing it out loud is also an answer
        assert sent == CAPABILITIES[api.provider][f"supports_native_{kind}"]


class TestStreaming:
    def test_text_and_reasoning_go_out_as_they_arrive(self, api):
        callbacks = Callbacks()
        api.ask(Reply(text="Hola", reasoning="Pienso"), stream_callbacks=callbacks)
        streams = getattr(api.adapter, "supports_streaming", False)
        assert (callbacks.text, callbacks.reasoning) == (("Hola", "Pienso") if streams else ("", ""))

    def test_a_cancelled_turn_is_not_an_error_of_the_provider(self, api):
        if not getattr(api.adapter, "supports_streaming", False):
            pytest.skip(f"{api.provider} does not stream")
        with pytest.raises(TurnCancelled):
            api.ask(Reply(text="Hola"), stream_callbacks=Callbacks(cancel=True))


class TestFailures:
    def test_a_connection_that_did_not_open_is_tried_again(self, api, mode):
        assert api.ask(httpx.ConnectError("reset"), Reply(text="ok"), **mode).output_text == "ok"

    def test_a_timeout_is_not(self, api, mode):
        with pytest.raises(IAToolkitException) as excinfo:
            api.ask(httpx.ReadTimeout("slow"), **mode)
        assert excinfo.value.error_type == IAToolkitException.ErrorType.LLM_ERROR
        assert len(api.bodies) == 1
