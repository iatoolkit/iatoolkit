# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

import pytest
from flask import Flask, url_for, get_flashed_messages
from unittest.mock import MagicMock, patch
from iatoolkit.services.profile_service import ProfileService
from iatoolkit.services.branding_service import BrandingService
from iatoolkit.services.i18n_service import I18nService
from iatoolkit.services.signup_guard_service import SignupGuardService
from iatoolkit.views.signup_view import SignupView
from iatoolkit.repositories.models import Company
import os


class TestSignupView:
    @classmethod
    def setup_class(cls):
        cls.patcher = patch.dict(os.environ, {"IATOOLKIT_SECRET_KEY": "mocked_verif_key"})
        cls.patcher.start()

    @classmethod
    def teardown_class(cls):
        cls.patcher.stop()

    @staticmethod
    def create_app():
        """Configura la aplicación Flask para pruebas."""
        app = Flask(__name__)
        app.config['SECRET_KEY'] = 'test-secret-key'
        app.testing = True
        return app

    @pytest.fixture(autouse=True)
    def setup(self):
        """Configura el cliente y los mocks antes de cada test."""
        self.app = self.create_app()
        self.client = self.app.test_client()
        self.profile_service = MagicMock(spec=ProfileService)
        self.branding_service = MagicMock(spec=BrandingService)
        self.i8n_service = MagicMock(spec=I18nService)
        self.signup_guard_service = MagicMock(spec=SignupGuardService)
        self.signup_guard_service.issue_form_token.return_value = 'form-token'
        self.signup_guard_service.check.return_value = None
        self.signup_guard_service.client_ip.return_value = '203.0.113.7'
        self.auth_service = MagicMock()

        self.test_company = Company(id=1, name="Empresa de Prueba", short_name="test_company")
        self.profile_service.get_company_by_short_name.return_value = self.test_company
        self.branding_service.get_company_branding.return_value = {"name": "Empresa de Prueba"}

        self.i8n_service.t.side_effect = lambda key, **kwargs: f"translated:{key}"

        # Registrar la vista
        view = SignupView.as_view("signup",
                                  profile_service=self.profile_service,
                                  branding_service=self.branding_service,
                                  i18n_service=self.i8n_service,
                                  signup_guard_service=self.signup_guard_service,
                                  auth_service=self.auth_service,)
        self.app.add_url_rule("/<string:company_short_name>/signup", view_func=view, methods=["GET", "POST"])

        # --- CORRECCIÓN: Añadir rutas dummy con los endpoints correctos ---
        @self.app.route("/<string:company_short_name>/home.html", endpoint="home")
        def dummy_home(company_short_name):
            return "Página Home", 200

        @self.app.route("/<string:company_short_name>/finalize", endpoint="finalize_no_token")
        def dummy_finalize(company_short_name):
            return "Chat", 200

        @self.app.route("/<string:company_short_name>/verify/<token>", endpoint="verify_account")
        def dummy_verify_account(company_short_name, token):
            return "Página de verificación", 200

    @patch("iatoolkit.views.signup_view.render_template")
    def test_get_when_invalid_company(self, mock_render):
        self.profile_service.get_company_by_short_name.return_value = None
        response = self.client.get("/test_company/signup")

        assert response.status_code == 404
        mock_render.assert_called_once()

    @patch("iatoolkit.views.signup_view.render_template")
    def test_post_when_invalid_company(self, mock_render):
        self.profile_service.get_company_by_short_name.return_value = None
        response = self.client.post("/test_company/signup", data={})

        assert response.status_code == 404
        mock_render.assert_called_once()

    @patch("iatoolkit.views.signup_view.render_template")
    def test_get_signup_page(self, mock_render_template):
        mock_render_template.return_value = "<html></html>"
        response = self.client.get("/test_company/signup")

        assert response.status_code == 200
        mock_render_template.assert_called_once_with(
            'signup.html',
            company_short_name='test_company',
            branding=self.branding_service.get_company_branding.return_value,
            demo=None,
            lang='en',
            form_token='form-token',
        )

    @patch("iatoolkit.views.signup_view.render_template")
    def test_invitation_only_signup_without_token_shows_invitation_page(self, mock_render_template):
        mock_render_template.return_value = "<html></html>"
        self.profile_service.signup_invitation_context.return_value = (True, None)
        self.profile_service.signup_invitation_status.return_value = "missing"

        response = self.client.get("/test_company/signup?lang=es")

        assert response.status_code == 403
        assert response.headers['Cache-Control'] == 'no-store'
        assert response.headers['Referrer-Policy'] == 'no-referrer'
        self.profile_service.signup_invitation_status.assert_called_once_with('test_company', None)
        mock_render_template.assert_called_once_with(
            'invitation_invalid.html',
            company_short_name='test_company',
            branding=self.branding_service.get_company_branding.return_value,
            lang='es',
            status='missing',
            company_name='Empresa de Prueba',
        )

    @pytest.mark.parametrize("status", ["expired", "used", "superseded", "revoked", "invalid"])
    @patch("iatoolkit.views.signup_view.render_template")
    def test_unusable_invitation_link_names_the_reason(self, mock_render_template, status):
        mock_render_template.return_value = "<html></html>"
        self.profile_service.signup_invitation_context.return_value = (True, None)
        self.profile_service.signup_invitation_status.return_value = status

        response = self.client.get("/test_company/signup?invite_token=old")

        assert response.status_code == 403
        self.profile_service.signup_invitation_status.assert_called_once_with('test_company', 'old')
        assert mock_render_template.call_args.args == ('invitation_invalid.html',)
        assert mock_render_template.call_args.kwargs['status'] == status

    @patch("iatoolkit.views.signup_view.render_template")
    def test_pending_status_without_email_is_treated_as_invalid(self, mock_render_template):
        mock_render_template.return_value = "<html></html>"
        self.profile_service.signup_invitation_context.return_value = (True, None)
        self.profile_service.signup_invitation_status.return_value = "pending"

        self.client.get("/test_company/signup?invite_token=race")

        assert mock_render_template.call_args.kwargs['status'] == 'invalid'

    @patch("iatoolkit.views.signup_view.render_template")
    def test_invitation_link_prefills_invited_email(self, mock_render_template):
        mock_render_template.return_value = "<html></html>"
        self.profile_service.signup_invitation_context.return_value = (
            True, 'invited@example.com',
        )

        response = self.client.get("/test_company/signup?invite_token=secret")

        assert response.status_code == 200
        assert mock_render_template.call_args.kwargs['invite_token'] == 'secret'
        assert mock_render_template.call_args.kwargs['invited_email'] == 'invited@example.com'

    @patch("iatoolkit.views.signup_view.render_template")
    def test_post_with_error(self, mock_render_template):
        mock_render_template.return_value = "<html></html>"
        self.profile_service.signup.return_value = {'error': 'El usuario ya existe'}
        form_data = {
            "first_name": "Juan", "last_name": "Perez", "email": "test@email.com",
            "password": "password123", "confirm_password": "password123"
        }

        response = self.client.post("/test_company/signup", data=form_data)

        assert response.status_code == 400
        mock_render_template.assert_called_once_with(
            'signup.html',
            company_short_name='test_company',
            branding=self.branding_service.get_company_branding.return_value,
            demo=None,
            form_data=form_data,
            form_token='form-token',
            lang=None
        )

    @patch("iatoolkit.views.signup_view.URLSafeTimedSerializer")
    def test_post_when_ok(self, mock_serializer_class):
        success_message = "¡Cuenta creada! Revisa tu correo para verificarla."
        mock_serializer_class.return_value.dumps.return_value = 'some-secure-token'
        self.profile_service.signup.return_value = {"message": success_message}

        with self.app.test_request_context():
            expected_redirect_url = url_for('home', company_short_name='test_company')

            with self.client:
                response = self.client.post("/test_company/signup", data={
                    "first_name": "Juan", "last_name": "Perez", "email": "juan@email.com",
                    "password": "password123", "confirm_password": "password123"
                })
                flashed_messages = get_flashed_messages(with_categories=True)

                assert len(flashed_messages) == 1
                assert flashed_messages[0][0] == 'success'

                assert response.status_code == 302
                assert response.location == expected_redirect_url



    @patch("iatoolkit.views.signup_view.render_template")
    def test_post_unexpected_error(self, mock_render_template):
        self.profile_service.signup.side_effect = Exception('an error')
        response = self.client.post("/test_company/signup", data={})

        assert response.status_code == 500
        mock_render_template.assert_called_once()

    def test_post_rejected_by_bot_guard_looks_like_success(self):
        self.signup_guard_service.check.return_value = 'honeypot'

        with self.client:
            response = self.client.post("/test_company/signup", data={
                "first_name": "hoddjzfoabcekfbgyu", "last_name": "eyixfj",
                "email": "victim@example.com", "password": "x", "confirm_password": "x",
                "website": "http://spam",
            })
            flashed_messages = get_flashed_messages(with_categories=True)

        assert response.status_code == 302
        assert flashed_messages == [('success', 'translated:flash_messages.signup_success')]
        self.profile_service.signup.assert_not_called()
        args, kwargs = self.signup_guard_service.check.call_args
        assert args[0] == 'test_company'
        assert kwargs == {'client_ip': '203.0.113.7', 'email': 'victim@example.com', 'invited': False}

    @pytest.mark.parametrize("invited_email, posted_email, expected", [
        ("ana@acme.com", "Ana@Acme.com ", True),
        ("ana@acme.com", "otra@acme.com", False),
        (None, "ana@acme.com", False),
    ])
    def test_post_tells_the_bot_guard_when_the_invitation_matches_the_email(
            self, invited_email, posted_email, expected):
        self.profile_service.signup_invitation_context.return_value = (True, invited_email)
        self.profile_service.signup.return_value = {"message": "ok", "invited_signup": False}

        self.client.post("/test_company/signup", data={
            "first_name": "Ana", "last_name": "P", "email": posted_email,
            "password": "Secret123!", "confirm_password": "Secret123!", "invite_token": "tok",
        })

        assert self.signup_guard_service.check.call_args.kwargs['invited'] is expected

    @patch("iatoolkit.views.signup_view.render_template")
    def test_post_with_expired_form_asks_to_retry(self, mock_render_template):
        mock_render_template.return_value = "<html></html>"
        self.signup_guard_service.check.return_value = SignupGuardService.EXPIRED

        with self.client:
            response = self.client.post("/test_company/signup", data={
                "first_name": "Juan", "last_name": "Perez", "email": "juan@email.com",
                "password": "password123", "confirm_password": "password123",
            })
            flashed_messages = get_flashed_messages(with_categories=True)

        assert response.status_code == 400
        assert flashed_messages == [('error', 'translated:errors.signup.form_expired')]
        self.profile_service.signup.assert_not_called()
        assert mock_render_template.call_args.kwargs['form_token'] == 'form-token'

    def test_an_invited_signup_signs_the_person_in_and_opens_the_chat(self):
        self.profile_service.signup.return_value = {"message": "ok", "invited_signup": True}
        self.auth_service.login_local_user.return_value = {"success": True, "user_identifier": "ana@acme.com"}

        response = self.client.post("/test_company/signup?lang=es", data={
            "first_name": "Ana", "last_name": "P", "email": "Ana@Acme.com",
            "password": "Secret123!", "confirm_password": "Secret123!", "invite_token": "tok",
        })

        assert response.status_code == 302
        assert response.location == "/test_company/finalize?lang=es"
        self.auth_service.login_local_user.assert_called_once_with(
            company_short_name="test_company", email="ana@acme.com", password="Secret123!")

    def test_an_invited_signup_whose_login_fails_goes_home_as_before(self):
        self.profile_service.signup.return_value = {"message": "ok", "invited_signup": True}
        self.auth_service.login_local_user.return_value = {"success": False}

        with self.client:
            response = self.client.post("/test_company/signup", data={
                "first_name": "Ana", "last_name": "P", "email": "ana@acme.com",
                "password": "Secret123!", "confirm_password": "Secret123!", "invite_token": "tok",
            })
            flashed = get_flashed_messages(with_categories=True)

        assert response.status_code == 302
        assert "/test_company/home.html" in response.location
        assert flashed == [("success", "ok")]

    def test_a_signup_without_invitation_does_not_sign_in(self):
        self.profile_service.signup.return_value = {"message": "check your e-mail", "invited_signup": False}

        response = self.client.post("/test_company/signup", data={
            "first_name": "Ana", "last_name": "P", "email": "ana@acme.com",
            "password": "Secret123!", "confirm_password": "Secret123!",
        })

        assert "/test_company/home.html" in response.location
        self.auth_service.login_local_user.assert_not_called()
