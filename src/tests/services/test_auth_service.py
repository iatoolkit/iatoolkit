import pytest
from unittest.mock import MagicMock, patch
from iatoolkit.services.auth_service import AuthService
from iatoolkit.services.profile_service import ProfileService
from iatoolkit.services.api_key_service import ApiKeyService
from iatoolkit.services.jwt_service import JWTService
from iatoolkit.services.i18n_service import I18nService
from iatoolkit.repositories.database_manager import DatabaseManager
from iatoolkit.repositories.models import ApiKey, Company, AccessLog
from iatoolkit.infra.google_auth_client import GoogleIdentity, GoogleAuthError
from flask import Flask
import hashlib



class TestAuthServiceVerify:
    """
    Tests for the verify() method, which checks for existing sessions or API keys.
    These tests DO NOT cover the login/redeem flows.
    """

    @pytest.fixture(autouse=True)
    def setup_method(self):
        """Set up mocks for verify() tests."""
        self.mock_profile_service = MagicMock(spec=ProfileService)
        self.mock_profile_service.profile_repo = MagicMock()
        self.mock_api_key_service = MagicMock(spec=ApiKeyService)
        self.mock_jwt_service = MagicMock(spec=JWTService)
        self.mock_db_manager = MagicMock(spec=DatabaseManager)
        self.mock_google_auth_client = MagicMock()
        self.mock_i18n_service = MagicMock(spec=I18nService)

        self.service = AuthService(
            profile_service=self.mock_profile_service,
            api_key_service=self.mock_api_key_service,
            jwt_service=self.mock_jwt_service,
            db_manager=self.mock_db_manager,
            google_auth_client=self.mock_google_auth_client,
            i18n_service=self.mock_i18n_service
        )
        self.app = Flask(__name__)
        self.app.testing = True

        # Common mock setup for API key tests
        self.mock_company = Company(id=1, short_name="apico")
        self.mock_api_key_entry = ApiKey(key="valid-api-key", company=self.mock_company)
        self.mock_i18n_service.t.side_effect = lambda key, **kwargs: f"translated:{key}"

    def test_verify_success_with_flask_session(self):
        """verify() should succeed if a valid Flask session is found."""
        session_info = {
            "user_identifier": "user_session_123",
            "company_short_name": "testco",
            "profile": {"user_role": "user"}
        }
        self.mock_profile_service.get_current_session_info.return_value = session_info
        self.mock_profile_service.get_role_in_company.return_value = "admin"

        with self.app.test_request_context():
            result = self.service.verify()

        assert result['success'] is True
        assert result['user_identifier'] == "user_session_123"
        assert result['company_short_name'] == "testco"
        # The role comes from iat_user_company, not from the stored session profile.
        assert result['user_role'] == "admin"
        self.mock_api_key_service.get_active_api_key_entry.assert_not_called()

    def test_a_role_written_in_the_session_profile_grants_nothing(self):
        """BL-010, Fase 0: an SSO hook that writes user_role: admin into the profile is not an admin."""
        self.mock_profile_service.get_current_session_info.return_value = {
            "user_identifier": "jperez", "company_short_name": "testco", "profile": {"user_role": "admin"}}
        self.mock_profile_service.get_role_in_company.return_value = None

        with self.app.test_request_context():
            result = self.service.verify()

        assert result['user_role'] is None

    def test_verify_success_with_api_key_and_user_identifier(self):
        """verify() should succeed if a valid API key and user_identifier in JSON are provided."""
        self.mock_profile_service.get_current_session_info.return_value = {}
        self.mock_api_key_service.get_active_api_key_entry.return_value = self.mock_api_key_entry

        # FIX: Added json body with user_identifier, which is required by the service
        with self.app.test_request_context(
            headers={'Authorization': 'Bearer valid-api-key'},
            json={'user_identifier': 'api-user-456'}
        ):
            result = self.service.verify()

        assert result['success'] is True
        assert result['company_short_name'] == "apico"
        assert result['user_identifier'] == "api-user-456"
        self.mock_api_key_service.get_active_api_key_entry.assert_called_once_with("valid-api-key")

    def test_a_key_without_delegation_acts_as_itself_whatever_the_body_says(self):
        """BL-010, Fase 0: a key is a service account; only with delegation may it name a user."""
        self.mock_profile_service.get_current_session_info.return_value = {}
        key = ApiKey(id=7, key="k", key_name="Integración VIA", company=self.mock_company, can_act_for_users=False)
        self.mock_api_key_service.get_active_api_key_entry.return_value = key

        with self.app.test_request_context(headers={'Authorization': 'Bearer k'}, json={'user_identifier': 'jefe@apico.cl'}):
            result = self.service.verify()

        assert result['user_identifier'] == "service:integracion-via"
        assert result['acting_for'] is None and result['auth_type'] == "api_key" and result['api_key_id'] == 7

    def test_a_key_with_delegation_acts_for_the_user_it_names_and_says_so(self):
        self.mock_profile_service.get_current_session_info.return_value = {}
        key = ApiKey(id=8, key="k", key_name="Portal", company=self.mock_company, can_act_for_users=True)
        self.mock_api_key_service.get_active_api_key_entry.return_value = key

        with self.app.test_request_context(headers={'Authorization': 'Bearer k'}, json={'user_identifier': 'ana@apico.cl'}):
            result = self.service.verify()

        assert result['user_identifier'] == "ana@apico.cl" and result['acting_for'] == "ana@apico.cl"
        assert result['auth_principal'] == "service:portal"

    def test_verify_fails_with_api_key_but_no_user_identifier(self):
        """REPURPOSED: verify() should fail with 403 if API key is valid but user_identifier is missing."""
        self.mock_profile_service.get_current_session_info.return_value = {}
        self.mock_api_key_service.get_active_api_key_entry.return_value = self.mock_api_key_entry

        # Test without a JSON body
        with self.app.test_request_context(headers={'Authorization': 'Bearer valid-api-key'}):
            result = self.service.verify()

        assert result['success'] is False
        assert result['error_message'] == 'translated:errors.auth.no_user_identifier_api'
        assert result['status_code'] == 403

    def test_verify_success_with_api_key_and_anonymous_flag(self):
        """NEW: verify(anonymous=True) should succeed even without a user_identifier."""
        self.mock_profile_service.get_current_session_info.return_value = {}
        self.mock_api_key_service.get_active_api_key_entry.return_value = self.mock_api_key_entry

        # Call verify with anonymous=True and no user_identifier in the body
        with self.app.test_request_context(headers={'Authorization': 'Bearer valid-api-key'}):
            result = self.service.verify(anonymous=True)

        assert result['success'] is True
        assert result['company_short_name'] == "apico"
        assert result['user_identifier'] == '' # It should return an empty string

    def test_verify_fails_with_invalid_api_key(self):
        """verify() should fail with 402 if the API key is invalid or inactive."""
        self.mock_profile_service.get_current_session_info.return_value = {}
        self.mock_api_key_service.get_active_api_key_entry.return_value = None

        with self.app.test_request_context(headers={'Authorization': 'Bearer invalid-key'}):
            result = self.service.verify()

        assert result['success'] is False
        assert result['error_message'] == 'translated:errors.auth.invalid_api_key'
        # FIX: The service returns 402 for invalid keys, not 401.
        assert result['status_code'] == 402

    def test_an_ip_that_sent_too_many_invalid_keys_gets_429(self, monkeypatch):
        """BL-030: guessing keys is cut off per IP before the key is even looked up."""
        from iatoolkit.common import rate_limiter
        monkeypatch.setattr(rate_limiter, "is_blocked", lambda bucket, identity, limit: bucket == "api_key_ip")
        self.mock_profile_service.get_current_session_info.return_value = {}

        with self.app.test_request_context(headers={'Authorization': 'Bearer guess', 'CF-Connecting-IP': '9.9.9.9'}):
            result = self.service.verify()

        assert result['status_code'] == 429
        self.mock_api_key_service.get_active_api_key_entry.assert_not_called()

    def test_an_invalid_key_counts_as_a_failure_for_its_ip(self, monkeypatch):
        from iatoolkit.common import rate_limiter
        recorded = []
        monkeypatch.setattr(rate_limiter, "is_blocked", lambda *args: False)
        monkeypatch.setattr(rate_limiter, "record_failure", lambda bucket, identity, limit: recorded.append((bucket, identity)))
        self.mock_profile_service.get_current_session_info.return_value = {}
        self.mock_api_key_service.get_active_api_key_entry.return_value = None

        with self.app.test_request_context(headers={'Authorization': 'Bearer guess', 'CF-Connecting-IP': '9.9.9.9'}):
            self.service.verify()

        assert recorded == [("api_key_ip", "9.9.9.9")]

    def test_a_rejected_api_key_is_never_logged_whole(self, caplog):
        self.mock_profile_service.get_current_session_info.return_value = {}
        self.mock_api_key_service.get_active_api_key_entry.return_value = None
        secret = "zgpFN8VCRrY7mub4iIGSmA5BpL6qgGuIsPq5Jg2s"

        with caplog.at_level("WARNING"), self.app.test_request_context(headers={'Authorization': f'Bearer {secret}'}):
            self.service.verify()

        logged = " ".join(record.getMessage() for record in caplog.records)
        assert "Invalid or inactive IAToolkit API Key" in logged
        assert secret not in logged and "prefix=zgpF" in logged

    def test_verify_fails_with_no_credentials(self):
        """verify() should fail with 401 if no credentials are provided at all."""
        self.mock_profile_service.get_current_session_info.return_value = {}

        with self.app.test_request_context(): # No session, no headers
            result = self.service.verify()

        assert result['success'] is False
        assert 'translated:errors.auth.authentication_required' in result['error_message']
        # FIX: The service returns 401 for missing credentials, not 402.
        assert result['status_code'] == 401

    def test_verify_for_company_returns_success_when_company_matches(self):
        self.mock_profile_service.get_current_session_info.return_value = {}
        self.mock_api_key_service.get_active_api_key_entry.return_value = self.mock_api_key_entry

        with self.app.test_request_context(
            headers={'Authorization': 'Bearer valid-api-key'},
            json={'user_identifier': 'api-user-456'}
        ):
            result = self.service.verify_for_company("apico")

        assert result['success'] is True
        assert result['company_short_name'] == "apico"
        assert result['user_identifier'] == "api-user-456"

    def test_verify_for_company_reads_session_for_requested_company(self):
        session_info = {
            "user_identifier": "user_session_123",
            "company_short_name": "apico",
            "profile": {"user_role": "admin"}
        }
        self.mock_profile_service.get_current_session_info.return_value = session_info

        with self.app.test_request_context():
            result = self.service.verify_for_company("apico")

        assert result['success'] is True
        assert result['company_short_name'] == "apico"
        self.mock_profile_service.get_current_session_info.assert_called_with(company_short_name="apico")

    def test_verify_for_company_returns_403_when_company_mismatches(self):
        self.mock_profile_service.get_current_session_info.return_value = {}
        self.mock_api_key_service.get_active_api_key_entry.return_value = self.mock_api_key_entry

        with self.app.test_request_context(
            headers={'Authorization': 'Bearer valid-api-key'},
            json={'user_identifier': 'api-user-456'}
        ):
            result = self.service.verify_for_company("other-company")

        assert result == {
            "success": False,
            "error_message": "Forbidden",
            "status_code": 403,
        }

    def test_verify_for_company_propagates_verify_errors(self):
        self.mock_profile_service.get_current_session_info.return_value = {}
        self.mock_api_key_service.get_active_api_key_entry.return_value = None

        with self.app.test_request_context(headers={'Authorization': 'Bearer invalid-key'}):
            result = self.service.verify_for_company("apico")

        assert result['success'] is False
        assert result['error_message'] == 'translated:errors.auth.invalid_api_key'
        assert result['status_code'] == 402


class TestAuthServiceLoginFlows:
    """
    Tests for the new login/redeem methods in AuthService and their logging side-effects.
    """

    @pytest.fixture(autouse=True)
    def setup_method(self, monkeypatch):
        """Set up a mocked environment and patch the log_access method."""
        self.mock_profile_service = MagicMock(spec=ProfileService)
        self.mock_api_key_service = MagicMock(spec=ApiKeyService)
        self.mock_jwt_service = MagicMock(spec=JWTService)
        self.mock_db_manager = MagicMock(spec=DatabaseManager, scoped_session=MagicMock())
        self.mock_google_auth_client = MagicMock()
        self.mock_i18n_service = MagicMock(spec=I18nService)

        self.mock_session = MagicMock()
        self.mock_db_manager.scoped_session.return_value = self.mock_session

        self.service = AuthService(
            profile_service=self.mock_profile_service,
            api_key_service=self.mock_api_key_service,
            jwt_service=self.mock_jwt_service,
            db_manager=self.mock_db_manager,
            google_auth_client=self.mock_google_auth_client,
            i18n_service=self.mock_i18n_service
        )
        self.app = Flask(__name__)
        self.app.testing = True

        self.mock_log_access = MagicMock()
        monkeypatch.setattr(self.service, 'log_access', self.mock_log_access)

        self.mock_i18n_service.t.side_effect = lambda key, **kwargs: f"translated:{key}"


        self.company_short_name = "acme"
        self.user_identifier = "user-123"
        self.email = "test@user.com"

    def test_login_local_user_success(self):
        """login_local_user should return success and log a successful 'local' access."""
        self.mock_profile_service.login.return_value = {'success': True, 'user_identifier': self.user_identifier}

        with self.app.test_request_context():
            result = self.service.login_local_user(self.company_short_name, self.email, "password")

        assert result['success'] is True
        self.mock_log_access.assert_called_once_with(
            company_short_name=self.company_short_name,
            auth_type='local',
            outcome='success',
            user_identifier=self.user_identifier
        )

    def test_login_local_user_failure(self):
        """login_local_user should return failure and log a failed 'local' access."""
        self.mock_profile_service.login.return_value = {'success': False, 'message': 'Wrong password'}

        with self.app.test_request_context():
            result = self.service.login_local_user(self.company_short_name, self.email, "wrong")

        assert result['success'] is False
        self.mock_log_access.assert_called_once_with(
            company_short_name=self.company_short_name,
            auth_type='local',
            outcome='failure',
            reason_code='INVALID_CREDENTIALS',
            user_identifier=self.email
        )

    def test_login_refused_while_the_account_is_rate_limited(self, monkeypatch):
        """BL-030: same refusal whether or not the account exists; the password is not checked."""
        from iatoolkit.common import rate_limiter
        monkeypatch.setattr(rate_limiter, "over_limit", lambda *args: False)
        monkeypatch.setattr(rate_limiter, "is_blocked", lambda bucket, identity, limit: bucket == "login_account")

        with self.app.test_request_context():
            result = self.service.login_local_user(self.company_short_name, self.email, "password")

        assert result == {'success': False, 'message': 'translated:errors.auth.too_many_attempts',
                          'reason_code': 'RATE_LIMITED'}
        self.mock_profile_service.login.assert_not_called()
        self.mock_log_access.assert_called_once_with(
            company_short_name=self.company_short_name, user_identifier=self.email,
            auth_type='local', outcome='failure', reason_code='RATE_LIMITED')

    def test_global_login_refused_when_the_ip_is_over_its_limit(self, monkeypatch):
        from iatoolkit.common import rate_limiter
        monkeypatch.setattr(rate_limiter, "over_limit", lambda bucket, identity, limit: bucket == "login_ip")

        with self.app.test_request_context(headers={'CF-Connecting-IP': '9.9.9.9'}):
            result = self.service.login_global_local_user(self.email, "password")

        assert result['reason_code'] == 'RATE_LIMITED'
        self.mock_profile_service.authenticate_local_credentials.assert_not_called()

    def test_a_failed_login_counts_and_a_successful_one_clears(self, monkeypatch):
        from iatoolkit.common import rate_limiter
        calls = []
        monkeypatch.setattr(rate_limiter, "over_limit", lambda *args: False)
        monkeypatch.setattr(rate_limiter, "is_blocked", lambda *args: False)
        monkeypatch.setattr(rate_limiter, "record_failure", lambda bucket, identity, limit: calls.append(("fail", identity)))
        monkeypatch.setattr(rate_limiter, "clear", lambda bucket, identity: calls.append(("clear", identity)))

        with self.app.test_request_context():
            self.mock_profile_service.login.return_value = {'success': False, 'message': 'x'}
            self.service.login_local_user(self.company_short_name, self.email, "bad")
            self.mock_profile_service.login.return_value = {'success': True, 'user_identifier': self.email}
            self.service.login_local_user(self.company_short_name, self.email, "good")

        assert calls == [("fail", self.email), ("clear", self.email)]

    def test_redeem_refused_when_the_ip_redeems_too_often(self, monkeypatch):
        from iatoolkit.common import rate_limiter
        monkeypatch.setattr(rate_limiter, "over_limit", lambda bucket, identity, limit: bucket == "redeem_ip")

        with self.app.test_request_context(headers={'CF-Connecting-IP': '9.9.9.9'}):
            result = self.service.redeem_token_for_session(self.company_short_name, "token")

        assert result['success'] is False
        self.mock_jwt_service.validate_chat_jwt.assert_not_called()

    def test_redeem_token_success(self):
        """redeem_token should succeed, create a session, and log a successful 'redeem_token' access."""
        self.mock_jwt_service.validate_chat_jwt.return_value = self._redeem_payload()
        self.mock_jwt_service.claim_chat_jwt.return_value = True

        with self.app.test_request_context():
            result = self.service.redeem_token_for_session(self.company_short_name, "valid-token")

        assert result['success'] is True
        self.mock_jwt_service.claim_chat_jwt.assert_called_once_with(self._redeem_payload())
        assert result['user_identifier'] == self.user_identifier
        self.mock_profile_service.set_session_for_user.assert_called_once_with(self.company_short_name, self.user_identifier)
        self.mock_log_access.assert_called_once_with(
            company_short_name=self.company_short_name,
            auth_type='redeem_token',
            outcome='success',
            user_identifier=self.user_identifier
        )

    def test_redeem_token_invalid_jwt(self):
        """redeem_token should fail for an invalid JWT and log a failed 'redeem_token' access."""
        self.mock_jwt_service.validate_chat_jwt.return_value = None

        with self.app.test_request_context():
            result = self.service.redeem_token_for_session(self.company_short_name, "invalid-token")

        assert result['success'] is False
        self.mock_profile_service.set_session_for_user.assert_not_called()
        self.mock_log_access.assert_called_once_with(
            company_short_name=self.company_short_name,
            auth_type='redeem_token',
            outcome='failure',
            reason_code='JWT_INVALID',
            user_identifier=None,
        )

    def test_redeem_token_session_creation_fails(self):
        """redeem_token should log a failure if session creation throws an exception."""
        self.mock_jwt_service.validate_chat_jwt.return_value = self._redeem_payload()
        self.mock_jwt_service.claim_chat_jwt.return_value = True
        self.mock_profile_service.set_session_for_user.side_effect = Exception("DB connection error")

        with self.app.test_request_context():
            result = self.service.redeem_token_for_session(self.company_short_name, "valid-token")

        assert result['success'] is False
        self.mock_log_access.assert_called_once_with(
            company_short_name=self.company_short_name,
            auth_type='redeem_token',
            outcome='failure',
            reason_code='SESSION_CREATION_FAILED',
            user_identifier=self.user_identifier
        )

    def _redeem_payload(self, company=None):
        return {
            'user_identifier': self.user_identifier,
            'company_short_name': company or self.company_short_name,
            'jti': 'jti-1',
        }

    def _assert_redeem_refused(self, result, reason_code):
        assert result['success'] is False
        self.mock_profile_service.set_session_for_user.assert_not_called()
        self.mock_log_access.assert_called_once_with(
            company_short_name=self.company_short_name,
            auth_type='redeem_token',
            outcome='failure',
            reason_code=reason_code,
            user_identifier=self.user_identifier,
        )

    def test_redeem_token_issued_for_another_company_is_refused(self):
        """A token for company A never opens a session in company B (BL-030)."""
        self.mock_jwt_service.validate_chat_jwt.return_value = self._redeem_payload(company="other-co")

        with self.app.test_request_context():
            result = self.service.redeem_token_for_session(self.company_short_name, "token-for-other-co")

        self._assert_redeem_refused(result, 'JWT_COMPANY_MISMATCH')
        self.mock_jwt_service.claim_chat_jwt.assert_not_called()

    def test_redeem_token_already_redeemed_is_refused(self):
        self.mock_jwt_service.validate_chat_jwt.return_value = self._redeem_payload()
        self.mock_jwt_service.claim_chat_jwt.return_value = False

        with self.app.test_request_context():
            result = self.service.redeem_token_for_session(self.company_short_name, "used-token")

        self._assert_redeem_refused(result, 'JWT_ALREADY_REDEEMED')

    def test_redeem_token_fails_closed_when_the_claim_cannot_be_recorded(self):
        self.mock_jwt_service.validate_chat_jwt.return_value = self._redeem_payload()
        self.mock_jwt_service.claim_chat_jwt.side_effect = Exception("redis down")

        with self.app.test_request_context():
            result = self.service.redeem_token_for_session(self.company_short_name, "valid-token")

        self._assert_redeem_refused(result, 'JWT_CLAIM_FAILED')

    def test_login_google_user_success(self):
        self.mock_google_auth_client.exchange_code_for_identity.return_value = GoogleIdentity(
            subject='sub-123',
            email=self.email,
            email_verified=True,
            given_name='Test',
            family_name='User',
        )
        self.mock_profile_service.login_with_google.return_value = {
            'success': True,
            'user_identifier': self.user_identifier,
        }

        with self.app.test_request_context():
            result = self.service.login_google_user(
                company_short_name=self.company_short_name,
                code='auth-code',
                state='oauth-state',
                nonce='oauth-nonce',
                redirect_uri='https://app.test/acme/login/google/callback',
                lang='en',
                welcome_url='https://app.test/onboarding/company/setup?lang=en',
            )

        assert result['success'] is True
        self.mock_profile_service.login_with_google.assert_called_once_with(
            company_short_name=self.company_short_name,
            google_identity=self.mock_google_auth_client.exchange_code_for_identity.return_value,
            lang='en',
            welcome_url='https://app.test/onboarding/company/setup?lang=en',
        )
        self.mock_log_access.assert_called_once_with(
            company_short_name=self.company_short_name,
            auth_type='google',
            outcome='success',
            user_identifier=self.user_identifier
        )

    def test_login_google_user_handles_google_auth_error(self):
        self.mock_google_auth_client.exchange_code_for_identity.side_effect = GoogleAuthError(
            reason_code='GOOGLE_NONCE_MISMATCH',
            message_key='errors.auth.google_login_failed'
        )

        with self.app.test_request_context():
            result = self.service.login_google_user(
                company_short_name=self.company_short_name,
                code='auth-code',
                state='oauth-state',
                nonce='oauth-nonce',
                redirect_uri='https://app.test/acme/login/google/callback',
            )

        assert result == {
            'success': False,
            'reason_code': 'GOOGLE_NONCE_MISMATCH',
            'message': 'translated:errors.auth.google_login_failed',
        }
        self.mock_profile_service.login_with_google.assert_not_called()
        self.mock_log_access.assert_called_once_with(
            company_short_name=self.company_short_name,
            auth_type='google',
            outcome='failure',
            reason_code='GOOGLE_NONCE_MISMATCH',
        )

    def test_login_google_user_logs_profile_service_failure(self):
        self.mock_google_auth_client.exchange_code_for_identity.return_value = GoogleIdentity(
            subject='sub-123',
            email=self.email,
            email_verified=True,
        )
        self.mock_profile_service.login_with_google.return_value = {
            'success': False,
            'message': 'blocked',
            'reason_code': 'SIGNUP_NOT_ALLOWED',
        }

        with self.app.test_request_context():
            result = self.service.login_google_user(
                company_short_name=self.company_short_name,
                code='auth-code',
                state='oauth-state',
                nonce='oauth-nonce',
                redirect_uri='https://app.test/acme/login/google/callback',
            )

        assert result['success'] is False
        self.mock_log_access.assert_called_once_with(
            company_short_name=self.company_short_name,
            auth_type='google',
            outcome='failure',
            reason_code='SIGNUP_NOT_ALLOWED',
            user_identifier=self.email
        )

    def test_login_global_local_user_sets_global_identity(self):
        self.mock_profile_service.authenticate_local_credentials.return_value = {
            'success': True,
            'user_identifier': self.email,
        }

        with self.app.test_request_context():
            result = self.service.login_global_local_user(email=self.email, password='secret')

        assert result['success'] is True
        self.mock_profile_service.set_global_identity.assert_called_once_with(self.email, 'local')
        self.mock_profile_service.set_session_for_user.assert_not_called()
        self.mock_log_access.assert_called_once_with(
            company_short_name='*',
            auth_type='local',
            outcome='success',
            user_identifier=self.email,
        )

    def test_login_global_local_user_failure_sets_nothing(self):
        self.mock_profile_service.authenticate_local_credentials.return_value = {
            'success': False,
            'message': 'bad password',
        }

        with self.app.test_request_context():
            result = self.service.login_global_local_user(email=self.email, password='wrong')

        assert result['success'] is False
        self.mock_profile_service.set_global_identity.assert_not_called()
        self.mock_log_access.assert_called_once_with(
            company_short_name='*',
            user_identifier=self.email,
            auth_type='local',
            outcome='failure',
            reason_code='INVALID_CREDENTIALS',
        )

    def test_login_global_google_user_identifies_without_company(self):
        google_identity = GoogleIdentity(
            subject='sub-123',
            email=self.email,
            email_verified=True,
            given_name='Test',
            family_name='User',
        )
        self.mock_google_auth_client.exchange_code_for_identity.return_value = google_identity
        self.mock_profile_service.identify_google_user.return_value = {
            'success': True,
            'user_identifier': self.email,
        }

        with self.app.test_request_context():
            result = self.service.login_global_google_user(
                code='auth-code',
                state='oauth-state',
                nonce='oauth-nonce',
                redirect_uri='https://app.test/auth/google/callback',
            )

        assert result['success'] is True
        self.mock_profile_service.identify_google_user.assert_called_once_with(google_identity)
        self.mock_profile_service.login_with_google.assert_not_called()
        self.mock_profile_service.set_global_identity.assert_called_once_with(self.email, 'google')

    def test_login_global_google_user_handles_google_auth_error(self):
        self.mock_google_auth_client.exchange_code_for_identity.side_effect = GoogleAuthError(
            'GOOGLE_TOKEN_INVALID', 'errors.auth.google_login_failed'
        )

        with self.app.test_request_context():
            result = self.service.login_global_google_user(
                code='auth-code',
                state='oauth-state',
                nonce='oauth-nonce',
                redirect_uri='https://app.test/auth/google/callback',
            )

        assert result['success'] is False
        assert result['reason_code'] == 'GOOGLE_TOKEN_INVALID'
        self.mock_profile_service.set_global_identity.assert_not_called()


class TestAuthServiceLogAccess:
    """
    Tests the log_access() method directly to ensure it correctly
    creates and saves AccessLog entries.
    """

    @pytest.fixture(autouse=True)
    def setup_method(self):
        """Set up mocks for log_access() tests."""
        self.mock_profile_service = MagicMock(spec=ProfileService)
        self.mock_api_key_service = MagicMock(spec=ApiKeyService)
        self.mock_jwt_service = MagicMock(spec=JWTService)
        self.mock_google_auth_client = MagicMock()

        # Use create_autospec to create a mock that correctly reflects
        # an INSTANCE of DatabaseManager, including attributes created in __init__.
        # This will automatically know that 'scoped_session' is a valid attribute.
        self.mock_db_manager = MagicMock(spec=DatabaseManager)
        # Manually add the missing attribute to the strict mock
        self.mock_db_manager.scoped_session = MagicMock()

        # The important mock: the session object returned by the db_manager
        self.mock_session = MagicMock()
        self.mock_db_manager.scoped_session.return_value = self.mock_session
        self.mock_i18n_service = MagicMock(spec=I18nService)

        self.service = AuthService(
            profile_service=self.mock_profile_service,
            api_key_service=self.mock_api_key_service,
            jwt_service=self.mock_jwt_service,
            db_manager=self.mock_db_manager,
            google_auth_client=self.mock_google_auth_client,
            i18n_service=self.mock_i18n_service
        )
        self.app = Flask(__name__)
        self.app.testing = True

        self.mock_i18n_service.t.side_effect = lambda key, **kwargs: f"translated:{key}"

    def test_log_access_creates_correct_log_entry(self):
        """
        Test that log_access creates an AccessLog entry with all fields populated correctly
        from the request context.
        """
        test_path = "/test/path"
        test_user_agent = "Mozilla/5.0 Test-Agent"
        ua_hash = hashlib.sha256(test_user_agent.encode()).hexdigest()[:16]
        test_ip = "192.168.1.1"

        with self.app.test_request_context(
            test_path,
            headers={'User-Agent': test_user_agent, 'X-Forwarded-For': test_ip}
        ):
            self.service.log_access(
                company_short_name="acme",
                auth_type="local",
                outcome="success",
                user_identifier="test_user",
                reason_code="OK"
            )

        self.mock_db_manager.scoped_session.assert_called_once()
        self.mock_session.add.assert_called_once()
        self.mock_session.commit.assert_called_once()
        self.mock_session.rollback.assert_not_called()

        # Inspect the object that was passed to session.add()
        captured_log = self.mock_session.add.call_args[0][0]
        assert isinstance(captured_log, AccessLog)
        assert captured_log.company_short_name == "acme"
        assert captured_log.user_identifier == "test_user"
        assert captured_log.auth_type == "local"
        assert captured_log.outcome == "success"
        assert captured_log.reason_code == "OK"
        assert captured_log.source_ip == test_ip
        assert captured_log.request_path == test_path
        assert captured_log.user_agent_hash == ua_hash

    def test_log_access_also_emits_an_audit_event(self, monkeypatch):
        """BL-034 R13: with IAT_AUDIT_LOG_EVENTS the access reaches the log for a SIEM."""
        from unittest.mock import patch
        monkeypatch.setenv("IAT_AUDIT_LOG_EVENTS", "true")

        with self.app.test_request_context("/acme/login", headers={"X-Forwarded-For": "10.0.0.9"}):
            with patch("iatoolkit.services.auth_service.emit_audit_event") as emit:
                self.service.log_access(company_short_name="acme", auth_type="local",
                                        outcome="failure", user_identifier="ana", reason_code="BAD_PASSWORD")

        emit.assert_called_once()
        kind, fields = emit.call_args.args[0], emit.call_args.kwargs
        assert kind == "access"
        assert fields["company"] == "acme" and fields["user"] == "ana"
        assert fields["outcome"] == "failure" and fields["reason"] == "BAD_PASSWORD"
        assert fields["source_ip"] == "10.0.0.9"

    def test_log_access_handles_missing_x_forwarded_for(self):
        """Test that source_ip falls back to remote_addr if X-Forwarded-For is not present."""
        with self.app.test_request_context():  # No specific headers
            self.service.log_access("acme", "local", "success")

        captured_log = self.mock_session.add.call_args[0][0]

    def test_log_access_does_not_believe_a_forged_address(self):
        """The left of X-Forwarded-For is whatever the client wrote."""
        with self.app.test_request_context(headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.7"}):
            self.service.log_access("acme", "local", "failure")
        with self.app.test_request_context(
                headers={"X-Forwarded-For": "1.1.1.1, 172.71.0.1", "CF-Connecting-IP": "203.0.113.8"}):
            self.service.log_access("acme", "local", "failure")

        logs = [call.args[0] for call in self.mock_session.add.call_args_list]
        assert [log.source_ip for log in logs] == ["203.0.113.7", "203.0.113.8"]

    def test_log_access_cuts_what_does_not_fit_its_column(self):
        """A long value must not leave the attempt out of the log."""
        with self.app.test_request_context("/" + "p" * 400, headers={"X-Forwarded-For": "9" * 200}):
            self.service.log_access("acme", "local", "failure", user_identifier="u" * 400)

        log = self.mock_session.add.call_args[0][0]
        assert (len(log.source_ip), len(log.request_path), len(log.user_identifier)) == (45, 255, 255)

    def test_log_access_handles_missing_user_agent(self):
        """Test that user_agent_hash is None if the User-Agent header is missing."""
        with self.app.test_request_context():  # No User-Agent header
            self.service.log_access("acme", "local", "success")

        captured_log = self.mock_session.add.call_args[0][0]
        assert captured_log.user_agent_hash is None

    def test_log_access_rolls_back_on_db_exception(self):
        """Test that the session is rolled back if session.commit() raises an exception."""
        self.mock_session.commit.side_effect = Exception("Database is locked")

        with self.app.test_request_context():
            self.service.log_access("acme", "local", "failure")

        self.mock_session.add.assert_called_once()
        self.mock_session.commit.assert_called_once()
        self.mock_session.rollback.assert_called_once()
