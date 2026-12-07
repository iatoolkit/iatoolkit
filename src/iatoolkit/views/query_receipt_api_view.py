# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

"""What an answer did to get there (the execution receipt).

    GET  /<co>/api/queries/<id>/receipt           the receipt of one of the person's turns
    POST /<co>/api/queries/<id>/receipt/summary   the receipt told in a few sentences (BL-035, Fase 3)

404 when the company turned the receipt off
(`parameters.chat_execution_receipt: false`), and for a turn of another person or
company, as if it did not exist.
"""

from __future__ import annotations

import logging

from flask import jsonify, request
from flask.views import MethodView
from injector import inject

from iatoolkit.common import pii_masking
from iatoolkit.common.user_errors import unexpected_error_message
from iatoolkit.services.auth_service import AuthService
from iatoolkit.services.execution_explanation_service import ExecutionExplanationService
from iatoolkit.services.execution_receipt_service import ExecutionReceiptService
from iatoolkit.services.i18n_service import I18nService
from iatoolkit.services.pii_masking_service import person_view_for


class QueryReceiptApiView(MethodView):
    @inject
    def __init__(self,
                 auth_service: AuthService,
                 receipt_service: ExecutionReceiptService,
                 i18n_service: I18nService):
        self.auth_service = auth_service
        self.receipt_service = receipt_service
        self.i18n_service = i18n_service

    def _not_found(self):
        return jsonify({"error_message": self.i18n_service.t("errors.receipt.not_found")}), 404

    def get(self, company_short_name: str, query_id: int):
        try:
            auth_result = self.auth_service.verify_for_company(company_short_name)
            if not auth_result.get("success"):
                return jsonify(auth_result), auth_result.get("status_code") or 401
            user_identifier = auth_result.get("user_identifier")
            if not self.receipt_service.is_enabled(company_short_name):
                return self._not_found()
            receipt = self.receipt_service.get_for_user(company_short_name, user_identifier, query_id)
            if receipt is None:
                return self._not_found()
            # The model saw pii tokens in place of values; the person reads the values.
            person_view = person_view_for(company_short_name, user_identifier)
            if person_view is not None:
                receipt["steps"] = pii_masking.replace_tokens_in(receipt["steps"], person_view.resolve)
                receipt["sources"] = pii_masking.replace_tokens_in(receipt["sources"], person_view.resolve)
            return jsonify({"receipt": receipt}), 200
        except Exception as e:
            logging.exception(f"query receipt api: {e}")
            return jsonify({"error_message": unexpected_error_message(
                self.i18n_service, e, where="query_receipt_api_view")}), 500


class QueryReceiptSummaryApiView(MethodView):
    """The explanation in words of one of the person's turns.

    404 as the receipt (setting off, or not their turn); 503 when no model can
    write it (the platform turned the agent off, or the company has no model).
    Body (optional): {"language": "es" | "en"}; by default the chat's language.
    """

    @inject
    def __init__(self,
                 auth_service: AuthService,
                 explanation_service: ExecutionExplanationService,
                 i18n_service: I18nService):
        self.auth_service = auth_service
        self.explanation_service = explanation_service
        self.i18n_service = i18n_service

    def _not_found(self):
        return jsonify({"error_message": self.i18n_service.t("errors.receipt.not_found")}), 404

    def post(self, company_short_name: str, query_id: int):
        from iatoolkit.services.system_agent_runner import SystemAgentUnavailable
        try:
            auth_result = self.auth_service.verify_for_company(company_short_name)
            if not auth_result.get("success"):
                return jsonify(auth_result), auth_result.get("status_code") or 401
            user_identifier = auth_result.get("user_identifier")
            if not self.explanation_service.is_enabled(company_short_name):
                return self._not_found()
            body = request.get_json(silent=True) or {}
            language = body.get("language") if isinstance(body, dict) else None
            if not language:
                language = self.i18n_service.language_service.get_current_language()
            try:
                explanation = self.explanation_service.explain(
                    company_short_name, user_identifier, query_id, language)
            except SystemAgentUnavailable as e:
                logging.warning(f"query receipt summary: {e}")
                return jsonify({"error_message": self.i18n_service.t("errors.receipt.summary_unavailable")}), 503
            if explanation is None:
                return self._not_found()
            # The agent read pii tokens in place of values; the person reads the values.
            person_view = person_view_for(company_short_name, user_identifier)
            if person_view is not None:
                explanation["sentences"] = pii_masking.replace_tokens_in(
                    explanation["sentences"], person_view.resolve)
            return jsonify({"explanation": explanation}), 200
        except Exception as e:
            logging.exception(f"query receipt summary api: {e}")
            return jsonify({"error_message": unexpected_error_message(
                self.i18n_service, e, where="query_receipt_summary_api_view")}), 500

