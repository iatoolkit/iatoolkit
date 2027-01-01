# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit

import unittest
from unittest.mock import MagicMock, patch, ANY
import os
import pytest
from flask import Flask, Blueprint
from datetime import timedelta
from iatoolkit.core import IAToolkit, current_iatoolkit, create_app
from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.repositories.database_manager import DatabaseManager
from injector import Injector


class TestIAToolkit(unittest.TestCase):

    def setUp(self):
        """
        Reset the Singleton instance before each test to ensure isolation.
        """
        import iatoolkit.core as iat_module
        iat_module._iatoolkit_instance = None

        # Clean environment variables that might interfere
        if 'DATABASE_URI' in os.environ:
            del os.environ['DATABASE_URI']

    @patch('iatoolkit.core.DatabaseManager')
    @patch('iatoolkit.core.FlaskInjector')
    @patch('iatoolkit.core.GraphInjector')
    def test_create_iatoolkit_initialization(self, mock_injector_cls, mock_flask_injector, mock_db_manager_cls):
        """Test that create_iatoolkit initializes the Flask app and core components correctly."""

        # Setup Mocks
        mock_injector_instance = MagicMock(spec=Injector)
        mock_injector_cls.return_value = mock_injector_instance
        mock_injector_instance.binder = MagicMock()

        mock_db_instance = MagicMock(spec=DatabaseManager)
        mock_db_manager_cls.return_value = mock_db_instance

        config = {'DATABASE_URI': 'sqlite:///:memory:', 'FLASK_ENV': 'test'}
        toolkit = IAToolkit(config)

        # Mock internal methods that depend on complex external logic or I/O
        with patch.object(toolkit, '_register_routes') as mock_register_routes, \
                patch.object(toolkit, '_instantiate_company_instances') as mock_init_companies, \
                patch.object(toolkit, '_setup_redis_sessions') as mock_setup_redis, \
                patch.object(toolkit, '_setup_cors') as mock_setup_cors, \
                patch.object(toolkit, '_setup_cli_commands') as mock_setup_cli, \
                patch.object(toolkit, '_register_company_blueprints') as mock_register_blueprints, \
                patch.object(toolkit, '_run_configured_startup_warmup') as mock_startup_warmup:
            # Act
            app = toolkit.create_iatoolkit()

            # Assert - State
            self.assertIsInstance(app, Flask)
            self.assertTrue(toolkit._initialized)

            # Assert - Database
            mock_db_manager_cls.assert_called_once_with(database_url='sqlite:///:memory:', schema='iatoolkit')
            mock_db_instance.create_all.assert_called_once()

            # Assert - Dependency Injection
            mock_injector_cls.assert_called_once()
            mock_flask_injector.assert_called_once_with(app=app, injector=mock_injector_instance)

            # Assert - Flow
            mock_register_routes.assert_called_once()
            mock_init_companies.assert_called_once()
            mock_setup_redis.assert_called_once()
            mock_setup_cors.assert_called_once()
            mock_setup_cli.assert_called_once()
            mock_register_blueprints.assert_called_once()
            mock_startup_warmup.assert_called_once()

    def test_singleton_pattern(self):
        """Test that IAToolkit follows the Singleton pattern strictly."""
        tk1 = IAToolkit({'key': 'value1'})
        tk2 = IAToolkit({'key': 'value2'})

        self.assertIs(tk1, tk2)

        # Verify config behavior before initialization
        # tk2's __init__ runs but shares instance, config might be overwritten if not guarded
        # In current implementation: _initialized is False initially.
        # create_iatoolkit sets _initialized = True.

        # If we haven't called create_iatoolkit, subsequent inits might overwrite config.
        # This matches the implementation provided.
        self.assertEqual(tk1.config, {'key': 'value2'})

        # Initialize tk1 (mocks needed to avoid real startup)
        with patch.object(tk1, '_create_flask_instance'), \
                patch.object(tk1, '_setup_database'), \
                patch.object(tk1, '_configure_core_dependencies'), \
                patch.object(tk1, '_register_routes'), \
                patch.object(tk1, '_instantiate_company_instances'), \
                patch.object(tk1, '_hydrate_company_configuration'), \
                patch.object(tk1, '_setup_redis_sessions'), \
                patch.object(tk1, '_setup_cors'), \
                patch.object(tk1, '_setup_additional_services'), \
                patch.object(tk1, '_setup_cli_commands'), \
                patch.object(tk1, '_setup_docling'), \
                patch.object(tk1, '_run_configured_startup_warmup'), \
                patch.object(tk1, 'register_data_sources'):
            # Inject dummy objects to allow flow to proceed
            tk1.app = MagicMock()
            tk1.create_iatoolkit()

        self.assertTrue(tk1._initialized)

        # Try creating a 3rd instance
        tk3 = IAToolkit({'key': 'value3'})
        self.assertIs(tk3, tk1)

        # Since _initialized is True, __init__ returns early, config NOT overwritten
        self.assertEqual(tk3.config, {'key': 'value2'})

    def test_get_config_value_priority(self):
        """Test configuration priority: Config dict > Environment Variable > Default."""
        config = {'TEST_KEY': 'config_value'}
        toolkit = IAToolkit(config)

        # 1. Priority: Config dict
        self.assertEqual(toolkit._get_config_value('TEST_KEY'), 'config_value')

        # 2. Priority: Env Var (when key not in dict)
        with patch.dict(os.environ, {'ENV_KEY': 'env_value'}):
            self.assertEqual(toolkit._get_config_value('ENV_KEY'), 'env_value')

        # 3. Priority: Default value
        self.assertEqual(toolkit._get_config_value('NON_EXISTENT', 'default'), 'default')

        # 4. Config dict should override Env Var
        with patch.dict(os.environ, {'TEST_KEY': 'env_value_override'}):
            self.assertEqual(toolkit._get_config_value('TEST_KEY'), 'config_value')

    def test_run_configured_startup_warmup_delegates_to_warmup_service(self):
        toolkit = IAToolkit({})
        warmup_service = MagicMock()
        warmup_service.warmup_startup_configured_companies.return_value = ["neuroscope"]
        toolkit._injector = MagicMock()
        toolkit._injector.get.return_value = warmup_service

        thread = toolkit._run_configured_startup_warmup()
        thread.join(timeout=5)

        warmup_service.warmup_startup_configured_companies.assert_called_once_with(trigger="core_startup")

    def test_run_configured_startup_warmup_releases_its_thread_session(self):
        # The session is per thread, so only the warm-up thread can hand back
        # the connection it used to read the endpoint credentials.
        toolkit = IAToolkit({})
        toolkit._injector = MagicMock()
        toolkit._injector.get.return_value.warmup_startup_configured_companies.side_effect = RuntimeError("cold")
        toolkit.db_manager = MagicMock()

        thread = toolkit._run_configured_startup_warmup()
        thread.join(timeout=5)

        toolkit.db_manager.remove_session.assert_called_once_with()

    def test_startup_warmup_survives_a_session_the_server_already_closed(self):
        # A cold endpoint can outlast the server's patience with the thread's
        # connection; closing the session then fails, and that must stay a log
        # line, not an unhandled exception in the thread.
        toolkit = IAToolkit({})
        toolkit._injector = MagicMock()
        toolkit._injector.get.return_value.warmup_startup_configured_companies.return_value = ["hf.endpoint"]
        toolkit.db_manager = MagicMock()
        toolkit.db_manager.remove_session.side_effect = RuntimeError("SSL SYSCALL error: EOF detected")
        unhandled = []

        def hook(args):
            unhandled.append(args.exc_value)

        with patch('threading.excepthook', hook), self.assertLogs(level='INFO') as logs:
            thread = toolkit._run_configured_startup_warmup()
            thread.join(timeout=5)

        self.assertEqual(unhandled, [])
        self.assertTrue(any("already closed by the server" in line for line in logs.output))

    @patch('iatoolkit.core.DatabaseManager')
    def test_setup_database_failure_missing_uri(self, mock_db_cls):
        """Test that missing DATABASE_URI raises IAToolkitException."""
        toolkit = IAToolkit({})  # Empty config

        with self.assertRaises(IAToolkitException) as cm:
            toolkit._setup_database()

        self.assertEqual(cm.exception.error_type, IAToolkitException.ErrorType.CONFIG_ERROR)

    def test_get_database_manager_raises_if_not_initialized(self):
        """Test get_database_manager raises error if not initialized."""
        toolkit = IAToolkit({})
        with self.assertRaises(IAToolkitException):
            toolkit.get_database_manager()

    @patch('iatoolkit.core.redis.Redis')
    @patch('iatoolkit.core.Session')
    def test_setup_redis_sessions(self, mock_session_cls, mock_redis_cls):
        """Test Redis session setup when REDIS_URL is present."""
        config = {'REDIS_URL': 'redis://localhost:6379/0'}
        toolkit = IAToolkit(config)
        toolkit.app = Flask(__name__)

        toolkit._setup_redis_sessions()

        mock_redis_cls.assert_called_once()
        mock_session_cls.assert_called_once_with(toolkit.app)
        self.assertEqual(toolkit.app.config['SESSION_TYPE'], 'redis')

    def test_create_flask_instance_configures_idle_session_timeout(self):
        toolkit = IAToolkit({})

        toolkit._create_flask_instance()

        self.assertEqual(toolkit.app.config['PERMANENT_SESSION_LIFETIME'], timedelta(minutes=120))
        self.assertTrue(toolkit.app.config['SESSION_REFRESH_EACH_REQUEST'])

    def test_production_refuses_to_boot_without_signing_secrets(self):
        toolkit = IAToolkit({'FLASK_ENV': 'production', 'FLASK_SECRET_KEY': '', 'IATOOLKIT_SECRET_KEY': ''})

        with self.assertRaises(IAToolkitException) as raised:
            toolkit._create_flask_instance()

        self.assertIn('FLASK_SECRET_KEY', str(raised.exception))

    def test_production_refuses_a_known_placeholder_secret(self):
        for placeholder in ('iatoolkit-default-secret', 'iatoolkit-jwt-secret', 'define-your-own-key'):
            import iatoolkit.core as iat_module
            iat_module._iatoolkit_instance = None
            toolkit = IAToolkit({
                'FLASK_ENV': 'production',
                'FLASK_SECRET_KEY': 'a' * 64,
                'IATOOLKIT_SECRET_KEY': placeholder,
            })

            with self.assertRaises(IAToolkitException) as raised:
                toolkit._create_flask_instance()

            self.assertIn('IATOOLKIT_SECRET_KEY', str(raised.exception))

    def test_an_unset_flask_env_counts_as_production(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('FLASK_ENV', None)
            os.environ.pop('FLASK_SECRET_KEY', None)
            toolkit = IAToolkit({'IATOOLKIT_SECRET_KEY': 'b' * 64})

            with self.assertRaises(IAToolkitException):
                toolkit._create_flask_instance()

    def test_production_uses_the_configured_secrets(self):
        toolkit = IAToolkit({
            'FLASK_ENV': 'production',
            'FLASK_SECRET_KEY': 'a' * 64,
            'IATOOLKIT_SECRET_KEY': 'b' * 64,
        })

        toolkit._create_flask_instance()

        self.assertEqual(toolkit.app.config['SECRET_KEY'], 'a' * 64)
        self.assertEqual(toolkit.app.config['IATOOLKIT_SECRET_KEY'], 'b' * 64)

    def test_development_falls_back_to_development_secrets(self):
        toolkit = IAToolkit({'FLASK_ENV': 'dev', 'FLASK_SECRET_KEY': '', 'IATOOLKIT_SECRET_KEY': ''})

        toolkit._create_flask_instance()

        self.assertEqual(toolkit.app.config['SECRET_KEY'], 'iatoolkit-default-secret')
        self.assertEqual(toolkit.app.config['IATOOLKIT_SECRET_KEY'], 'iatoolkit-jwt-secret')

    def test_create_flask_instance_accepts_custom_session_cookie_settings(self):
        toolkit = IAToolkit({
            'SESSION_COOKIE_NAME': 'iatoolkit_enterprise_session',
            'SESSION_KEY_PREFIX': 'iatoolkit_enterprise_session:',
        })

        toolkit._create_flask_instance()

        self.assertEqual(toolkit.app.config['SESSION_COOKIE_NAME'], 'iatoolkit_enterprise_session')
        self.assertEqual(toolkit.app.config['SESSION_KEY_PREFIX'], 'iatoolkit_enterprise_session:')

    @patch('iatoolkit.cli_commands.register_core_commands')
    @patch('iatoolkit.company_registry.get_company_registry')
    def test_setup_cli_commands(self, mock_get_registry, mock_register_core):
        """Test registration of core and company-specific CLI commands."""
        toolkit = IAToolkit({})
        toolkit.app = MagicMock()

        # Setup mock registry returning one mock company
        mock_company_instance = MagicMock()
        mock_registry = MagicMock()
        mock_registry.get_all_company_instances.return_value = {'test_co': mock_company_instance}
        mock_get_registry.return_value = mock_registry

        toolkit._setup_cli_commands()

        mock_register_core.assert_called_once_with(toolkit.app)
        mock_company_instance.register_cli_commands.assert_called_once_with(toolkit.app)

    @patch('iatoolkit.core.FlaskInjector')
    @patch('iatoolkit.company_registry.get_company_registry')
    def test_register_company_blueprints_registers_and_rewraps_views(self, mock_get_registry, mock_flask_injector):
        toolkit = IAToolkit({})
        toolkit.app = Flask(__name__)
        toolkit._injector = MagicMock()

        blueprint = Blueprint('acme', __name__)
        blueprint.add_url_rule('/acme/home', endpoint='home', view_func=lambda: 'ok')
        with_routes = MagicMock()
        with_routes.get_blueprint.return_value = blueprint
        without_routes = MagicMock()
        without_routes.get_blueprint.return_value = None
        mock_get_registry.return_value.get_all_company_instances.return_value = {
            'acme': with_routes,
            'plain': without_routes,
        }

        toolkit._register_company_blueprints()

        self.assertIn('acme', toolkit.app.blueprints)
        self.assertEqual(toolkit.app.url_map.bind('').match('/acme/home')[0], 'acme.home')
        mock_flask_injector.assert_called_once_with(app=toolkit.app, injector=toolkit._injector)

    @patch('iatoolkit.core.FlaskInjector')
    @patch('iatoolkit.company_registry.get_company_registry')
    def test_register_company_blueprints_without_blueprints_does_not_rewrap(self, mock_get_registry, mock_flask_injector):
        toolkit = IAToolkit({})
        toolkit.app = Flask(__name__)
        company = MagicMock()
        company.get_blueprint.return_value = None
        mock_get_registry.return_value.get_all_company_instances.return_value = {'plain': company}

        toolkit._register_company_blueprints()

        self.assertEqual(toolkit.app.blueprints, {})
        mock_flask_injector.assert_not_called()

    @patch('iatoolkit.core.FlaskInjector')
    @patch('iatoolkit.company_registry.get_company_registry')
    def test_register_company_blueprints_rejects_a_blueprint_named_after_someone_else(self, mock_get_registry, mock_flask_injector):
        toolkit = IAToolkit({})
        toolkit.app = Flask(__name__)
        company = MagicMock()
        company.get_blueprint.return_value = Blueprint('other_tenant', __name__)
        mock_get_registry.return_value.get_all_company_instances.return_value = {'acme': company}

        with self.assertRaises(RuntimeError):
            toolkit._register_company_blueprints()
        self.assertEqual(toolkit.app.blueprints, {})

    def test_current_iatoolkit_helper(self):
        """Test current_iatoolkit helper function returns the singleton."""
        tk = current_iatoolkit()
        self.assertIsInstance(tk, IAToolkit)
        self.assertIs(current_iatoolkit(), tk)

    @patch('iatoolkit.core.IAToolkit')
    def test_create_app_helper(self, mock_iatoolkit_cls):
        """Test create_app helper function wraps initialization."""
        mock_instance = MagicMock()
        mock_iatoolkit_cls.return_value = mock_instance
        mock_instance.app = "flask_app_instance"

        config = {'test': 1}
        app = create_app(config)

        mock_iatoolkit_cls.assert_called_with(config)
        mock_instance.create_iatoolkit.assert_called_once()
        self.assertEqual(app, "flask_app_instance")

    def test_bootstrap_defaults_repairs_schema_and_loads_configuration(self):
        toolkit = IAToolkit({})
        toolkit.db_manager = MagicMock()

        mock_tool_service = MagicMock()
        mock_config_service = MagicMock()
        mock_config = {"company": MagicMock()}
        mock_config_service.load_configuration.return_value = (mock_config, [])

        def injector_get(dependency):
            if dependency.__name__ == "ConfigurationService":
                return mock_config_service
            if dependency.__name__ == "ToolService":
                return mock_tool_service
            raise AssertionError(f"Unexpected dependency requested: {dependency}")

        toolkit._injector = MagicMock()
        toolkit._injector.get.side_effect = injector_get

        result = toolkit.bootstrap_defaults(" sample_company ")

        toolkit.db_manager.create_all.assert_called_once()
        mock_config_service.load_configuration.assert_called_once_with("sample_company")
        mock_tool_service.register_system_tools.assert_called_once()
        mock_config_service.register_data_sources.assert_called_once_with("sample_company", mock_config)
        self.assertEqual(result, {"company_short_name": "sample_company", "errors": []})

    @patch('iatoolkit.company_registry.get_company_registry')
    @patch('iatoolkit.core.CORS')
    def test_setup_cors(self, mock_cors, mock_get_registry):
        """Test CORS setup aggregates origins from all companies."""
        toolkit = IAToolkit({})
        toolkit.app = Flask(__name__)

        # Mock registry with 2 companies having different cors_origin params
        mock_co1 = MagicMock()
        mock_co1.company.parameters = {'cors_origin': ['https://a.com']}
        mock_co2 = MagicMock()
        mock_co2.company.parameters = {'cors_origin': ['https://b.com']}

        mock_registry = MagicMock()
        mock_registry.get_all_company_instances.return_value = {
            'co1': mock_co1,
            'co2': mock_co2
        }
        mock_get_registry.return_value = mock_registry

        toolkit._setup_cors()

        # Verify CORS was initialized with combined origins
        mock_cors.assert_called_once()
        call_kwargs = mock_cors.call_args[1]
        self.assertIn('https://a.com', call_kwargs['origins'])


class TestEnterpriseOverridesSurviveTheDefaults(unittest.TestCase):
    """Bindings enterprise registers before boot must outlive the community defaults.

    Enterprise binds its subclasses first, then calls create_iatoolkit(). The
    defaults used to overwrite two of them, and not just for a moment:
    `_instantiate_company_instances()` runs later in that same boot and builds
    singletons, so the task executor graph froze holding the community classes
    while every later injector.get() returned the enterprise ones. A prompt then
    answered from the web and failed from the worker — the worker's copy knew
    nothing of the model catalogue and routed an OpenRouter model by guessing at
    its name.
    """

    def setUp(self):
        import iatoolkit.core as iat_module
        iat_module._iatoolkit_instance = None

    @staticmethod
    def _bound_class(injector, interface):
        return injector.binder._bindings[interface].provider._cls

    def test_a_pre_registered_override_is_not_replaced_by_the_default(self):
        from iatoolkit.services.configuration_service import ConfigurationService
        from iatoolkit.services.prompt_service import PromptService

        class OverriddenConfigurationService(ConfigurationService):
            pass

        class OverriddenPromptService(PromptService):
            pass

        toolkit = IAToolkit.__new__(IAToolkit)
        toolkit._injector = Injector()
        toolkit._injector.binder.bind(ConfigurationService, to=OverriddenConfigurationService)
        toolkit._injector.binder.bind(PromptService, to=OverriddenPromptService)

        toolkit._bind_services(toolkit._injector.binder)

        assert self._bound_class(toolkit._injector, ConfigurationService) is OverriddenConfigurationService
        assert self._bound_class(toolkit._injector, PromptService) is OverriddenPromptService

    def test_without_an_override_the_default_still_answers(self):
        from iatoolkit.services.configuration_service import ConfigurationService
        from iatoolkit.services.prompt_service import PromptService

        toolkit = IAToolkit.__new__(IAToolkit)
        toolkit._injector = Injector()

        toolkit._bind_services(toolkit._injector.binder)

        assert self._bound_class(toolkit._injector, ConfigurationService) is ConfigurationService
        assert self._bound_class(toolkit._injector, PromptService) is PromptService


class TestRegisterDataSourcesAtBoot(unittest.TestCase):
    """A company deleted while a worker boots took the whole worker down."""

    def setUp(self):
        # IAToolkit is a singleton: these fakes must not reach any other test.
        singleton = patch("iatoolkit.core._iatoolkit_instance", None)
        singleton.start()
        self.addCleanup(singleton.stop)

    def _toolkit(self, existing):
        from iatoolkit.repositories.profile_repo import ProfileRepo

        config_service, profile_repo = MagicMock(), MagicMock()
        config_service.register_data_sources.side_effect = self._register
        profile_repo.get_company_by_short_name.side_effect = lambda name: MagicMock() if name in existing else None
        toolkit = IAToolkit({})
        toolkit.db_manager = MagicMock()
        toolkit._injector = MagicMock()
        toolkit._injector.get.side_effect = lambda cls: profile_repo if cls is ProfileRepo else config_service
        return toolkit, config_service

    @staticmethod
    def _register(company):
        if company == "demo":
            raise IAToolkitException(IAToolkitException.ErrorType.INVALID_NAME, "Company 'demo' not found")

    def _boot(self, toolkit):
        with patch("iatoolkit.core.get_registered_companies", return_value={"acme": None, "demo": None, "zeta": None}):
            toolkit.register_data_sources()

    def test_a_deleted_company_is_skipped_and_the_rest_go_on(self):
        toolkit, config_service = self._toolkit(existing={"acme", "zeta"})

        self._boot(toolkit)

        registered = [call.args[0] for call in config_service.register_data_sources.call_args_list]
        self.assertEqual(registered, ["acme", "demo", "zeta"])

    def test_the_failure_of_a_company_that_exists_still_stops_the_boot(self):
        toolkit, _ = self._toolkit(existing={"acme", "demo", "zeta"})

        with self.assertRaises(IAToolkitException):
            self._boot(toolkit)

    def test_a_database_that_does_not_answer_still_stops_the_boot(self):
        toolkit, _ = self._toolkit(existing=set())
        toolkit.db_manager.get_session.side_effect = ConnectionError("down")

        with self.assertRaises(IAToolkitException):
            self._boot(toolkit)
