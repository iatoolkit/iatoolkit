# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

from flask.views import MethodView
from flask import (request, redirect, render_template, url_for,
                   render_template_string, flash)
from injector import inject
from iatoolkit.common import oauth_state_store
from iatoolkit.infra.google_auth_client import GoogleAuthClient
from iatoolkit.services.profile_service import ProfileService
from iatoolkit.services.auth_service import AuthService
from iatoolkit.services.jwt_service import JWTService
from iatoolkit.services.query_service import QueryService
from iatoolkit.services.prompt_service import PromptService
from iatoolkit.services.branding_service import BrandingService
from iatoolkit.services.configuration_service import ConfigurationService
from iatoolkit.services.i18n_service import I18nService
from iatoolkit.views.base_login_view import BaseLoginView
from iatoolkit.common.util import Utility
import logging
import secrets
from urllib.parse import urlparse
from iatoolkit.common import access
from iatoolkit.common.demo_entry import chat_welcome, demo_entry
from iatoolkit.common.user_errors import unexpected_error_message


# Pending Google sign-ins in oauth_state_store, company and global alike.
GOOGLE_STATE_NAMESPACE = "google"


def _failure_redirect(company_short_name: str, lang: str, failure_target: str | None):
    """Where a sign-in that failed goes: the page that asked for it, else the company home.

    A page that starts the Google sign-in for its own purpose (the MCP sign-in page in
    enterprise) passes `failure_next` so the error is shown there, flashed, rather than
    on a home the person never saw.
    """
    if failure_target:
        return redirect(_url_on_this_site(failure_target))
    return redirect(url_for('home', company_short_name=company_short_name, lang=lang))


def _normalize_safe_next_target(raw_target: str | None) -> str | None:
    target = str(raw_target or "").strip()
    if not target:
        return None

    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        return None
    if not target.startswith("/"):
        return None
    if target.startswith("//"):
        return None
    return target


def _url_on_this_site(target: str) -> str:
    """The absolute address of a normalized target. Joined as text: `urljoin` reads a path
    like `/https://other.example` as another site once its slash is gone."""
    return request.url_root.rstrip('/') + target


class LoginView(BaseLoginView):
    """
    Handles login for local users.
    Authenticates and then delegates the path decision (fast/slow) to the base class.
    """
    def post(self, company_short_name: str):
        company = self.profile_service.get_company_by_short_name(company_short_name)
        if not company:
            return render_template('error.html',
                                   message=self.i18n_service.t('errors.templates.company_not_found')), 404

        branding_data = self.branding_service.get_company_branding(company_short_name)
        email = request.form.get('email')
        password = request.form.get('password')
        current_lang = request.form.get('lang') or request.args.get('lang') or 'en'
        # Carried by the login widget as a hidden field; the query string is the
        # fallback for a form posted without it.
        next_target = _normalize_safe_next_target(
            request.form.get('next') or request.args.get('next')
        )

        # 1. Authenticate internal user
        auth_response = self.auth_service.login_local_user(
            company_short_name=company_short_name,
            email=email,
            password=password
        )

        if not auth_response['success']:
            flash(auth_response["message"], 'error')
            invitation_context = self.profile_service.signup_invitation_context(company_short_name, None)
            login_context = (
                {"signup_invitation_required": True}
                if isinstance(invitation_context, tuple) and invitation_context[0] is True else {}
            )

            # Resolve the correct template name based on language (e.g., home_en.html or home_es.html)
            template_name = self.utility.get_template_by_language("home")
            home_template = self.utility.get_company_template(company_short_name, template_name)

            if not home_template:
                # No home page of its own (e.g. a company entered from its own portal):
                # the same sign-in page the home shows, with the error flashed on it.
                hosted = (
                    Utility.is_hosted_company_record(company)
                    or self.utility.is_hosted_company_runtime(company_short_name)
                )
                return render_template(
                    "home_hosted_default.html" if hosted else "home_default.html",
                    company_short_name=company_short_name,
                    company=company,
                    demo=demo_entry(company),
                    branding=branding_data,
                    form_data={"email": email},
                    **login_context,
                ), 400

            return render_template_string(
                home_template,
                company_short_name=company_short_name,
                company=company,
                branding=branding_data,
                form_data={"email": email},
                **login_context,
            ), 400

        user_identifier = auth_response['user_identifier']

        # The login was a means to an end — an MCP authorization, a page the
        # user was already asked for — so it ends there rather than in chat.
        # Same decision the Google callback makes, and for the same reason: the
        # context rebuild below is a chat concern, and this user is not opening
        # chat. It will happen the first time they do.
        if next_target:
            return redirect(next_target)

        # 3. define URL to call when slow path is finished
        target_url = url_for('finalize_no_token',
                             company_short_name=company_short_name,
                             _external=True,
                             lang=current_lang)

        # 2. Delegate the path decision to the centralized logic.
        try:
            return self._handle_login_path(company_short_name, user_identifier, target_url)
        except Exception as e:
            message = unexpected_error_message(self.i18n_service, e, where="login_view", key="errors.templates.processing_error")
            return render_template(
                "error.html",
                company_short_name=company_short_name,
                branding=branding_data,
                message=message
            ), 500


class GoogleLoginStartView(MethodView):
    @inject
    def __init__(self,
                 profile_service: ProfileService,
                 google_auth_client: GoogleAuthClient,
                 i18n_service: I18nService):
        self.profile_service = profile_service
        self.google_auth_client = google_auth_client
        self.i18n_service = i18n_service

    def get(self, company_short_name: str):
        current_lang = request.args.get('lang') or 'en'
        next_target = _normalize_safe_next_target(request.args.get('next'))
        failure_target = _normalize_safe_next_target(request.args.get('failure_next'))
        company = self.profile_service.get_company_by_short_name(company_short_name)
        if not company:
            return render_template(
                'error.html',
                message=self.i18n_service.t('errors.templates.company_not_found')
            ), 404

        if not self.google_auth_client.is_enabled():
            flash(self.i18n_service.t('errors.auth.google_login_not_available'), 'error')
            return _failure_redirect(company_short_name, current_lang, failure_target)

        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        redirect_uri = url_for(
            'login_google_callback',
            _external=True,
        )

        pending_state = {
            'nonce': nonce,
            'company_short_name': company_short_name,
            'lang': current_lang,
        }
        if next_target:
            pending_state['next_target'] = next_target
        if failure_target:
            pending_state['failure_target'] = failure_target
        oauth_state_store.save(GOOGLE_STATE_NAMESPACE, state, pending_state)

        try:
            logging.debug(
                "Google login start redirect_uri=%s request_host=%s url_root=%s company=%s",
                redirect_uri,
                request.host,
                request.url_root,
                company_short_name,
            )
            authorization_url = self.google_auth_client.build_authorization_url(
                redirect_uri=redirect_uri,
                state=state,
                nonce=nonce,
            )
        except Exception:
            flash(self.i18n_service.t('errors.auth.google_login_failed'), 'error')
            return _failure_redirect(company_short_name, current_lang, failure_target)

        return oauth_state_store.with_binding_cookie(redirect(authorization_url))


class GoogleLoginCallbackView(BaseLoginView):
    def get(self):
        state = request.args.get('state') or ''
        code = request.args.get('code') or ''
        oauth_error = request.args.get('error')

        pending_state = oauth_state_store.peek(GOOGLE_STATE_NAMESPACE, state)

        company_short_name = (pending_state or {}).get('company_short_name')
        current_lang = (pending_state or {}).get('lang') or request.args.get('lang') or 'en'
        next_target = _normalize_safe_next_target((pending_state or {}).get('next_target'))
        failure_target = _normalize_safe_next_target((pending_state or {}).get('failure_target'))

        if pending_state and pending_state.get('global'):
            return self._finish_global_login(state, code, oauth_error, pending_state)

        if not pending_state or not company_short_name:
            logging.warning("Google login callback missing or expired oauth state. state=%s", state)
            flash(self.i18n_service.t('errors.auth.google_login_failed'), 'error')
            return redirect(url_for('root_redirect', lang=current_lang))

        company = self.profile_service.get_company_by_short_name(company_short_name)
        if not company:
            return render_template(
                'error.html',
                message=self.i18n_service.t('errors.templates.company_not_found')
            ), 404

        if oauth_error or not code:
            logging.warning(
                "Google login callback returned oauth error. company=%s error=%s code_present=%s",
                company_short_name,
                oauth_error,
                bool(code),
            )
            flash(self.i18n_service.t('errors.auth.google_login_failed'), 'error')
            return _failure_redirect(company_short_name, current_lang, failure_target)

        oauth_state_store.discard(GOOGLE_STATE_NAMESPACE, state)

        redirect_uri = url_for(
            'login_google_callback',
            _external=True,
        )
        welcome_url = (
            _url_on_this_site(next_target)
            if next_target
            else url_for(
                'home',
                company_short_name=company_short_name,
                lang=current_lang,
                _external=True,
            )
        )
        auth_response = self.auth_service.login_google_user(
            company_short_name=company_short_name,
            code=code,
            state=state,
            nonce=pending_state.get('nonce', ''),
            redirect_uri=redirect_uri,
            lang=current_lang,
            welcome_url=welcome_url,
        )

        if not auth_response.get('success'):
            logging.warning(
                "Google login callback rejected login. company=%s reason_code=%s message=%s",
                company_short_name,
                auth_response.get('reason_code'),
                auth_response.get('message'),
            )
            flash(auth_response.get('message') or self.i18n_service.t('errors.auth.google_login_failed'), 'error')
            return _failure_redirect(company_short_name, current_lang, failure_target)

        if next_target:
            redirect_target = _url_on_this_site(next_target)
            logging.info(
                "Google login callback redirecting to next target. company=%s next_target=%s "
                "redirect_uri=%s welcome_url=%s location=%s",
                company_short_name,
                next_target,
                redirect_uri,
                welcome_url,
                redirect_target,
            )
            return redirect(redirect_target)

        target_url = url_for(
            'finalize_no_token',
            company_short_name=company_short_name,
            _external=True,
            lang=current_lang,
        )

        try:
            return self._handle_login_path(
                company_short_name,
                auth_response['user_identifier'],
                target_url,
            )
        except Exception as e:
            message = unexpected_error_message(self.i18n_service, e, where="login_view", key="errors.templates.processing_error")
            return render_template(
                "error.html",
                company_short_name=company_short_name,
                message=message,
            ), 500


    def _finish_global_login(self, state, code, oauth_error, pending_state):
        current_lang = pending_state.get('lang') or 'en'
        next_target = _normalize_safe_next_target(pending_state.get('next_target'))
        failure_target = _normalize_safe_next_target(pending_state.get('failure_target'))

        oauth_state_store.discard(GOOGLE_STATE_NAMESPACE, state)

        if oauth_error or not code:
            logging.warning(
                "Company-less Google login returned oauth error. error=%s code_present=%s",
                oauth_error,
                bool(code),
            )
            flash(self.i18n_service.t('errors.auth.google_login_failed'), 'error')
            return _global_failure_redirect(current_lang, next_target, failure_target)

        auth_response = self.auth_service.login_global_google_user(
            code=code,
            state=state,
            nonce=pending_state.get('nonce', ''),
            redirect_uri=url_for('login_google_callback', _external=True),
        )
        if not auth_response.get('success'):
            flash(auth_response.get('message') or self.i18n_service.t('errors.auth.google_login_failed'), 'error')
            return _global_failure_redirect(current_lang, next_target, failure_target)

        return redirect(_global_login_destination(next_target, current_lang))


def _global_failure_redirect(lang: str, next_target: str | None, failure_target: str | None):
    """Where a company-less sign-in that failed goes: the page that asked for it, else its own."""
    if failure_target:
        return redirect(_url_on_this_site(failure_target))
    return redirect(url_for('global_login', lang=lang, next=next_target))


def _global_login_destination(next_target: str | None, lang: str) -> str:
    if next_target:
        return _url_on_this_site(next_target)
    return url_for('root_redirect', lang=lang)


class GlobalLoginView(MethodView):
    """
    Company-less login. It identifies the person and returns to `next`; it does
    not open a company session. Whoever sent the user here (e.g. an MCP
    authorization) chooses the company among the user's memberships.
    """
    @inject
    def __init__(self, auth_service: AuthService, i18n_service: I18nService):
        self.auth_service = auth_service
        self.i18n_service = i18n_service

    def get(self):
        return self._render(
            lang=request.args.get('lang') or 'en',
            next_target=_normalize_safe_next_target(request.args.get('next')),
        )

    def post(self):
        current_lang = request.form.get('lang') or request.args.get('lang') or 'en'
        next_target = _normalize_safe_next_target(request.form.get('next') or request.args.get('next'))
        email = request.form.get('email')

        auth_response = self.auth_service.login_global_local_user(
            email=email,
            password=request.form.get('password'),
        )
        if not auth_response.get('success'):
            flash(auth_response.get('message'), 'error')
            return self._render(lang=current_lang, next_target=next_target, email=email), 400

        return redirect(_global_login_destination(next_target, current_lang))

    def _render(self, *, lang: str, next_target: str | None, email: str | None = None):
        return render_template(
            'login_global.html',
            lang=lang,
            login_next=next_target,
            form_data={'email': email or ''},
        )


class GlobalGoogleLoginStartView(MethodView):
    @inject
    def __init__(self, google_auth_client: GoogleAuthClient, i18n_service: I18nService):
        self.google_auth_client = google_auth_client
        self.i18n_service = i18n_service

    def get(self):
        current_lang = request.args.get('lang') or 'en'
        next_target = _normalize_safe_next_target(request.args.get('next'))
        failure_target = _normalize_safe_next_target(request.args.get('failure_next'))

        if not self.google_auth_client.is_enabled():
            flash(self.i18n_service.t('errors.auth.google_login_not_available'), 'error')
            return _global_failure_redirect(current_lang, next_target, failure_target)

        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        pending_state = {
            'nonce': nonce,
            'global': True,
            'lang': current_lang,
        }
        if next_target:
            pending_state['next_target'] = next_target
        if failure_target:
            pending_state['failure_target'] = failure_target
        oauth_state_store.save(GOOGLE_STATE_NAMESPACE, state, pending_state)

        try:
            authorization_url = self.google_auth_client.build_authorization_url(
                redirect_uri=url_for('login_google_callback', _external=True),
                state=state,
                nonce=nonce,
            )
        except Exception:
            flash(self.i18n_service.t('errors.auth.google_login_failed'), 'error')
            return _global_failure_redirect(current_lang, next_target, failure_target)

        return oauth_state_store.with_binding_cookie(redirect(authorization_url))


class FinalizeContextView(MethodView):
    """
    Finalizes context loading in the slow path.
    This view is invoked by the iframe inside onboarding_shell.html.
    """
    @inject
    def __init__(self,
                 profile_service: ProfileService,
                 query_service: QueryService,
                 prompt_service: PromptService,
                 branding_service: BrandingService,
                 config_service: ConfigurationService,
                 jwt_service: JWTService,
                 i18n_service: I18nService
                 ):
        self.profile_service = profile_service
        self.jwt_service = jwt_service
        self.query_service = query_service
        self.prompt_service = prompt_service
        self.branding_service = branding_service
        self.config_service = config_service
        self.i18n_service = i18n_service

    def get(self, company_short_name: str, token: str = None):
        try:
            # get the languaje from the query string if it exists
            current_lang = request.args.get('lang') or 'en'

            session_info = self.profile_service.get_current_session_info(company_short_name=company_short_name)
            if session_info:
                # session exists, internal user
                user_identifier = session_info.get('user_identifier')
                token = ''
            elif token:
                # user identified by api-key
                # Only a token issued for this company; the browser redeems it later.
                payload = self.jwt_service.validate_chat_jwt(token, company_short_name=company_short_name)
                if not payload:
                    logging.warning("Fallo crítico: No se pudo leer el auth token.")
                    return redirect(url_for('home', company_short_name=company_short_name, lang=current_lang))

                user_identifier = payload.get('user_identifier')
            else:
                logging.error("missing session information or auth token")
                return redirect(url_for('home', company_short_name=company_short_name, lang=current_lang))

            company = self.profile_service.get_company_by_short_name(company_short_name)
            if not company:
                return render_template('error.html',
                            company_short_name=company_short_name,
                            message="Empresa no encontrada"), 404
            branding_data = self.branding_service.get_company_branding(company_short_name)

            default_llm_model, available_llm_models = self.config_service.get_llm_configuration(company_short_name)
            default_llm_model, available_llm_models = access.filter_llm_models(
                company_short_name, user_identifier, default_llm_model, available_llm_models)
            llm_request_defaults = self.config_service.get_llm_request_defaults(company_short_name) or {}
            llm_default_reasoning_effort = str(
                ((llm_request_defaults.get("reasoning") or {}).get("effort")) or ""
            ).strip().lower()

            # 2. Start the conversation history with the prepared context. It is
            # stored in the session only: no model is called on login (BL-009).
            self.query_service.set_context_for_llm(
                company_short_name=company_short_name,
                user_identifier=user_identifier
            )

            # 3. render the chat page.
            prompts = self.prompt_service.get_prompts(company_short_name, user_identifier=user_identifier)
            onboarding_cards = self.config_service.get_configuration(company_short_name, 'onboarding_cards')

            # Get the entire 'js_messages' block in the correct language.
            js_translations = self.i18n_service.get_translation_block('js_messages')

            # Importante: no envolver con make_response; dejar que Flask gestione
            # tanto strings como tuplas (string, status) que pueda devolver render_template
            return render_template(
                "chat.html",
                company_short_name=company_short_name,
                user_identifier=user_identifier,
                branding=branding_data,
                prompts=prompts,
                onboarding_cards=onboarding_cards,
                welcome=chat_welcome(self.config_service, company, (session_info or {}).get('profile')),
                js_translations=js_translations,
                redeem_token=token,
                llm_default_model=default_llm_model,
                llm_available_models=available_llm_models,
                llm_default_reasoning_effort=llm_default_reasoning_effort,
                chat_streaming=self.config_service.is_chat_streaming_enabled(company_short_name),
                chat_execution_receipt=self.config_service.is_chat_execution_receipt_enabled(company_short_name),
                chat_execution_receipt_summary=self.config_service.is_chat_execution_receipt_summary_enabled(company_short_name),
            )

        except Exception as e:
            return render_template("error.html",
                                   company_short_name=company_short_name,
                                   branding=branding_data,
                                   message=unexpected_error_message(
                                       self.i18n_service, e, where="login_view.finalize",
                                       key="errors.templates.processing_error")), 500
