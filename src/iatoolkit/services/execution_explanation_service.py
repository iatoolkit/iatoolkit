# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

"""How an answer was obtained, told in a few sentences (BL-035, Fase 3).

The `execution_explainer` system agent reads the turn's receipt (never the
answer) and writes 3 to 5 sentences, each citing the steps behind it. The code,
not the prompt, keeps it honest:

- a sentence that cites no step, or a step the receipt does not have, is dropped;
- a step that ended with an error the sentences do not cite gets a fixed
  sentence that says so, and a turn stopped early gets one too: the explanation
  never hides a failure;
- when no sentence of the model survives, nothing is stored and the person
  keeps the receipt.

It is written on demand and kept per turn and language (`iat_query_explanations`).
"""

from __future__ import annotations

import json
import logging
import re

from injector import inject

from iatoolkit.repositories.llm_query_repo import LLMQueryRepo
from iatoolkit.repositories.models import QueryExplanation
from iatoolkit.repositories.profile_repo import ProfileRepo
from iatoolkit.services.configuration_service import ConfigurationService
from iatoolkit.services.execution_receipt_service import ExecutionReceiptService
from iatoolkit.services.i18n_service import I18nService


#: A step number the model also wrote in the text ("(step 2)", "(pasos 1 y 3)"):
#: the citations are drawn as links next to the sentence.
INLINE_STEP_CITATION = re.compile(r"\s*\((?:steps?|pasos?)\s+\d+(?:\s*(?:,|y|and|&)\s*\d+)*\)", re.I)


class ExecutionExplanationService:
    AGENT_KEY = "execution_explainer"
    MAX_SENTENCES = 5
    MAX_SENTENCE_CHARS = 600
    MAX_QUESTION_CHARS = 2000
    #: The language the agent is asked to write in, by the chat's language code.
    LANGUAGE_NAMES = {"es": "Spanish (español)", "en": "English"}
    DEFAULT_LANGUAGE = "es"

    KIND_MODEL = "model"
    KIND_ERROR = "error"
    KIND_STOPPED = "stopped"
    #: Why a tool loop can stop early (llm_client_service), each with its sentence.
    STOP_REASONS = ("repeated_tool_failures", "tool_budget_exhausted")

    @inject
    def __init__(self,
                 llmquery_repo: LLMQueryRepo,
                 profile_repo: ProfileRepo,
                 config_service: ConfigurationService,
                 i18n_service: I18nService):
        self.llmquery_repo = llmquery_repo
        self.profile_repo = profile_repo
        self.config_service = config_service
        self.i18n_service = i18n_service

    @property
    def system_agent_runner(self):
        runner = getattr(self, "_system_agent_runner", None)
        if runner is None:
            from iatoolkit import current_iatoolkit
            from iatoolkit.services.system_agent_runner import SystemAgentRunner
            runner = current_iatoolkit().get_injector().get(SystemAgentRunner)
            self._system_agent_runner = runner
        return runner

    @system_agent_runner.setter
    def system_agent_runner(self, runner):
        self._system_agent_runner = runner

    def is_enabled(self, company_short_name: str) -> bool:
        """The company turned it on. When the platform turned the agent off,
        `explain` raises SystemAgentDisabled, before any stored explanation is
        lost to the person (those are still read)."""
        return self.config_service.is_chat_execution_receipt_summary_enabled(company_short_name)

    @classmethod
    def language_of(cls, language: str | None) -> str:
        code = str(language or "").strip().lower()[:2]
        return code if code in cls.LANGUAGE_NAMES else cls.DEFAULT_LANGUAGE

    def explain(self, company_short_name: str, user_identifier: str, query_id: int,
                language: str | None = None) -> dict | None:
        """
        The explanation of one of the person's own turns, or None when the turn
        is not theirs (or does not exist). Raises SystemAgentUnavailable (and
        SystemAgentDisabled) when there is no model to write it.
        """
        owner = str(user_identifier or "").strip()
        if not owner:
            return None
        company = self.profile_repo.get_company_by_short_name(company_short_name)
        if company is None:
            return None
        query = self.llmquery_repo.get_query_for_user(company.id, int(query_id), owner)
        if query is None:
            return None
        lang = self.language_of(language)

        stored = self.llmquery_repo.get_explanation(query.id, lang)
        if stored is not None:
            return self._payload(query.id, lang, stored.sentences, stored.model, cached=True)

        receipt = ExecutionReceiptService.build(query)
        if not receipt["steps"]:
            # Nothing ran: there is nothing to explain, and no call is made.
            return self._payload(query.id, lang, [], None, cached=False)

        response = self.system_agent_runner.run(
            company, self.AGENT_KEY,
            {
                "question": str(query.query or "")[:self.MAX_QUESTION_CHARS],
                "receipt": json.dumps(self._for_model(receipt), ensure_ascii=False, indent=1),
                "language": self.LANGUAGE_NAMES[lang],
            },
            user_identifier=owner,
        )
        sentences, written = self.validate(self._sentences_in(response), receipt, lang)
        model = (response or {}).get("model") if isinstance(response, dict) else None
        if not written:
            logging.warning("Explanation of query %s: the agent wrote no sentence that cites a step: %r",
                            query.id, str((response or {}).get("output_text") or "")[:300])
            return self._payload(query.id, lang, sentences, model, cached=False, complete=False)

        saved = self.llmquery_repo.save_explanation(QueryExplanation(
            query_id=query.id, company_id=company.id, language=lang, model=model, sentences=sentences))
        return self._payload(query.id, lang, saved.sentences, saved.model, cached=False)

    # ------------------------------------------------------------------ checking
    def validate(self, raw_sentences: list, receipt: dict, lang: str) -> tuple[list[dict], int]:
        """The sentences the receipt backs, plus the failures they left out;
        and how many of them the model wrote."""
        steps = {step["index"]: step for step in receipt.get("steps") or []}
        sentences = []
        for item in raw_sentences[:self.MAX_SENTENCES]:
            if not isinstance(item, dict):
                continue
            text = " ".join(INLINE_STEP_CITATION.sub("", str(item.get("text") or "")).split())
            cited = []
            for value in item.get("steps") or []:
                try:
                    number = int(value)
                except (TypeError, ValueError):
                    continue
                if number in steps and number not in cited:
                    cited.append(number)
            if not text or not cited:
                continue
            if len(text) > self.MAX_SENTENCE_CHARS:
                text = text[:self.MAX_SENTENCE_CHARS - 1].rstrip() + "…"
            sentences.append({"text": text, "steps": sorted(cited), "kind": self.KIND_MODEL})
        written = len(sentences)

        cited_steps = {number for sentence in sentences for number in sentence["steps"]}
        for number, step in steps.items():
            if step.get("status") == "error" and number not in cited_steps:
                sentences.append({
                    "text": self.i18n_service.t("receipt_summary.failed_step", lang=lang, step=number),
                    "steps": [number], "kind": self.KIND_ERROR})
        stop_reason = (receipt.get("summary") or {}).get("stop_reason")
        if stop_reason and steps:
            reason = stop_reason if stop_reason in self.STOP_REASONS else "other"
            sentences.append({
                "text": self.i18n_service.t(f"receipt_summary.stopped.{reason}", lang=lang),
                "steps": [max(steps)], "kind": self.KIND_STOPPED})
        return sentences, written

    @staticmethod
    def _sentences_in(response) -> list:
        if not isinstance(response, dict):
            return []
        for key in ("structured_output", "parsed_output"):
            value = response.get(key)
            if isinstance(value, dict) and isinstance(value.get("sentences"), list):
                return value["sentences"]
        text = str(response.get("output_text") or "").strip()
        if text.startswith("{"):
            try:
                value = json.loads(text)
            except ValueError:
                return []
            if isinstance(value, dict) and isinstance(value.get("sentences"), list):
                return value["sentences"]
        return []

    @staticmethod
    def _for_model(receipt: dict) -> dict:
        """What the agent reads: the steps and the counts, not ids or dates."""
        summary = receipt.get("summary") or {}
        keep = ("model", "response_time_s", "tool_call_count", "tool_error_count", "stop_reason")
        steps = []
        for step in receipt.get("steps") or []:
            item = {"index": step["index"], "tool": step["tool"], "status": step["status"]}
            if step.get("fields"):
                item["arguments"] = {field["name"]: field["value"] for field in step["fields"]}
            if step.get("code"):
                item["code"] = step["code"].get("text")
            if step.get("excerpt"):
                item["excerpt"] = step["excerpt"]
            steps.append(item)
        return {"summary": {key: summary[key] for key in keep if key in summary},
                "steps": steps, "sources": receipt.get("sources") or []}

    @staticmethod
    def _payload(query_id: int, language: str, sentences: list, model: str | None, *,
                 cached: bool, complete: bool = True) -> dict:
        return {"query_id": query_id, "language": language, "sentences": list(sentences or []),
                "model": model, "cached": cached, "complete": complete}
