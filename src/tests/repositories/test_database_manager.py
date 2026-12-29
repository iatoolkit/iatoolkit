# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

from unittest.mock import patch, MagicMock
from iatoolkit.repositories.database_manager import DatabaseManager
from iatoolkit.common.interfaces.database_provider import DatabaseProvider
from iatoolkit.common.exceptions import IAToolkitException
import pytest

class TestDatabaseManager:
    def setup_method(self):
        self.mock_engine = MagicMock()
        self.mock_engine.execution_options.return_value = self.mock_engine
        self.mock_sessionmaker = MagicMock()
        self.mock_scoped_session = MagicMock()
        self.mock_base_metadata = MagicMock()
        self.mock_inspect = MagicMock()

        self.database_url = "sqlite:///:memory:"

        # Lista para almacenar todos los patches
        self.patchers = []

        # Crear y agregar patches a la lista
        patcher_engine = patch('iatoolkit.repositories.database_manager.create_engine', return_value=self.mock_engine)
        patcher_sessionmaker = patch('iatoolkit.repositories.database_manager.sessionmaker', return_value=self.mock_sessionmaker)
        patcher_scoped_session = patch('iatoolkit.repositories.database_manager.scoped_session',
                                       return_value=self.mock_scoped_session)
        patcher_metadata = patch('iatoolkit.repositories.database_manager.Base.metadata', self.mock_base_metadata)
        patcher_inspect = patch('iatoolkit.repositories.database_manager.inspect', self.mock_inspect)
        patcher_registry_register = patch('iatoolkit.repositories.database_manager.registry.register')

        self.patchers.extend(
            [patcher_engine, patcher_sessionmaker, patcher_scoped_session, patcher_metadata, patcher_inspect,
             patcher_registry_register])

        # Inicia todos los patches y almacena los mocks retornados si es necesario
        self.mock_create_engine = patcher_engine.start()
        self.mock_sessionmaker_function = patcher_sessionmaker.start()
        self.mock_scoped_session_function = patcher_scoped_session.start()
        self.mock_inspect = patcher_inspect.start()
        self.mock_registry_register = patcher_registry_register.start()
        patcher_metadata.start()

        self.db_manager = DatabaseManager(self.database_url)

    def teardown_method(self):
        for patcher in self.patchers:
            patcher.stop()

    def test_implements_interface(self):
        """Verify that DatabaseManager implements DatabaseProvider"""
        assert isinstance(self.db_manager, DatabaseProvider)

    def test_get_session_returns_scoped_session(self):
        session = self.db_manager.get_session()
        assert session == self.mock_scoped_session

    def test_create_all_calls_metadata_create_all(self):
        self.db_manager.create_all()
        assert self.mock_base_metadata.create_all.call_count == 1


    def test_drop_all_calls_metadata_drop_all(self):
        self.db_manager.drop_all()
        self.mock_base_metadata.drop_all.assert_called_once_with(self.mock_engine)

    def test_remove_session_calls_scoped_session_remove(self):
        self.db_manager.remove_session()
        self.mock_scoped_session.remove.assert_called_once()

    def test_get_dialect_returns_backend_name(self):
        assert self.db_manager.get_dialect() == "sqlite"

    def test_redshift_uses_native_connector_timeout_and_sanitizes_url(self):
        db_manager = DatabaseManager(
            "redshift+redshift_connector://user:pass@example.com:5439/dev?sslmode=require&timeout=15"
        )

        assert db_manager.get_dialect() == "redshift"
        self.mock_registry_register.assert_any_call(
            "redshift",
            "sqlalchemy_redshift.dialect",
            "RedshiftDialect_psycopg2",
        )
        self.mock_registry_register.assert_any_call(
            "redshift.redshift_connector",
            "sqlalchemy_redshift.dialect",
            "RedshiftDialect_redshift_connector",
        )
        self.mock_create_engine.assert_called_with(
            "redshift+redshift_connector://user:pass@example.com:5439/dev?sslmode=require",
            echo=False,
            pool_size=DatabaseManager.DEFAULT_POOL_SIZE,
            max_overflow=DatabaseManager.DEFAULT_MAX_OVERFLOW,
            pool_timeout=30,
            pool_recycle=1800,
            pool_pre_ping=True,
            pool_use_lifo=True,
            connect_args={"timeout": 15},
            future=True,
        )

    def test_redshift_sets_search_path_only_for_non_public_schema(self):
        redshift_manager = DatabaseManager(
            "redshift+redshift_connector://user:pass@example.com:5439/dev",
            schema="analytics",
        )
        mock_session = self.mock_scoped_session
        mock_result = mock_session.execute.return_value
        mock_result.returns_rows = True
        mock_result.keys.return_value = ["id"]
        mock_result.fetchmany.return_value = [(1,)]

        redshift_manager.execute_query(query="SELECT 1 AS id")

        executed_sql = [str(call.args[0]) for call in mock_session.execute.call_args_list]
        assert executed_sql[0] == "SET search_path TO analytics, public"
        assert executed_sql[1] == "SELECT 1 AS id"
    # --- Tests for Execution Methods (New Interface) ---

    def test_execute_query_returns_rows_as_dict(self):
        """
        GIVEN a SELECT query
        WHEN execute_query is called
        THEN it should return a list of dictionaries.
        """
        # Arrange
        mock_session = self.mock_scoped_session
        mock_result = mock_session.execute.return_value
        mock_result.returns_rows = True
        mock_result.keys.return_value = ['id', 'val']
        mock_result.fetchmany.return_value = [(1, 'a'), (2, 'b')]

        # Act
        result = self.db_manager.execute_query(query="SELECT * FROM t")

        # Assert
        assert result == [{'id': 1, 'val': 'a'}, {'id': 2, 'val': 'b'}]
        assert mock_session.execute.call_count >= 1

    def test_execute_query_does_not_set_search_path_for_sqlite(self):
        mock_session = self.mock_scoped_session
        mock_result = mock_session.execute.return_value
        mock_result.returns_rows = True
        mock_result.keys.return_value = ['id']
        mock_result.fetchmany.return_value = [(1,)]

        self.db_manager.execute_query(query="SELECT 1 AS id")

        executed_sql = [str(call.args[0]) for call in mock_session.execute.call_args_list]
        assert all("SET search_path" not in statement for statement in executed_sql)

    def test_execute_query_no_rows_returns_rowcount(self):
        """
        GIVEN an UPDATE/DELETE query
        WHEN execute_query is called
        THEN it should return {'rowcount': N}.
        """
        # Arrange
        mock_session = self.mock_scoped_session
        mock_result = mock_session.execute.return_value
        mock_result.returns_rows = False
        mock_result.rowcount = 5

        # Act
        result = self.db_manager.execute_query(query="UPDATE t SET val='x'")

        # Assert
        assert result == {'rowcount': 5}

    def test_execute_query_rejects_result_sets_over_limit(self):
        mock_session = self.mock_scoped_session
        mock_result = mock_session.execute.return_value
        mock_result.returns_rows = True
        mock_result.keys.return_value = ['id']
        self.db_manager.MAX_RESULT_ROWS = 2
        mock_result.fetchmany.return_value = [(1,), (2,), (3,)]

        with pytest.raises(IAToolkitException) as exc_info:
            self.db_manager.execute_query(query="SELECT * FROM t")

        assert exc_info.value.error_type == IAToolkitException.ErrorType.INVALID_SQL
        assert "Query returned more than 2 rows" in str(exc_info.value)

    def test_postgres_applies_statement_timeout_when_explicit(self):
        with patch("iatoolkit.repositories.database_manager.event.listen"):
            postgres_manager = DatabaseManager(
                "postgresql://user:pass@example.com:5432/app",
                timeout=15,
            )
        mock_session = self.mock_scoped_session
        mock_result = mock_session.execute.return_value
        mock_result.returns_rows = True
        mock_result.keys.return_value = ['id']
        mock_result.fetchmany.return_value = [(1,)]

        postgres_manager.execute_query(query="SELECT 1 AS id")

        executed_sql = [str(call.args[0]) for call in mock_session.execute.call_args_list]
        assert executed_sql[0] == "SET search_path TO public"
        assert executed_sql[1] == "SET LOCAL statement_timeout = 15000"
        assert executed_sql[2] == "SELECT 1 AS id"

    @pytest.mark.parametrize("url,first_statement", [
        ("postgresql://user:pass@example.com:5432/app", "SET TRANSACTION READ ONLY"),
        ("mysql+pymysql://user:pass@example.com:3306/app", "START TRANSACTION READ ONLY"),
    ])
    def test_execute_query_read_only_opens_a_read_only_transaction(self, url, first_statement):
        with patch("iatoolkit.repositories.database_manager.event.listen"):
            manager = DatabaseManager(url)
        mock_session = self.mock_scoped_session
        mock_session.execute.return_value.returns_rows = False

        manager.execute_query(query="SELECT 1 AS id", read_only=True)
        executed_sql = [str(call.args[0]) for call in mock_session.execute.call_args_list]
        assert executed_sql[0] == first_statement
        assert executed_sql[-1] == "SELECT 1 AS id"

        mock_session.execute.reset_mock()
        manager.execute_query(query="SELECT 1 AS id")
        executed_sql = [str(call.args[0]) for call in mock_session.execute.call_args_list]
        assert first_statement not in executed_sql

    def test_execute_query_with_commit(self):
        """
        GIVEN commit=True
        WHEN execute_query is called
        THEN it should call session.commit().
        """
        mock_session = self.mock_scoped_session
        mock_result = mock_session.execute.return_value
        mock_result.returns_rows = False

        self.db_manager.execute_query(query="INSERT INTO ...", commit=True)

        mock_session.commit.assert_called_once()

    def test_commit_and_rollback(self):
        """Test wrapper methods"""
        mock_session = self.mock_scoped_session

        self.db_manager.commit()
        mock_session.commit.assert_called()

        self.db_manager.rollback()
        mock_session.rollback.assert_called()

        # --- Tests for Schema Methods ---

        def test_get_database_structure_success(self):
            """
            GIVEN a database with tables
            WHEN get_database_structure is called
            THEN it should return the correct dictionary structure.
            """
            # Arrange
            # Configure the inspector instance (returned by calling inspect())
            inspector_mock = self.mock_inspect.return_value
            inspector_mock.get_table_names.return_value = ['users', 'orders']
            inspector_mock.get_view_names.return_value = []

            # Mock columns for 'users'
            inspector_mock.get_columns.side_effect = [
                [
                    {'name': 'id', 'type': 'INTEGER', 'nullable': False},
                    {'name': 'name', 'type': 'VARCHAR', 'nullable': True}
                ],
                [
                    {'name': 'id', 'type': 'INTEGER', 'nullable': False},
                    {'name': 'user_id', 'type': 'INTEGER', 'nullable': False}
                ]
            ]

            # Mock PKs
            inspector_mock.get_pk_constraint.side_effect = [
                {'constrained_columns': ['id']},  # users PK
                {'constrained_columns': ['id']}  # orders PK
            ]

            # Act
            structure = self.db_manager.get_database_structure()

            # Assert
            assert 'users' in structure
            assert 'orders' in structure

            # Check users structure
            users_cols = structure['users']['columns']
            assert len(users_cols) == 2
            assert structure['users']['object_type'] == 'table'
            assert users_cols[0]['name'] == 'id'
            assert users_cols[0]['pk'] is True
            assert users_cols[0]['nullable'] is False
            assert users_cols[1]['name'] == 'name'
            assert users_cols[1]['pk'] is False

            # Verify inspect calls
            inspector_mock.get_table_names.assert_called_with(schema='public')
            inspector_mock.get_view_names.assert_called_with(schema='public')
            assert inspector_mock.get_columns.call_count == 2

        def test_get_database_structure_includes_views(self):
            inspector_mock = self.mock_inspect.return_value
            inspector_mock.get_table_names.return_value = ['users']
            inspector_mock.get_view_names.return_value = ['active_users']
            inspector_mock.get_columns.side_effect = [
                [{'name': 'id', 'type': 'INTEGER', 'nullable': False}],
                [{'name': 'id', 'type': 'INTEGER', 'nullable': True}],
            ]
            inspector_mock.get_pk_constraint.side_effect = [
                {'constrained_columns': ['id']},
                {'constrained_columns': []},
            ]

            structure = self.db_manager.get_database_structure()

            assert structure['users']['object_type'] == 'table'
            assert structure['active_users']['object_type'] == 'view'
            assert structure['active_users']['columns'][0]['name'] == 'id'
            assert structure['active_users']['columns'][0]['pk'] is False

        def test_a_table_listing_that_fails_raises_instead_of_an_empty_source(self):
            """Wrong schema or grants: an error, not a source "without tables"."""
            inspector_mock = self.mock_inspect.return_value
            inspector_mock.get_table_names.side_effect = Exception("Access denied to database 'general'")

            with pytest.raises(Exception, match="Access denied"):
                self.db_manager.get_database_structure()

        def test_views_that_cannot_be_listed_are_left_out(self):
            inspector_mock = self.mock_inspect.return_value
            inspector_mock.get_table_names.return_value = ['users']
            inspector_mock.get_view_names.side_effect = Exception("views not supported")
            inspector_mock.get_columns.return_value = [{'name': 'id', 'type': 'INTEGER', 'nullable': False}]
            inspector_mock.get_pk_constraint.return_value = {'constrained_columns': ['id']}

            assert list(self.db_manager.get_database_structure()) == ['users']

        def test_get_database_structure_handles_introspection_error(self):
            """
            GIVEN an error occurs during column introspection for a table
            WHEN get_database_structure is called
            THEN it should log the error and return partial structure (empty columns for that table).
            """
            # Arrange
            inspector_mock = self.mock_inspect.return_value
            inspector_mock.get_table_names.return_value = ['broken_table']
            inspector_mock.get_view_names.return_value = []
            inspector_mock.get_columns.side_effect = Exception("DB Error")

            with patch('iatoolkit.repositories.database_manager.logging') as mock_logging:
                # Act
                structure = self.db_manager.get_database_structure()

                # Assert
                assert 'broken_table' in structure
                assert structure['broken_table']['object_type'] == 'table'
                assert structure['broken_table']['columns'] == []  # Should be empty list on error

                # Check that warning was logged
                mock_logging.warning.assert_called_once()
                assert "Could not inspect columns" in mock_logging.warning.call_args[0][0]


class TestDatabaseManagerPoolSizing:
    """Every process opens one pool per database it touches, so the connection ceiling a
    deployment must respect is processes x databases x (pool_size + max_overflow). A fleet
    of 16 workers over two databases on a 103-slot Postgres exhausted it with the previous
    10/20 and lost two of every three ingestions to "remaining connection slots are
    reserved", so the sizing is configurable per service rather than baked in."""

    def test_defaults_are_used_when_the_environment_is_silent(self, monkeypatch):
        monkeypatch.delenv("IAT_DB_POOL_SIZE", raising=False)
        monkeypatch.delenv("IAT_DB_MAX_OVERFLOW", raising=False)

        assert DatabaseManager._resolve_pool_setting("IAT_DB_POOL_SIZE", DatabaseManager.DEFAULT_POOL_SIZE) == DatabaseManager.DEFAULT_POOL_SIZE
        assert DatabaseManager._resolve_pool_setting("IAT_DB_MAX_OVERFLOW", DatabaseManager.DEFAULT_MAX_OVERFLOW) == DatabaseManager.DEFAULT_MAX_OVERFLOW

    def test_the_environment_overrides_the_default(self, monkeypatch):
        monkeypatch.setenv("IAT_DB_POOL_SIZE", "1")

        assert DatabaseManager._resolve_pool_setting("IAT_DB_POOL_SIZE", 3) == 1

    def test_zero_is_honoured_because_sqlalchemy_reads_it_as_unbounded_overflow(self, monkeypatch):
        monkeypatch.setenv("IAT_DB_MAX_OVERFLOW", "0")

        assert DatabaseManager._resolve_pool_setting("IAT_DB_MAX_OVERFLOW", 5) == 0

    @pytest.mark.parametrize("value", ["", "   ", "abc", "-1", "3.5"])
    def test_an_unusable_value_falls_back_instead_of_crashing_startup(self, monkeypatch, value):
        monkeypatch.setenv("IAT_DB_POOL_SIZE", value)

        assert DatabaseManager._resolve_pool_setting("IAT_DB_POOL_SIZE", 3) == 3
