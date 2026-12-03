"""The execution receipt API."""

from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from iatoolkit.services.auth_service import AuthService
from iatoolkit.services.execution_receipt_service import ExecutionReceiptService
from iatoolkit.views.query_receipt_api_view import QueryReceiptApiView

RECEIPT = {"query_id": 5, "summary": {"tool_call_count": 1},
           "steps": [{"index": 1, "tool": "crm_find", "status": "ok", "ms": 10,
                      "fields": [{"name": "name", "value": "[[PII:abc]]"}]}],
           "sources": []}


@pytest.fixture
def api():
    auth = MagicMock(spec=AuthService)
    auth.verify_for_company.return_value = {"success": True, "user_identifier": "ana@acme.cl"}
    receipts = MagicMock(spec=ExecutionReceiptService)
    receipts.is_enabled.return_value = True
    receipts.get_for_user.return_value = {**RECEIPT, "steps": [dict(RECEIPT["steps"][0])]}
    i18n = MagicMock(**{"t.side_effect": lambda key, **kw: key})

    app = Flask(__name__)
    view = QueryReceiptApiView.as_view("query_receipt_api", auth_service=auth, receipt_service=receipts,
                                       i18n_service=i18n)
    app.add_url_rule('/<company_short_name>/api/queries/<int:query_id>/receipt', view_func=view,
                     methods=['GET'])
    client = app.test_client()
    client.auth, client.receipts = auth, receipts
    return client


class TestQueryReceiptApi:
    @patch("iatoolkit.views.query_receipt_api_view.person_view_for", return_value=None)
    def test_returns_the_owners_receipt(self, _view, api):
        response = api.get("/acme/api/queries/5/receipt")

        assert response.status_code == 200
        assert response.get_json()["receipt"]["steps"][0]["tool"] == "crm_find"
        api.receipts.get_for_user.assert_called_once_with("acme", "ana@acme.cl", 5)

    def test_not_found_when_the_company_has_it_off(self, api):
        api.receipts.is_enabled.return_value = False

        response = api.get("/acme/api/queries/5/receipt")

        assert response.status_code == 404
        api.receipts.get_for_user.assert_not_called()

    @patch("iatoolkit.views.query_receipt_api_view.person_view_for", return_value=None)
    def test_not_found_for_somebody_elses_turn(self, _view, api):
        api.receipts.get_for_user.return_value = None

        response = api.get("/acme/api/queries/6/receipt")

        assert response.status_code == 404
        assert response.get_json()["error_message"] == "errors.receipt.not_found"

    def test_needs_a_session(self, api):
        api.auth.verify_for_company.return_value = {"success": False, "status_code": 401}

        assert api.get("/acme/api/queries/5/receipt").status_code == 401
        api.receipts.get_for_user.assert_not_called()

    def test_values_behind_pii_tokens_are_restored(self, api):
        person_view = MagicMock()
        person_view.resolve = lambda token: "Ana Pérez"
        with patch("iatoolkit.views.query_receipt_api_view.person_view_for", return_value=person_view), \
                patch("iatoolkit.views.query_receipt_api_view.pii_masking.replace_tokens_in",
                      side_effect=lambda payload, resolve: [
                          {**s, "fields": [{"name": "name", "value": resolve("x")}]} for s in payload]
                      if payload else payload):
            response = api.get("/acme/api/queries/5/receipt")

        assert response.get_json()["receipt"]["steps"][0]["fields"][0]["value"] == "Ana Pérez"

    def test_unexpected_error_is_500(self, api):
        api.receipts.get_for_user.side_effect = RuntimeError("boom")

        with patch("iatoolkit.views.query_receipt_api_view.unexpected_error_message", return_value="oops"):
            response = api.get("/acme/api/queries/5/receipt")

        assert response.status_code == 500
