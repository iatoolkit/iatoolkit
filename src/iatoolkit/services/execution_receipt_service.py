# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

"""What an answer did to get there, read back from its turn (the execution receipt).

The receipt is built only from what the turn recorded in `iat_queries`
(`function_calls` and `stats`): it never asks the model to describe itself.
Each step is one tool call, in order, with the arguments that matter for that
tool, how it ended and the start of what it returned. The chat shows it under
an answer unless the company turns it off (`parameters.chat_execution_receipt: false`).
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from injector import inject

from iatoolkit.repositories.models import LLMQuery
from iatoolkit.repositories.llm_query_repo import LLMQueryRepo
from iatoolkit.repositories.profile_repo import ProfileRepo
from iatoolkit.services.configuration_service import ConfigurationService


#: Keys of a `function_calls` entry that are not the tool's name.
TOOL_CALL_META_KEYS = ("time", "result")

#: The longest value a step shows for one argument.
MAX_FIELD_CHARS = 500
#: The longest SQL a step shows.
MAX_CODE_CHARS = 20000

#: An argument whose name says it is a secret is never shown.
SECRET_ARGUMENT = re.compile(r"(pass(word)?|secret|token|api[_-]?key|authorization|credential)", re.I)
MASKED_VALUE = "•••"

#: Tables an SQL statement reads, for the receipt's sources (a best effort).
SQL_TABLE = re.compile(r"\b(?:from|join)\s+((?:[a-z_][\w$]*\.)?[a-z_][\w$]*)", re.I)

#: A JSON escape left in an excerpt (`Categoría`): the excerpt is cut, so
#: it cannot be parsed back, but the person should read "Categoría".
JSON_UNICODE_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _unescape_unicode(text: str) -> str:
    def replace(match):
        char = chr(int(match.group(1), 16))
        # Surrogates and control characters stay escaped.
        return match.group(0) if 0xD800 <= ord(char) <= 0xDFFF or ord(char) < 0x20 else char
    return JSON_UNICODE_ESCAPE.sub(replace, text)


class ExecutionReceiptService:
    @inject
    def __init__(self,
                 llmquery_repo: LLMQueryRepo,
                 profile_repo: ProfileRepo,
                 config_service: ConfigurationService):
        self.llmquery_repo = llmquery_repo
        self.profile_repo = profile_repo
        self.config_service = config_service

    def is_enabled(self, company_short_name: str) -> bool:
        return self.config_service.is_chat_execution_receipt_enabled(company_short_name)

    def get_for_user(self, company_short_name: str, user_identifier: str, query_id: int) -> dict | None:
        """The receipt of the person's own turn, or None (also for somebody else's)."""
        owner = str(user_identifier or "").strip()
        if not owner:
            return None
        company = self.profile_repo.get_company_by_short_name(company_short_name)
        if company is None:
            return None
        query = self.llmquery_repo.get_query_for_user(company.id, int(query_id), owner)
        if query is None:
            return None
        return self.build(query)

    def get_for_admin(self, company_short_name: str, query_id) -> dict | None:
        """
        The receipt of any turn of the company, for the admin's monitoring:
        each step also carries `raw`, the arguments as the model sent them
        (secrets masked), for debugging. None when the turn is not the
        company's, and for a system agent's own call (not a turn).
        """
        company = self.profile_repo.get_company_by_short_name(company_short_name)
        if company is None:
            return None
        try:
            number = int(query_id)
        except (TypeError, ValueError):
            return None
        query = self.llmquery_repo.get_query(company.id, number)
        if query is None or str(query.prompt_name or "").startswith(LLMQueryRepo.SYSTEM_AGENT_PROMPT_PREFIX):
            return None
        return self.build(query, raw=True)

    # ------------------------------------------------------------------ building
    @classmethod
    def build(cls, query: LLMQuery, raw: bool = False) -> dict:
        stats = query.stats if isinstance(query.stats, dict) else {}
        calls = query.function_calls if isinstance(query.function_calls, list) else []
        steps = []
        for call in calls:
            step = cls._step(call)
            if step is not None:
                step["index"] = len(steps) + 1
                if raw:
                    step["raw"] = {"arguments": _masked(cls._arguments(call, step["tool"]))}
                steps.append(step)
        return {
            "query_id": query.id,
            "summary": cls._summary(query, stats, steps),
            "steps": steps,
            "sources": cls._sources(steps),
        }

    @staticmethod
    def _summary(query: LLMQuery, stats: dict, steps: list[dict]) -> dict:
        response_time = stats.get("response_time")
        if not isinstance(response_time, (int, float)):
            response_time = query.answer_time or 0
        summary = {
            "model": stats.get("model") or None,
            "response_time_s": response_time,
            "input_tokens": stats.get("input_tokens"),
            "output_tokens": stats.get("output_tokens"),
            "total_tokens": stats.get("total_tokens"),
            "cost_usd": stats.get("cost_usd"),
            "tool_call_count": len(steps),
            "tool_error_count": sum(1 for step in steps if step["status"] == "error"),
            "stop_reason": stats.get("tool_loop_stop_reason") or None,
            "created_at": query.created_at.isoformat() if query.created_at else None,
        }
        return {key: value for key, value in summary.items() if value is not None}

    @staticmethod
    def _arguments(call: dict, name: str):
        args = call.get(name)
        if isinstance(args, str):
            try:
                return json.loads(args)
            except (TypeError, ValueError):
                return args
        return args

    @classmethod
    def _step(cls, call) -> dict | None:
        if not isinstance(call, dict):
            return None
        name = next((key for key in call.keys() if key not in TOOL_CALL_META_KEYS), None)
        if not name:
            return None
        args = call.get(name)
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (TypeError, ValueError):
                args = {"input": args}
        if not isinstance(args, dict):
            args = {}
        result = call.get("result") if isinstance(call.get("result"), dict) else {}
        try:
            ms = int(round(float(call.get("time") or 0) * 1000))
        except (TypeError, ValueError):
            ms = 0

        summarize = TOOL_SUMMARIES.get(name, _generic)
        detail = summarize(args)
        step = {
            "tool": name,
            "status": "error" if result.get("status") == "error" else "ok",
            "ms": ms,
            "fields": detail.get("fields", []),
        }
        if detail.get("code"):
            step["code"] = detail["code"]
        if detail.get("sources"):
            step["sources"] = detail["sources"]
        excerpt = result.get("excerpt")
        if isinstance(excerpt, str) and excerpt:
            step["excerpt"] = _unescape_unicode(excerpt)
        if isinstance(result.get("tokens"), int):
            step["tokens"] = result["tokens"]
        return step

    @staticmethod
    def _sources(steps: list[dict]) -> list[dict]:
        seen, sources = set(), []
        for step in steps:
            if step["status"] == "error":
                # A document that was not found was not used.
                continue
            for source in step.get("sources") or []:
                key = (source.get("kind"), str(source.get("label") or "").lower())
                if key in seen or not source.get("label"):
                    continue
                seen.add(key)
                sources.append(source)
        return sources


# ---------------------------------------------------------------------- per tool
def _masked(value):
    """The arguments with every secret-looking key masked, at any depth."""
    if isinstance(value, dict):
        return {key: MASKED_VALUE if SECRET_ARGUMENT.search(str(key)) else _masked(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_masked(item) for item in value]
    return value


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)) and all(not isinstance(v, (dict, list)) for v in value):
        text = ", ".join(str(v) for v in value)
    elif isinstance(value, (dict, list, tuple)):
        text = json.dumps(value, ensure_ascii=False, default=str)
    else:
        text = str(value)
    text = text.strip()
    if len(text) > MAX_FIELD_CHARS:
        text = text[:MAX_FIELD_CHARS - 1].rstrip() + "…"
    return text


def _fields(args: dict, keys: list[str] | None = None) -> list[dict]:
    """The arguments as name/value pairs: the given keys in order, or every one."""
    fields = []
    for key in (keys if keys is not None else list(args.keys())):
        if key not in args:
            continue
        value = args.get(key)
        if value is None or value == "" or value == [] or value == {}:
            continue
        shown = MASKED_VALUE if SECRET_ARGUMENT.search(str(key)) else _text(value)
        if shown:
            fields.append({"name": str(key), "value": shown})
    return fields


def _sql(query) -> dict | None:
    if not isinstance(query, str) or not query.strip():
        return None
    text = query.strip()
    if len(text) > MAX_CODE_CHARS:
        text = text[:MAX_CODE_CHARS - 1].rstrip() + "…"
    return {"language": "sql", "text": text}


def _tables_in(query) -> list[dict]:
    if not isinstance(query, str):
        return []
    return [{"kind": "table", "label": match} for match in SQL_TABLE.findall(query)]


def _generic(args: dict) -> dict:
    return {"fields": _fields(args)}


def _keys(*keys: str, source: tuple[str, str] | None = None) -> Callable[[dict], dict]:
    """A summary that shows only these arguments; `source` = (kind, argument)."""
    def summarize(args: dict) -> dict:
        detail = {"fields": _fields(args, list(keys))}
        if source:
            kind, key = source
            value = _text(args.get(key))
            if value:
                detail["sources"] = [{"kind": kind, "label": value}]
        return detail
    return summarize


def _sql_query(args: dict) -> dict:
    return {"fields": _fields(args, ["database_key"]), "code": _sql(args.get("query")),
            "sources": _tables_in(args.get("query"))}


def _sql_schema(args: dict) -> dict:
    tables = args.get("table_names")
    tables = tables if isinstance(tables, list) else ([tables] if tables else [])
    return {"fields": _fields(args, ["database_key", "table_names"]),
            "sources": [{"kind": "table", "label": str(table)} for table in tables if table]}


def _chart(args: dict) -> dict:
    detail = {"fields": _fields(args, ["type", "title", "database_key"])}
    code = _sql(args.get("query"))
    if code:
        detail["code"] = code
        detail["sources"] = _tables_in(args.get("query"))
    return detail


TOOL_SUMMARIES: dict[str, Callable[[dict], dict]] = {
    "iat_sql_query": _sql_query,
    "iat_sql_schema": _sql_schema,
    "iat_chart": _chart,
    "iat_document_search": _keys("query", "collection", "keywords"),
    "iat_document_list": _keys("collection", "document_type", "text"),
    "iat_document_read": _keys("document_id", source=("document", "document_id")),
    "iat_wiki_search": _keys("query", "wiki_key"),
    "iat_wiki_get_page": _keys("wiki_key", "path", source=("wiki_page", "path")),
    "iat_memory_search": _keys("query"),
    "iat_memory_get_page": _keys("page_id", source=("memory_page", "page_id")),
    "iat_memory_save": _keys("title"),
    "iat_memory_register_question": _keys("question"),
    "iat_memory_pending_questions": _keys(),
    "iat_memory_answer_question": _keys("question_id"),
    "iat_image_search": _keys("query", "collection"),
    "iat_visual_search": _keys("collection"),
    "iat_web_search": _keys("query", source=("web", "query")),
    "iat_generate_pdf": _keys("filename"),
    "iat_generate_excel": _keys("filename", "sheet_name"),
    # The recipient and the subject; never the body.
    "iat_send_email": _keys("recipient", "subject"),
}
