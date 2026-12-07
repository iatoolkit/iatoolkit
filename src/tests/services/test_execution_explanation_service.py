"""The receipt told in words (BL-035, Fase 3): sentences that cite the steps."""

import json
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from iatoolkit.repositories.database_manager import DatabaseManager
from iatoolkit.repositories.llm_query_repo import LLMQueryRepo
from iatoolkit.repositories.models import Company, LLMQuery
from iatoolkit.repositories.profile_repo import ProfileRepo
from iatoolkit.services.configuration_service import ConfigurationService
from iatoolkit.services.execution_explanation_service import ExecutionExplanationService
from iatoolkit.services.execution_receipt_service import ExecutionReceiptService
from iatoolkit.services.system_agent_catalog import SystemAgentCatalog
from iatoolkit.services.system_agent_runner import SystemAgentRunner, SystemAgentUnavailable


def _call(name, args, status="ok"):
    return {name: args, "time": "0.2", "result": {"status": status, "excerpt": "[]", "tokens": 3}}


CALLS = [_call("iat_sql_schema", {"database_key": "db", "table_names": ["product"]}),
         _call("iat_sql_query", {"database_key": "db", "query": "SELECT 1 FROM product"}, status="error"),
         _call("iat_sql_query", {"database_key": "db", "query": "SELECT 2 FROM product"})]

TEXTS = {"receipt_summary.failed_step": "El paso {step} terminó con error.",
         "receipt_summary.stopped.repeated_tool_failures": "Las herramientas fallaron.",
         "receipt_summary.stopped.other": "Se detuvo."}


def _i18n():
    i18n = MagicMock()
    i18n.t.side_effect = lambda key, lang=None, **kw: TEXTS.get(key, key).format(**kw)
    return i18n


def _receipt(calls=CALLS, stats=None):
    return ExecutionReceiptService.build(LLMQuery(id=1, company_id=1, user_identifier="ana", query="q", output="a",
                                                  function_calls=calls, stats=stats or {}, answer_time=1))


class TestValidate:
    def setup_method(self):
        self.service = ExecutionExplanationService(MagicMock(), MagicMock(), MagicMock(), _i18n())

    def test_keeps_only_sentences_that_cite_real_steps(self):
        sentences, written = self.service.validate([
            {"text": "Revisó la tabla de productos.", "steps": [1]},
            {"text": "Sin cita.", "steps": []},
            {"text": "Cita un paso que no existe.", "steps": [9]},
            {"text": "  Consultó   la base. ", "steps": ["3", 3, "x", 2]},
            "not a sentence",
            {"text": "", "steps": [1]},
        ], _receipt(), "es")

        assert written == 2
        assert sentences == [
            {"text": "Revisó la tabla de productos.", "steps": [1], "kind": "model"},
            {"text": "Consultó la base.", "steps": [2, 3], "kind": "model"},
        ]

    def test_step_numbers_written_in_the_text_are_removed(self):
        sentences, _ = self.service.validate([
            {"text": "Consultó la base (paso 1).", "steps": [1]},
            {"text": "The query failed (steps 2 and 3) and was retried (step 3).", "steps": [2, 3]},
        ], _receipt(), "es")
        assert [s["text"] for s in sentences] == ["Consultó la base.", "The query failed and was retried."]

    def test_adds_the_failure_the_sentences_left_out(self):
        sentences, written = self.service.validate(
            [{"text": "Consultó la base de datos.", "steps": [3]}], _receipt(), "es")

        assert written == 1
        assert sentences[-1] == {"text": "El paso 2 terminó con error.", "steps": [2], "kind": "error"}

    def test_a_cited_failure_is_not_repeated(self):
        sentences, _ = self.service.validate(
            [{"text": "La primera consulta falló y la repitió.", "steps": [2, 3]}], _receipt(), "es")
        assert [s["kind"] for s in sentences] == ["model"]

    def test_says_when_it_stopped_early(self):
        receipt = _receipt(stats={"tool_loop_stop_reason": "repeated_tool_failures"})
        sentences, _ = self.service.validate([{"text": "x", "steps": [2]}], receipt, "es")
        assert sentences[-1] == {"text": "Las herramientas fallaron.", "steps": [3], "kind": "stopped"}

        receipt = _receipt(stats={"tool_loop_stop_reason": "something_new"})
        sentences, _ = self.service.validate([{"text": "x", "steps": [2]}], receipt, "es")
        assert sentences[-1]["text"] == "Se detuvo."

    def test_at_most_five_and_long_ones_cut(self):
        raw = [{"text": "y" * 900, "steps": [1]}] + [{"text": f"s{i}", "steps": [1]} for i in range(9)]
        sentences, written = self.service.validate(raw, _receipt(calls=CALLS[:1]), "es")
        assert written == 5 and len(sentences) == 5
        assert len(sentences[0]["text"]) == 600 and sentences[0]["text"].endswith("…")

    def test_reads_the_sentences_however_the_model_returned_them(self):
        reader = ExecutionExplanationService._sentences_in
        assert reader({"structured_output": {"sentences": [1]}}) == [1]
        assert reader({"structured_output": None, "parsed_output": {"sentences": [2]}}) == [2]
        assert reader({"output_text": '{"sentences": [3]}'}) == [3]
        assert reader({"output_text": "texto libre"}) == []
        assert reader(None) == []

    def test_reads_the_sentences_returned_as_a_bare_list(self):
        # DeepSeek V4 Flash, in Maxxa: the list without its `sentences` key.
        reader = ExecutionExplanationService._sentences_in
        sentence = {"text": "Buscó al cliente por su RUT.", "steps": [1]}
        response = {"structured_output": None, "parsed_output": None,
                    "output_text": json.dumps([sentence], indent=2)}
        assert reader(response) == [sentence]
        assert reader({"output_text": "[no es json"}) == []
        assert reader({"output_text": '"una frase"'}) == []

    def test_the_model_reads_steps_not_ids(self):
        shown = ExecutionExplanationService._for_model(_receipt())
        assert set(shown) == {"summary", "steps", "sources"}
        assert shown["steps"][1] == {"index": 2, "tool": "iat_sql_query", "status": "error",
                                     "arguments": {"database_key": "db"}, "code": "SELECT 1 FROM product",
                                     "excerpt": "[]"}
        assert "created_at" not in shown["summary"]

    def test_language(self):
        assert ExecutionExplanationService.language_of("en-US") == "en"
        assert ExecutionExplanationService.language_of("pt") == "es"
        assert ExecutionExplanationService.language_of(None) == "es"


class TestExplain:
    @pytest.fixture
    def service(self, tmp_path):
        db = DatabaseManager(f"sqlite:///{tmp_path / 'explain.db'}")
        db.create_all()
        session = db.get_session()
        acme = Company(name="Acme", short_name="acme")
        session.add(acme)
        session.commit()
        session.add_all([
            LLMQuery(company_id=acme.id, user_identifier="ana", query="¿productos?", output="8",
                     function_calls=CALLS, stats={}, created_at=datetime(2026, 12, 3)),
            LLMQuery(company_id=acme.id, user_identifier="beto", query="q", output="a",
                     function_calls=CALLS, stats={}),
            LLMQuery(company_id=acme.id, user_identifier="ana", query="hola", output="hola",
                     function_calls=[], stats={}),
            LLMQuery(company_id=acme.id, user_identifier="ana", query="x", output="y",
                     prompt_name="system_agent:execution_explainer", function_calls=CALLS, stats={}),
        ])
        session.commit()
        service = ExecutionExplanationService(LLMQueryRepo(db), ProfileRepo(db),
                                              MagicMock(spec=ConfigurationService), _i18n())
        service.system_agent_runner = MagicMock(spec=SystemAgentRunner)
        service.system_agent_runner.run.return_value = {
            "model": "gpt-5.2",
            "structured_output": {"sentences": [{"text": "Revisó productos y consultó la base.", "steps": [1, 3]}]}}
        return service

    def test_writes_it_once_and_keeps_it(self, service):
        first = service.explain("acme", "ana", 1, "es")

        assert first["cached"] is False and first["complete"] is True and first["model"] == "gpt-5.2"
        assert [s["kind"] for s in first["sentences"]] == ["model", "error"]
        company, key, inputs = service.system_agent_runner.run.call_args.args
        assert key == "execution_explainer" and company.short_name == "acme"
        assert inputs["question"] == "¿productos?" and inputs["language"] == "Spanish (español)"
        assert '"SELECT 1 FROM product"' in inputs["receipt"]
        assert service.system_agent_runner.run.call_args.kwargs == {"user_identifier": "ana"}

        again = service.explain("acme", "ana", 1, "es")
        assert again["cached"] is True and again["sentences"] == first["sentences"]
        assert service.system_agent_runner.run.call_count == 1

        # Another language is another explanation.
        service.explain("acme", "ana", 1, "en")
        assert service.system_agent_runner.run.call_count == 2

    def test_only_the_owners_turn(self, service):
        assert service.explain("acme", "ana", 2, "es") is None
        assert service.explain("acme", "", 1, "es") is None
        assert service.explain("nope", "ana", 1, "es") is None
        assert service.explain("acme", "ana", 99, "es") is None
        service.system_agent_runner.run.assert_not_called()

    def test_a_turn_without_steps_needs_no_model(self, service):
        result = service.explain("acme", "ana", 3, "es")
        assert result["sentences"] == [] and result["complete"] is True
        service.system_agent_runner.run.assert_not_called()

    def test_nothing_is_kept_when_no_sentence_cites_a_step(self, service):
        service.system_agent_runner.run.return_value = {"structured_output": {"sentences": [{"text": "x", "steps": []}]}}

        result = service.explain("acme", "ana", 1, "es")

        assert result["complete"] is False
        # The failure is still told, from the receipt alone.
        assert [s["kind"] for s in result["sentences"]] == ["error"]
        service.explain("acme", "ana", 1, "es")
        assert service.system_agent_runner.run.call_count == 2

    def test_no_model_raises(self, service):
        service.system_agent_runner.run.side_effect = SystemAgentUnavailable("no model")
        with pytest.raises(SystemAgentUnavailable):
            service.explain("acme", "ana", 1, "es")

    def test_admin_reads_without_calling_a_model(self, service):
        missing = service.stored_for_admin("acme", 2, "es")
        assert missing["exists"] is False and missing["sentences"] == []
        assert missing["steps"] == [{"index": 1, "tool": "iat_sql_schema", "status": "ok"},
                                    {"index": 2, "tool": "iat_sql_query", "status": "error"},
                                    {"index": 3, "tool": "iat_sql_query", "status": "ok"}]
        assert service.stored_for_admin("acme", 3, "es")["steps"] == []
        service.system_agent_runner.run.assert_not_called()

        # What the person asked for in English is shown when there is none in Spanish.
        service.explain("acme", "ana", 1, "en")
        shown = service.stored_for_admin("acme", 1, "es")
        assert shown["language"] == "en" and shown["cached"] is True and "exists" not in shown
        assert service.system_agent_runner.run.call_count == 1

    def test_admin_writes_any_turn_of_the_company(self, service):
        result = service.explain_for_admin("acme", 2, "es", "admin@acme.cl")

        assert result["cached"] is False and result["sentences"][0]["kind"] == "model"
        assert len(result["steps"]) == 3
        assert service.system_agent_runner.run.call_args.kwargs == {"user_identifier": "admin@acme.cl"}
        # The same row the person reads in their chat.
        assert service.explain("acme", "beto", 2, "es")["cached"] is True
        assert service.system_agent_runner.run.call_count == 1

    def test_admin_never_reaches_another_company_or_a_system_agent_call(self, service):
        for query_id in (4, 99, "x"):
            assert service.stored_for_admin("acme", query_id, "es") is None
            assert service.explain_for_admin("acme", query_id, "es", "admin") is None
        assert service.explain_for_admin("nope", 1, "es", "admin") is None
        service.system_agent_runner.run.assert_not_called()

    def test_enabled_follows_the_company_setting(self, service):
        service.config_service.is_chat_execution_receipt_summary_enabled.return_value = True
        assert service.is_enabled("acme") is True


class TestAgentAndSetting:
    def test_the_agent_is_in_the_catalog(self):
        agent = SystemAgentCatalog.get("execution_explainer")
        assert agent.module == "chat"
        assert agent.inputs == ("question", "receipt", "language")
        prompt = SystemAgentRunner.render_prompt(agent, {"question": "q", "receipt": "{}", "language": "English"})
        assert "Write in this language: English." in prompt

    @pytest.mark.parametrize("receipt, summary, expected", [
        (None, None, True),         # on by default
        (True, True, True), (None, "yes", True),
        (None, False, False),       # only false turns it off
        (False, True, False),       # never without the receipt
    ])
    def test_summary_needs_the_receipt_on(self, receipt, summary, expected):
        config = ConfigurationService.__new__(ConfigurationService)
        parameters = {}
        if summary is not None:
            parameters["chat_execution_receipt_summary"] = summary
        if receipt is not None:
            parameters["chat_execution_receipt"] = receipt
        config.get_configuration = MagicMock(return_value=parameters)
        assert config.is_chat_execution_receipt_summary_enabled("acme") is expected
