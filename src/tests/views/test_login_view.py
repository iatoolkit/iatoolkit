# tests/views/test_login_view.py
# IAToolkit is open source software.

import pytest
from flask import Flask
from unittest.mock import ANY, MagicMock, patch
from iatoolkit.views.login_view import (
    LoginView,
    GoogleLoginStartView,
    GoogleLoginCallbackView,
    FinalizeContextView,
)
from iatoolkit.views.base_login_view import BaseLoginView



def _state_store_mock():
    """oauth_state_store replaced: pending sign-ins come from `peek`, responses pass through."""
    store = MagicMock()
    store.with_binding_cookie.side_effect = lambda response: response
    store.peek.return_value = None
    return store


def _peek_from(pending: dict):
    return lambda namespace, state: pending.get(state)

class TestLoginView:
    """Test suite for LoginView and FinalizeContextView."""

    @pytest.fixture(autouse=True)
    def setup_method(self, monkeypatch):
        """Centralized setup: app, client, and service mocks."""
        # Flask app and client
        self.app = Flask(__name__)
        self.app.secret_key = "test-secret"
        self.client = self.app.test_client()

        # Service mocks
        self.profile_service = MagicMock()
        self.query_service = MagicMock()
        self.branding_service = MagicMock()
        self.config_service = MagicMock()
        self.prompt_service = MagicMock()
        self.jwt_service = MagicMock()
        self.auth_service = MagicMock()
        self.google_auth_client = MagicMock()
        self.utility = MagicMock()
        self.i18n_service = MagicMock()
        self.i18n_service.t.side_effect = lambda key, **kwargs: f"translated:{key}"

        # Patch BaseLoginView.__init__ to inject mocks before as_view is called
        original_base_init = BaseLoginView.__init__

        def patched_base_init(instance, **kwargs):
            """Call original __init__ with mocked services."""
            return original_base_init(
                instance,
                profile_service=self.profile_service,
                auth_service=self.auth_service,
                jwt_service=self.jwt_service,
                branding_service=self.branding_service,
                prompt_service=self.prompt_service,
                config_service=self.config_service,
                query_service=self.query_service,
                utility=self.utility,
                i18n_service=self.i18n_service,
            )

        monkeypatch.setattr(BaseLoginView, "__init__", patched_base_init)

        original_google_start_init = GoogleLoginStartView.__init__

        def patched_google_start_init(instance, **kwargs):
            return original_google_start_init(
                instance,
                profile_service=self.profile_service,
                google_auth_client=self.google_auth_client,
                i18n_service=self.i18n_service,
            )

        monkeypatch.setattr(GoogleLoginStartView, "__init__", patched_google_start_init)

        # Patch FinalizeContextView.__init__ to inject mocks before as_view is called
        original_finalize_init = FinalizeContextView.__init__

        def patched_finalize_init(instance, **kwargs):
            """Call original __init__ with mocked services."""
            return original_finalize_init(
                instance,
                profile_service=self.profile_service,
                query_service=self.query_service,
                prompt_service=self.prompt_service,
                branding_service=self.branding_service,
                config_service=self.config_service,
                jwt_service=self.jwt_service,
                i18n_service=self.i18n_service,
            )

        monkeypatch.setattr(FinalizeContextView, "__init__", patched_finalize_init)

        # Register endpoints after patching constructors
        self.app.add_url_rule(
            "/<company_short_name>/login",
            view_func=LoginView.as_view("login_post"),
            methods=["POST"],
        )
        self.app.add_url_rule(
            "/<company_short_name>/login",
            view_func=FinalizeContextView.as_view("login"),
            methods=["GET"],
        )
        self.app.add_url_rule(
            "/<company_short_name>/login/google",
            view_func=GoogleLoginStartView.as_view("login_google_start"),
            methods=["GET"],
        )
        self.app.add_url_rule(
            "/auth/google/callback",
            view_func=GoogleLoginCallbackView.as_view("login_google_callback"),
            methods=["GET"],
        )

        self.app.add_url_rule(
            '/<company_short_name>/finalize',
            view_func=FinalizeContextView.as_view('finalize_no_token')
        )

        self.app.add_url_rule(
            '/<company_short_name>/finalize/<token>',
            view_func=FinalizeContextView.as_view('finalize_with_token')
        )

        # Minimal endpoint used by FinalizeContextView redirect
        @self.app.route("/<company_short_name>/home",
                        endpoint="home")
        def index(company_short_name):
            return "Index Page", 200

        @self.app.route("/home", endpoint="root_redirect")
        def root_redirect():
            return "Root redirect", 200

        # Common test values
        self.company_short_name = "acme"
        self.email = "user@example.com"
        self.password = "secret"
        self.user_identifier = "user-123"

        # Company lookup returns a dummy object (truthy) by default
        self.profile_service.get_company_by_short_name.return_value = MagicMock()
        self.google_auth_client.is_enabled.return_value = True
        self.google_auth_client.build_authorization_url.return_value = "https://accounts.google.com/mock"

        self.config_service.get_llm_configuration.return_value = (
            "test-model",
            [{"id": "test-model", "label": "Test model", "description": "desc"}],
        )

    def test_login_failure_renders_index_with_400(self):
        """When login fails, it should render index.html with 400."""
        self.auth_service.login_local_user.return_value = {
            "success": False,
            "message": "Invalid credentials",
        }
        self.utility.get_company_template.return_value = "<html>index</html>"

        resp = self.client.post(
                f"/{self.company_short_name}/login",
                data={"email": self.email, "password": self.password}
        )

        assert resp.status_code == 400


    def test_login_success_delegates_to_base_handler(self, monkeypatch):
        """When login succeeds, it should delegate to BaseLoginView._handle_login_path."""
        self.profile_service.login.return_value = {
            "success": True,
            "user_identifier": self.user_identifier,
        }

        # Patch the base handler to a predictable response
        def fake_handle(instance, csn, uid, company):
            return "OK", 200

        monkeypatch.setattr(BaseLoginView, "_handle_login_path", fake_handle, raising=True)

        resp = self.client.post(
            f"/{self.company_short_name}/login",
            data={"email": self.email, "password": self.password},
        )

        assert resp.status_code == 200
        assert resp.data == b"OK"

    def test_login_success_returns_to_where_the_user_was_sent(self, monkeypatch):
        """A local login can be a means to an end — an MCP authorization the
        assistant opened. It ends there, not in chat, exactly as the Google
        callback already does."""
        self.auth_service.login_local_user.return_value = {
            "success": True,
            "user_identifier": self.user_identifier,
        }

        def fail_if_called(instance, csn, uid, company):
            raise AssertionError("the chat path must be skipped when a target was given")

        monkeypatch.setattr(BaseLoginView, "_handle_login_path", fail_if_called, raising=True)

        resp = self.client.post(
            f"/{self.company_short_name}/login",
            data={
                "email": self.email,
                "password": self.password,
                "next": f"/{self.company_short_name}/api/mcp/authorize?redirect_uri=x",
            },
        )

        assert resp.status_code == 302
        assert resp.headers["Location"] == f"/{self.company_short_name}/api/mcp/authorize?redirect_uri=x"

    def test_login_success_reads_the_target_from_the_query_string_too(self, monkeypatch):
        """Not every company home posts the hidden field."""
        self.auth_service.login_local_user.return_value = {
            "success": True,
            "user_identifier": self.user_identifier,
        }
        monkeypatch.setattr(BaseLoginView, "_handle_login_path", lambda *a: ("OK", 200), raising=True)

        resp = self.client.post(
            f"/{self.company_short_name}/login?next=/{self.company_short_name}/admin/dashboard",
            data={"email": self.email, "password": self.password},
        )

        assert resp.status_code == 302
        assert resp.headers["Location"] == f"/{self.company_short_name}/admin/dashboard"

    def test_login_success_ignores_an_offsite_target(self, monkeypatch):
        """An attacker-supplied absolute URL would turn login into an open
        redirect; those fall back to the normal path."""
        self.auth_service.login_local_user.return_value = {
            "success": True,
            "user_identifier": self.user_identifier,
        }
        monkeypatch.setattr(
            BaseLoginView, "_handle_login_path", lambda *a: ("OK", 200), raising=True
        )

        resp = self.client.post(
            f"/{self.company_short_name}/login",
            data={"email": self.email, "password": self.password, "next": "https://evil.example/steal"},
        )

        assert resp.status_code == 200
        assert resp.data == b"OK"

    def test_a_failed_login_never_follows_the_target(self):
        self.auth_service.login_local_user.return_value = {
            "success": False,
            "message": "Invalid credentials",
        }
        self.utility.get_company_template.return_value = "<html>index</html>"

        resp = self.client.post(
            f"/{self.company_short_name}/login",
            data={"email": self.email, "password": self.password, "next": "/acme/admin/dashboard"},
        )

        assert resp.status_code == 400

    @patch("iatoolkit.views.login_view.render_template")
    def test_failed_login_renders_hosted_default_when_template_missing_for_hosted_company(self, mock_render):
        self.auth_service.login_local_user.return_value = {
            "success": False,
            "message": "Invalid credentials",
        }
        self.profile_service.get_company_by_short_name.return_value.runtime_mode = "hosted"
        self.utility.get_company_template.return_value = None
        mock_render.return_value = "HOSTED"

        resp = self.client.post(
            f"/{self.company_short_name}/login",
            data={"email": self.email, "password": self.password, "lang": "en"},
        )

        assert resp.status_code == 400
        assert resp.data == b"HOSTED"
        assert mock_render.call_args[0][0] == "home_hosted_default.html"
        assert mock_render.call_args[1]["company_short_name"] == self.company_short_name

    @patch("iatoolkit.views.login_view.demo_entry", return_value={"name": "Banco"})
    @patch("iatoolkit.views.login_view.render_template", return_value="HOSTED")
    def test_failed_login_in_a_demo_still_says_who_it_is_for(self, mock_render, _demo):
        self.auth_service.login_local_user.return_value = {"success": False, "message": "Invalid credentials"}
        self.utility.get_company_template.return_value = None
        self.client.post(f"/{self.company_short_name}/login", data={"email": self.email, "password": "x"})
        assert mock_render.call_args[1]["demo"] == {"name": "Banco"}

    @patch("iatoolkit.views.login_view.render_template")
    def test_failed_login_renders_the_sign_in_for_a_company_without_home(self, mock_render):
        """Maxxa has no home page of its own: a failed login shows its sign-in again, not an error."""
        self.auth_service.login_local_user.return_value = {"success": False, "message": "Invalid credentials"}
        self.profile_service.get_company_by_short_name.return_value.runtime_mode = "static"
        self.utility.get_company_template.return_value = None
        self.utility.is_hosted_company_runtime.return_value = False
        mock_render.return_value = "SIGN IN"

        resp = self.client.post(
            f"/{self.company_short_name}/login",
            data={"email": self.email, "password": self.password, "lang": "es"},
        )

        assert resp.status_code == 400
        assert resp.data == b"SIGN IN"
        assert mock_render.call_args[0][0] == "home_default.html"
        assert mock_render.call_args[1]["form_data"] == {"email": self.email}

    @patch("iatoolkit.views.login_view.oauth_state_store", new_callable=_state_store_mock)
    def test_google_login_start_redirects_to_google(self, mock_state_store):
        resp = self.client.get(f"/{self.company_short_name}/login/google?lang=es")

        assert resp.status_code == 302
        assert resp.headers["Location"] == "https://accounts.google.com/mock"
        self.google_auth_client.build_authorization_url.assert_called_once()
        mock_state_store.save.assert_called_once()

    @patch("iatoolkit.views.login_view.oauth_state_store", new_callable=_state_store_mock)
    def test_google_login_start_persists_safe_next_target(self, mock_state_store):
        resp = self.client.get(
            f"/{self.company_short_name}/login/google?lang=es&next=/{self.company_short_name}/admin/dashboard"
        )

        assert resp.status_code == 302
        saved_state = mock_state_store.save.call_args.args[2]
        assert saved_state["next_target"] == f"/{self.company_short_name}/admin/dashboard"

    @patch("iatoolkit.views.login_view.oauth_state_store", new_callable=_state_store_mock)
    def test_google_login_start_ignores_unsafe_next_target(self, mock_state_store):
        resp = self.client.get(
            f"/{self.company_short_name}/login/google?lang=es&next=https://evil.example/path"
        )

        assert resp.status_code == 302
        saved_state = mock_state_store.save.call_args.args[2]
        assert "next_target" not in saved_state

    def test_google_login_start_redirects_home_when_disabled(self):
        self.google_auth_client.is_enabled.return_value = False

        resp = self.client.get(f"/{self.company_short_name}/login/google?lang=es")

        assert resp.status_code == 302
        assert f"/{self.company_short_name}/home?lang=es" in resp.headers["Location"]

    @patch("iatoolkit.views.login_view.oauth_state_store", new_callable=_state_store_mock)
    def test_google_login_callback_delegates_to_base_handler(self, mock_state_store, monkeypatch):
        mock_state_store.peek.side_effect = _peek_from({
            "oauth-state": {
                "nonce": "oauth-nonce",
                "company_short_name": self.company_short_name,
                "lang": "es",
            }
        })
        self.auth_service.login_google_user.return_value = {
            "success": True,
            "user_identifier": self.user_identifier,
        }

        def fake_handle(instance, csn, uid, target_url):
            assert "lang=es" in target_url
            return "GOOGLE-OK", 200

        monkeypatch.setattr(BaseLoginView, "_handle_login_path", fake_handle, raising=True)

        resp = self.client.get(
            "/auth/google/callback?state=oauth-state&code=auth-code"
        )

        assert resp.status_code == 200
        assert resp.data == b"GOOGLE-OK"

    @patch("iatoolkit.views.login_view.oauth_state_store", new_callable=_state_store_mock)
    def test_google_login_callback_redirects_to_safe_next_target(self, mock_state_store):
        mock_state_store.peek.side_effect = _peek_from({
            "oauth-state": {
                "nonce": "oauth-nonce",
                "company_short_name": self.company_short_name,
                "lang": "es",
                "next_target": f"/{self.company_short_name}/admin/dashboard",
            }
        })
        self.auth_service.login_google_user.return_value = {
            "success": True,
            "user_identifier": self.user_identifier,
        }

        resp = self.client.get("/auth/google/callback?state=oauth-state&code=auth-code")

        assert resp.status_code == 302
        assert resp.headers["Location"] == f"http://localhost/{self.company_short_name}/admin/dashboard"
        auth_call = self.auth_service.login_google_user.call_args.kwargs
        assert auth_call["lang"] == "es"
        assert auth_call["welcome_url"] == f"http://localhost/{self.company_short_name}/admin/dashboard"
        mock_state_store.discard.assert_called_once_with("google", "oauth-state")

    @patch("iatoolkit.views.login_view.oauth_state_store", new_callable=_state_store_mock)
    def test_google_login_callback_redirects_home_on_auth_failure(self, mock_state_store):
        mock_state_store.peek.side_effect = _peek_from({
            "oauth-state": {
                "nonce": "oauth-nonce",
                "company_short_name": self.company_short_name,
                "lang": "en",
            }
        })
        self.auth_service.login_google_user.return_value = {
            "success": False,
            "message": "Google failed",
        }

        resp = self.client.get(
            "/auth/google/callback?state=oauth-state&code=auth-code"
        )

        assert resp.status_code == 302
        assert f"/{self.company_short_name}/home?lang=en" in resp.headers["Location"]

    @patch("iatoolkit.views.login_view.oauth_state_store", new_callable=_state_store_mock)
    def test_google_login_callback_preserves_state_for_oauth_error_retry(self, mock_state_store):
        pending_states = {
            "oauth-state": {
                "nonce": "oauth-nonce",
                "company_short_name": self.company_short_name,
                "lang": "en",
            }
        }
        mock_state_store.peek.side_effect = _peek_from(pending_states)

        resp = self.client.get(
            "/auth/google/callback?state=oauth-state&error=access_denied"
        )

        assert resp.status_code == 302
        assert f"/{self.company_short_name}/home?lang=en" in resp.headers["Location"]
        self.auth_service.login_google_user.assert_not_called()
        mock_state_store.save.assert_not_called()
        mock_state_store.discard.assert_not_called()

    @patch("iatoolkit.views.login_view.oauth_state_store", new_callable=_state_store_mock)
    def test_google_login_start_keeps_a_safe_failure_target(self, mock_state_store):
        self.client.get(
            f"/{self.company_short_name}/login/google?lang=es"
            f"&failure_next=/{self.company_short_name}/api/mcp/authorize%3Fstate%3Ds1"
        )
        saved_state = mock_state_store.save.call_args.args[2]
        assert saved_state["failure_target"] == f"/{self.company_short_name}/api/mcp/authorize?state=s1"

        self.client.get(f"/{self.company_short_name}/login/google?failure_next=https://evil.example/x")
        assert "failure_target" not in mock_state_store.save.call_args.args[2]

    def test_google_login_start_when_disabled_goes_back_to_the_failure_target(self):
        self.google_auth_client.is_enabled.return_value = False

        resp = self.client.get(
            f"/{self.company_short_name}/login/google?lang=es&failure_next=/{self.company_short_name}/api/mcp/authorize"
        )

        assert resp.headers["Location"] == f"http://localhost/{self.company_short_name}/api/mcp/authorize"

    @pytest.mark.parametrize("query", ["code=auth-code", "error=access_denied"])
    @patch("iatoolkit.views.login_view.oauth_state_store", new_callable=_state_store_mock)
    def test_google_login_callback_failure_goes_back_to_the_failure_target(self, mock_state_store, query):
        """The MCP sign-in page asks for its own errors: they are flashed there, not on the home."""
        mock_state_store.peek.side_effect = _peek_from({
            "oauth-state": {
                "nonce": "oauth-nonce",
                "company_short_name": self.company_short_name,
                "lang": "es",
                "next_target": f"/{self.company_short_name}/api/mcp/authorize?state=s1",
                "failure_target": f"/{self.company_short_name}/api/mcp/authorize?state=s1",
            }
        })
        self.auth_service.login_google_user.return_value = {"success": False, "message": "No eres miembro"}

        resp = self.client.get(f"/auth/google/callback?state=oauth-state&{query}")

        assert resp.status_code == 302
        assert resp.headers["Location"] == f"http://localhost/{self.company_short_name}/api/mcp/authorize?state=s1"
        with self.client.session_transaction() as session:
            assert session["_flashes"][0][0] == "error"

    @patch("iatoolkit.views.login_view.oauth_state_store", new_callable=_state_store_mock)
    def test_google_login_callback_rejects_invalid_state(self, mock_state_store):
        mock_state_store.peek.return_value = None

        resp = self.client.get(
            "/auth/google/callback?state=bad-state&code=auth-code"
        )

        assert resp.status_code == 302
        assert "/home?lang=en" in resp.headers["Location"]
        self.auth_service.login_google_user.assert_not_called()

    def test_google_sign_in_survives_a_session_rewritten_by_another_tab(self, monkeypatch):
        """Production (maxxa): a 50-second admin request wrote back a stale session while the
        person was at Google, and the callback found no state."""
        from iatoolkit.infra.redis_session_manager import RedisSessionManager
        from tests.common.test_oauth_state_store import FakeRedis
        monkeypatch.setattr(RedisSessionManager, "_client", FakeRedis())
        self.auth_service.login_google_user.return_value = {"success": True, "user_identifier": self.user_identifier}
        monkeypatch.setattr(BaseLoginView, "_handle_login_path", lambda *args: ("GOOGLE-OK", 200), raising=True)

        self.client.get(f"/{self.company_short_name}/login/google?lang=es")
        state = self.google_auth_client.build_authorization_url.call_args.kwargs["state"]
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["user_identifier"] = "someone@example.com"

        resp = self.client.get(f"/auth/google/callback?state={state}&code=auth-code")

        assert resp.data == b"GOOGLE-OK"
        assert self.auth_service.login_google_user.call_args.kwargs["state"] == state

    def test_finalize_success_renders_chat(self):
        """FinalizeContextView should finalize context and render chat on success."""
        self.profile_service.get_current_session_info.return_value = {
            "user_identifier": self.user_identifier
        }
        self.prompt_service.get_prompts.return_value = [{"id": "p1"}]
        self.branding_service.get_company_branding.return_value = {"logo": "x.png"}
        self.config_service.get_configuration.return_value = [{"title": "card1"}]

        with patch("iatoolkit.views.login_view.render_template") as mock_rt:
            mock_rt.return_value = "CHAT", 200
            resp = self.client.get(f"/{self.company_short_name}/login")

        assert resp.status_code == 200
        assert resp.data == b"CHAT"
        self.query_service.set_context_for_llm.assert_called_once_with(
            company_short_name=self.company_short_name,
            user_identifier=self.user_identifier,
        )
        self.prompt_service.get_prompts.assert_called_once_with(self.company_short_name, user_identifier=ANY)
        self.branding_service.get_company_branding.assert_called_once()
        self.config_service.get_configuration.assert_any_call(self.company_short_name, "onboarding_cards")

        # Ensure chat.html is rendered with expected context
        mock_rt.assert_called_once()
        assert mock_rt.call_args[0][0] == "chat.html"
        ctx = mock_rt.call_args[1]
        assert ctx["branding"] == {"logo": "x.png"}
        assert ctx["prompts"] == [{"id": "p1"}]

    def test_finalize_redirects_when_no_user_in_session(self):
        """If there is no user in session, it should redirect to login_page."""
        self.profile_service.get_current_session_info.return_value = {}

        resp = self.client.get(f"/{self.company_short_name}/login")

        assert resp.status_code == 302
        assert f"/{self.company_short_name}/home" in resp.headers["Location"]

    def test_finalize_exception_renders_error_with_500(self):
        """If finalize fails, it should render error.html with 500."""
        self.profile_service.get_current_session_info.return_value = {
            "user_identifier": self.user_identifier
        }
        self.query_service.set_context_for_llm.side_effect = Exception("boom")

        with patch("iatoolkit.views.login_view.render_template") as mock_rt:
            mock_rt.return_value = "<html>error</html>"
            resp = self.client.get(f"/{self.company_short_name}/login")

        assert resp.status_code == 500
        mock_rt.assert_called_once()
        assert mock_rt.call_args[0][0] == "error.html"

    def test_finalize_with_token_success_renders_chat(self):
        """Si no hay sesión pero llega token válido, debe validar JWT, finalizar contexto y renderizar chat."""
        # No hay sesión
        self.profile_service.get_current_session_info.return_value = {}
        # JWT válido
        self.jwt_service.validate_chat_jwt.return_value = {"user_identifier": self.user_identifier}
        # Datos auxiliares
        self.prompt_service.get_prompts.return_value = [{"id": "p1"}]
        self.branding_service.get_company_branding.return_value = {"logo": "x.png"}
        self.config_service.get_configuration.return_value = [{"title": "card1"}]

        with patch("iatoolkit.views.login_view.render_template") as mock_rt:
            mock_rt.return_value = "CHAT", 200
            resp = self.client.get(f"/{self.company_short_name}/finalize/abc123")

        assert resp.status_code == 200
        assert resp.data == b"CHAT"

        # Debe haberse validado el token y usado el user_identifier del payload
        self.jwt_service.validate_chat_jwt.assert_called_once_with(
            "abc123", company_short_name=self.company_short_name)
        self.query_service.set_context_for_llm.assert_called_once_with(
            company_short_name=self.company_short_name,
            user_identifier=self.user_identifier,
        )
        self.prompt_service.get_prompts.assert_called_once_with(self.company_short_name, user_identifier=ANY)
        self.branding_service.get_company_branding.assert_called_once()
        self.config_service.get_configuration.assert_any_call(self.company_short_name, "onboarding_cards")

        mock_rt.assert_called_once()
        assert mock_rt.call_args[0][0] == "chat.html"
        ctx = mock_rt.call_args[1]
        assert ctx["user_identifier"] == self.user_identifier
        assert ctx["redeem_token"] == "abc123"

    def test_finalize_with_token_invalid_redirects_index(self):
        """Si no hay sesión y el token es inválido, debe redirigir a index."""
        # No hay sesión
        self.profile_service.get_current_session_info.return_value = {}
        # Token inválido
        self.jwt_service.validate_chat_jwt.return_value = None

        resp = self.client.get(f"/{self.company_short_name}/finalize/bad")

        assert resp.status_code == 302
        assert f"/{self.company_short_name}/home" in resp.headers["Location"]
        self.jwt_service.validate_chat_jwt.assert_called_once_with(
            "bad", company_short_name=self.company_short_name)
        self.query_service.finalize_context_rebuild.assert_not_called()
