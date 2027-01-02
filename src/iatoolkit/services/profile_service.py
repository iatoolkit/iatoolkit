# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

from injector import inject
from iatoolkit.repositories.profile_repo import ProfileRepo
from iatoolkit.services.i18n_service import I18nService
from iatoolkit.repositories.models import User, Company, user_company
from flask_bcrypt import check_password_hash
from flask import request, has_request_context
from iatoolkit.common.session_manager import SessionManager
from iatoolkit.services.dispatcher_service import Dispatcher
from iatoolkit.services.language_service import LanguageService
from iatoolkit.services.user_session_context_service import UserSessionContextService
from iatoolkit.services.configuration_service import ConfigurationService
from flask_bcrypt import Bcrypt
from iatoolkit.services.mail_service import MailService
from iatoolkit.infra.google_auth_client import GoogleIdentity, GOOGLE_ISSUER
from iatoolkit.infra.oidc_client import OidcIdentity
from iatoolkit.common.interfaces.identity_provider_resolver import (
    CompanyIdentityProvider, CompanyLoginMethods, IdentityProviderResolver)
import hashlib
import hmac
import re
import secrets
import string
import logging
import time
from html import escape
from datetime import datetime, timedelta
from typing import List, Dict
from sqlalchemy import update
from iatoolkit.common.interfaces.signup_policy_resolver import SignupPolicyResolver
from iatoolkit.services.signup_policy_resolver import AllowAllSignupPolicyResolver
from iatoolkit.common import access
from iatoolkit.common.company_access import access_expired
from iatoolkit.common import rate_limiter, security_counters
from iatoolkit.common.user_errors import unexpected_error_message


class ProfileService:
    GLOBAL_IDENTITY_SESSION_KEY = 'global_identity'

    @inject
    def __init__(self,
                 i18n_service: I18nService,
                 profile_repo: ProfileRepo,
                 session_context_service: UserSessionContextService,
                 config_service: ConfigurationService,
                 lang_service: LanguageService,
                 dispatcher: Dispatcher,
                 mail_service: MailService,
                 signup_policy_resolver: SignupPolicyResolver = None,
                 identity_provider_resolver: IdentityProviderResolver = None):
        self.i18n_service = i18n_service
        self.profile_repo = profile_repo
        self.dispatcher = dispatcher
        self.session_context = session_context_service
        self.config_service = config_service
        self.lang_service = lang_service
        self.mail_service = mail_service
        self.signup_policy_resolver = signup_policy_resolver or AllowAllSignupPolicyResolver()
        self.identity_provider_resolver = identity_provider_resolver
        self.bcrypt = Bcrypt()

    def login_methods(self, company_short_name: str) -> CompanyLoginMethods:
        """How people may sign in to the company (BL-031). Every method when the
        edition has no resolver or it fails: a lookup error must not lock anyone out."""
        if self.identity_provider_resolver is None:
            return CompanyLoginMethods()
        try:
            return self.identity_provider_resolver.get_login_methods(company_short_name)
        except Exception as exc:
            logging.warning("Login methods of %s could not be read: %s", company_short_name, type(exc).__name__)
            return CompanyLoginMethods()

    @staticmethod
    def _is_google_auth_user(user: User | None) -> bool:
        if not user:
            return False
        return str(getattr(user, "auth_method", "local") or "local").lower() == "google"

    def _safe_rollback(self):
        """
        Best-effort rollback to recover the scoped session after DB failures.
        """
        try:
            self.profile_repo.session.rollback()
        except Exception as rollback_error:
            logging.warning(f"ProfileService rollback failed: {rollback_error}")

    def signup_invitation_context(
        self, company_short_name: str, invite_token: str | None,
    ) -> tuple[bool, str | None]:
        required = self.signup_policy_resolver.requires_invitation(company_short_name)
        email = (
            self.signup_policy_resolver.invitation_email(company_short_name, invite_token)
            if invite_token else None
        )
        return required, email

    INVITATION_STATUSES = ("pending", "expired", "used", "superseded", "revoked", "invalid")

    def signup_invitation_status(self, company_short_name: str, invite_token: str | None) -> str:
        """Why a signup link cannot be used, so the page can say it plainly.

        ``missing`` when the link has no token at all; otherwise the resolver's
        reading of the token, ``invalid`` when it cannot tell.
        """
        if not invite_token:
            return "missing"
        status = self.signup_policy_resolver.invitation_status(company_short_name, invite_token)
        return status if status in self.INVITATION_STATUSES else "invalid"

    @staticmethod
    def _normalize_name_value(value: str | None, fallback: str) -> str:
        text = str(value or "").strip()
        if not text:
            text = fallback
        return text.lower()

    @staticmethod
    def _normalize_email_value(email: str | None) -> str:
        return str(email or "").strip().lower()

    def _resolve_google_names(self, email: str, google_identity: GoogleIdentity) -> tuple[str, str]:
        given_name = str(google_identity.given_name or "").strip()
        family_name = str(google_identity.family_name or "").strip()
        full_name = str(google_identity.full_name or "").strip()

        if not given_name and full_name:
            parts = [part.strip() for part in full_name.split() if part.strip()]
            if parts:
                given_name = parts[0]
            if len(parts) > 1:
                family_name = " ".join(parts[1:])

        local_part = str(email or "user").split("@", 1)[0].strip() or "user"
        first_name = self._normalize_name_value(given_name, local_part)
        last_name = self._normalize_name_value(family_name, "user")
        return first_name, last_name

    def _build_session_user_profile(self, user: User, company: Company, user_role: str | None,
                                    login_method: str | None = None) -> dict:
        # Every way of signing in ends here, after the credentials were checked.
        if access_expired(company):
            return {'success': False, 'reason_code': 'DEMO_EXPIRED',
                    'message': self.i18n_service.t('errors.auth.demo_expired')}

        if access.Access.registered():
            # What the person can do over the company (BL-010, Fase 1), for screens and
            # prompt context; access is always decided with `access.can`.
            user_role = access.effective_role(company.short_name, user.email)
        auth_method = str(getattr(user, "auth_method", "local") or "local").lower()
        is_local = auth_method == "local"
        user_identifier = user.email
        user_profile = {
            "user_email": user.email,
            "user_fullname": f'{user.first_name} {user.last_name}',
            "user_is_local": is_local,
            "user_id": user.id,
            "user_role": user_role,
            "extras": {
                "auth_method": auth_method,
            }
        }
        if login_method:
            # How this session signed in, when it differs from the account's own method
            # (a local account entering through the company's identity provider).
            user_profile["extras"]["login_method"] = login_method
        if auth_method == "google":
            user_profile["extras"]["google_email_verified"] = bool(user.google_email_verified)
            if user.google_email:
                user_profile["extras"]["google_email"] = user.google_email

        self.save_user_profile(company, user_identifier, user_profile)
        self.set_session_for_user(company.short_name, user_identifier)

        return {
            'success': True,
            'user_identifier': user_identifier,
            'message': 'Login ok',
        }

    def _promote_bootstrap_owner_if_needed(self, company: Company, user: User) -> None:
        params = company.parameters if isinstance(company.parameters, dict) else {}
        pending_admin_email = self._normalize_email_value(params.get("bootstrap_admin_email"))
        user_email = self._normalize_email_value(getattr(user, "email", ""))

        if not pending_admin_email or pending_admin_email != user_email:
            return

        self.profile_repo.session.execute(
            update(user_company)
            .where(
                user_company.c.user_id == user.id,
                user_company.c.company_id == company.id,
            )
            .values(role="admin")
        )
        access.role_assigned(company.short_name, user_email, "admin")

        updated_params = dict(params)
        updated_params.pop("bootstrap_admin_email", None)
        updated_params["workspace_owner_email"] = user_email
        company.parameters = updated_params
        self.profile_repo.session.add(company)
        self.profile_repo.session.commit()

    def _find_user_by_google_subject(self, subject: str) -> User | None:
        # iat_user_identities first; google_sub for links made before it existed (BL-031).
        user = self.profile_repo.get_user_by_identity(GOOGLE_ISSUER, subject)
        return user or self.profile_repo.get_user_by_google_sub(subject)

    @staticmethod
    def _linked_google_subject(user: User) -> str | None:
        identity = user.find_identity(GOOGLE_ISSUER)
        return identity.subject if identity else user.google_sub

    def _has_other_google_account(self, user: User, subject: str) -> bool:
        linked = self._linked_google_subject(user)
        return self._is_google_auth_user(user) and bool(linked) and linked != subject

    def _link_user_to_google(self, user: User, google_identity: GoogleIdentity):
        user.auth_method = 'google'
        user.google_sub = google_identity.subject
        user.google_email = google_identity.email
        user.google_email_verified = bool(google_identity.email_verified)
        user.google_linked_at = user.google_linked_at or datetime.now()
        user.verified = True
        user.link_identity(GOOGLE_ISSUER, google_identity.subject,
                           google_identity.email, google_identity.email_verified)

        first_name, last_name = self._resolve_google_names(google_identity.email, google_identity)
        if not str(user.first_name or "").strip():
            user.first_name = first_name
        if not str(user.last_name or "").strip():
            user.last_name = last_name

    # A bcrypt hash of a random value nobody kept, with the cost of the real ones.
    NO_ACCOUNT_HASH = "$2b$12$dyYtOvcedivvCbmhgGe55.cE.8Q6lREaqTOpXDeRbl2qEpRjRGadC"

    def _check_local_credentials(self, email: str, password: str) -> tuple[User | None, dict | None]:
        # One answer for an unknown email, a Google account and a wrong password, and a hash
        # checked in the three: neither the text nor the time says which emails have an account.
        user = self.profile_repo.get_user_by_email(email)
        if not user:
            reason = "unregistered email"
        elif self._is_google_auth_user(user):
            reason = f"Google account (user_id={user.id})"
        elif not user.password:
            reason = f"account without password (user_id={user.id})"
        else:
            reason = None

        matches = check_password_hash(self.NO_ACCOUNT_HASH if reason else user.password, password or "")
        if reason or not matches:
            logging.info("Password sign-in refused: %s.", reason or "wrong password")
            return None, {'success': False, 'message': self.i18n_service.t('errors.auth.invalid_credentials')}

        return user, None

    def authenticate_local_credentials(self, email: str, password: str) -> dict:
        """
        Checks email and password without tying the user to a company and
        without opening a company session. Used by the company-less login,
        where the company is chosen afterwards among the user's memberships.
        """
        try:
            user, error = self._check_local_credentials(email, password)
            if error:
                return error

            if not user.verified:
                return {'success': False,
                        "message": self.i18n_service.t('errors.services.account_not_verified')}

            return {'success': True, 'user_identifier': user.email}
        except Exception as e:
            self._safe_rollback()
            return {'success': False, "message": unexpected_error_message(
                self.i18n_service, e, where="profile_service.authenticate_local_credentials")}

    def identify_google_user(self, google_identity: GoogleIdentity) -> dict:
        """
        Resolves an existing user from a Google identity without creating the
        user, linking the Google account or adding a company membership: the
        company-less login only lets in people who already belong somewhere.
        """
        email = str(google_identity.email or "").strip().lower()
        if not email or not google_identity.email_verified:
            return {
                "success": False,
                "message": self.i18n_service.t('errors.auth.google_email_not_verified'),
                "reason_code": "GOOGLE_EMAIL_NOT_VERIFIED",
            }

        user = self._find_user_by_google_subject(google_identity.subject)
        if user:
            if str(user.email or "").strip().lower() != email:
                return {
                    "success": False,
                    "message": self.i18n_service.t('errors.auth.google_account_email_changed'),
                    "reason_code": "GOOGLE_EMAIL_CHANGED",
                }
        else:
            user = self.profile_repo.get_user_by_email(email)
            if not user:
                return {
                    "success": False,
                    "message": self.i18n_service.t('errors.auth.user_not_found'),
                    "reason_code": "USER_NOT_FOUND",
                }
            if self._has_other_google_account(user, google_identity.subject):
                return {
                    "success": False,
                    "message": self.i18n_service.t('errors.auth.google_account_conflict'),
                    "reason_code": "GOOGLE_ACCOUNT_CONFLICT",
                }

        return {"success": True, "user_identifier": user.email}

    def set_global_identity(self, user_identifier: str, auth_method: str):
        """
        Records who authenticated through the company-less login. It is not a
        company session: no profile is built and no company page trusts it.
        """
        SessionManager.set_permanent(True)
        SessionManager.set(self.GLOBAL_IDENTITY_SESSION_KEY, {
            'user_identifier': user_identifier,
            'auth_method': auth_method,
            'authenticated_at': int(time.time()),
        })

    def get_global_identity(self) -> dict | None:
        identity = SessionManager.get(self.GLOBAL_IDENTITY_SESSION_KEY)
        if not isinstance(identity, dict) or not identity.get('user_identifier'):
            return None
        return identity

    def clear_global_identity(self):
        SessionManager.remove(self.GLOBAL_IDENTITY_SESSION_KEY)

    def enter_company(self, company_short_name: str, user_identifier: str) -> dict:
        """
        Opens a company session for somebody the company-less login already identified.
        The caller answers for that: nothing here checks who is asking, only that the
        person belongs to the company and that it is open.
        """
        try:
            user = self.profile_repo.get_user_by_email(user_identifier)
            company = self.profile_repo.get_company_by_short_name(company_short_name)
            if not user or not company or company not in user.companies:
                return {'success': False, 'reason_code': 'NOT_A_MEMBER',
                        'message': self.i18n_service.t('errors.services.user_not_authorized')}
            user_role = self.profile_repo.get_user_role_in_company(company.id, user.id)
            return self._build_session_user_profile(user, company, user_role)
        except Exception as e:
            self._safe_rollback()
            return {'success': False, 'message': unexpected_error_message(
                self.i18n_service, e, where="profile_service.enter_company")}

    def login(self, company_short_name: str, email: str, password: str) -> dict:
        try:
            user, error = self._check_local_credentials(email, password)
            if error:
                return error

            company = self.profile_repo.get_company_by_short_name(company_short_name)
            if not company:
                return {'success': False, "message": "missing company"}

            # check that user belongs to company
            if company not in user.companies:
                return {'success': False, "message": self.i18n_service.t('errors.services.user_not_authorized')}

            if not user.verified:
                return {'success': False,
                        "message": self.i18n_service.t('errors.services.account_not_verified')}

            if not self.login_methods(company_short_name).password and not access.is_owner(
                    company_short_name, user.email):
                return {'success': False, 'reason_code': 'PASSWORD_LOGIN_DISABLED',
                        "message": self.i18n_service.t('errors.auth.password_login_disabled')}

            user_role = self.profile_repo.get_user_role_in_company(company.id, user.id)

            return self._build_session_user_profile(user, company, user_role)
        except Exception as e:
            self._safe_rollback()
            logging.error(f"Error in login: {e}")
            return {'success': False, "message": unexpected_error_message(
                self.i18n_service, e, where="profile_service.login")}

    def save_user_profile(self, company: Company, user_identifier: str, user_profile: dict):
        """
        Private helper: Takes a pre-built profile, saves it to Redis, and sets the Flask cookie.
        """
        user_profile['company_short_name'] = company.short_name
        user_profile['user_identifier'] = user_identifier
        user_profile['id'] = user_identifier
        user_profile['company_id'] = company.id
        user_profile['company'] = company.name
        user_profile['language'] = self.lang_service.get_current_language()

        # save user_profile in Redis session
        self.session_context.save_profile_data(company.short_name, user_identifier, user_profile)

    def _get_company_sessions(self) -> dict[str, dict]:
        raw_sessions = SessionManager.get('company_sessions', {})
        return raw_sessions if isinstance(raw_sessions, dict) else {}

    def _resolve_session_company_short_name(self, company_short_name: str = None) -> str | None:
        if company_short_name:
            return company_short_name

        if has_request_context() and request.view_args and request.view_args.get('company_short_name'):
            return request.view_args.get('company_short_name')

        active_company_short_name = SessionManager.get('active_company_short_name')
        if active_company_short_name:
            return active_company_short_name

        company_sessions = self._get_company_sessions()
        if len(company_sessions) == 1:
            return next(iter(company_sessions.keys()))

        return None

    def set_session_for_user(self, company_short_name: str, user_identifier:str ):
        # save a min Flask session cookie for this user
        SessionManager.set_permanent(True)
        company_sessions = self._get_company_sessions()
        company_sessions[company_short_name] = {
            'user_identifier': user_identifier,
        }
        SessionManager.set('company_sessions', company_sessions)
        SessionManager.set('active_company_short_name', company_short_name)
        # The Google and SSO callbacks have no company in their URL: until here the request
        # spoke the language of whichever company was open before.
        self.lang_service.forget_current_language()

    def _set_active_company_short_name(self, company_short_name: str | None):
        if not company_short_name:
            return
        if SessionManager.get('active_company_short_name') == company_short_name:
            return
        SessionManager.set('active_company_short_name', company_short_name)

    def clear_session_for_company(self, company_short_name: str):
        company_sessions = self._get_company_sessions()
        if company_short_name in company_sessions:
            company_sessions.pop(company_short_name, None)

        if company_sessions:
            SessionManager.set('company_sessions', company_sessions)
        else:
            SessionManager.remove('company_sessions')

        active_company_short_name = SessionManager.get('active_company_short_name')
        if active_company_short_name == company_short_name:
            if company_sessions:
                SessionManager.set('active_company_short_name', next(iter(company_sessions.keys())))
            else:
                SessionManager.remove('active_company_short_name')

    def get_current_session_info(self, company_short_name: str = None) -> dict:
        """
         Gets the current web user's profile from the unified session.
         This is the standard way to access user data for web requests.
        """
        resolved_company_short_name = self._resolve_session_company_short_name(company_short_name)
        if not resolved_company_short_name:
            return {}

        company_sessions = self._get_company_sessions()
        session_entry = company_sessions.get(resolved_company_short_name) or {}
        user_identifier = session_entry.get('user_identifier')

        if not user_identifier:
            # No authenticated web user.
            return {}

        # A session opened before a demo ended does not outlive it.
        if access_expired(self.profile_repo.get_company_by_short_name(resolved_company_short_name)):
            return {}

        # Keep the fallback session pointer aligned with the company currently
        # resolved for this request. This helps any subsequent non-scoped reads.
        self._set_active_company_short_name(resolved_company_short_name)

        # 2. Use the identifiers to fetch the full, authoritative profile from Redis.
        profile = self.session_context.get_profile_data(resolved_company_short_name, user_identifier)

        return {
            "user_identifier": user_identifier,
            "company_short_name": resolved_company_short_name,
            "profile": profile
        }

    def get_role_in_company(self, company_short_name: str, user_identifier: str) -> str | None:
        """
        The person's role in the company as iat_user_company records it; None if
        not a member. Every authorization reads the role here, never from the
        stored session profile: an SSO hook writes that profile (BL-010, Fase 0).
        """
        try:
            company = self.profile_repo.get_company_by_short_name(company_short_name)
            user = self.profile_repo.get_user_by_email(str(user_identifier or "").strip().lower()) if company else None
            return self.profile_repo.get_user_role_in_company(company.id, user.id) if user else None
        except Exception as exc:
            logging.warning("Role of %s in %s could not be read: %s", user_identifier, company_short_name, exc)
            return None

    def _account_user(self, company_short_name: str, session_info: dict):
        profile = session_info.get("profile") or {}
        method = (profile.get("extras") or {}).get("auth_method")
        if not profile.get("user_is_local") and method not in ("google", "sso"):
            return None
        user = self.profile_repo.get_user_by_email(session_info["user_identifier"])
        company = self.profile_repo.get_company_by_short_name(company_short_name)
        if not user or not company or not self.profile_repo.get_user_role_in_company(company.id, user.id):
            return None
        return user

    def get_account_profile(self, company_short_name: str, session_info: dict) -> dict:
        profile = session_info.get("profile") or {}
        user = self._account_user(company_short_name, session_info)
        method = str(user.auth_method or "local") if user else "corporate"
        return {
            "first_name": user.first_name if user else "",
            "last_name": user.last_name if user else "",
            "full_name": f"{user.first_name} {user.last_name}" if user else profile.get("user_fullname", ""),
            "email": profile.get("user_email") or session_info["user_identifier"],
            "role": (access.effective_role(company_short_name, session_info["user_identifier"])
                     if access.Access.registered() else profile.get("user_role")) or "user",
            "auth_method": method,
            "can_edit_name": bool(user and method == "local"),
            "language": self.lang_service.get_current_language(),
            "language_is_browser_only": user is None,
        }

    def update_account(self, company_short_name: str, session_info: dict, *, action: str,
                       first_name: str = "", last_name: str = "", language: str = "") -> dict:
        if session_info.get("company_short_name") != company_short_name or not session_info.get("profile"):
            return {"error": "ui.account.update_failed", "status_code": 403}
        user = self._account_user(company_short_name, session_info)
        profile = dict(session_info["profile"])
        identifier = session_info["user_identifier"]
        try:
            if action == "update_profile":
                if not user or str(user.auth_method or "local") != "local":
                    return {"error": "ui.account.managed_identity", "status_code": 403}
                first_name, last_name = first_name.strip(), last_name.strip()
                if not all(0 < len(value) <= 100 and not any(ord(c) < 32 for c in value)
                           for value in (first_name, last_name)):
                    return {"error": "ui.account.invalid_name"}
                self.profile_repo.update_user(identifier, first_name=first_name, last_name=last_name)
                profile["user_fullname"] = f"{first_name} {last_name}"
            elif action == "update_preferences":
                if language not in {"es", "en"}:
                    return {"error": "errors.general.unsupported_language"}
                if user:
                    self.profile_repo.update_user(identifier, preferred_language=language)
                else:
                    preferences = SessionManager.get("account_languages", {})
                    preferences.setdefault(company_short_name, {})[identifier] = language
                    SessionManager.set("account_languages", preferences)
                profile["language"] = language
            else:
                return {"error": "ui.account.update_failed"}
            self.session_context.save_profile_data(company_short_name, identifier, profile)
            return {"success": True}
        except Exception:
            self._safe_rollback()
            logging.exception("Failed to update account for %s/%s", company_short_name, identifier)
            return {"error": "ui.account.update_failed", "status_code": 500}

    def update_user_language(self, user_identifier: str, new_lang: str) -> dict:
        """
        Business logic to update a user's preferred language.
        It validates the language and then calls the generic update method.
        """
        # 1. Validate that the language is supported by checking the loaded translations.
        if new_lang not in self.i18n_service.translations:
            return {'success': False, 'error_message': self.i18n_service.t('errors.general.unsupported_language')}

        try:
            # 2. Call the generic update_user method, passing the specific field to update.
            self.update_user(user_identifier, preferred_language=new_lang)
            return {'success': True, 'message': 'Language updated successfully.'}
        except Exception as e:
            self._safe_rollback()
            # Log the error and return a generic failure message.
            logging.error(f"Failed to update language for {user_identifier}: {e}")
            return {'success': False, 'error_message': unexpected_error_message(self.i18n_service, e, where="profile_service")}


    def get_profile_by_identifier(self, company_short_name: str, user_identifier: str) -> dict:
        """
        Fetches a user profile directly by their identifier, bypassing the Flask session.
        This is ideal for API-side checks.
        """
        if not company_short_name or not user_identifier:
            return {}
        return self.session_context.get_profile_data(company_short_name, user_identifier)

    def login_with_google(
        self,
        company_short_name: str,
        google_identity: GoogleIdentity,
        lang: str | None = None,
        welcome_url: str | None = None,
    ) -> dict:
        try:
            company = self.profile_repo.get_company_by_short_name(company_short_name)
            if not company:
                return {
                    "success": False,
                    "message": self.i18n_service.t('errors.signup.company_not_found', company_name=company_short_name),
                    "reason_code": "COMPANY_NOT_FOUND",
                }

            if not self.login_methods(company_short_name).google:
                return {
                    "success": False,
                    "message": self.i18n_service.t('errors.auth.google_login_disabled'),
                    "reason_code": "GOOGLE_LOGIN_DISABLED",
                }

            email = str(google_identity.email or "").strip().lower()
            if not email or not google_identity.email_verified:
                return {
                    "success": False,
                    "message": self.i18n_service.t('errors.auth.google_email_not_verified'),
                    "reason_code": "GOOGLE_EMAIL_NOT_VERIFIED",
                }

            user = None
            persisted = False
            new_google_user = False
            user_by_google_sub = self._find_user_by_google_subject(google_identity.subject)

            provisioning_outcome = "existing_google_subject"
            policy_metadata = {}

            if user_by_google_sub:
                logging.debug(
                    "Google login matched existing google_sub. company=%s email=%s user_id=%s",
                    company_short_name,
                    email,
                    user_by_google_sub.id,
                )
                user = user_by_google_sub
                if str(user.email or "").strip().lower() != email:
                    return {
                        "success": False,
                        "message": self.i18n_service.t('errors.auth.google_account_email_changed'),
                        "reason_code": "GOOGLE_EMAIL_CHANGED",
                    }
                self._link_user_to_google(user, google_identity)
                persisted = True
            else:
                user = self.profile_repo.get_user_by_email(email)
                if user:
                    logging.debug(
                        "Google login matched existing email. company=%s email=%s user_id=%s current_auth_method=%s",
                        company_short_name,
                        email,
                        user.id,
                        getattr(user, "auth_method", None),
                    )
                    if self._has_other_google_account(user, google_identity.subject):
                        return {
                            "success": False,
                            "message": self.i18n_service.t('errors.auth.google_account_conflict'),
                            "reason_code": "GOOGLE_ACCOUNT_CONFLICT",
                        }
                    self._link_user_to_google(user, google_identity)
                    persisted = True
                else:
                    logging.debug(
                        "Google login creating new user. company=%s email=%s",
                        company_short_name,
                        email,
                    )
                    first_name, last_name = self._resolve_google_names(email, google_identity)
                    provisioning_outcome = "new_google_user"
                    new_google_user = True
                    user = User(
                        email=email,
                        password=None,
                        auth_method='google',
                        first_name=first_name,
                        last_name=last_name,
                        verified=True,
                        google_sub=google_identity.subject,
                        google_email=email,
                        google_email_verified=True,
                        google_linked_at=datetime.now(),
                    )
                    user.link_identity(GOOGLE_ISSUER, google_identity.subject, email, True)

            if company not in user.companies:
                logging.debug(
                    "Google login evaluating company association. company=%s email=%s",
                    company_short_name,
                    email,
                )
                policy_decision = self.signup_policy_resolver.evaluate_signup(
                    company_short_name=company_short_name,
                    email=email,
                    invite_token=None,
                )
                policy_metadata = dict(policy_decision.metadata or {})
                if not policy_decision.allowed:
                    self._safe_rollback()
                    logging.info(
                        "Google login blocked by signup policy. company=%s email=%s policy=%s metadata=%s",
                        company_short_name,
                        email,
                        policy_metadata.get("policy_mode") or "unknown",
                        policy_metadata,
                    )
                    if policy_decision.reason_message:
                        message = policy_decision.reason_message
                    elif policy_decision.reason_key:
                        message = self.i18n_service.t(policy_decision.reason_key)
                    else:
                        message = self.i18n_service.t('errors.signup.signup_not_allowed')
                    return {
                        "success": False,
                        "message": message,
                        "reason_code": "SIGNUP_NOT_ALLOWED",
                    }
                if not self.signup_policy_resolver.claim_signup(
                    company_short_name, email, verified_email=True,
                ):
                    self._safe_rollback()
                    return {
                        "success": False,
                        "message": self.i18n_service.t('errors.signup.signup_not_allowed'),
                        "reason_code": "SIGNUP_NOT_ALLOWED",
                    }
                user.companies.append(company)
                provisioning_outcome = "company_associated" if user.id is not None else provisioning_outcome
                persisted = True

            if user.id is None:
                logging.debug(
                    "Google login persisting new user. company=%s email=%s",
                    company_short_name,
                    email,
                )
                self.profile_repo.create_user(user)
                provisioning_outcome = "created_and_associated"
                if new_google_user:
                    try:
                        self.send_google_welcome_email(
                            user=user,
                            company_short_name=company_short_name,
                            lang=lang,
                            welcome_url=welcome_url,
                            display_name=google_identity.given_name,
                        )
                    except Exception:
                        logging.exception(
                            "Google account welcome email failed. company=%s email=%s",
                            company_short_name,
                            email,
                        )
            elif persisted:
                logging.debug(
                    "Google login saving existing user updates. company=%s email=%s user_id=%s",
                    company_short_name,
                    email,
                    user.id,
                )
                self.profile_repo.save_user(user)

            logging.info(
                "Google login provisioning success. company=%s email=%s outcome=%s policy_mode=%s metadata=%s",
                company_short_name,
                email,
                provisioning_outcome,
                (policy_metadata.get("policy_mode") or "existing_membership"),
                policy_metadata,
            )

            user_role = self.profile_repo.get_user_role_in_company(company.id, user.id)
            return self._build_session_user_profile(user, company, user_role)
        except Exception as e:
            self._safe_rollback()
            return {
                "success": False,
                "message": unexpected_error_message(self.i18n_service, e, where="profile_service"),
                "reason_code": "UNEXPECTED_ERROR",
            }

    @staticmethod
    def _sso_email_is_trusted(identity: OidcIdentity, provider: CompanyIdentityProvider) -> bool:
        """
        BL-031: believe the provider when it says whether the e-mail is verified;
        when it does not say (Entra ID), trust only the company's own domains.
        """
        if identity.email_verified is not None:
            return identity.email_verified
        domain = (identity.email or "").rsplit("@", 1)[-1].lower()
        trusted = {str(d or "").strip().lower().lstrip("@") for d in provider.trusted_email_domains}
        return bool(domain) and domain in trusted

    def login_with_sso(self, provider: CompanyIdentityProvider, identity: OidcIdentity) -> dict:
        """
        Opens a company session for someone the company's identity provider just
        signed in. The account is found by (issuer, subject); an existing account
        with the same, trusted e-mail is linked to it; otherwise a new account is
        created. Joining the company is decided by its Signup Policy, as with Google.
        """
        company_short_name = provider.company_short_name

        def refuse(reason_code: str, key: str = 'errors.auth.sso_login_failed', message: str | None = None):
            self._safe_rollback()
            return {"success": False, "reason_code": reason_code,
                    "message": message or self.i18n_service.t(key)}

        try:
            company = self.profile_repo.get_company_by_short_name(company_short_name)
            if not company:
                return refuse("COMPANY_NOT_FOUND")

            email = str(identity.email or "").strip().lower()
            if not email or "@" not in email:
                return refuse("SSO_EMAIL_MISSING", 'errors.auth.sso_email_missing')
            if not self._sso_email_is_trusted(identity, provider):
                return refuse("SSO_EMAIL_NOT_TRUSTED", 'errors.auth.sso_email_not_trusted')

            outcome = "existing_identity"
            user = self.profile_repo.get_user_by_identity(identity.issuer, identity.subject)
            if user is None:
                user = self.profile_repo.get_user_by_email(email)
                if user is not None:
                    linked = user.find_identity(identity.issuer)
                    if linked is not None and linked.subject != identity.subject:
                        # Another account at the same provider already owns this user.
                        return refuse("SSO_ACCOUNT_CONFLICT", 'errors.auth.sso_account_conflict')
                    outcome = "linked_existing_user"
                else:
                    first_name, last_name = self._resolve_google_names(email, identity)
                    user = User(email=email, password=None, auth_method='sso',
                                first_name=first_name, last_name=last_name, verified=True)
                    outcome = "new_sso_user"

            user.link_identity(identity.issuer, identity.subject, email, True)
            user.verified = True

            policy_metadata = {}
            if company not in user.companies:
                decision = self.signup_policy_resolver.evaluate_signup(
                    company_short_name=company_short_name, email=email, invite_token=None)
                policy_metadata = dict(decision.metadata or {})
                if not decision.allowed:
                    logging.info("SSO login blocked by signup policy. company=%s email=%s policy=%s",
                                 company_short_name, email, policy_metadata.get("policy_mode") or "unknown")
                    message = decision.reason_message or (
                        self.i18n_service.t(decision.reason_key) if decision.reason_key else None)
                    return refuse("SIGNUP_NOT_ALLOWED", 'errors.signup.signup_not_allowed', message)
                if not self.signup_policy_resolver.claim_signup(company_short_name, email, verified_email=True):
                    return refuse("SIGNUP_NOT_ALLOWED", 'errors.signup.signup_not_allowed')
                user.companies.append(company)
                if outcome != "new_sso_user":
                    outcome = "company_associated"

            if user.id is None:
                self.profile_repo.create_user(user)
            else:
                self.profile_repo.save_user(user)

            logging.info("SSO login success. company=%s provider=%s email=%s outcome=%s policy_mode=%s",
                         company_short_name, provider.provider_type, email, outcome,
                         policy_metadata.get("policy_mode") or "existing_membership")

            user_role = self.profile_repo.get_user_role_in_company(company.id, user.id)
            return self._build_session_user_profile(user, company, user_role, login_method="sso")
        except Exception as e:
            self._safe_rollback()
            return {"success": False, "reason_code": "UNEXPECTED_ERROR",
                    "message": unexpected_error_message(self.i18n_service, e, where="profile_service.login_with_sso")}

    def send_google_welcome_email(
        self,
        *,
        user: User,
        company_short_name: str,
        lang: str | None = None,
        welcome_url: str | None = None,
        display_name: str | None = None,
    ):
        name = str(display_name or user.first_name or user.email.split("@", 1)[0]).strip()
        email = str(user.email or "").strip()
        safe_url = escape(str(welcome_url or "").strip(), quote=True)
        subject = self.i18n_service.t("emails.google_welcome.subject", lang=lang)
        continue_block = ""
        if safe_url:
            continue_block = f"""
                <p style="text-align:center; margin:28px 0;">
                    <a href="{safe_url}" style="display:inline-block; background:#4a55a2; color:#fff; text-decoration:none; padding:12px 22px; border-radius:7px; font-weight:700;">
                        {escape(self.i18n_service.t("emails.google_welcome.cta", lang=lang))}
                    </a>
                </p>
            """
        body = f"""
            <!DOCTYPE html>
            <html>
            <head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
            <body style="font-family:Arial,sans-serif; background:#f5f7fc; margin:0; padding:24px; color:#1f2641;">
                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                    <tr><td align="center">
                        <table role="presentation" width="600" cellpadding="28" cellspacing="0" border="0" style="max-width:600px; width:100%; background:#fff; border:1px solid #d6def2; border-radius:12px;">
                            <tr><td>
                                <div style="font-size:22px; font-weight:800; color:#4a55a2; margin-bottom:22px;">IAToolkit</div>
                                <h1 style="font-size:24px; margin:0 0 18px;">{escape(self.i18n_service.t("emails.google_welcome.title", lang=lang))}</h1>
                                <p>{escape(self.i18n_service.t("emails.google_welcome.greeting", lang=lang, name=name))}</p>
                                <p>{escape(self.i18n_service.t("emails.google_welcome.intro", lang=lang))}</p>
                                <p style="background:#eef0f9; border-radius:8px; padding:14px;">
                                    {escape(self.i18n_service.t("emails.google_welcome.account", lang=lang, email=email))}
                                </p>
                                <p>{escape(self.i18n_service.t("emails.google_welcome.password_note", lang=lang))}</p>
                                {continue_block}
                                <p style="font-size:13px; color:#6b7386; margin-top:28px;">{escape(self.i18n_service.t("emails.google_welcome.security_note", lang=lang))}</p>
                            </td></tr>
                        </table>
                    </td></tr>
                </table>
            </body>
            </html>
        """
        return self.mail_service.send_mail(
            company_short_name=company_short_name,
            recipient=user.email,
            subject=subject,
            body=body,
        )


    def _invitation_is_for(self, company_short_name: str, invite_token: str | None, email: str) -> bool:
        """Whether invite_token is a pending invitation to this company for this address."""
        if not invite_token:
            return False
        try:
            invited_email = self.signup_policy_resolver.invitation_email(company_short_name, invite_token)
        except Exception as exc:
            logging.warning("Invitation lookup failed for %s: %s", company_short_name, type(exc).__name__)
            return False
        return bool(invited_email) and str(invited_email).strip().lower() == str(email or "").strip().lower()

    def signup(self,
               company_short_name: str,
               email: str,
               first_name: str,
               last_name: str,
               password: str,
               confirm_password: str,
               verification_url: str,
               invite_token: str = None) -> dict:
        try:

            # get company info
            company = self.profile_repo.get_company_by_short_name(company_short_name)
            if not company:
                return {
                    "error": self.i18n_service.t('errors.signup.company_not_found', company_name=company_short_name)}

            if not self.login_methods(company_short_name).password:
                return {"error": self.i18n_service.t('errors.signup.password_signup_disabled')}

            # normalize  format's
            email = email.lower()

            policy_decision = self.signup_policy_resolver.evaluate_signup(
                company_short_name=company_short_name,
                email=email,
                invite_token=invite_token,
            )
            if not policy_decision.allowed:
                if policy_decision.reason_message:
                    return {"error": policy_decision.reason_message}
                if policy_decision.reason_key:
                    return {"error": self.i18n_service.t(policy_decision.reason_key)}
                return {"error": self.i18n_service.t('errors.signup.signup_not_allowed')}

            # Arriving through an invitation sent to this very address proves the
            # address: no verification e-mail, and the view can sign the person in.
            # Read before claiming, which consumes the invitation.
            invited = self._invitation_is_for(company_short_name, invite_token, email)

            # check if user exists
            existing_user = self.profile_repo.get_user_by_email(email)
            if existing_user:
                if self._is_google_auth_user(existing_user):
                    return {"error": self.i18n_service.t('errors.signup.google_account_requires_google_login', email=email)}

                # validate password
                if not existing_user.password or not self.bcrypt.check_password_hash(existing_user.password, password):
                    return {"error": self.i18n_service.t('errors.signup.incorrect_password_for_existing_user', email=email)}

                # check if register
                if company in existing_user.companies:
                    return {"error": self.i18n_service.t('errors.signup.user_already_registered', email=email)}
                else:
                    # add new company to existing user
                    if not self.signup_policy_resolver.claim_signup(
                        company_short_name, email, invite_token,
                    ):
                        self._safe_rollback()
                        return {"error": self.i18n_service.t('errors.signup.signup_not_allowed')}
                    existing_user.companies.append(company)
                    self.profile_repo.save_user(existing_user)
                    self._promote_bootstrap_owner_if_needed(company, existing_user)
                    return {"message": self.i18n_service.t('flash_messages.user_associated_success'),
                            "invited_signup": invited}

            # add the new user
            if password != confirm_password:
                return {"error": self.i18n_service.t('errors.signup.password_mismatch')}

            is_valid, message = self.validate_password(password)
            if not is_valid:
                # Translate the key returned by validate_password
                return {"error": self.i18n_service.t(message)}

            # encrypt the password
            hashed_password = self.bcrypt.generate_password_hash(password).decode('utf-8')

            # account verification can be skiped with this security parameter
            verified = False
            cfg = self.config_service.get_configuration(company_short_name, 'parameters')
            if invited or (cfg and not cfg.get('verify_account', True)):
                verified = True
                message = self.i18n_service.t('flash_messages.signup_success_no_verification')

            # create the new user
            new_user = User(email=email,
                            password=hashed_password,
                            auth_method='local',
                            first_name=first_name.lower(),
                            last_name=last_name.lower(),
                            verified=verified,
                            verification_url=verification_url
                            )

            # associate new company to user
            if not self.signup_policy_resolver.claim_signup(
                company_short_name, email, invite_token,
            ):
                self._safe_rollback()
                return {"error": self.i18n_service.t('errors.signup.signup_not_allowed')}
            new_user.companies.append(company)

            # and create in the database
            self.profile_repo.create_user(new_user)
            self._promote_bootstrap_owner_if_needed(company, new_user)

            # send email with verification
            if not verified:
                self.send_verification_email(new_user, company_short_name)
                message = self.i18n_service.t('flash_messages.signup_success')

            return {"message": message, "invited_signup": invited}
        except Exception as e:
            self._safe_rollback()
            return {"error": unexpected_error_message(self.i18n_service, e, where="profile_service")}

    def update_user(self, email: str, **kwargs) -> User:
        return self.profile_repo.update_user(email, **kwargs)

    def verify_account(self, email: str):
        try:
            # check if user exist
            user = self.profile_repo.get_user_by_email(email)
            if not user:
                return {"error": self.i18n_service.t('errors.verification.user_not_found')}

            # activate the user account
            self.profile_repo.verify_user(email)
            return {"message": self.i18n_service.t('flash_messages.account_verified_success')}

        except Exception as e:
            self._safe_rollback()
            return {"error": unexpected_error_message(self.i18n_service, e, where="profile_service")}

    def change_password(self,
                         email: str,
                         temp_code: str,
                         new_password: str,
                         confirm_password: str):
        try:
            client_ip = rate_limiter.client_ip(request) if has_request_context() else None
            if rate_limiter.over_limit('password_change_ip', client_ip,
                                       rate_limiter.PASSWORD_CHANGE_ATTEMPTS_PER_IP):
                return {"error": self.i18n_service.t('errors.auth.too_many_attempts')}

            if new_password != confirm_password:
                return {"error": self.i18n_service.t('errors.change_password.password_mismatch')}

            # check the temporary code
            user = self.profile_repo.get_user_by_email(email)
            if self._is_google_auth_user(user):
                return {"error": self.i18n_service.t('errors.change_password.google_account_password_disabled')}
            if not user or not self._temp_code_matches(user, temp_code):
                return {"error": self.i18n_service.t('errors.change_password.invalid_temp_code')}

            # the same password policy as on signup
            is_valid, message_key = self.validate_password(new_password or '')
            if not is_valid:
                return {"error": self.i18n_service.t(message_key)}

            # encrypt and save the password, make the temporary code invalid
            hashed_password = self.bcrypt.generate_password_hash(new_password).decode('utf-8')
            self.profile_repo.update_password(email, hashed_password)
            self.profile_repo.reset_temp_code(email)
            security_counters.forget_failures(email)

            return {"message": self.i18n_service.t('flash_messages.password_changed_success')}
        except Exception as e:
            self._safe_rollback()
            return {"error": unexpected_error_message(self.i18n_service, e, where="profile_service")}

    def forgot_password(self, company_short_name: str, email: str, reset_url: str):
        # The answer is the same whether or not the email is registered (or belongs to
        # a Google account): it must not tell anyone which emails have an account (BL-030).
        success = {"message": self.i18n_service.t('flash_messages.forgot_password_success')}
        try:
            # Too many requests for this mailbox or from this IP: same answer, no email (BL-030).
            client_ip = rate_limiter.client_ip(request) if has_request_context() else None
            if rate_limiter.over_limit('reset_request_ip', client_ip,
                                       rate_limiter.PASSWORD_RESET_REQUESTS_PER_IP) or \
                    rate_limiter.over_limit('reset_request_account', email,
                                            rate_limiter.PASSWORD_RESET_REQUESTS_PER_ACCOUNT):
                return success

            user = self.profile_repo.get_user_by_email(email)
            if not user:
                logging.info("Password reset requested for an unregistered email.")
                return success

            if self._is_google_auth_user(user):
                logging.info("Password reset requested for a Google account (user_id=%s).", user.id)
                return success

            # A random code, stored only as its hash, valid for a short time.
            temp_code = ''.join(secrets.choice(self.TEMP_CODE_ALPHABET) for _ in range(self.TEMP_CODE_LENGTH))
            expires_at = datetime.now() + timedelta(minutes=self.TEMP_CODE_TTL_MINUTES)
            self.profile_repo.set_temp_code(email, self._hash_temp_code(temp_code), expires_at)

            # send email to the user
            self.send_forgot_password_email(company_short_name, user, reset_url, temp_code)

            return success
        except Exception as e:
            self._safe_rollback()
            return {"error": unexpected_error_message(self.i18n_service, e, where="profile_service")}

    # Password reset code (BL-030): 8 characters from 36, 15 minutes, 5 wrong attempts.
    TEMP_CODE_ALPHABET = string.ascii_uppercase + string.digits
    TEMP_CODE_LENGTH = 8
    TEMP_CODE_TTL_MINUTES = 15
    TEMP_CODE_MAX_ATTEMPTS = 5

    @staticmethod
    def _hash_temp_code(temp_code: str) -> str:
        normalized = str(temp_code or '').strip().upper()
        return hashlib.sha256(normalized.encode('utf-8')).hexdigest()

    def _temp_code_matches(self, user: User, temp_code: str) -> bool:
        """
        True when `temp_code` is the user's current reset code. A wrong code counts
        as an attempt; once the attempts run out, or the code expires, it stops
        working and a new one has to be requested.
        """
        stored_hash = getattr(user, 'temp_code', None)
        expires_at = getattr(user, 'temp_code_expires_at', None)
        if not stored_hash or not expires_at or datetime.now() > expires_at:
            return False

        attempts = int(getattr(user, 'temp_code_attempts', 0) or 0)
        if attempts >= self.TEMP_CODE_MAX_ATTEMPTS:
            return False

        if temp_code and hmac.compare_digest(stored_hash, self._hash_temp_code(temp_code)):
            return True

        attempts += 1
        if attempts >= self.TEMP_CODE_MAX_ATTEMPTS:
            self.profile_repo.reset_temp_code(user.email)
        else:
            self.profile_repo.record_failed_temp_code(user.email, attempts)
        return False

    def validate_password(self, password):
        """
        Validates that a password meets all requirements.
        Returns (True, "...") on success, or (False, "translation.key") on failure.
        """
        if len(password) < 8:
            return False, "errors.validation.password_too_short"

        if not any(char.isupper() for char in password):
            return False, "errors.validation.password_no_uppercase"

        if not any(char.islower() for char in password):
            return False, "errors.validation.password_no_lowercase"

        if not any(char.isdigit() for char in password):
            return False, "errors.validation.password_no_digit"

        if not re.search(r'[!@#$%^&*(),.?":{}|<>]', password):
            return False, "errors.validation.password_no_special_char"

        return True, "Password is valid."

    def get_companies(self):
        return self.profile_repo.get_companies()

    def get_company_by_short_name(self, short_name: str) -> Company:
        return self.profile_repo.get_company_by_short_name(short_name)

    def get_company_users(self, company_short_name: str) -> List[Dict]:
        company = self.profile_repo.get_company_by_short_name(company_short_name)
        if not company:
            return []

        # get the company users from the repo
        company_users =  self.profile_repo.get_company_users_with_details(company_short_name)

        effective = access.effective_roles(company_short_name, [u.email for u, _, _ in company_users]) \
            if access.Access.registered() else {}
        users_data = []
        for user, role, last_access in company_users:
            role = effective.get(user.email, role) if access.Access.registered() else role
            users_data.append({
                "first_name": user.first_name,
                "last_name": user.last_name,
                "email": user.email,
                "created": user.created_at,
                "verified": user.verified,
                "role": role or "user",
                "last_access": last_access
            })

        return users_data

    def send_verification_email(self, new_user: User, company_short_name):
        # send verification account email
        subject = f"Verificación de Cuenta - {company_short_name}"
        body = f"""
            <!DOCTYPE html>
            <html>
            <head>
                <meta charset="UTF-8">
                <meta name="viewport" content="width=device-width, initial-scale=1.0">
                <title>Verificación de Cuenta - {company_short_name}</title>
            </head>
            <body style="font-family: Arial, sans-serif; background-color: #f4f4f4; margin: 0; padding: 0;">
                <table role="presentation" width="100%" bgcolor="#f4f4f4" cellpadding="0" cellspacing="0" border="0">
                    <tr>
                        <td align="center">
                            <table role="presentation" width="600" bgcolor="#ffffff" cellpadding="20" cellspacing="0" border="0" style="border-radius: 8px; box-shadow: 0px 0px 10px rgba(0, 0, 0, 0.1);">
                                
                                <tr>
                                    <td style="text-align: left; font-size: 16px; color: #333;">
                                        <p>Hola <strong>{new_user.first_name}</strong>,</p>
                                        <p>¡Bienvenido a <strong>IAToolkit</strong>! Estamos encantados de tenerte con nosotros.</p>
                                        <p>Para comenzar, verifica tu cuenta haciendo clic en el siguiente botón:</p>
                                        <p style="text-align: center; margin: 20px 0;">
                                            <a href="{new_user.verification_url}"
                                               style="background-color: #007bff; color: #ffffff; text-decoration: none; padding: 12px 24px; border-radius: 5px; font-size: 16px; display: inline-block;">
                                                Verificar Cuenta
                                            </a>
                                        </p>
                                        <p>Si no puedes hacer clic en el botón, copia y pega el siguiente enlace en tu navegador:</p>
                                        <p style="word-break: break-word; color: #007bff;">
                                            <a href="{new_user.verification_url}"
                                               style="color: #007bff;">
                                                {new_user.verification_url}
                                            </a>
                                        </p>
                                        <p>Si no creaste una cuenta en {company_short_name}, simplemente ignora este correo.</p>
                                        <p>¡Gracias por unirte a nuestra comunidad!</p>
                                        <p style="margin-top: 20px;">Saludos,<br><strong>El equipo de {company_short_name}</strong></p>
                                    </td>
                                </tr>
                            </table>
                            <p style="font-size: 12px; color: #666; margin-top: 10px;">
                                Este es un correo automático, por favor no respondas a este mensaje.
                            </p>
                        </td>
                    </tr>
                </table>
            </body>
            </html>
            """
        self.mail_service.send_mail(company_short_name=company_short_name,
                                    recipient=new_user.email,
                                    subject=subject,
                                    body=body)

    def send_forgot_password_email(self, company_short_name: str, user: User, reset_url: str, temp_code: str):
        # send email to the user
        subject = f"Recuperación de Contraseña "
        body = f"""
                <!DOCTYPE html>
                <html>
                <head>
                    <meta charset="UTF-8">
                    <meta name="viewport" content="width=device-width, initial-scale=1.0">
                    <title>Restablecer Contraseña </title>
                </head>
                <body style="font-family: Arial, sans-serif; background-color: #f4f4f4; margin: 0; padding: 0;">
                    <table role="presentation" width="100%" bgcolor="#f4f4f4" cellpadding="0" cellspacing="0" border="0">
                        <tr>
                            <td align="center">
                                <table role="presentation" width="600" bgcolor="#ffffff" cellpadding="20" cellspacing="0" border="0" style="border-radius: 8px; box-shadow: 0px 0px 10px rgba(0, 0, 0, 0.1);">
            
                                    <tr>
                                        <td style="text-align: left; font-size: 16px; color: #333;">
                                            <p>Hola <strong>{user.first_name}</strong>,</p>
                                            <p>Hemos recibido una solicitud para restablecer tu contraseña. </p>
                                            <p>Utiliza el siguiente botón para ingresar tu código temporal y cambiar tu contraseña:</p>
                                            <p style="text-align: center; margin: 20px 0;">
                                                <a href="{reset_url}"
                                                   style="background-color: #007bff; color: #ffffff; text-decoration: none; padding: 12px 24px; border-radius: 5px; font-size: 16px; display: inline-block;">
                                                    Restablecer Contraseña
                                                </a>
                                            </p>
                                            <p><strong>Tu código temporal es:</strong></p>
                                            <p style="font-size: 20px; font-weight: bold; text-align: center; background-color: #f8f9fa; padding: 10px; border-radius: 5px; border: 1px solid #ccc;">
                                                {escape(temp_code)}
                                            </p>
                                            <p>Si el botón no funciona, también puedes copiar y pegar el siguiente enlace en tu navegador:</p>
                                            <p style="word-break: break-word; color: #007bff;">
                                                <a href="{reset_url}" style="color: #007bff;">{reset_url}</a>
                                            </p>
                                            <p>Si no solicitaste este cambio, ignora este correo. Tu cuenta permanecerá segura.</p>
                                            <p style="margin-top: 20px;">Saludos,<br><strong>El equipo de TI</strong></p>
                                        </td>
                                    </tr>
                                </table>
                                <p style="font-size: 12px; color: #666; margin-top: 10px;">
                                    Este es un correo automático, por favor no respondas a este mensaje.
                                </p>
                            </td>
                        </tr>
                    </table>
                </body>
                </html>
                """

        self.mail_service.send_mail(company_short_name=company_short_name,
                                    recipient=user.email,
                                    subject=subject,
                                    body=body)
        return {"message": self.i18n_service.t('services.mail_change_password') }
