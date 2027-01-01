# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

"""The adapters against what the providers really answer.

The battery writes the answers by hand, so it only knows what we believe a
provider sends. Here they are real. The same questions run in three ways, chosen
with `LLM_RESPONSES`:

- `replay` (default, what CI does): the recorded answers. No key, no network.
- `live`: the real API. Needs the keys, costs cents. Before a release, or when a
  provider announces a change.
- `record`: the same as `live`, and saves the answers for `replay`.

    LLM_RESPONSES=live uv run pytest src/tests/infra/llm_providers/test_real_responses.py -k anthropic

The `llm-live.yml` workflow runs both with the keys kept in GitHub. This
repository is public: the questions are made up, only the body of an answer is
saved, and nothing that names an account may reach a recording or a log.
"""

import base64
import json
import os
import re
import struct
import zlib
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from iatoolkit.common.model_registry import SERVABLE_PROVIDERS
from iatoolkit.infra.llm_proxy import LLMProxy
from iatoolkit.services.llm_client_service import llmClient

MODE = os.environ.get("LLM_RESPONSES", "replay")
RECORDINGS = Path(__file__).parent / "recordings"
OPENROUTER_URL = "https://openrouter.ai/api/v1"

#: provider -> (model, environment variable with the key, base url). Cheap models
#: that reason. The compatible adapter is asked through OpenRouter, which speaks
#: the format it expects.
PROVIDERS = {
    "openai": ("gpt-6-luna", "OPENAI_API_KEY", ""),
    "anthropic": ("claude-haiku-5-5", "ANTHROPIC_API_KEY", ""),
    "gemini": ("gemini-3.8-flash", "GEMINI_API_KEY", ""),
    "openrouter": ("google/gemini-3.8-flash", "OPENROUTER_API_KEY", OPENROUTER_URL),
    "openai_compatible": ("deepseek/deepseek-v4.1-flash", "OPENROUTER_API_KEY", OPENROUTER_URL),
}

#: How a caller limits the length of an answer. The other two take no limit.
OUTPUT_LIMIT = {
    "anthropic": {"text": {"max_tokens": 16}},
    "gemini": {"text": {"max_tokens": 16}},
    "openrouter": {"max_tokens": 16},
}

ACCOUNT_DATA = re.compile(
    r"\bsk-[\w*.-]{8,}|\bAIza[\w-]{10,}|\b(?:org|user|proj|acct)[-_][A-Za-z0-9]{8,}|[\w.+-]+@[\w-]+\.[\w.]+")

TOOL = {
    "type": "function",
    "name": "read_note",
    "description": "Reads one note of the notebook.",
    "parameters": {
        "type": "object",
        "properties": {"name": {"type": "string", "description": "The name of the note."}},
        "required": ["name"],
        "additionalProperties": False,
    },
    "strict": True,
}
#: Some arithmetic, because a model that has nothing to think about sends no
#: reasoning, and sending it back between rounds is what breaks most easily.
NOTES = {
    "197": "The code is in the note named with this number: the sum of the digits of 197, times 19.",
    "323": "The code is 7391.",
}


def scrub(text):
    for _, variable, _ in PROVIDERS.values():
        if os.environ.get(variable):
            text = text.replace(os.environ[variable], "[removed]")
    return ACCOUNT_DATA.sub("[removed]", text)


class Callbacks:
    def __init__(self):
        self.text, self.reasoning = "", ""

    def raise_if_cancelled(self):
        pass

    def on_text_delta(self, value):
        self.text += value

    def on_reasoning_delta(self, value):
        self.reasoning += value


class RealApi:
    """One provider with the client the app builds. Only the network is replaced."""

    def __init__(self, provider, scenario, monkeypatch):
        self.provider = provider
        self.model, variable, base_url = PROVIDERS[provider]
        self.path = RECORDINGS / provider / f"{scenario}.json"
        self.answers = []

        key = "replayed"
        if MODE != "replay":
            key = os.environ.get(variable, "")
            assert key, f"{variable} is not set"
        if MODE == "replay":
            assert self.path.exists(), f"No recording for {provider}/{scenario}: run with LLM_RESPONSES=record"
            self.answers = json.loads(self.path.read_text())
            monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, request: self._replay(request))
        elif MODE == "record":
            send = httpx.HTTPTransport.handle_request
            monkeypatch.setattr(
                httpx.HTTPTransport, "handle_request",
                lambda transport, request: self._record(send(transport, request), request))

        proxy = LLMProxy(MagicMock(), MagicMock(), MagicMock(), MagicMock(), telemetry_service=MagicMock())
        self.adapter = proxy._build_adapter(
            provider, proxy._create_client_for_provider(provider, key, base_url=base_url))

    def _replay(self, request):
        assert self.answers, "The adapter made more requests than were recorded"
        return self._response(self.answers.pop(0), request)

    def _record(self, response, request):
        # Read through the client's own Response, so that it is saved uncompressed.
        body = httpx.Response(response.status_code, headers=response.headers, stream=response.stream).read()
        self.answers.append({
            "status": response.status_code,
            "content_type": response.headers.get("content-type", ""),
            "body": scrub(body.decode()),
        })
        return self._response(self.answers[-1], request)

    @staticmethod
    def _response(answer, request):
        return httpx.Response(
            answer["status"], headers={"content-type": answer["content_type"]},
            stream=httpx.ByteStream(answer["body"].encode()), request=request)

    def ask(self, input, **kwargs):
        return self.adapter.create_response(model=self.model, input=input, **kwargs)

    def finish(self):
        if MODE == "replay":
            assert not self.answers, "The adapter made fewer requests than were recorded"
        elif MODE == "record":
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.answers, indent=1, ensure_ascii=False) + "\n")


def ask_plainly(api):
    response = api.ask([
        {"role": "system", "content": "You answer with one lowercase word and nothing else."},
        {"role": "user", "content": "Which fruit is yellow, long and peeled by hand?"},
    ])
    assert response.status == "completed"
    assert "banana" in response.output_text.lower()
    assert response.output == []
    assert response.usage.input_tokens > 0 and response.usage.output_tokens > 0


def use_a_tool_twice(api):
    """The loop the app runs: streamed, with reasoning, and the history sent again each round."""
    messages, read = [{"role": "user", "content": (
        "Find the code. Start with the note named with the sum of the first 12 prime numbers, in digits. "
        "Read it with the tool and do what it says, one note at a time. "
        "Answer with the code only.")}], []
    reasoned = False
    for _ in range(5):
        callbacks = Callbacks()
        response = api.ask(
            messages, tools=[TOOL], tool_choice="auto", reasoning={"effort": "high"}, stream_callbacks=callbacks)
        assert response.status in ("tool_calls", "completed")
        assert callbacks.text == response.output_text
        assert response.usage.input_tokens > 0 and response.usage.output_tokens > 0
        # Every provider says how much of the input came from its cache, and it is part of the input.
        assert response.usage.cached_input_tokens is not None
        assert 0 <= response.usage.cached_input_tokens <= response.usage.input_tokens
        if not response.output:
            break
        reasoned = reasoned or bool(response.reasoning_details or response.reasoning_content)
        messages = messages + llmClient._build_history_messages_from_response(response)
        for call in response.output:
            name = json.loads(call.arguments)["name"]
            read.append(name)
            messages.append({
                "type": "function_call_output", "call_id": call.call_id, "status": "completed",
                "output": NOTES.get(name, "No such note.")})

    assert read == ["197", "323"]
    if MODE != "live":
        assert reasoned, "The model did not reason before a tool: record it again"
    assert "7391" in response.output_text


def run_out_of_tokens(api):
    response = api.ask([{"role": "user", "content": "Write the numbers from 1 to 200 in words."}],
                       **OUTPUT_LIMIT[api.provider])
    assert response.status == "incomplete"


def read_a_pdf_and_an_image(api):
    response = api.ask(
        [{"role": "user", "content": "Which word is in the document, and what is the colour of the image? "
                                     "Answer with those two words, in English."}],
        attachments=[{"name": "note.pdf", "mime_type": "application/pdf", "base64": pdf_with("PINEAPPLE")}],
        images=[{"name": "square.png", "mime_type": "image/png", "base64": red_png()}])
    assert response.status == "completed"
    assert "pineapple" in response.output_text.lower()
    assert "red" in response.output_text.lower()


def red_png(side=64):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    pixels = zlib.compress((b"\0" + b"\xff\0\0" * side) * side)
    return base64.b64encode(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")).decode()


def pdf_with(word):
    content = f"BT /F1 36 Tf 40 120 Td ({word}) Tj ET".encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 400 240]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(content), content),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    pdf, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj%s\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    pdf += b"xref\n0 6\n0000000000 65535 f \n%strailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (table, len(pdf))
    return base64.b64encode(pdf).decode()


SCENARIOS = {
    "plain": (ask_plainly, sorted(PROVIDERS)),
    "tools": (use_a_tool_twice, sorted(PROVIDERS)),
    "cut": (run_out_of_tokens, sorted(OUTPUT_LIMIT)),
    "files": (read_a_pdf_and_an_image, ["anthropic", "gemini", "openai", "openrouter"]),
}


@pytest.mark.parametrize(
    "provider, scenario",
    [(provider, name) for name, (_, providers) in SCENARIOS.items() for provider in providers])
def test_real_response(provider, scenario, monkeypatch):
    failure = None
    try:
        api = RealApi(provider, scenario, monkeypatch)
        SCENARIOS[scenario][0](api)
        api.finish()
    except Exception as error:
        if MODE == "replay":
            raise
        # The log of the workflow is public: only the message, without account data.
        failure = scrub(f"{type(error).__name__}: {error}")
    if failure:
        pytest.fail(failure, pytrace=False)


def test_every_provider_is_here():
    assert set(PROVIDERS) == set(SERVABLE_PROVIDERS)


def test_recordings_name_no_account():
    for path in RECORDINGS.rglob("*.json"):
        assert not ACCOUNT_DATA.search(path.read_text()), path.name
