"""What a chat turn sends to the model, with the real history manager, client, proxy and adapters."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from iatoolkit.common.model_registry import ModelRegistry
from iatoolkit.infra.llm_proxy import LLMProxy
from iatoolkit.services.history_manager_service import HistoryManagerService
from iatoolkit.services.llm_client_service import llmClient
from iatoolkit.services.query_service import HistoryHandle, QueryService
from iatoolkit.services.telemetry_service import NoopTelemetryService

COMPANY = SimpleNamespace(short_name="acme", id=1, parameters={})
QUESTION = "how many orders today?"


class _Captured(Exception):
    pass


def _sent(provider, model, *, configured_effort=None, effort=None, as_system=False):
    """The parameters the adapter was about to send to the provider."""
    config = MagicMock()
    config.get_llm_model_config.return_value = {"provider": provider}
    config.get_llm_provider_config.return_value = {}
    config.get_configuration.return_value = {}
    config.get_llm_request_defaults.return_value = {
        "text": {}, "reasoning": {"effort": configured_effort} if configured_effort else {}}

    registry = ModelRegistry()
    proxy = LLMProxy(MagicMock(), config, registry, MagicMock(), gateway_resolver=MagicMock())
    adapter = proxy._build_adapter(provider, MagicMock())
    proxy._get_or_create_adapter = lambda **_: adapter
    captured = {}

    def capture(_execution, payload):
        captured.update(payload)
        raise _Captured()

    adapter._record_telemetry_input = capture

    client = llmClient(MagicMock(), proxy, registry, MagicMock(), MagicMock(),
                       telemetry_service=NoopTelemetryService())
    client._count_text_tokens = lambda content: len(content or "") // 4

    session = MagicMock()
    session.get_context_history.return_value = [
        {"role": "user", "content": "company context"},
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "earlier answer"},
    ]
    session.get_context_tokens.return_value = 0
    history = HistoryManagerService(session, MagicMock(), MagicMock(), MagicMock(), client, config)
    handle = HistoryHandle(company_short_name="acme", user_identifier="u", type="client_side", model=model)
    assert history.populate_request_params(handle, QUESTION) is False

    sent_history = handle.request_params["context_history"]
    if as_system:
        sent_history = QueryService._with_system_context(sent_history)

    with pytest.raises(Exception):
        client.invoke(company=COMPANY, user_identifier="u", question=QUESTION, context=QUESTION, tools=[], text={},
                      model=model, context_history=sent_history,
                      reasoning={"effort": effort} if effort else None)
    assert captured, "the request never reached the adapter"
    return captured


@pytest.mark.parametrize("provider, model", [
    ("openai", "gpt-5.2"),
    ("anthropic", "claude-sonnet-5"),
    ("gemini", "gemini-3-pro"),
    ("openrouter", "deepseek/deepseek-v4"),
])
def test_the_question_travels_once_after_the_history(provider, model):
    sent = json.dumps(_sent(provider, model), default=str)

    assert sent.count(QUESTION) == 1
    assert sent.index("company context") < sent.index("earlier answer") < sent.index(QUESTION)


@pytest.mark.parametrize("provider, model, system_of", [
    ("openai", "gpt-5.2", lambda sent: sent["input"][0]),
    ("openrouter", "deepseek/deepseek-v4", lambda sent: sent["messages"][0]),
    ("anthropic", "claude-sonnet-5", lambda sent: sent["system"]),
    ("gemini", "gemini-3-pro", lambda sent: sent["config"]),
])
def test_the_context_reaches_each_provider_as_its_system_message(provider, model, system_of):
    captured = _sent(provider, model, as_system=True)
    sent = json.dumps(captured, default=str)
    system = system_of(captured)

    assert sent.count("company context") == 1
    assert "company context" in str(system)
    if provider in ("openai", "openrouter"):
        assert system["role"] == "system"


@pytest.mark.parametrize("configured, requested, expected", [
    ("high", None, "high"),      # the company's level, not the platform's "low"
    (None, None, "low"),         # nothing configured: the platform's default
    ("high", "medium", "medium"),  # what the call asks for wins
])
def test_reasoning_level_of_a_gpt_model(configured, requested, expected):
    openai = _sent("openai", "gpt-5.2", configured_effort=configured, effort=requested)
    openrouter = _sent("openrouter", "openai/gpt-5.2", configured_effort=configured, effort=requested)

    assert openai["reasoning"]["effort"] == expected
    assert openrouter["extra_body"]["reasoning"]["effort"] == expected
