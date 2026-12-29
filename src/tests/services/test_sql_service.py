# tests/services/test_sql_service.py

import pytest
from unittest.mock import MagicMock, patch
import json
import logging
from datetime import datetime

from sqlalchemy import exc as sa_exc

from oauthlib.uri_validate import query

from iatoolkit.services.sql_service import SqlService
from iatoolkit.services.i18n_service import I18nService
from iatoolkit.common.util import Utility
from iatoolkit.common.exceptions import IAToolkitException
from iatoolkit.common.interfaces.database_provider import DatabaseProvider

# Constants
COMPANY_SHORT_NAME = 'test_company'
DB_NAME_SUCCESS = 'test_db'
DB_NAME_UNREGISTERED = 'unregistered_db'
DUMMY_URI = 'sqlite:///:memory:'


class TestSqlService:
    """
    Unit tests for the refactored SqlService.
    Now verifies that it correctly delegates to DatabaseProviders via the Factory pattern.
    """

    @pytest.fixture(autouse=True)
    def setup_method(self):
        """
        Sets up mocks for dependencies and creates a fresh SqlService instance for each test.
        """
        self.util_mock = MagicMock(spec=Utility)
        # Default serialize behavior: just return the object (json.dumps handles basic types)
        self.util_mock.serialize.side_effect = lambda x: x

        self.mock_i18n_service = MagicMock(spec=I18nService)
        self.mock_i18n_service.t.side_effect = lambda key, **kwargs: f"translated:{key}"

        self.service = SqlService(util=self.util_mock, i18n_service=self.mock_i18n_service)

    # --- Tests for Factory & Registration ---

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_register_database_direct_creates_manager(self, MockDatabaseManager):
        """
        GIVEN a 'direct' connection config
        WHEN register_database is called
        THEN it should instantiate DatabaseManager with the correct URI and schema.
        """
        # Arrange
        config = {
            'connection_type': 'direct',
            'DATABASE_URI': DUMMY_URI,
            'schema': 'an_schema',
            'timeout': 25,
        }

        # Act
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)

        # Assert
        MockDatabaseManager.assert_called_once_with(
            DUMMY_URI,
            schema='an_schema',
            register_pgvector=False,
            timeout=25,
        )

        expected_key = (COMPANY_SHORT_NAME, DB_NAME_SUCCESS)
        assert expected_key in self.service._db_connections
        assert self.service._db_connections[expected_key] == MockDatabaseManager.return_value

    def test_register_custom_provider_factory(self):
        """
        GIVEN a custom provider factory (e.g., for Bridge)
        WHEN register_provider_factory is used and then register_database is called
        THEN it should use the custom factory to create the provider.
        """
        # Arrange
        mock_factory = MagicMock()
        mock_provider = MagicMock(spec=DatabaseProvider)
        mock_factory.return_value = mock_provider

        # Register the custom factory/plugin
        self.service.register_provider_factory('bridge', mock_factory)

        config = {
            'connection_type': 'bridge',
            'bridge_id': 'agent-123'
        }

        # Act
        self.service.register_database(COMPANY_SHORT_NAME, 'bridge_db', config)

        # Assert: the factory receives the config plus the owning company.
        # Providers that reach a shared cross-tenant resource (the Enterprise
        # bridge transport) need it — a source name alone is not unique across
        # companies, so scoping by it would let one company's queries reach
        # another company's bridge.
        mock_factory.assert_called_once_with({**config, 'company_short_name': COMPANY_SHORT_NAME})
        assert self.service.get_database_provider(COMPANY_SHORT_NAME, 'bridge_db') == mock_provider
        # The caller's dict must not be mutated in the process.
        assert 'company_short_name' not in config

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_register_database_not_skips_if_already_exists(self, MockDatabaseManager):
        """
        GIVEN a database is already registered
        WHEN register_database is called again
        THEN it should verify cache hit and NOT create a new instance.
        """
        config = {'connection_type': 'direct', 'DATABASE_URI': DUMMY_URI}

        # Act
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)  # Second call

        # Assert
        assert MockDatabaseManager.call_count == 2

    # --- Tests for Provider Retrieval ---

    def test_get_database_provider_raises_exception_if_not_found(self):
        """
        GIVEN an empty SqlService
        WHEN get_database_provider is called with unregistered DB
        THEN it should raise IAToolkitException.
        """
        with pytest.raises(IAToolkitException) as exc_info:
            self.service.get_database_provider(COMPANY_SHORT_NAME, DB_NAME_UNREGISTERED)

        assert exc_info.value.error_type == IAToolkitException.ErrorType.DATABASE_ERROR
        assert f"Database '{DB_NAME_UNREGISTERED}' is not registered" in str(exc_info.value)

    def test_get_database_provider_rehydrates_from_catalog_on_cache_miss(self):
        mock_provider = MagicMock(spec=DatabaseProvider)
        mock_sql_source_service = MagicMock()

        def ensure_side_effect(company_short_name, db_name):
            self.service._db_connections[(company_short_name, db_name)] = mock_provider
            return True

        mock_sql_source_service.ensure_runtime_registration.side_effect = ensure_side_effect

        mock_injector = MagicMock()
        mock_injector.get.return_value = mock_sql_source_service

        mock_toolkit = MagicMock()
        mock_toolkit.get_injector.return_value = mock_injector

        with patch('iatoolkit.core.current_iatoolkit', return_value=mock_toolkit):
            provider = self.service.get_database_provider(COMPANY_SHORT_NAME, DB_NAME_SUCCESS)

        assert provider == mock_provider
        mock_sql_source_service.ensure_runtime_registration.assert_called_once_with(
            COMPANY_SHORT_NAME,
            DB_NAME_SUCCESS,
        )

    def test_get_db_names_filters_by_company(self):
        """
        GIVEN multiple registered databases
        WHEN get_db_names is called
        THEN it should return strictly the databases for that company.
        """
        config = {'DATABASE_URI': DUMMY_URI}

        # We assume mocks for the underlying providers since we just check keys here
        with patch('iatoolkit.services.sql_service.DatabaseManager'):
            self.service.register_database('company_A', 'db_sales', config)
            self.service.register_database('company_A', 'db_hr', config)
            self.service.register_database('company_B', 'db_sales', config)

            # Act
        db_names_A = self.service.get_db_names('company_A')

        # Assert
        assert set(db_names_A) == {'db_sales', 'db_hr'}

    def test_get_database_dialect_reads_provider_dialect(self):
        mock_provider = MagicMock(spec=DatabaseProvider)
        mock_provider.get_dialect.return_value = "mysql"
        self.service._db_connections[(COMPANY_SHORT_NAME, DB_NAME_SUCCESS)] = mock_provider

        assert self.service.get_database_dialect(COMPANY_SHORT_NAME, DB_NAME_SUCCESS) == "mysql"

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_clear_company_connections_removes_only_company_entries(self, MockDatabaseManager):
        config = {'DATABASE_URI': DUMMY_URI}
        self.service.register_database('company_A', 'db_sales', config)
        self.service.register_database('company_B', 'db_sales', config)

        self.service.clear_company_connections('company_A')

        assert ('company_A', 'db_sales') not in self.service._db_connections
        assert ('company_B', 'db_sales') in self.service._db_connections

    # --- Tests for exec_sql (Delegation Logic) ---

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_exec_sql_delegates_to_provider_success(self, MockDatabaseManager):
        """
        GIVEN a registered provider
        WHEN exec_sql is called
        THEN it should call provider.execute_query and serialize the result.
        """
        # Arrange
        mock_provider = MockDatabaseManager.return_value

        # The provider is expected to return a list of dicts directly now (clean interface)
        db_data = [{'id': 1, 'name': 'Alice'}, {'id': 2, 'name': 'Bob'}]
        mock_provider.execute_query.return_value = db_data

        config = {'DATABASE_URI': DUMMY_URI, 'schema': 'web_db'}
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)

        # Act
        result_json = self.service.exec_sql(company_short_name=COMPANY_SHORT_NAME,
                                            database_key=DB_NAME_SUCCESS,
                                            query="SELECT * FROM users",
                                            commit=True)

        # Assert
        # 1. Verify delegation
        mock_provider.execute_query.assert_called_once_with(
            query="SELECT * FROM users",
            commit=False,
        )
        mock_provider.remove_session.assert_called_once()

        # 2. Verify serialization
        expected_json = json.dumps(db_data)
        assert result_json == expected_json

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_exec_sql_with_custom_serialization(self, MockDatabaseManager):
        """
        GIVEN a provider returning complex objects (datetime)
        WHEN exec_sql is called
        THEN it should use util.serialize to handle them.
        """
        # Arrange
        mock_provider = MockDatabaseManager.return_value
        dt = datetime(2024, 1, 1)

        # Mocking the provider response (raw data)
        mock_provider.execute_query.return_value = [{'event_time': dt}]

        # Mocking utility serializer logic
        self.util_mock.serialize.side_effect = lambda obj: obj.isoformat() if isinstance(obj, datetime) else obj

        config = {'DATABASE_URI': DUMMY_URI}
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)

        # Act
        result_json = self.service.exec_sql(company_short_name=COMPANY_SHORT_NAME,
                                            database_key=DB_NAME_SUCCESS,
                                            query="SELECT time")

        # Assert
        self.util_mock.serialize.assert_called_with(dt)
        assert '"2024-01-01T00:00:00"' in result_json

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_exec_sql_handles_provider_error(self, MockDatabaseManager):
        """
        GIVEN a provider that raises an exception during execution
        WHEN exec_sql is called
        THEN it should clean up the provider session and re-raise as IAToolkitException.
        """
        # Arrange
        mock_provider = MockDatabaseManager.return_value
        db_error = Exception("Connection lost")
        mock_provider.execute_query.side_effect = db_error

        config = {'DATABASE_URI': DUMMY_URI}
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)

        # Act & Assert
        with pytest.raises(IAToolkitException) as exc_info:
            self.service.exec_sql(company_short_name=COMPANY_SHORT_NAME,
                                  database_key=DB_NAME_SUCCESS,
                                  query="SELECT *")

        assert exc_info.value.error_type == IAToolkitException.ErrorType.DATABASE_ERROR
        assert "Connection lost" in str(exc_info.value)

        # Verify provider session cleanup
        mock_provider.remove_session.assert_called_once()

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_exec_sql_rejects_blocked_statement(self, MockDatabaseManager):
        mock_provider = MockDatabaseManager.return_value
        config = {'DATABASE_URI': DUMMY_URI}
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)

        with pytest.raises(IAToolkitException) as exc_info:
            self.service.exec_sql(
                company_short_name=COMPANY_SHORT_NAME,
                database_key=DB_NAME_SUCCESS,
                query="UP/* hidden */DATE users SET name = 'Mallory'",
            )

        assert exc_info.value.error_type == IAToolkitException.ErrorType.INVALID_SQL
        assert "Blocked SQL keyword detected: SET." in str(exc_info.value)
        mock_provider.execute_query.assert_not_called()

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_exec_sql_rejects_multiple_statements(self, MockDatabaseManager):
        mock_provider = MockDatabaseManager.return_value
        config = {'DATABASE_URI': DUMMY_URI}
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)

        with pytest.raises(IAToolkitException) as exc_info:
            self.service.exec_sql(
                company_short_name=COMPANY_SHORT_NAME,
                database_key=DB_NAME_SUCCESS,
                query="SELECT * FROM users; SELECT * FROM orders",
            )

        assert "Only a single read-only SQL statement is allowed." in str(exc_info.value)
        mock_provider.execute_query.assert_not_called()

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_exec_sql_allows_single_statement_with_trailing_semicolon(self, MockDatabaseManager):
        mock_provider = MockDatabaseManager.return_value
        mock_provider.execute_query.return_value = [{'id': 1}]
        config = {'DATABASE_URI': DUMMY_URI}
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)

        result_json = self.service.exec_sql(
            company_short_name=COMPANY_SHORT_NAME,
            database_key=DB_NAME_SUCCESS,
            query="SELECT 1 AS id;",
        )

        assert result_json == json.dumps([{'id': 1}])
        mock_provider.execute_query.assert_called_once_with(
            query="SELECT 1 AS id;",
            commit=False,
        )

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_exec_sql_allows_read_only_with_query(self, MockDatabaseManager):
        mock_provider = MockDatabaseManager.return_value
        mock_provider.execute_query.return_value = [{'id': 1}]
        config = {'DATABASE_URI': DUMMY_URI}
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)

        result_json = self.service.exec_sql(
            company_short_name=COMPANY_SHORT_NAME,
            database_key=DB_NAME_SUCCESS,
            query="WITH recent AS (SELECT 1 AS id) SELECT id FROM recent",
        )

        assert result_json == json.dumps([{'id': 1}])
        mock_provider.execute_query.assert_called_once_with(
            query="WITH recent AS (SELECT 1 AS id) SELECT id FROM recent",
            commit=False,
        )

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_exec_sql_allows_use_as_identifier(self, MockDatabaseManager):
        # USE is not a write: inside a SELECT it can only be a column or alias.
        mock_provider = MockDatabaseManager.return_value
        mock_provider.execute_query.return_value = [{'use': 'venta'}]
        config = {'DATABASE_URI': DUMMY_URI}
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)

        result = self.service.exec_sql(
            company_short_name=COMPANY_SHORT_NAME,
            database_key=DB_NAME_SUCCESS,
            query="SELECT d.kind AS use FROM documents d",
            format='dict',
        )

        assert result == [{'use': 'venta'}]
        mock_provider.execute_query.assert_called_once()

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_exec_sql_rejected_sql_is_invalid_sql_and_logged(self, MockDatabaseManager, caplog):
        mock_provider = MockDatabaseManager.return_value
        config = {'DATABASE_URI': DUMMY_URI}
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)

        with caplog.at_level(logging.INFO), pytest.raises(IAToolkitException) as exc_info:
            self.service.exec_sql(
                company_short_name=COMPANY_SHORT_NAME,
                database_key=DB_NAME_SUCCESS,
                query="SELECT *\n  FROM users WHERE rut = '12345678-9' AND id > 42; DELETE FROM users",
            )

        assert exc_info.value.error_type == IAToolkitException.ErrorType.INVALID_SQL
        rejected = [r for r in caplog.records if r.getMessage().startswith("SQL rejected")]
        assert len(rejected) == 1
        assert rejected[0].levelno == logging.INFO
        message = rejected[0].getMessage()
        assert f"company={COMPANY_SHORT_NAME} database={DB_NAME_SUCCESS}" in message
        # Literals and numbers are redacted: the structure explains the rejection.
        assert "sql=SELECT * FROM users WHERE rut = '?' AND id > ?; DELETE FROM users" in message
        assert "12345678" not in message

    @pytest.mark.parametrize("db_error_class", [sa_exc.ProgrammingError, sa_exc.DataError])
    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_exec_sql_sql_rejected_by_database_is_invalid_sql(self, MockDatabaseManager, db_error_class, caplog):
        mock_provider = MockDatabaseManager.return_value
        mock_provider.execute_query.side_effect = db_error_class(
            "SELECT neto FROM docs", {}, Exception('column "neto" does not exist')
        )
        config = {'DATABASE_URI': DUMMY_URI}
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)

        with caplog.at_level(logging.INFO), pytest.raises(IAToolkitException) as exc_info:
            self.service.exec_sql(
                company_short_name=COMPANY_SHORT_NAME,
                database_key=DB_NAME_SUCCESS,
                query="SELECT neto FROM docs",
            )

        assert exc_info.value.error_type == IAToolkitException.ErrorType.INVALID_SQL
        assert 'column "neto" does not exist' in str(exc_info.value)
        rejected = [r.getMessage() for r in caplog.records if r.getMessage().startswith("SQL rejected")]
        assert len(rejected) == 1
        # The driver's message carries the statement after "[SQL:"; it is not logged twice.
        assert rejected[0].count("SELECT neto FROM docs") == 1
        assert not any(r.levelno >= logging.ERROR for r in caplog.records)
        mock_provider.remove_session.assert_called_once()

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_exec_sql_database_failure_stays_database_error(self, MockDatabaseManager):
        mock_provider = MockDatabaseManager.return_value
        mock_provider.execute_query.side_effect = sa_exc.OperationalError(
            "SELECT 1", {}, Exception("server closed the connection unexpectedly")
        )
        config = {'DATABASE_URI': DUMMY_URI}
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, config)

        with pytest.raises(IAToolkitException) as exc_info:
            self.service.exec_sql(
                company_short_name=COMPANY_SHORT_NAME,
                database_key=DB_NAME_SUCCESS,
                query="SELECT 1",
            )

        assert exc_info.value.error_type == IAToolkitException.ErrorType.DATABASE_ERROR

    @patch('iatoolkit.services.sql_service.DatabaseManager')
    def test_exec_sql_asks_for_a_read_only_transaction_when_supported(self, MockDatabaseManager):
        mock_provider = MockDatabaseManager.return_value
        mock_provider.SUPPORTS_READ_ONLY = True
        mock_provider.get_dialect.return_value = "postgresql"
        mock_provider.execute_query.return_value = [{'id': 1}]
        self.service.register_database(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, {'DATABASE_URI': DUMMY_URI})

        self.service.exec_sql(company_short_name=COMPANY_SHORT_NAME, database_key=DB_NAME_SUCCESS,
                              query="SELECT 1 AS id")

        mock_provider.execute_query.assert_called_once_with(query="SELECT 1 AS id", commit=False, read_only=True)

    def test_exec_sql_falls_back_to_rollback_when_provider_has_no_remove_session(self):
        mock_provider = MagicMock(spec=DatabaseProvider)
        mock_provider.execute_query.return_value = [{'id': 1}]
        self.service._db_connections[(COMPANY_SHORT_NAME, DB_NAME_SUCCESS)] = mock_provider
        self.service._db_schemas[(COMPANY_SHORT_NAME, DB_NAME_SUCCESS)] = 'public'

        result_json = self.service.exec_sql(
            company_short_name=COMPANY_SHORT_NAME,
            database_key=DB_NAME_SUCCESS,
            query="SELECT 1 AS id",
        )

        assert result_json == json.dumps([{'id': 1}])
        mock_provider.rollback.assert_called_once()


class TestStructureCache:
    """BL-017: the introspected structure is reused through Redis for a few minutes."""

    @pytest.fixture(autouse=True)
    def setup_method(self):
        util = MagicMock(spec=Utility)
        self.service = SqlService(util=util, i18n_service=MagicMock(spec=I18nService))
        self.provider = MagicMock(spec=DatabaseProvider)
        self.provider.get_database_structure.return_value = {"orders": {"columns": [{"name": "id"}]}}
        self.service._db_connections[(COMPANY_SHORT_NAME, DB_NAME_SUCCESS)] = self.provider
        self.store, self.ttls = {}, {}
        redis = MagicMock()
        redis.get_json.side_effect = lambda key, default=None: self.store.get(key, default)
        redis.set_json.side_effect = lambda key, value, ex=None: self.store.update({key: value}) or self.ttls.update({key: ex})
        redis.remove.side_effect = lambda key: self.store.pop(key, None)
        patcher = patch('iatoolkit.infra.redis_session_manager.RedisSessionManager', redis)
        patcher.start()
        self.redis = redis
        yield
        patcher.stop()

    def test_the_second_read_comes_from_the_cache(self):
        first = self.service.get_database_structure(COMPANY_SHORT_NAME, DB_NAME_SUCCESS)
        second = self.service.get_database_structure(COMPANY_SHORT_NAME, DB_NAME_SUCCESS)

        assert first == second == {"orders": {"columns": [{"name": "id"}]}}
        self.provider.get_database_structure.assert_called_once()
        assert self.ttls[f"sql_structure:{COMPANY_SHORT_NAME}:{DB_NAME_SUCCESS}"] == SqlService.STRUCTURE_CACHE_SECONDS

    def test_fresh_reads_the_database_and_refreshes_the_cache(self):
        self.service.get_database_structure(COMPANY_SHORT_NAME, DB_NAME_SUCCESS)
        self.service.get_database_structure(COMPANY_SHORT_NAME, DB_NAME_SUCCESS, fresh=True)

        assert self.provider.get_database_structure.call_count == 2

    def test_an_invalidated_source_is_read_again(self):
        self.service.get_database_structure(COMPANY_SHORT_NAME, DB_NAME_SUCCESS)
        self.service.invalidate_structure_cache(COMPANY_SHORT_NAME)
        self.service.get_database_structure(COMPANY_SHORT_NAME, DB_NAME_SUCCESS)

        assert self.provider.get_database_structure.call_count == 2

    def test_without_redis_the_structure_is_read_from_the_database(self):
        self.redis.get_json.side_effect = ConnectionError("redis down")
        self.redis.set_json.side_effect = ConnectionError("redis down")

        assert self.service.get_database_structure(COMPANY_SHORT_NAME, DB_NAME_SUCCESS) == {
            "orders": {"columns": [{"name": "id"}]}}
