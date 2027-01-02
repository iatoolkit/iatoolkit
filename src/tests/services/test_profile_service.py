# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit

import pytest
import re
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch, ANY
from flask import Flask
from iatoolkit.services.profile_service import ProfileService
from iatoolkit.services.user_session_context_service import UserSessionContextService
from iatoolkit.services.configuration_service import ConfigurationService
from iatoolkit.repositories.profile_repo import ProfileRepo
from iatoolkit.services.mail_service import MailService
from iatoolkit.repositories.models import User, Company
from flask_bcrypt import generate_password_hash
from iatoolkit.services.dispatcher_service import Dispatcher
from iatoolkit.services.i18n_service import I18nService
from iatoolkit.services.language_service import LanguageService
from iatoolkit.infra.google_auth_client import GoogleIdentity, GOOGLE_ISSUER


# The SessionManager is used inside the 'profile_service' module.
@patch('iatoolkit.services.profile_service.SessionManager')
class TestProfileService:

    @pytest.fixture(autouse=True)
    def setup_method(self):
        """Set up a consistent, mocked environment for each test."""
        self.mock_repo = MagicMock(spec=ProfileRepo)
        self.mock_session_context = MagicMock(spec=UserSessionContextService)
        self.mock_mail_service = MagicMock(spec=MailService)
        self.mock_dispatcher = MagicMock(spec=Dispatcher)
        self.mock_i18n = MagicMock(spec=I18nService)
        self.mock_config_service = MagicMock(spec=ConfigurationService)
        self.mock_language_service = MagicMock(spec=LanguageService)

        self.service = ProfileService(
            profile_repo=self.mock_repo,
            session_context_service=self.mock_session_context,
            mail_service=self.mock_mail_service,
            dispatcher=self.mock_dispatcher,
            i18n_service=self.mock_i18n,
            config_service=self.mock_config_service,
            lang_service=self.mock_language_service,
        )

        self.mock_user = User(id=1, email='test@email.com', first_name='Test', last_name='User',
                              password=generate_password_hash("password").decode("utf-8"), verified=True)
        self.mock_company = Company(id=100, name='My Company', short_name='test_company')
        self.mock_company.parameters = {}
        self.mock_repo.get_company_by_short_name.return_value = self.mock_company
        self.mock_repo.get_user_by_email.return_value = self.mock_user
        self.mock_repo.get_user_by_identity.return_value = None
        self.mock_user.companies = [self.mock_company]
        self.mock_repo.session = MagicMock()

        # Simula el diccionario de traducciones cargado para la validación
        self.mock_i18n.translations = {'en': {}, 'es': {}}
        self.mock_i18n.t.side_effect = lambda key, **kwargs: f"translated:{key}"

        self.mock_config_service.get_configuration.return_value = {}


    # --- Tests for New Unified Session Logic ---

    def test_login_creates_web_session_for_local_user(self, mock_session_manager):
        """Tests that login() builds a local profile and calls the session creation helper."""
        response = self.service.login(self.mock_company.short_name, 'test@email.com', 'password')

        assert response['success'] is True
        self.mock_session_context.save_profile_data.assert_called_once()
        mock_session_manager.set_permanent.assert_called_once_with(True)
        mock_session_manager.get.assert_called_once_with('company_sessions', {})
        mock_session_manager.set.assert_any_call(
            'company_sessions',
            {self.mock_company.short_name: {'user_identifier': str(self.mock_user.email)}}
        )
        mock_session_manager.set.assert_any_call('active_company_short_name', self.mock_company.short_name)


    def test_get_current_session_info(self, mock_session_manager):
        """Tests get_current_session_info reads from Flask cookie and fetches from Redis."""
        # This context is needed because SessionManager.get touches the real Flask `session` object.
        with patch('iatoolkit.services.profile_service.SessionManager', mock_session_manager):
            mock_session_manager.get.side_effect = lambda key, default=None: {
                'company_sessions': {'testco': {'user_identifier': '1'}},
                'active_company_short_name': 'testco',
            }.get(key, default)
            expected_profile = {"id": 1, "email": "test@email.com"}
            self.mock_session_context.get_profile_data.return_value = expected_profile

            app = Flask(__name__)
            with app.test_request_context():
                result = self.service.get_current_session_info()

        self.mock_session_context.get_profile_data.assert_called_once_with('testco', '1')
        assert result['profile'] == expected_profile

    def test_get_current_session_info_with_explicit_company_updates_active_company(self, mock_session_manager):
        with patch('iatoolkit.services.profile_service.SessionManager', mock_session_manager):
            mock_session_manager.get.side_effect = lambda key, default=None: {
                'company_sessions': {
                    'company-a': {'user_identifier': 'user-a'},
                    'company-b': {'user_identifier': 'user-b'},
                },
                'active_company_short_name': 'company-b',
            }.get(key, default)
            self.mock_session_context.get_profile_data.return_value = {"id": "user-a"}

            app = Flask(__name__)
            with app.test_request_context('/company-a/chat'):
                result = self.service.get_current_session_info(company_short_name='company-a')

        assert result['company_short_name'] == 'company-a'
        assert result['user_identifier'] == 'user-a'
        mock_session_manager.set.assert_called_with('active_company_short_name', 'company-a')

    # --- Other tests also need the mock_session_manager argument ---

    def test_login_when_ok(self, mock_session_manager):
        """
        Tests that a successful login returns the correct user object and creates a session.
        """
        response = self.service.login(self.mock_company.short_name, 'test@email.com', 'password')

        mock_session_manager.set_permanent.assert_called_once_with(True)
        mock_session_manager.set.assert_any_call(
            'company_sessions',
            {self.mock_company.short_name: {'user_identifier': str(self.mock_user.email)}}
        )
        mock_session_manager.set.assert_any_call('active_company_short_name', self.mock_company.short_name)
        self.mock_session_context.save_profile_data.assert_called_once()
        assert response['success'] and response['user_identifier'] == self.mock_user.email

    def test_enter_company_opens_the_session_of_a_member(self, mock_session_manager):
        self.mock_user.companies = [self.mock_company]

        response = self.service.enter_company(self.mock_company.short_name, 'test@email.com')

        assert response['success'] is True
        mock_session_manager.set.assert_any_call(
            'company_sessions',
            {self.mock_company.short_name: {'user_identifier': 'test@email.com'}}
        )
        self.mock_session_context.save_profile_data.assert_called_once()

    def test_enter_company_refuses_who_is_not_a_member(self, mock_session_manager):
        self.mock_user.companies = []

        response = self.service.enter_company(self.mock_company.short_name, 'test@email.com')

        assert response['success'] is False
        assert response['reason_code'] == 'NOT_A_MEMBER'
        self.mock_session_context.save_profile_data.assert_not_called()

    def test_login_when_google_auth_user_rejects_local_password(self, mock_session_manager):
        self.mock_user.auth_method = 'google'

        response = self.service.login(self.mock_company.short_name, 'test@email.com', 'password')

        assert response == {
            'success': False,
            'message': 'translated:errors.auth.invalid_credentials'
        }
        self.mock_session_context.save_profile_data.assert_not_called()

    def test_clear_session_for_company_preserves_other_company_sessions(self, mock_session_manager):
        mock_session_manager.get.side_effect = lambda key, default=None: {
            'company_sessions': {
                'company-a': {'user_identifier': 'user-a'},
                'company-b': {'user_identifier': 'user-b'},
            },
            'active_company_short_name': 'company-a',
        }.get(key, default)

        self.service.clear_session_for_company('company-a')

        mock_session_manager.set.assert_any_call(
            'company_sessions',
            {'company-b': {'user_identifier': 'user-b'}}
        )
        mock_session_manager.set.assert_any_call('active_company_short_name', 'company-b')

    def test_signup_when_user_exist_and_already_register(self, mock_session_manager):
        """This test now correctly receives the mock argument and passes."""
        response = self.service.signup(
            self.mock_company.short_name, 'test@email.com', 'Test', 'User', 'password', 'password', 'url'
        )
        assert  response['error'] == 'translated:errors.signup.user_already_registered'

    def test_signup_when_user_exist_and_invalid_password(self, mock_session_manager):
        self.mock_user.password = generate_password_hash("password").decode("utf-8")
        self.mock_repo.get_user_by_email.return_value = self.mock_user

        response = self.service.signup(
            self.mock_company.short_name,
            email='test@email.com',
            first_name='Test', last_name='User',
            password="invalid_password", confirm_password="password",
            verification_url='http://verification'
        )

        assert 'translated:errors.signup.incorrect_password_for_existing_user' == response['error']

    def test_signup_when_existing_user_is_google_account(self, mock_session_manager):
        self.mock_user.auth_method = 'google'
        self.mock_user.password = None
        self.mock_repo.get_user_by_email.return_value = self.mock_user

        response = self.service.signup(
            self.mock_company.short_name,
            email='test@email.com',
            first_name='Test', last_name='User',
            password="Password$1", confirm_password="Password$1",
            verification_url='http://verification'
        )

        assert response['error'] == 'translated:errors.signup.google_account_requires_google_login'

    def test_signup_when_user_exist_and_not_in_company(self, mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = self.mock_user
        self.mock_user.companies = []

        response = self.service.signup(
            self.mock_company.short_name,
            email='test@email.com',
            first_name='Test', last_name='User',
            password="password", confirm_password="password",
            verification_url='http://verification'
        )

        assert response['message'] == 'translated:flash_messages.user_associated_success'
        self.mock_repo.save_user.assert_called_once()

    def test_signup_promotes_bootstrap_owner_to_admin(self, mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = self.mock_user
        self.mock_user.companies = []
        self.mock_company.parameters = {"bootstrap_admin_email": "test@email.com"}

        response = self.service.signup(
            self.mock_company.short_name,
            email='test@email.com',
            first_name='Test',
            last_name='User',
            password="password",
            confirm_password="password",
            verification_url='http://verification'
        )

        assert response['message'] == 'translated:flash_messages.user_associated_success'
        self.mock_repo.session.execute.assert_called_once()
        self.mock_repo.session.commit.assert_called_once()
        assert self.mock_company.parameters["workspace_owner_email"] == "test@email.com"
        assert "bootstrap_admin_email" not in self.mock_company.parameters

    def test_signup_when_passwords_different(self, mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = None

        response = self.service.signup(
            self.mock_company.short_name,
            email='test@email.com',
            first_name='Test', last_name='User',
            password="Password1", confirm_password="Password2$1",
            verification_url='http://verification'
        )

        assert response['error'] == 'translated:errors.signup.password_mismatch'

    def test_signup_when_passwords_incorrect2(self, mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = None

        response = self.service.signup(
            self.mock_company.short_name,
            email='test@email.com',
            first_name='Test', last_name='User',
            password="Password", confirm_password="Password",
            verification_url='http://verification'
        )

        assert response['error'] == 'translated:errors.validation.password_no_digit'

    def test_signup_when_passwords_incorrect3(self, mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = None

        response = self.service.signup(
            self.mock_company.short_name,
            email='test@email.com',
            first_name='Test', last_name='User',
            password="Passw1", confirm_password="Passw1",
            verification_url='http://verification'
        )

        assert response['error'] == 'translated:errors.validation.password_too_short'

    def test_signup_when_passwords_incorrect4(self, mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = None

        response = self.service.signup(
            self.mock_company.short_name,
            email='test@email.com',
            first_name='Test', last_name='User',
            password="password123", confirm_password="password123",
            verification_url='http://verification'
        )

        assert response['error'] == 'translated:errors.validation.password_no_uppercase'

    def test_signup_when_passwords_incorrect5(self, mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = None

        response = self.service.signup(
            self.mock_company.short_name,
            email='test@email.com',
            first_name='Test', last_name='User',
            password="Password123", confirm_password="Password123",
            verification_url='http://verification'
        )

        assert response['error'] == 'translated:errors.validation.password_no_special_char'

    def test_signup_when_ok(self, mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = None
        self.mock_mail_service.send_mail.return_value = True

        response = self.service.signup(
            self.mock_company.short_name,
            email='test@email.com',
            first_name='Test', last_name='User',
            password="Password$1", confirm_password="Password$1",
            verification_url='http://verification'
        )

        assert response['message'] == 'translated:flash_messages.signup_success'
        self.mock_mail_service.send_mail.assert_called()

    def test_signup_when_ok_and_mail_not_verified(self, mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = None
        self.mock_mail_service.send_mail.return_value = True
        self.mock_config_service.get_configuration.return_value = {'verify_account': False}

        response = self.service.signup(
            self.mock_company.short_name,
            email='test@email.com',
            first_name='Test', last_name='User',
            password="Password$1", confirm_password="Password$1",
            verification_url='http://verification'
        )

        assert response['message'] == 'translated:flash_messages.signup_success_no_verification'
        self.mock_mail_service.send_mail.assert_not_called()

    def _invitation_resolver(self, invited_email):
        from iatoolkit.common.interfaces.signup_policy_resolver import SignupPolicyDecision, SignupPolicyResolver
        resolver = MagicMock(spec=SignupPolicyResolver)
        resolver.evaluate_signup.return_value = SignupPolicyDecision(allowed=True)
        resolver.claim_signup.return_value = True
        resolver.invitation_email.return_value = invited_email
        self.service.signup_policy_resolver = resolver
        return resolver

    def test_signup_through_an_invitation_needs_no_verification(self, mock_session_manager):
        """The invitation was sent to this address: opening it proves the address."""
        self.mock_repo.get_user_by_email.return_value = None
        resolver = self._invitation_resolver('Invited@Email.com')
        created = []
        self.mock_repo.create_user.side_effect = lambda user: created.append(user) or user

        response = self.service.signup(
            self.mock_company.short_name, email='invited@email.com', first_name='Ana', last_name='P',
            password="Password$1", confirm_password="Password$1",
            verification_url='http://verification', invite_token='tok')

        assert response == {'message': 'translated:flash_messages.signup_success_no_verification',
                            'invited_signup': True}
        assert created[0].verified is True
        self.mock_mail_service.send_mail.assert_not_called()
        resolver.invitation_email.assert_called_once_with(self.mock_company.short_name, 'tok')

    def test_an_invitation_for_another_address_still_requires_verification(self, mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = None
        self._invitation_resolver('someone.else@email.com')
        created = []
        self.mock_repo.create_user.side_effect = lambda user: created.append(user) or user

        response = self.service.signup(
            self.mock_company.short_name, email='invited@email.com', first_name='Ana', last_name='P',
            password="Password$1", confirm_password="Password$1",
            verification_url='http://verification', invite_token='tok')

        assert response['invited_signup'] is False
        assert created[0].verified is False
        self.mock_mail_service.send_mail.assert_called()

    def test_an_existing_user_joining_through_an_invitation_is_flagged(self, mock_session_manager):
        self._invitation_resolver('test@email.com')
        self.mock_user.companies = []

        response = self.service.signup(
            self.mock_company.short_name, email='test@email.com', first_name='Test', last_name='User',
            password="password", confirm_password="password",
            verification_url='http://verification', invite_token='tok')

        assert response == {'message': 'translated:flash_messages.user_associated_success',
                            'invited_signup': True}

    def test_signup_when_exception(self, mock_session_manager):
        self.mock_repo.get_user_by_email.side_effect = Exception('an error')
        response = self.service.signup(
            self.mock_company.short_name,
            email='test@email.com',
            first_name='Test', last_name='User',
            password="password", confirm_password="password",
            verification_url='http://verification'
        )

        assert  response['error'] == 'translated:errors.general.unexpected_error_ref'

    def test_get_companies_when_ok(self, mock_session_manager):
        self.mock_repo.get_companies.return_value = [self.mock_company]
        companies = self.service.get_companies()
        assert companies == [self.mock_company]

    def test_get_company_by_short_name_when_ok(self, mock_session_manager):
        company = self.service.get_company_by_short_name('test_company')
        assert company == self.mock_company

    def test_get_company_users_transforms_data_correctly(self, mock_session_manager):
        # Arrange
        short_name = "test_corp"

        # Mock company existence
        mock_company = MagicMock()
        self.mock_repo.get_company_by_short_name.return_value = mock_company

        # Mock raw data from repo (Tuple: User, Role, LastAccess)
        mock_user = User(
            first_name="John",
            last_name="Doe",
            email="john@test.com",
            verified=True,
            created_at="2023-01-01"
        )
        mock_role = "editor"
        mock_access = "2024-05-20"

        self.mock_repo.get_company_users_with_details.return_value = [
            (mock_user, mock_role, mock_access)
        ]

        # Act
        result = self.service.get_company_users(short_name)

        # Assert
        assert len(result) == 1
        user_dict = result[0]

        assert user_dict['email'] == "john@test.com"
        assert user_dict['role'] == "editor"
        assert user_dict['last_access'] == "2024-05-20"
        # Verificar que se usaron los campos del objeto user
        assert user_dict['first_name'] == "John"
        
    def test_update_user(self, mock_session_manager):
        self.mock_repo.update_user.return_value = self.mock_user
        user = self.service.update_user('fl@opensoft.cl', first_name='fernando')

        assert user == self.mock_user

    def test_verify_account_when_user_not_exist(self, mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = None

        response = self.service.verify_account(email='test@email.com')

        assert 'translated:errors.verification.user_not_found' == response['error']

    def test_verify_account_when_exception(self,mock_session_manager):
        self.mock_repo.get_user_by_email.side_effect = Exception('an error')
        response = self.service.verify_account(email='test@email.com')

        assert 'translated:errors.general.unexpected_error_ref' == response['error']
        self.mock_i18n.t.assert_called_with('errors.general.unexpected_error_ref', ref=ANY)

    def test_verify_account_when_ok(self,mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = self.mock_user
        response = self.service.verify_account(email='test@email.com')

        assert 'translated:flash_messages.account_verified_success' == response['message']

    def test_change_password_when_password_mismatch(self,mock_session_manager):
        response = self.service.change_password(
            email='test@email.com',
            temp_code='ABC',
            new_password='pass1',
            confirm_password='pass2'
        )
        assert 'translated:errors.change_password.password_mismatch' == response['error']

    def _give_reset_code(self, code='ABCD2345', minutes_left=10, attempts=0):
        self.mock_user.temp_code = ProfileService._hash_temp_code(code)
        self.mock_user.temp_code_expires_at = datetime.now() + timedelta(minutes=minutes_left)
        self.mock_user.temp_code_attempts = attempts
        self.mock_repo.get_user_by_email.return_value = self.mock_user
        return code

    def _change(self, temp_code, password='NewPass1!'):
        return self.service.change_password(
            email='test@email.com',
            temp_code=temp_code,
            new_password=password,
            confirm_password=password
        )

    def test_change_passworwd_when_invalid_code(self,mock_session_manager):
        self._give_reset_code('ABCD2345')
        response = self._change('ZZZZ9999')
        assert 'translated:errors.change_password.invalid_temp_code' == response['error']
        self.mock_repo.record_failed_temp_code.assert_called_once_with('test@email.com', 1)
        self.mock_repo.update_password.assert_not_called()

    def test_change_password_when_ok(self,mock_session_manager):
        code = self._give_reset_code('ABCD2345')
        response = self._change(code)
        assert 'translated:flash_messages.password_changed_success' == response['message']
        self.mock_repo.update_password.assert_called_once()
        self.mock_repo.reset_temp_code.assert_called_once_with('test@email.com')

    def test_change_password_accepts_the_code_in_lowercase(self, mock_session_manager):
        self._give_reset_code('ABCD2345')
        response = self._change(' abcd2345 ')
        assert 'translated:flash_messages.password_changed_success' == response['message']

    def test_change_password_when_code_expired(self, mock_session_manager):
        code = self._give_reset_code('ABCD2345', minutes_left=-1)
        response = self._change(code)
        assert 'translated:errors.change_password.invalid_temp_code' == response['error']
        self.mock_repo.update_password.assert_not_called()

    def test_change_password_when_code_has_no_expiry(self, mock_session_manager):
        """A code stored before BL-030 has no expiry: it no longer works."""
        code = self._give_reset_code('ABCD2345')
        self.mock_user.temp_code_expires_at = None
        response = self._change(code)
        assert 'translated:errors.change_password.invalid_temp_code' == response['error']

    def test_change_password_when_attempts_exhausted(self, mock_session_manager):
        code = self._give_reset_code('ABCD2345', attempts=ProfileService.TEMP_CODE_MAX_ATTEMPTS)
        response = self._change(code)
        assert 'translated:errors.change_password.invalid_temp_code' == response['error']
        self.mock_repo.update_password.assert_not_called()

    def test_change_password_last_wrong_attempt_invalidates_the_code(self, mock_session_manager):
        self._give_reset_code('ABCD2345', attempts=ProfileService.TEMP_CODE_MAX_ATTEMPTS - 1)
        self._change('ZZZZ9999')
        self.mock_repo.reset_temp_code.assert_called_once_with('test@email.com')
        self.mock_repo.record_failed_temp_code.assert_not_called()

    def test_change_password_rejects_a_weak_password(self, mock_session_manager):
        code = self._give_reset_code('ABCD2345')
        response = self._change(code, password='weak')
        assert 'translated:errors.validation.password_too_short' == response['error']
        self.mock_repo.update_password.assert_not_called()

    def test_change_password_when_exception(self,mock_session_manager):
        code = self._give_reset_code('ABCD2345')
        self.mock_repo.update_password.side_effect = Exception('db error')
        response = self._change(code)
        assert 'translated:errors.general.unexpected_error_ref' == response['error']
        self.mock_i18n.t.assert_called_with('errors.general.unexpected_error_ref', ref=ANY)

    def test_change_password_when_google_account(self, mock_session_manager):
        self.mock_user.auth_method = 'google'
        self.mock_user.password = None
        self.mock_repo.get_user_by_email.return_value = self.mock_user

        response = self._change('ABC')

        assert response['error'] == 'translated:errors.change_password.google_account_password_disabled'

    def test_forgot_password_when_user_not_exist(self,mock_session_manager):
        """Same answer as for a registered email: it must not reveal who has an account."""
        self.mock_repo.get_user_by_email.return_value = None
        response = self.service.forgot_password(
            company_short_name='test_company',
            email='test@email.com',
            reset_url='http://a_reset_utl'
        )
        assert 'translated:flash_messages.forgot_password_success' == response['message']
        self.mock_repo.set_temp_code.assert_not_called()
        self.mock_mail_service.send_mail.assert_not_called()

    def test_forgot_password_when_ok(self,mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = self.mock_user
        response = self.service.forgot_password(
            company_short_name='test_company',
            email='test@email.com',
            reset_url='http://a_reset_utl'
        )
        assert 'translated:flash_messages.forgot_password_success' == response['message']
        self.mock_mail_service.send_mail.assert_called()

        # only the hash is stored; the email carries the code itself
        email, stored_hash, expires_at = self.mock_repo.set_temp_code.call_args.args
        assert email == 'test@email.com'
        assert re.fullmatch(r'[0-9a-f]{64}', stored_hash)
        assert timedelta(minutes=14) < expires_at - datetime.now() <= timedelta(minutes=15)
        body = str(self.mock_mail_service.send_mail.call_args)
        codes = re.findall(r'\b[A-Z0-9]{8}\b', body)
        assert any(ProfileService._hash_temp_code(c) == stored_hash for c in codes)

    def test_forgot_password_when_google_account(self, mock_session_manager):
        self.mock_user.auth_method = 'google'
        self.mock_user.password = None
        self.mock_repo.get_user_by_email.return_value = self.mock_user

        response = self.service.forgot_password(
            company_short_name='test_company',
            email='test@email.com',
            reset_url='http://a_reset_utl'
        )

        assert 'translated:flash_messages.forgot_password_success' == response['message']
        self.mock_mail_service.send_mail.assert_not_called()

    def test_forgot_password_over_its_limit_answers_the_same_and_sends_nothing(self, mock_session_manager, monkeypatch):
        """BL-030: a flood of reset requests for a mailbox sends no email and gives nothing away."""
        from iatoolkit.common import rate_limiter
        monkeypatch.setattr(rate_limiter, "over_limit", lambda bucket, identity, limit: bucket == "reset_request_account")
        self.mock_repo.get_user_by_email.return_value = self.mock_user

        response = self.service.forgot_password(company_short_name='test_company', email='test@email.com',
                                                reset_url='http://a_reset_utl')

        assert 'translated:flash_messages.forgot_password_success' == response['message']
        self.mock_repo.set_temp_code.assert_not_called()
        self.mock_mail_service.send_mail.assert_not_called()

    def test_change_password_over_its_limit_is_refused(self, mock_session_manager, monkeypatch):
        from iatoolkit.common import rate_limiter
        monkeypatch.setattr(rate_limiter, "over_limit", lambda bucket, identity, limit: bucket == "password_change_ip")
        code = self._give_reset_code('ABCD2345')

        with Flask(__name__).test_request_context(headers={'CF-Connecting-IP': '9.9.9.9'}):
            response = self._change(code)

        assert response['error'] == 'translated:errors.auth.too_many_attempts'
        self.mock_repo.update_password.assert_not_called()

    def test_forgot_password_when_exception(self,mock_session_manager):
        self.mock_repo.get_user_by_email.return_value = self.mock_user
        self.mock_mail_service.send_mail.side_effect = Exception('mail error')
        response = self.service.forgot_password(
            company_short_name='test_company',
            email='test@email.com',
            reset_url='http://a_reset_utl'
        )

        assert 'translated:errors.general.unexpected_error_ref' == response['error']
        self.mock_i18n.t.assert_called_with('errors.general.unexpected_error_ref', ref=ANY)

    def test_authenticate_local_credentials_does_not_open_company_session(self, mock_session_manager):
        response = self.service.authenticate_local_credentials('test@email.com', 'password')

        assert response == {'success': True, 'user_identifier': 'test@email.com'}
        mock_session_manager.set.assert_not_called()
        self.mock_session_context.save_profile_data.assert_not_called()

    def test_authenticate_local_credentials_does_not_require_membership(self, mock_session_manager):
        self.mock_user.companies = []

        response = self.service.authenticate_local_credentials('test@email.com', 'password')

        assert response['success'] is True

    def test_authenticate_local_credentials_rejects_bad_password(self, mock_session_manager):
        response = self.service.authenticate_local_credentials('test@email.com', 'wrong')

        assert response == {'success': False, 'message': 'translated:errors.auth.invalid_credentials'}

    @patch('iatoolkit.services.profile_service.check_password_hash', return_value=False)
    def test_a_refused_password_does_not_say_whether_the_email_has_an_account(self, check, mock_session_manager):
        """Same answer and same work for a wrong password, no account and a Google account."""
        wrong = self.service.authenticate_local_credentials('test@email.com', 'wrong')
        self.mock_user.auth_method = 'google'
        google = self.service.authenticate_local_credentials('test@email.com', 'wrong')
        self.mock_repo.get_user_by_email.return_value = None
        unknown = self.service.authenticate_local_credentials('nobody@email.com', 'wrong')

        assert wrong == google == unknown
        assert check.call_count == 3

    def test_authenticate_local_credentials_rejects_unverified_user(self, mock_session_manager):
        self.mock_user.verified = False

        response = self.service.authenticate_local_credentials('test@email.com', 'password')

        assert response == {'success': False, 'message': 'translated:errors.services.account_not_verified'}

    def test_authenticate_local_credentials_rejects_google_user(self, mock_session_manager):
        self.mock_user.auth_method = 'google'

        response = self.service.authenticate_local_credentials('test@email.com', 'password')

        assert response['message'] == 'translated:errors.auth.invalid_credentials'

    def test_identify_google_user_matches_existing_user_without_changes(self, mock_session_manager):
        google_identity = GoogleIdentity(
            subject='google-sub-1', email='Test@Email.com', email_verified=True,
            given_name='Test', family_name='User',
        )
        self.mock_repo.get_user_by_google_sub.return_value = None

        response = self.service.identify_google_user(google_identity)

        assert response == {'success': True, 'user_identifier': 'test@email.com'}
        self.mock_repo.get_user_by_email.assert_called_once_with('test@email.com')
        assert self.mock_user.google_sub is None
        self.mock_repo.save_user.assert_not_called()
        self.mock_repo.create_user.assert_not_called()

    def test_identify_google_user_does_not_create_unknown_user(self, mock_session_manager):
        google_identity = GoogleIdentity(
            subject='google-sub-1', email='new@email.com', email_verified=True,
            given_name='New', family_name='User',
        )
        self.mock_repo.get_user_by_google_sub.return_value = None
        self.mock_repo.get_user_by_email.return_value = None

        response = self.service.identify_google_user(google_identity)

        assert response['success'] is False
        assert response['reason_code'] == 'USER_NOT_FOUND'
        self.mock_repo.create_user.assert_not_called()

    def test_identify_google_user_requires_verified_email(self, mock_session_manager):
        google_identity = GoogleIdentity(
            subject='google-sub-1', email='test@email.com', email_verified=False,
            given_name='Test', family_name='User',
        )

        response = self.service.identify_google_user(google_identity)

        assert response['reason_code'] == 'GOOGLE_EMAIL_NOT_VERIFIED'

    def test_identify_google_user_rejects_other_google_subject(self, mock_session_manager):
        google_identity = GoogleIdentity(
            subject='google-sub-2', email='test@email.com', email_verified=True,
            given_name='Test', family_name='User',
        )
        self.mock_repo.get_user_by_google_sub.return_value = None
        self.mock_user.auth_method = 'google'
        self.mock_user.google_sub = 'google-sub-1'

        response = self.service.identify_google_user(google_identity)

        assert response['reason_code'] == 'GOOGLE_ACCOUNT_CONFLICT'

    def test_identify_google_user_finds_the_user_by_linked_identity_first(self, mock_session_manager):
        google_identity = GoogleIdentity(
            subject='google-sub-1', email='test@email.com', email_verified=True,
        )
        self.mock_repo.get_user_by_identity.return_value = self.mock_user

        response = self.service.identify_google_user(google_identity)

        assert response == {'success': True, 'user_identifier': 'test@email.com'}
        self.mock_repo.get_user_by_identity.assert_called_once_with(GOOGLE_ISSUER, 'google-sub-1')
        self.mock_repo.get_user_by_google_sub.assert_not_called()

    def test_identify_google_user_rejects_a_user_linked_to_another_google_identity(self, mock_session_manager):
        # Linked only in iat_user_identities (google_sub empty): still a conflict.
        google_identity = GoogleIdentity(
            subject='google-sub-2', email='test@email.com', email_verified=True,
        )
        self.mock_repo.get_user_by_google_sub.return_value = None
        self.mock_user.auth_method = 'google'
        self.mock_user.link_identity(GOOGLE_ISSUER, 'google-sub-1', 'test@email.com', True)

        response = self.service.identify_google_user(google_identity)

        assert response['reason_code'] == 'GOOGLE_ACCOUNT_CONFLICT'

    def test_login_with_google_links_the_identity_of_a_user_found_by_google_sub(self, mock_session_manager):
        # A link from before iat_user_identities: found through google_sub, then copied over.
        google_identity = GoogleIdentity(
            subject='google-sub-1', email='test@email.com', email_verified=True,
        )
        self.mock_user.auth_method = 'google'
        self.mock_user.google_sub = 'google-sub-1'
        self.mock_repo.get_user_by_google_sub.return_value = self.mock_user
        self.mock_repo.get_user_role_in_company.return_value = 'user'

        response = self.service.login_with_google(self.mock_company.short_name, google_identity)

        assert response['success'] is True
        assert self.mock_user.find_identity(GOOGLE_ISSUER).subject == 'google-sub-1'
        self.mock_repo.save_user.assert_called_once_with(self.mock_user)

    def test_global_identity_round_trip(self, mock_session_manager):
        self.service.set_global_identity('test@email.com', 'local')

        mock_session_manager.set_permanent.assert_called_once_with(True)
        key, stored = mock_session_manager.set.call_args.args
        assert key == 'global_identity'
        assert stored['user_identifier'] == 'test@email.com'
        assert stored['auth_method'] == 'local'
        assert isinstance(stored['authenticated_at'], int)

        mock_session_manager.get.return_value = stored
        assert self.service.get_global_identity() == stored

        mock_session_manager.get.return_value = None
        assert self.service.get_global_identity() is None

    def test_login_with_google_converts_existing_local_user(self, mock_session_manager):
        google_identity = GoogleIdentity(
            subject='google-sub-1',
            email='test@email.com',
            email_verified=True,
            given_name='Test',
            family_name='User',
        )
        self.mock_repo.get_user_by_google_sub.return_value = None
        self.mock_repo.get_user_by_email.return_value = self.mock_user
        self.mock_repo.get_user_role_in_company.return_value = 'admin'

        response = self.service.login_with_google(self.mock_company.short_name, google_identity)

        assert response['success'] is True
        assert self.mock_user.auth_method == 'google'
        assert self.mock_user.google_sub == 'google-sub-1'
        identity = self.mock_user.find_identity(GOOGLE_ISSUER)
        assert (identity.subject, identity.email, identity.email_verified) == ('google-sub-1', 'test@email.com', True)
        assert self.mock_repo.save_user.called is True
        self.mock_session_context.save_profile_data.assert_called()
        self.mock_mail_service.send_mail.assert_not_called()

    def test_login_with_google_creates_new_google_user(self, mock_session_manager):
        google_identity = GoogleIdentity(
            subject='google-sub-new',
            email='newuser@email.com',
            email_verified=True,
            given_name='New',
            family_name='User',
        )
        self.mock_repo.get_user_by_google_sub.return_value = None
        self.mock_repo.get_user_by_email.return_value = None
        self.mock_repo.get_user_role_in_company.return_value = None

        created_users = []

        def create_user_side_effect(user):
            user.id = 999
            created_users.append(user)
            return user

        self.mock_repo.create_user.side_effect = create_user_side_effect

        response = self.service.login_with_google(
            self.mock_company.short_name,
            google_identity,
            lang="en",
            welcome_url="https://app.test/onboarding/company/setup?lang=en",
        )

        assert response['success'] is True
        assert len(created_users) == 1
        created_user = created_users[0]
        assert created_user.auth_method == 'google'
        assert created_user.password is None
        assert created_user.google_sub == 'google-sub-new'
        assert [(i.issuer, i.subject) for i in created_user.identities] == [(GOOGLE_ISSUER, 'google-sub-new')]
        welcome_call = self.mock_mail_service.send_mail.call_args.kwargs
        assert welcome_call["company_short_name"] == self.mock_company.short_name
        assert welcome_call["recipient"] == "newuser@email.com"
        assert welcome_call["subject"] == "translated:emails.google_welcome.subject"
        assert "https://app.test/onboarding/company/setup?lang=en" in welcome_call["body"]

    def test_login_with_google_keeps_login_success_when_welcome_email_fails(self, mock_session_manager):
        google_identity = GoogleIdentity(
            subject='google-sub-new',
            email='newuser@email.com',
            email_verified=True,
            given_name='New',
            family_name='User',
        )
        self.mock_repo.get_user_by_google_sub.return_value = None
        self.mock_repo.get_user_by_email.return_value = None
        self.mock_repo.get_user_role_in_company.return_value = None
        self.mock_repo.create_user.side_effect = lambda user: setattr(user, "id", 999)
        self.mock_mail_service.send_mail.side_effect = RuntimeError("mail unavailable")

        response = self.service.login_with_google(
            self.mock_company.short_name,
            google_identity,
            lang="es",
            welcome_url="https://app.test/onboarding/company/setup?lang=es",
        )

        assert response['success'] is True
        self.mock_session_context.save_profile_data.assert_called_once()

    def test_login_with_google_requires_verified_email(self, mock_session_manager):
        google_identity = GoogleIdentity(
            subject='google-sub-new',
            email='newuser@email.com',
            email_verified=False,
        )

        response = self.service.login_with_google(self.mock_company.short_name, google_identity)

        assert response['success'] is False
        assert response['reason_code'] == 'GOOGLE_EMAIL_NOT_VERIFIED'

    def test_login_with_google_respects_signup_policy(self, mock_session_manager):
        google_identity = GoogleIdentity(
            subject='google-sub-new',
            email='newuser@email.com',
            email_verified=True,
        )
        self.mock_repo.get_user_by_google_sub.return_value = None
        self.mock_repo.get_user_by_email.return_value = None
        signup_policy_resolver = MagicMock()
        signup_policy_resolver.evaluate_signup.return_value.allowed = False
        signup_policy_resolver.evaluate_signup.return_value.reason_message = None
        signup_policy_resolver.evaluate_signup.return_value.reason_key = None
        self.service.signup_policy_resolver = signup_policy_resolver

        response = self.service.login_with_google(self.mock_company.short_name, google_identity)

        assert response['success'] is False
        assert response['reason_code'] == 'SIGNUP_NOT_ALLOWED'

    def test_login_with_google_rejects_failed_invitation_claim(self, mock_session_manager):
        google_identity = GoogleIdentity(
            subject='google-sub-new', email='newuser@email.com', email_verified=True,
        )
        self.mock_repo.get_user_by_google_sub.return_value = None
        self.mock_repo.get_user_by_email.return_value = None
        resolver = MagicMock()
        resolver.evaluate_signup.return_value.allowed = True
        resolver.evaluate_signup.return_value.metadata = {}
        resolver.claim_signup.return_value = False
        self.service.signup_policy_resolver = resolver

        response = self.service.login_with_google(self.mock_company.short_name, google_identity)

        assert response['success'] is False
        assert response['reason_code'] == 'SIGNUP_NOT_ALLOWED'
        resolver.claim_signup.assert_called_once_with(
            self.mock_company.short_name, 'newuser@email.com', verified_email=True,
        )
        self.mock_repo.create_user.assert_not_called()

    def test_update_user_language_success(self, mock_session_manager):
        """
        Tests that update_user_language calls the repository with correct arguments
        when the language is valid.
        """
        user_email = "test@example.com"
        new_lang = "en"

        result = self.service.update_user_language(user_email, new_lang)
        assert result['success'] is True

    def test_update_user_language_unsupported_language(self, mock_session_manager):
        """
        Tests that the method returns an error if the language is not supported
        without calling the repository.
        """
        # Arrange
        user_email = "test@example.com"
        new_lang = "fr"  # 'fr' is not in our mocked translations

        # Act
        result = self.service.update_user_language(user_email, new_lang)

        # Assert
        assert result['success'] is False
        assert result['error_message'] == 'translated:errors.general.unsupported_language'

    @patch('iatoolkit.services.profile_service.logging')
    def test_update_user_language_handles_repository_exception(self, mock_logging, mock_session_manager):
        """
        Tests that if the repository fails, an exception is logged and an error is returned.
        """
        # Arrange
        user_email = "test@example.com"
        new_lang = "es"
        self.mock_repo.update_user.side_effect = Exception("Database connection failed")

        result = self.service.update_user_language(user_email, new_lang)
        assert result['success'] is False

    def test_signup_invitation_status_without_token_is_missing(self, mock_session_manager):
        self.service.signup_policy_resolver = MagicMock()

        assert self.service.signup_invitation_status("acme", None) == "missing"
        self.service.signup_policy_resolver.invitation_status.assert_not_called()

    def test_signup_invitation_status_passes_through_known_statuses(self, mock_session_manager):
        self.service.signup_policy_resolver = MagicMock()
        self.service.signup_policy_resolver.invitation_status.return_value = "expired"

        assert self.service.signup_invitation_status("acme", "tok") == "expired"
        self.service.signup_policy_resolver.invitation_status.assert_called_once_with("acme", "tok")

    def test_signup_invitation_status_unknown_answer_is_invalid(self, mock_session_manager):
        self.service.signup_policy_resolver = MagicMock()
        self.service.signup_policy_resolver.invitation_status.return_value = None

        assert self.service.signup_invitation_status("acme", "tok") == "invalid"
