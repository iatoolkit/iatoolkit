"""The execution receipt: what an answer did, read back from its turn."""

from datetime import datetime
from unittest.mock import MagicMock

import pytest

from iatoolkit.repositories.database_manager import DatabaseManager
from iatoolkit.repositories.llm_query_repo import LLMQueryRepo
from iatoolkit.repositories.models import Company, LLMQuery
from iatoolkit.repositories.profile_repo import ProfileRepo
from iatoolkit.services.configuration_service import ConfigurationService
from iatoolkit.services.execution_receipt_service import ExecutionReceiptService, MASKED_VALUE

SQL = ("SELECT c.categoryname, COUNT(p.productid)\nFROM categories c\n"
       "LEFT JOIN product p ON p.categoryid = c.categoryid\nGROUP BY c.categoryname")


def _query(function_calls, stats=None, **kwargs) -> LLMQuery:
    return LLMQuery(id=kwargs.get("id", 7), company_id=1, user_identifier=kwargs.get("user", "ana@acme.cl"),
                    query="¿productos por categoría?", output="Hay 8 categorías.",
                    function_calls=function_calls, stats=stats or {}, answer_time=3,
                    created_at=datetime(2026, 12, 3, 10, 0, 0))


def _call(name, args, status="ok", time="0.2", excerpt="...", tokens=12):
    return {name: args, "time": time, "result": {"status": status, "excerpt": excerpt, "tokens": tokens}}


class TestBuild:
    def test_steps_in_order_with_summary_and_sources(self):
        query = _query(
            [_call("iat_sql_schema", {"database_key": "sample_db", "table_names": ["categories", "product"]}),
             _call("iat_sql_query", {"database_key": "sample_db", "query": SQL}, time="0.04")],
            stats={"model": "gpt-5.2", "response_time": 55, "input_tokens": 100, "output_tokens": 20,
                   "total_tokens": 120, "tool_loop_stop_reason": None})

        receipt = ExecutionReceiptService.build(query)

        assert receipt["query_id"] == 7
        assert receipt["summary"] == {
            "model": "gpt-5.2", "response_time_s": 55, "input_tokens": 100, "output_tokens": 20,
            "total_tokens": 120, "tool_call_count": 2, "tool_error_count": 0,
            "created_at": "2026-12-03T10:00:00"}
        schema, sql = receipt["steps"]
        assert (schema["index"], schema["tool"], schema["status"], schema["ms"]) == (1, "iat_sql_schema", "ok", 200)
        assert schema["fields"] == [{"name": "database_key", "value": "sample_db"},
                                    {"name": "table_names", "value": "categories, product"}]
        assert sql["index"] == 2 and sql["ms"] == 40
        assert sql["fields"] == [{"name": "database_key", "value": "sample_db"}]
        assert sql["code"] == {"language": "sql", "text": SQL}
        assert sql["excerpt"] == "..." and sql["tokens"] == 12
        # Tables from the schema and the SQL, each once.
        assert receipt["sources"] == [{"kind": "table", "label": "categories"},
                                      {"kind": "table", "label": "product"}]

    def test_failed_step_counts_as_error(self):
        receipt = ExecutionReceiptService.build(_query(
            [_call("iat_sql_query", {"database_key": "db", "query": "SELECT 1 FROM nope"}, status="error")],
            stats={"tool_loop_stop_reason": "repeated_tool_failures"}))

        assert receipt["steps"][0]["status"] == "error"
        # What failed was not used: it is not a source.
        assert receipt["sources"] == []
        assert receipt["summary"]["tool_error_count"] == 1
        assert receipt["summary"]["stop_reason"] == "repeated_tool_failures"
        # No response_time in stats: the turn's own answer_time.
        assert receipt["summary"]["response_time_s"] == 3

    def test_email_never_shows_its_body(self):
        step = ExecutionReceiptService.build(_query([_call(
            "iat_send_email", {"recipient": "beto@acme.cl", "subject": "Ventas", "body": "secreto"})]))["steps"][0]

        assert step["fields"] == [{"name": "recipient", "value": "beto@acme.cl"},
                                  {"name": "subject", "value": "Ventas"}]

    def test_unknown_tool_shows_every_argument_and_masks_secrets(self):
        step = ExecutionReceiptService.build(_query([_call(
            "crm_find_customer", {"rut": "11.111.111-1", "api_key": "sk-123", "filters": {"active": True},
                                  "empty": "", "tags": ["a", "b"]})]))["steps"][0]

        assert step["fields"] == [
            {"name": "rut", "value": "11.111.111-1"},
            {"name": "api_key", "value": MASKED_VALUE},
            {"name": "filters", "value": '{"active": true}'},
            {"name": "tags", "value": "a, b"},
        ]
        assert "code" not in step and "sources" not in step

    def test_excerpt_shows_accents_not_json_escapes(self):
        step = ExecutionReceiptService.build(_query([_call(
            "iat_sql_query", {"query": "SELECT 1"},
            excerpt='[{"Categor\\u00eda": "Bebidas", "x": "\\ud83d\\u0001"}]')]))["steps"][0]

        assert step["excerpt"] == '[{"Categoría": "Bebidas", "x": "\\ud83d\\u0001"}]'

    def test_long_values_are_cut(self):
        step = ExecutionReceiptService.build(_query([_call("other_tool", {"text": "x" * 2000})]))["steps"][0]

        assert len(step["fields"][0]["value"]) == 500 and step["fields"][0]["value"].endswith("…")

    def test_sources_of_documents_memory_and_web(self):
        receipt = ExecutionReceiptService.build(_query([
            _call("iat_document_read", {"document_id": 42}),
            _call("iat_memory_get_page", {"page_id": 9}),
            _call("iat_memory_get_page", {"page_id": 9}),
            _call("iat_web_search", {"query": "UF hoy"}),
        ]))

        assert receipt["sources"] == [{"kind": "document", "label": "42"},
                                      {"kind": "memory_page", "label": "9"},
                                      {"kind": "web", "label": "UF hoy"}]

    def test_turn_without_tools_and_malformed_calls(self):
        assert ExecutionReceiptService.build(_query(None))["steps"] == []
        receipt = ExecutionReceiptService.build(_query(
            ["not a call", {"time": "1.0"}, {"my_tool": '{"a": 1}', "time": "x"}, {"other": "plain text"}]))

        assert [(s["tool"], s["ms"], s["fields"]) for s in receipt["steps"]] == [
            ("my_tool", 0, [{"name": "a", "value": "1"}]),
            ("other", 0, [{"name": "input", "value": "plain text"}]),
        ]
        assert [s["index"] for s in receipt["steps"]] == [1, 2]


class TestGetForUser:
    @pytest.fixture
    def service(self, tmp_path):
        db = DatabaseManager(f"sqlite:///{tmp_path / 'receipt.db'}")
        db.create_all()
        session = db.get_session()
        acme, other = Company(name="Acme", short_name="acme"), Company(name="Other", short_name="other")
        session.add_all([acme, other])
        session.commit()
        for company, user in ((acme, "ana@acme.cl"), (acme, "beto@acme.cl"), (other, "ana@acme.cl")):
            session.add(LLMQuery(company_id=company.id, user_identifier=user, query="q", output="a",
                                 function_calls=[_call("iat_web_search", {"query": "x"})], stats={}))
        session.add(LLMQuery(company_id=acme.id, user_identifier="ana@acme.cl", query="q", output="a",
                             prompt_name="system_agent:execution_explainer",
                             function_calls=[_call("iat_web_search", {"query": "x"})], stats={}))
        session.add(LLMQuery(company_id=acme.id, user_identifier="beto@acme.cl", query="q", output="a",
                             function_calls=[_call("crm_find", {"rut": "1-9", "auth": {"api_key": "sk-1", "user": "u"},
                                                                "body": "texto"})], stats={}))
        session.commit()
        config = MagicMock(spec=ConfigurationService)
        return ExecutionReceiptService(LLMQueryRepo(db), ProfileRepo(db), config)

    def test_only_the_owners_turn_in_its_company(self, service):
        assert service.get_for_user("acme", "ana@acme.cl", 1)["steps"][0]["tool"] == "iat_web_search"
        assert service.get_for_user("acme", "ana@acme.cl", 2) is None      # beto's turn
        assert service.get_for_user("acme", "ana@acme.cl", 3) is None      # another company's turn
        assert service.get_for_user("other", "ana@acme.cl", 1) is None
        assert service.get_for_user("acme", "", 1) is None
        assert service.get_for_user("nope", "ana@acme.cl", 1) is None
        assert service.get_for_user("acme", "ana@acme.cl", 999) is None

    def test_admin_reads_any_turn_of_the_company_with_raw_arguments(self, service):
        receipt = service.get_for_admin("acme", 2)                         # beto's turn
        assert receipt["steps"][0]["raw"] == {"arguments": {"query": "x"}}
        # Secrets masked at any depth; everything else as the model sent it.
        raw = service.get_for_admin("acme", 5)["steps"][0]["raw"]["arguments"]
        assert raw == {"rut": "1-9", "auth": {"api_key": MASKED_VALUE, "user": "u"}, "body": "texto"}
        assert service.get_for_admin("acme", 3) is None                    # another company's turn
        assert service.get_for_admin("acme", 4) is None                    # a system agent's call
        assert service.get_for_admin("acme", "x") is None
        assert service.get_for_admin("nope", 1) is None
        # The person's receipt carries no raw arguments.
        assert "raw" not in service.get_for_user("acme", "ana@acme.cl", 1)["steps"][0]

    def test_is_enabled_reads_the_company_setting(self, service):
        service.config_service.is_chat_execution_receipt_enabled.return_value = True
        assert service.is_enabled("acme") is True


class TestCompanySetting:
    @pytest.mark.parametrize("parameters, expected", [
        ({}, True),                                  # on by default
        (None, True),
        ({"chat_execution_receipt": True}, True),
        ({"chat_execution_receipt": "yes"}, True),
        ({"chat_execution_receipt": False}, False),  # only false turns it off
    ])
    def test_on_unless_false(self, parameters, expected):
        config = ConfigurationService.__new__(ConfigurationService)
        config.get_configuration = MagicMock(return_value=parameters)
        assert config.is_chat_execution_receipt_enabled("acme") is expected

    def test_on_when_the_configuration_fails(self):
        # The standard of IAToolkit's switches (as chat_streaming).
        config = ConfigurationService.__new__(ConfigurationService)
        config.get_configuration = MagicMock(side_effect=RuntimeError("boom"))
        assert config.is_chat_execution_receipt_enabled("acme") is True
