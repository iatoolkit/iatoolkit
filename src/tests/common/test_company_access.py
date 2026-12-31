from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from iatoolkit.common.company_access import ACCESS_EXPIRES_AT, access_expired, access_expires_at
from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.services.auth_service import AuthService
from iatoolkit.services.llm_client_service import llmClient
from iatoolkit.services.profile_service import ProfileService

YESTERDAY = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
TOMORROW = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()


def company(model="demo", ends=YESTERDAY):
    return SimpleNamespace(short_name="acme", service_model=model, parameters={ACCESS_EXPIRES_AT: ends})


class TestWhenAccessEnds:
    def test_a_demo_ends_on_its_date(self):
        assert access_expired(company()) is True
        assert access_expired(company(ends=TOMORROW)) is False

    @pytest.mark.parametrize("model", ["hosted", "self_hosted", "internal", None])
    def test_only_a_demo_can_be_cut(self, model):
        assert access_expired(company(model=model)) is False

    @pytest.mark.parametrize("ends", [None, "", "not a date"])
    def test_without_a_readable_date_it_stays_open(self, ends):
        assert access_expired(company(ends=ends)) is False

    def test_a_date_without_zone_is_utc(self):
        assert access_expires_at(company(ends="2027-01-14T23:59:59")).tzinfo is timezone.utc

    def test_missing_company_or_parameters(self):
        assert access_expired(None) is False
        assert access_expired(SimpleNamespace(service_model="demo", parameters=None)) is False


class TestWhereItIsHonoured:
    def profile_service(self, target):
        service = ProfileService.__new__(ProfileService)
        service.profile_repo = MagicMock()
        service.profile_repo.get_company_by_short_name.return_value = target
        service.i18n_service = MagicMock()
        service.i18n_service.t.side_effect = lambda key, **_: key
        service.session_context = MagicMock()
        service._resolve_session_company_short_name = lambda name: "acme"
        service._get_company_sessions = lambda: {"acme": {"user_identifier": "ana@acme.com"}}
        service._set_active_company_short_name = MagicMock()
        return service

    def test_nobody_signs_in(self):
        result = self.profile_service(company())._build_session_user_profile(MagicMock(), company(), "admin")
        assert result == {"success": False, "reason_code": "DEMO_EXPIRED", "message": "errors.auth.demo_expired"}

    def test_an_open_session_stops_working(self):
        assert self.profile_service(company()).get_current_session_info("acme") == {}
        live = self.profile_service(company(ends=TOMORROW)).get_current_session_info("acme")
        assert live["user_identifier"] == "ana@acme.com"

    def test_no_model_runs(self):
        with pytest.raises(IAToolkitException, match="has ended"):
            llmClient._assert_runtime_not_suspended(company())
        llmClient._assert_runtime_not_suspended(company(ends=TOMORROW))

    def test_api_keys_stop_working(self, monkeypatch):
        from flask import Flask
        service = AuthService.__new__(AuthService)
        service.profile_service = MagicMock()
        service.profile_service.get_current_session_info.return_value = {}
        service.i18n_service = MagicMock()
        service.i18n_service.t.side_effect = lambda key, **_: key
        service.api_key_service = MagicMock()
        service.api_key_service.get_active_api_key_entry.return_value = SimpleNamespace(
            id=1, key_name="k", company=company(), can_act_for_users=False)
        monkeypatch.setattr("iatoolkit.services.auth_service.rate_limiter.is_blocked", lambda *a: False)
        with Flask(__name__).test_request_context(headers={"Authorization": "Bearer x"}):
            result = service.verify(company_short_name="acme")
        assert (result["success"], result["status_code"]) == (False, 403)
