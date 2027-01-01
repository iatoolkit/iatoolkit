# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

from flask import Flask, url_for, get_flashed_messages, request
from flask_session import Session
from flask_injector import FlaskInjector
from flask_bcrypt import Bcrypt
from flask_cors import CORS
from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.common.graph_injector import GraphInjector
from iatoolkit.repositories.database_manager import DatabaseManager
from iatoolkit.common.interfaces.asset_storage import AssetRepository
from iatoolkit.common.interfaces.secret_provider import SecretProvider
from iatoolkit.company_registry import get_registered_companies
from werkzeug.middleware.proxy_fix import ProxyFix
from injector import Binder, Injector, singleton
from typing import Optional, Dict, Any
from urllib.parse import urlparse
from datetime import timedelta
import redis
import logging
import os
import threading

from iatoolkit import __version__ as IATOOLKIT_VERSION
from iatoolkit.runtime_logging import configure_runtime_logging, install_flask_request_logging
from iatoolkit.common.security_headers import install_security_headers
from iatoolkit.common.csrf_guard import install_csrf_guard
from iatoolkit.common.upload_guard import max_request_bytes
from iatoolkit.services.configuration_service import ConfigurationService

# global variable for the unique instance of IAToolkit
_iatoolkit_instance: Optional['IAToolkit'] = None

# Environments where the signing secrets may fall back to a development value.
# Anything else, an unset FLASK_ENV included, is treated as production.
NON_PRODUCTION_ENVS = frozenset({'dev', 'development', 'test', 'testing'})

# The secrets that sign sessions and tokens, with the value each one falls back to
# outside production.
SIGNING_SECRETS = {
    'FLASK_SECRET_KEY': 'iatoolkit-default-secret',
    'IATOOLKIT_SECRET_KEY': 'iatoolkit-jwt-secret',
}

# Values that are public, so signing with them signs nothing: the development
# fallbacks above and the placeholders the docs and templates show.
KNOWN_PLACEHOLDER_SECRETS = frozenset({
    'iatoolkit-default-secret',
    'iatoolkit-jwt-secret',
    'define-your-own-key',
    'una_clave_larga',
    'a-long-random-string',
})

def is_bound(injector: Injector, cls) -> bool:
    return cls in injector.binder._bindings

class IAToolkit:
    """
    IAToolkit main class
    """
    def __new__(cls, config: Optional[Dict[str, Any]] = None):
        """
        Implementa el patrón Singleton
        """
        global _iatoolkit_instance
        if _iatoolkit_instance is None:
            _iatoolkit_instance = super().__new__(cls)
            _iatoolkit_instance._initialized = False
        return _iatoolkit_instance


    def __init__(self, config: Optional[Dict[str, Any]] = None):
        """
        Args:
            config: Diccionario opcional de configuración que sobrescribe variables de entorno
        """
        if self._initialized:
            return

        self.config = config or {}
        self.app = None
        self.db_manager = None
        self._injector = GraphInjector()    # init empty injector
        self.version = IATOOLKIT_VERSION
        self.license = "Community Edition"
        self.is_community = True

    @classmethod
    def get_instance(cls) -> 'IAToolkit':
        # get the global IAToolkit instance
        global _iatoolkit_instance
        if _iatoolkit_instance is None:
            _iatoolkit_instance = cls()
        return _iatoolkit_instance

    def create_iatoolkit(self, start: bool = True):
        """
            Creates, configures, and returns the Flask application instance.
            this is the main entry point for the application factory.
        """
        if self._initialized and self.app:
            return self.app

        # Lets any code (core, enterprise, or company modules) tell apart the
        # Flask/web process from an RQ worker process (which also calls this
        # same factory via IatEnterprise.create()). setdefault so a worker
        # entrypoint that already set this to "worker" before reaching here
        # isn't overwritten.
        os.environ.setdefault("IATOOLKIT_PROCESS_ROLE", "web")

        self._setup_logging()

        # Step 1: Create the Flask app instance
        self._create_flask_instance()

        # Step 2: Set up the core components that DI depends on
        self._setup_database()

        # Step 3: Configure dependencies using the existing injector
        self._configure_core_dependencies(self._injector)

        # Step 4: Register routes using the fully configured injector
        self._register_routes()

        # Step 5: Initialize FlaskInjector. This is now primarily for request-scoped injections
        # and other integrations, as views are handled manually.
        FlaskInjector(app=self.app, injector=self._injector)

        # Step 6: initialize registered companies
        self._instantiate_company_instances()

        # Re-apply logging configuration in case it was modified by company-specific code
        self._setup_logging()

        # Step 7: load company configuration file
        self._hydrate_company_configuration()

        # Step 7b: web routes, templates and static files owned by each company
        self._register_company_blueprints()

        # Step 8: Finalize setup within the application context
        self._setup_redis_sessions()

        self._setup_cors()
        self._setup_additional_services()
        self._setup_cli_commands()
        self._setup_request_globals()
        self._setup_context_processors()
        self._sync_system_tools_on_boot()
        self._run_configured_startup_warmup()

        # register data sources
        if start:
            self.register_data_sources()

        logging.info(f"🎉 IAToolkit {self.license} version {self.version} correctly initialized.")
        self._initialized = True

        return self.app

    def register_data_sources(self):
        # load the company configurations
        configuration_service = self._injector.get(ConfigurationService)
        for company in get_registered_companies():
            try:
                configuration_service.register_data_sources(company)
            except Exception as e:
                # A company deleted while this process boots must not take the
                # others down with it. Any other failure still stops the boot.
                if not self._company_is_gone(company):
                    raise
                logging.warning("⚠️ Company '%s' was deleted during boot, skipping it: %s", company, e)

    def _company_is_gone(self, company_short_name: str) -> bool:
        from iatoolkit.repositories.profile_repo import ProfileRepo

        try:
            self.get_database_manager().get_session().rollback()
            return self._injector.get(ProfileRepo).get_company_by_short_name(company_short_name) is None
        except Exception as e:
            logging.warning("Could not check whether company '%s' still exists: %s", company_short_name, e)
            return False

    def _sync_system_tools_on_boot(self):
        from iatoolkit.services.tool_service import ToolService

        try:
            tool_service = self._injector.get(ToolService)
            result = tool_service.sync_system_tools_if_catalog_changed()
            data = (result or {}).get("data", {})
            logging.info(
                "System tools boot sync: status=%s reason=%s source=%s upserted=%s deactivated=%s",
                data.get("status", "unknown"),
                data.get("reason", "-"),
                data.get("catalog_source", "-"),
                data.get("upserted_tools", 0),
                data.get("deactivated_tools", 0),
            )
        except Exception as exc:
            logging.warning("⚠️ Unable to sync system tools on boot: %s", exc)

    def _run_configured_startup_warmup(self):
        # Runs in a background thread: a remote embedding endpoint that is cold, slow, or
        # unreachable can block for minutes (up to the HTTP client's read timeout). Running
        # this inline would block create_app() itself, which blocks every gunicorn worker
        # from ever finishing boot - the app never starts accepting connections and the
        # deploy's port-scan times out. Warm-up is a best-effort optimization; it must never
        # be able to prevent the app from serving traffic.
        from iatoolkit.services.warmup_service import WarmupService

        def _run_warmup():
            try:
                warmup_service = self._injector.get(WarmupService)
                woken_endpoints = warmup_service.warmup_startup_configured_companies(trigger="core_startup")
                if woken_endpoints:
                    logging.info("🔥 Startup warm-up completed for endpoints=%s", woken_endpoints)
            except Exception:
                logging.exception("⚠️ Startup warm-up failed.")
            finally:
                # The scoped session is per thread: whatever this thread read
                # (the endpoint's credentials, from the secrets table) keeps its
                # connection "idle in transaction" until the thread's own session
                # is removed - and nothing else ever removes it.
                if self.db_manager is not None:
                    try:
                        self.db_manager.remove_session()
                    except Exception as exc:
                        # The server may have closed the connection while the
                        # endpoint was waking; the pool discards it either way.
                        logging.info("Startup warm-up: database session already closed by the server (%s).", exc.__class__.__name__)

        thread = threading.Thread(target=_run_warmup, name="iatoolkit-startup-warmup", daemon=True)
        thread.start()
        return thread

    @staticmethod
    def _effective_role(company_short_name: str | None, user_identifier: str | None) -> str | None:
        if not company_short_name or not user_identifier:
            return None
        from iatoolkit.common import access
        return access.effective_role(company_short_name, user_identifier)

    def _get_config_value(self, key: str, default=None):
        # get a value from the config dict or the environment variable
        return self.config.get(key, os.getenv(key, default))

    def _get_redis_max_connections(self) -> int:
        raw_value = self._get_config_value("REDIS_MAX_CONNECTIONS", "30")
        try:
            parsed = int(raw_value)
            if parsed > 0:
                return parsed
        except (TypeError, ValueError):
            pass
        return 30

    def _setup_request_globals(self):
        """
        Configures functions to run before each request to set up
        request-global variables, such as language.
        """
        injector = self._injector
        install_flask_request_logging(self.app)

        @self.app.before_request
        def set_request_language():
            """
            Determines and caches the language for the current request in g.lang.
            """
            from iatoolkit.services.language_service import LanguageService
            language_service = injector.get(LanguageService)
            language_service.get_current_language()

    def _setup_logging(self):
        configure_runtime_logging()

    def _register_routes(self):
        """Registers routes by passing the configured injector."""
        from iatoolkit.common.routes import register_views

        # Pass the injector to the view registration function
        register_views(self.app)
        logging.info("✅ Community routes registered.")

    def _get_signing_secret(self, name: str, flask_env: str) -> str:
        """
        A secret that signs sessions or tokens. Outside production it falls back to a
        development value; in production a missing or publicly known value stops the
        boot, because anyone could forge what it signs.
        """
        value = str(self._get_config_value(name, '') or '').strip()
        if flask_env in NON_PRODUCTION_ENVS:
            return value or SIGNING_SECRETS[name]
        if not value or value in KNOWN_PLACEHOLDER_SECRETS:
            raise IAToolkitException(
                IAToolkitException.ErrorType.CONFIG_ERROR,
                f"{name} must be set to a private random value in production "
                f"(FLASK_ENV={flask_env or 'unset'}). Generate one with: "
                f"python -c \"import secrets; print(secrets.token_hex(32))\""
            )
        return value

    def _create_flask_instance(self):
        static_folder = self._get_config_value('STATIC_FOLDER') or self._get_default_static_folder()
        template_folder = self._get_config_value('TEMPLATE_FOLDER') or self._get_default_template_folder()
        idle_timeout_minutes = int(self._get_config_value('BROWSER_SESSION_IDLE_TIMEOUT_MINUTES', 120))
        flask_env = str(self._get_config_value('FLASK_ENV', '') or '').strip().lower()

        session_cookie_secure_default = 'false' if flask_env == 'dev' else 'true'
        session_cookie_samesite_default = 'Lax' if flask_env == 'dev' else 'None'
        session_cookie_secure = str(
            self._get_config_value('SESSION_COOKIE_SECURE', session_cookie_secure_default)
        ).strip().lower() in {'1', 'true', 'yes', 'on'}
        session_cookie_samesite = str(
            self._get_config_value('SESSION_COOKIE_SAMESITE', session_cookie_samesite_default)
        ).strip()
        flask_secret_key = self._get_signing_secret('FLASK_SECRET_KEY', flask_env)
        iatoolkit_secret_key = self._get_signing_secret('IATOOLKIT_SECRET_KEY', flask_env)
        session_cookie_name = str(self._get_config_value('SESSION_COOKIE_NAME', 'session')).strip() or 'session'
        session_key_prefix = str(self._get_config_value('SESSION_KEY_PREFIX', 'session:')).strip() or 'session:'

        self.app = Flask(__name__,
                         static_folder=static_folder,
                         template_folder=template_folder)

        self.app.config.update({
            'VERSION': self.version,
            'SECRET_KEY': flask_secret_key,
            'SESSION_COOKIE_NAME': session_cookie_name,
            'SESSION_COOKIE_SAMESITE': session_cookie_samesite,
            'SESSION_COOKIE_SECURE': session_cookie_secure,
            'SESSION_KEY_PREFIX': session_key_prefix,
            'SESSION_PERMANENT': False,
            'PERMANENT_SESSION_LIFETIME': timedelta(minutes=idle_timeout_minutes),
            'SESSION_REFRESH_EACH_REQUEST': True,
            'SESSION_USE_SIGNER': True,
            'IATOOLKIT_SECRET_KEY': iatoolkit_secret_key,
            'JWT_ALGORITHM': 'HS256',
            # Every request body, multipart or JSON with base64 files, is capped here;
            # a larger one gets 413 before any view reads it (BL-034, R12).
            'MAX_CONTENT_LENGTH': max_request_bytes(),
        })

        # 2. ProxyFix para no tener problemas con iframes y rutas
        self.app.wsgi_app = ProxyFix(self.app.wsgi_app, x_proto=1)

        # Security headers on every response; the CSP starts in report-only (BL-030).
        install_security_headers(self.app, self.config)
        # Refuses cross-site requests that ride on the session cookie (BL-030).
        install_csrf_guard(self.app, self.config)

        # Configuración para tokenizers en desarrollo
        if flask_env == 'dev':
            os.environ["TOKENIZERS_PARALLELISM"] = "false"

    def _setup_database(self):
        database_uri = self._get_config_value('DATABASE_URI') or self._get_config_value('DATABASE_URL')
        if not database_uri:
            raise IAToolkitException(
                IAToolkitException.ErrorType.CONFIG_ERROR,
                "DATABASE_URI is required (config dict or env. variable)"
            )

        self.db_manager = DatabaseManager(database_url=database_uri, schema='iatoolkit')
        self.db_manager.create_all()
        logging.info("✅ Database configured successfully")

        @self.app.teardown_appcontext
        def remove_session(exception=None):
            """
            Flask calls this after each request.
            It ensures the SQLAlchemy session is properly closed
            and the DB connection is returned to the pool.
            """
            try:
                self.db_manager.scoped_session.remove()
            except Exception as e:
                # Avoid masking the original request error with teardown failures.
                logging.warning(f"Error removing SQLAlchemy scoped session: {e}")

    def _setup_redis_sessions(self):
        from iatoolkit.infra.redis_tls import redis_tls_kwargs
        redis_url = self._get_config_value('REDIS_URL')
        if not redis_url:
            logging.warning("⚠️ REDIS_URL not configured, will use memory sessions")
            return

        try:
            url = urlparse(redis_url)
            redis_instance = redis.Redis(
                host=url.hostname,
                port=url.port,
                password=url.password,
                ssl=(url.scheme == "rediss"),
                max_connections=self._get_redis_max_connections(),
                **redis_tls_kwargs(redis_url),
            )

            self.app.config.update({
                'SESSION_TYPE': 'redis',
                'SESSION_REDIS': redis_instance
            })

            Session(self.app)
            logging.info("✅ Redis and sessions configured successfully")

        except Exception as e:
            logging.error(f"❌ Error configuring Redis: {e}")
            raise e

    def _setup_cors(self):
        """🌐 Configura CORS"""
        from iatoolkit.company_registry import get_company_registry

        # default CORS origin
        default_origins = []

        # Iterate through the registered company names
        extra_origins = []
        all_company_instances = get_company_registry().get_all_company_instances()
        for company_name, company_instance in all_company_instances.items():
            if company_instance.company:
                cors_origin = company_instance.company.parameters.get('cors_origin', [])
                extra_origins += cors_origin

        all_origins = default_origins + extra_origins
        # The same origins may post with the session cookie: the CSRF guard trusts
        # them (BL-030). Maxxa's portal serves the chat and calls back this way.
        self.app.config['IAT_CORS_ORIGINS'] = list(all_origins)

        CORS(self.app,
             supports_credentials=True,
             origins=all_origins,
             allow_headers=[
                 "Content-Type", "Authorization", "X-Requested-With",
                 "X-Chat-Token", "x-chat-token"
             ],
             methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])

        logging.info(f"✅ CORS configured for: {all_origins}")

    def _configure_core_dependencies(self, injector: Injector):
        """⚙️ Configures all system dependencies."""

        # get the binder from injector
        binder = injector.binder
        try:
            # Core dependencies
            binder.bind(Flask, to=self.app)
            binder.bind(DatabaseManager, to=self.db_manager, scope=singleton)

            # Bind all application components by calling the specific methods
            self._bind_repositories(binder)
            self._bind_services(binder)
            self._bind_infrastructure(binder)

            logging.info("✅ Dependencies configured successfully")

        except Exception as e:
            logging.error(f"❌ Error configuring dependencies: {e}")
            raise IAToolkitException(
                IAToolkitException.ErrorType.CONFIG_ERROR,
                f"❌ Error configuring dependencies: {e}"
            )

    def _bind_repositories(self, binder: Binder):
        from iatoolkit.repositories.api_key_repo import ApiKeyRepo
        from iatoolkit.repositories.document_repo import DocumentRepo
        from iatoolkit.repositories.profile_repo import ProfileRepo
        from iatoolkit.repositories.llm_query_repo import LLMQueryRepo
        from iatoolkit.repositories.conversation_repo import ConversationRepo
        from iatoolkit.repositories.memory_repo import MemoryRepo
        from iatoolkit.repositories.memory_question_repo import MemoryQuestionRepo
        from iatoolkit.repositories.mcp_token_repo import McpTokenRepo
        from iatoolkit.repositories.sql_dataset_repo import SqlDatasetRepo
        from iatoolkit.repositories.sql_source_repo import SqlSourceRepo
        from iatoolkit.repositories.vs_repo import VSRepo
        from iatoolkit.repositories.filesystem_asset_repository import FileSystemAssetRepository
        from iatoolkit.repositories.env_secret_provider import EnvSecretProvider
        from iatoolkit.common.interfaces.memory_compilation_trigger import MemoryCompilationTrigger
        from iatoolkit.services.noop_memory_compilation_trigger import NoopMemoryCompilationTrigger
        from iatoolkit.common.interfaces.history_compaction_trigger import HistoryCompactionTrigger
        from iatoolkit.services.noop_history_compaction_trigger import NoopHistoryCompactionTrigger
        from iatoolkit.services.memory_lookup_policy_service import MemoryLookupPolicyService

        binder.bind(ApiKeyRepo, to=ApiKeyRepo)
        binder.bind(DocumentRepo, to=DocumentRepo)
        binder.bind(ProfileRepo, to=ProfileRepo)
        binder.bind(LLMQueryRepo, to=LLMQueryRepo)
        binder.bind(ConversationRepo, to=ConversationRepo)
        binder.bind(MemoryRepo, to=MemoryRepo)
        binder.bind(MemoryQuestionRepo, to=MemoryQuestionRepo)
        binder.bind(McpTokenRepo, to=McpTokenRepo)
        binder.bind(SqlDatasetRepo, to=SqlDatasetRepo)
        binder.bind(SqlSourceRepo, to=SqlSourceRepo)
        binder.bind(VSRepo, to=VSRepo)

        # this class can be setup befor by iatoolkit enterprise
        if not is_bound(self._injector, AssetRepository):
            binder.bind(AssetRepository, to=FileSystemAssetRepository)

        # this class can be setup before by iatoolkit enterprise
        if not is_bound(self._injector, SecretProvider):
            binder.bind(SecretProvider, to=EnvSecretProvider)
        if not is_bound(self._injector, MemoryCompilationTrigger):
            binder.bind(MemoryCompilationTrigger, to=NoopMemoryCompilationTrigger)
        if not is_bound(self._injector, HistoryCompactionTrigger):
            binder.bind(HistoryCompactionTrigger, to=NoopHistoryCompactionTrigger)
        binder.bind(MemoryLookupPolicyService, to=MemoryLookupPolicyService)

    def _bind_services(self, binder: Binder):
        from iatoolkit.services.query_service import QueryService
        from iatoolkit.services.api_key_service import ApiKeyService
        from iatoolkit.services.parsers.parsing_service import ParsingService
        from iatoolkit.services.parsers.provider_factory import ParsingProviderFactory
        from iatoolkit.services.parsers.provider_resolver import ParsingProviderResolver
        from iatoolkit.services.parsers.providers.basic_provider import BasicParsingProvider
        from iatoolkit.services.parsers.providers.docling_provider import DoclingParsingProvider
        from iatoolkit.services.prompt_service import PromptService
        from iatoolkit.services.excel_service import ExcelService
        from iatoolkit.services.pdf_service import PdfService
        from iatoolkit.services.mail_service import MailService
        from iatoolkit.services.memory_compiler_service import MemoryCompilerService
        from iatoolkit.services.memory_question_service import MemoryQuestionService
        from iatoolkit.services.system_agent_runner import SystemAgentRunner
        from iatoolkit.services.memory_service import MemoryService
        from iatoolkit.services.mcp_token_service import McpTokenService
        from iatoolkit.services.memory_wiki_service import MemoryWikiService
        from iatoolkit.services.profile_service import ProfileService
        from iatoolkit.services.jwt_service import JWTService
        from iatoolkit.services.sql_dataset_service import SqlDatasetService
        from iatoolkit.services.sql_source_service import SqlSourceService
        from iatoolkit.services.dispatcher_service import Dispatcher
        from iatoolkit.services.branding_service import BrandingService
        from iatoolkit.services.signup_guard_service import SignupGuardService
        from iatoolkit.services.i18n_service import I18nService
        from iatoolkit.services.language_service import LanguageService
        from iatoolkit.services.configuration_service import ConfigurationService
        from iatoolkit.services.telemetry_service import TelemetryService
        from iatoolkit.services.embedding_service import EmbeddingService
        from iatoolkit.services.history_manager_service import HistoryManagerService
        from iatoolkit.services.conversation_service import ConversationService
        from iatoolkit.services.tool_service import ToolService
        from iatoolkit.services.attachment_policy_service import AttachmentPolicyService
        from iatoolkit.services.llm_client_service import llmClient
        from iatoolkit.services.auth_service import AuthService
        from iatoolkit.services.sql_service import SqlService
        from iatoolkit.services.knowledge_base_service import KnowledgeBaseService
        from iatoolkit.services.inference_service import InferenceService
        from iatoolkit.services.http_tool_service import HttpToolService
        from iatoolkit.services.web_search_service import WebSearchService
        from iatoolkit.services.web_search.provider_factory import WebSearchProviderFactory
        from iatoolkit.services.web_search.providers.brave_provider import BraveWebSearchProvider
        from iatoolkit.services.warmup_service import WarmupService
        from iatoolkit.common.interfaces.signup_policy_resolver import SignupPolicyResolver
        from iatoolkit.services.signup_policy_resolver import AllowAllSignupPolicyResolver
        from iatoolkit.common.interfaces.identity_provider_resolver import IdentityProviderResolver
        from iatoolkit.services.identity_provider_resolver import NoIdentityProviderResolver

        binder.bind(QueryService, to=QueryService)
        binder.bind(ApiKeyService, to=ApiKeyService)
        binder.bind(ParsingService, to=ParsingService)
        binder.bind(ParsingProviderFactory, to=ParsingProviderFactory)
        binder.bind(ParsingProviderResolver, to=ParsingProviderResolver)
        binder.bind(DoclingParsingProvider, to=DoclingParsingProvider)
        binder.bind(BasicParsingProvider, to=BasicParsingProvider)
        # this class can be setup before by iatoolkit enterprise
        if not is_bound(self._injector, PromptService):
            binder.bind(PromptService, to=PromptService)
        binder.bind(ExcelService, to=ExcelService)
        binder.bind(PdfService, to=PdfService)
        binder.bind(MailService, to=MailService)
        binder.bind(MemoryWikiService, to=MemoryWikiService)
        binder.bind(SystemAgentRunner, to=SystemAgentRunner)
        binder.bind(MemoryCompilerService, to=MemoryCompilerService)
        binder.bind(MemoryQuestionService, to=MemoryQuestionService)
        binder.bind(MemoryService, to=MemoryService)
        binder.bind(McpTokenService, to=McpTokenService)
        binder.bind(ProfileService, to=ProfileService)
        binder.bind(JWTService, to=JWTService)
        binder.bind(SqlDatasetService, to=SqlDatasetService)
        binder.bind(SqlSourceService, to=SqlSourceService)
        binder.bind(Dispatcher, to=Dispatcher)
        binder.bind(BrandingService, to=BrandingService)
        binder.bind(SignupGuardService, to=SignupGuardService)
        binder.bind(I18nService, to=I18nService)
        binder.bind(LanguageService, to=LanguageService)
        # this class can be setup before by iatoolkit enterprise.
        #
        # Binding it unconditionally overwrote that override for the rest of this
        # method and, crucially, for `_instantiate_company_instances()` a few
        # steps later: anything built there — `TaskExecutorRegistry` is a
        # singleton, so its whole graph froze — kept the community
        # ConfigurationService for the life of the process, while every later
        # `injector.get()` got the enterprise one. Prompts answered from the web
        # and failed from the worker: the task executor's copy knew nothing of
        # the model catalogue, so an OpenRouter model was routed by guessing at
        # its name.
        if not is_bound(self._injector, ConfigurationService):
            binder.bind(ConfigurationService, to=ConfigurationService)
        binder.bind(TelemetryService, to=TelemetryService)
        binder.bind(EmbeddingService, to=EmbeddingService)
        binder.bind(HistoryManagerService, to=HistoryManagerService)
        binder.bind(ConversationService, to=ConversationService)
        binder.bind(ToolService, to=ToolService)
        binder.bind(AttachmentPolicyService, to=AttachmentPolicyService)
        binder.bind(llmClient, to=llmClient)
        binder.bind(AuthService, to=AuthService)
        binder.bind(SqlService, to=SqlService)
        binder.bind(KnowledgeBaseService, to=KnowledgeBaseService)
        binder.bind(InferenceService, to=InferenceService)
        binder.bind(HttpToolService, to=HttpToolService)
        binder.bind(WebSearchService, to=WebSearchService)
        binder.bind(WebSearchProviderFactory, to=WebSearchProviderFactory)
        binder.bind(BraveWebSearchProvider, to=BraveWebSearchProvider)
        binder.bind(WarmupService, to=WarmupService)

        if not is_bound(self._injector, SignupPolicyResolver):
            binder.bind(SignupPolicyResolver, to=AllowAllSignupPolicyResolver)
        if not is_bound(self._injector, IdentityProviderResolver):
            binder.bind(IdentityProviderResolver, to=NoIdentityProviderResolver)

    def _bind_infrastructure(self, binder: Binder):
        from iatoolkit.infra.llm_proxy import LLMProxy
        from iatoolkit.infra.google_chat_app import GoogleChatApp
        from iatoolkit.infra.google_auth_client import GoogleAuthClient
        from iatoolkit.infra.oidc_client import OidcClient
        from iatoolkit.infra.brevo_mail_app import BrevoMailApp
        from iatoolkit.infra.jina_embeddings_client import JinaEmbeddingsClient
        from iatoolkit.common.util import Utility
        from iatoolkit.common.model_registry import ModelRegistry

        binder.bind(LLMProxy, to=LLMProxy)
        binder.bind(GoogleChatApp, to=GoogleChatApp)
        binder.bind(GoogleAuthClient, to=GoogleAuthClient)
        # One instance per process: it caches each provider's metadata and keys.
        binder.bind(OidcClient, to=OidcClient, scope=singleton)
        binder.bind(BrevoMailApp, to=BrevoMailApp)
        binder.bind(JinaEmbeddingsClient, to=JinaEmbeddingsClient)
        binder.bind(Utility, to=Utility)
        binder.bind(ModelRegistry, to=ModelRegistry)

    def _setup_additional_services(self):
        Bcrypt(self.app)

    def _instantiate_company_instances(self):
        from iatoolkit.company_registry import get_company_registry

        # instantiate all the registered companies
        get_company_registry().instantiate_companies(self._injector)

    def _hydrate_company_configuration(self):
        from iatoolkit.company_registry import get_company_registry

        config_service = self._injector.get(ConfigurationService)
        all_company_instances = get_company_registry().get_all_company_instances()

        for company_short_name, company_instance in all_company_instances.items():
            try:
                config, _errors = config_service.load_configuration(company_short_name)
                company_instance.company_short_name = company_short_name
                company_instance.company = config.get('company')
            except Exception as e:
                logging.error(f"❌ Failed to register configuration for '{company_short_name}': {e}")
                raise e

    def _register_company_blueprints(self):
        from iatoolkit.company_registry import get_company_registry

        registered = []
        for company_short_name, company_instance in get_company_registry().get_all_company_instances().items():
            blueprint = company_instance.get_blueprint()
            if blueprint is None:
                continue
            # The blueprint name is the namespace of the company's endpoints, so
            # it must be the company itself: anything else could collide with
            # another tenant or with the platform.
            if blueprint.name != company_short_name:
                raise RuntimeError(
                    f"Company '{company_short_name}' returned a blueprint named "
                    f"'{blueprint.name}'; it must be named '{company_short_name}'."
                )
            self.app.register_blueprint(blueprint)
            registered.append(company_short_name)

        if registered:
            # FlaskInjector wraps the views that exist when it runs, and the first
            # pass ran before any company was loaded.
            FlaskInjector(app=self.app, injector=self._injector)
            logging.info(f"✅ Company blueprints registered: {', '.join(registered)}")

    def _setup_cli_commands(self):
        from iatoolkit.cli_commands import register_core_commands
        from iatoolkit.company_registry import get_company_registry

        # 1. Register core commands
        register_core_commands(self.app)
        logging.info("✅ Core CLI commands registered.")

        # 2. Register company-specific commands
        try:
            # Iterate through the registered company names
            all_company_instances = get_company_registry().get_all_company_instances()
            for company_name, company_instance in all_company_instances.items():
                company_instance.register_cli_commands(self.app)

        except Exception as e:
            logging.error(f"❌ error while registering company commands: {e}")

    def _setup_context_processors(self):
        # Kept apart from inject_globals: every page needs it, even those
        # rendered where the services behind inject_globals are not usable.
        @self.app.context_processor
        def inject_environment_marker():
            from iatoolkit.common.environment_marker import environment_marker
            return {'iat_environment': environment_marker()}

        # Configura context processors para templates
        @self.app.context_processor
        def inject_globals():
            from iatoolkit.services.profile_service import ProfileService
            from iatoolkit.services.i18n_service import I18nService
            from iatoolkit.infra.google_auth_client import GoogleAuthClient

            # Get services from the injector
            profile_service = self._injector.get(ProfileService)
            i18n_service = self._injector.get(I18nService)
            google_auth_client = self._injector.get(GoogleAuthClient)

            # The 't' function wrapper no longer needs to determine the language itself.
            # It will be automatically handled by the refactored I18nService.
            def translate_for_template(key: str, **kwargs):
                return i18n_service.t(key, **kwargs)

            def optional_url_for(endpoint: str, **kwargs):
                if endpoint not in self.app.view_functions:
                    return None
                return url_for(endpoint, **kwargs)

            route_company_short_name = None
            if request.view_args and request.view_args.get('company_short_name'):
                route_company_short_name = request.view_args.get('company_short_name')

            # Resolve the session using the current company in the route when available.
            session_info = profile_service.get_current_session_info(
                company_short_name=route_company_short_name
            )
            user_profile = session_info.get('profile', {})

            # How people sign in to the company in the route (BL-031): the login,
            # signup and invitation pages show only the allowed methods.
            login_methods = {'sso': None, 'google': True, 'password': True}
            if route_company_short_name:
                methods = profile_service.login_methods(route_company_short_name)
                login_methods = {
                    'sso': ({'display_name': methods.sso.display_name,
                             'provider_type': methods.sso.provider_type} if methods.sso else None),
                    'google': methods.google,
                    'password': methods.password,
                }

            return {
                'url_for': url_for,
                'iatoolkit_version': f'{self.version}',
                'license': self.license,
                'app_name': 'IAToolkit',
                'user_identifier': session_info.get('user_identifier'),
                'company_short_name': route_company_short_name or session_info.get('company_short_name'),
                # What the person can do over the company (BL-010, Fase 1), never the
                # role an SSO hook may have written into the session profile.
                'user_role': self._effective_role(route_company_short_name or session_info.get('company_short_name'),
                                                  session_info.get('user_identifier')),
                'user_is_local': user_profile.get('user_is_local'),
                'user_email': user_profile.get('user_email'),
                'iatoolkit_base_url': request.url_root,
                'flashed_messages': get_flashed_messages(with_categories=True),
                't': translate_for_template,
                'optional_url_for': optional_url_for,
                'google_analytics_id': self._get_config_value('GOOGLE_ANALYTICS_ID', ''),
                'google_login_enabled': google_auth_client.is_enabled() and login_methods['google'],
                'login_methods': login_methods,
            }

    def _get_default_static_folder(self) -> str:
        try:
            current_dir = os.path.dirname(os.path.abspath(__file__))  # .../src/iatoolkit
            return os.path.join(current_dir, "static")
        except:
            return 'static'

    def _get_default_template_folder(self) -> str:
        try:
            current_dir = os.path.dirname(os.path.abspath(__file__))  # .../src/iatoolkit
            return os.path.join(current_dir, "templates")
        except:
            return 'templates'

    def get_injector(self) -> Injector:
        """Obtiene el injector actual"""
        if not self._injector:
            raise IAToolkitException(
                IAToolkitException.ErrorType.CONFIG_ERROR,
                f"❌ injector not initialized"
            )
        return self._injector

    def get_dispatcher(self):
        from iatoolkit.services.dispatcher_service import Dispatcher
        if not self._injector:
            raise IAToolkitException(
                IAToolkitException.ErrorType.CONFIG_ERROR,
                "App no initialized. Call create_app() first"
            )
        return self._injector.get(Dispatcher)

    def get_database_manager(self) -> DatabaseManager:
        if not self.db_manager:
            raise IAToolkitException(
                IAToolkitException.ErrorType.CONFIG_ERROR,
                "Database manager not initialized."
            )
        return self.db_manager

    def bootstrap_defaults(self, company_short_name: str):
        from iatoolkit.services.configuration_service import ConfigurationService
        from iatoolkit.services.tool_service import ToolService

        company_short_name = (company_short_name or "").strip()
        if not company_short_name:
            raise IAToolkitException(
                IAToolkitException.ErrorType.INVALID_NAME,
                "company_short_name is required",
            )

        # Re-run schema bootstrap explicitly so the CLI can repair legacy installs on demand.
        self.get_database_manager().create_all()

        configuration_service = self.get_injector().get(ConfigurationService)
        tool_service = self.get_injector().get(ToolService)
        config, errors = configuration_service.load_configuration(company_short_name)
        tool_service.register_system_tools()
        configuration_service.register_data_sources(company_short_name, config)

        return {
            "company_short_name": company_short_name,
            "errors": errors or [],
        }

    def _setup_docling(self):
        from iatoolkit.services.parsers.parsing_service import ParsingService

        parsing_service = self.get_injector().get(ParsingService)
        parsing_service.warmup()


def current_iatoolkit() -> IAToolkit:
    return IAToolkit.get_instance()

# Función de conveniencia para inicialización rápida
def create_app(config: Optional[Dict[str, Any]] = None) -> Flask:
    toolkit = IAToolkit(config)
    toolkit.create_iatoolkit()

    return toolkit.app
