# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

# database_manager.py
import os
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.dialects import registry
from sqlalchemy.orm import sessionmaker, scoped_session
from sqlalchemy.engine.url import make_url
from iatoolkit.repositories.models import Base, ORM_SCHEMA
from injector import inject
from pgvector.psycopg2 import register_vector
from iatoolkit.common.interfaces.database_provider import DatabaseProvider
from iatoolkit.common.exceptions import IAToolkitException, is_worker_timeout_signal
import logging


class DatabaseManager(DatabaseProvider):
    _POSTGRES_BOOTSTRAP_PATCHES = (
    )
    _DEFAULT_CONNECT_TIMEOUT = 60
    MAX_RESULT_ROWS = 2000
    #: Connections each pool may hold. Every process opens one pool per database it
    #: touches, so the ceiling a deployment must respect is
    #: processes x databases x (pool_size + max_overflow), against the server's
    #: max_connections. A worker fleet of 16 processes over two databases on a 103-slot
    #: instance exhausted it with the previous 10/20, and the papers pipeline lost two of
    #: every three ingestions to "FATAL: remaining connection slots are reserved".
    #: Override per service with IAT_DB_POOL_SIZE / IAT_DB_MAX_OVERFLOW.
    DEFAULT_POOL_SIZE = 3
    DEFAULT_MAX_OVERFLOW = 5
    #: execute_query accepts read_only (see _begin_read_only).
    SUPPORTS_READ_ONLY = True

    @inject
    def __init__(self,
                 database_url: str,
                 schema: str = 'public',
                 register_pgvector: bool = True,
                 timeout: int | None = None):
        """
        Inicializa el gestor de la base de datos.
        :param database_url: URL de la base de datos.
        :param schema: Esquema por defecto para la conexión (search_path).
        :param echo: Si True, habilita logs de SQL.
        """

        self.schema = schema
        self.timeout = self._normalize_timeout(timeout)

        self.url = make_url(database_url)
        self.backend = self.url.get_backend_name()
        self.statement_timeout_seconds = self._resolve_statement_timeout(timeout)
        if self._is_redshift():
            self._ensure_redshift_dialect_registered()
        self.engine_url = self._build_engine_url()

        if self.backend == 'sqlite':
            raw_engine = create_engine(self.engine_url, echo=False)
        else:
            raw_engine = create_engine(
                self.engine_url,
                echo=False,
                pool_size=self._resolve_pool_setting("IAT_DB_POOL_SIZE", self.DEFAULT_POOL_SIZE),
                max_overflow=self._resolve_pool_setting("IAT_DB_MAX_OVERFLOW", self.DEFAULT_MAX_OVERFLOW),
                pool_timeout=30,
                pool_recycle=1800,
                pool_pre_ping=True,
                pool_use_lifo=True,
                connect_args=self._build_connect_args(),
                future=True,
            )
        translated_schema = self.schema if self._is_postgres() else None
        self._engine = raw_engine.execution_options(
            schema_translate_map={ORM_SCHEMA: translated_schema}
        )
        self.engine = self._engine
        self.SessionFactory = sessionmaker(bind=self._engine,
                                           autoflush=False,
                                           autocommit=False,
                                           expire_on_commit=False)
        self.scoped_session = scoped_session(self.SessionFactory)

        # Register pgvector for each new connection
        if self._is_postgres():
            if register_pgvector:
                event.listen(raw_engine, 'connect', self.on_connect)

            # if there is a schema, configure the search_path for each connection
            if self.schema:
                event.listen(raw_engine, 'checkout', self.set_search_path)

    def _is_postgres(self) -> bool:
        return self.backend in ('postgresql', 'postgres')

    def _is_redshift(self) -> bool:
        return self.backend == 'redshift'

    def _is_mysql(self) -> bool:
        return self.backend == 'mysql'

    @staticmethod
    def _resolve_pool_setting(env_name: str, default: int) -> int:
        raw_value = str(os.getenv(env_name, "") or "").strip()
        if not raw_value:
            return default
        try:
            value = int(raw_value)
        except (TypeError, ValueError):
            logging.warning("%s=%r is not an integer; using %s", env_name, raw_value, default)
            return default
        if value < 0:
            logging.warning("%s=%s is negative; using %s", env_name, value, default)
            return default
        return value

    @classmethod
    def _normalize_timeout(cls, timeout: int | str | None) -> int:
        if timeout is None:
            return cls._DEFAULT_CONNECT_TIMEOUT

        try:
            normalized = int(timeout)
        except (TypeError, ValueError):
            return cls._DEFAULT_CONNECT_TIMEOUT

        return normalized if normalized > 0 else cls._DEFAULT_CONNECT_TIMEOUT

    def _resolve_timeout(self) -> int:
        if self.timeout != self._DEFAULT_CONNECT_TIMEOUT:
            return self.timeout

        for query_key in ("timeout", "connect_timeout"):
            value = self.url.query.get(query_key)
            if value is None:
                continue
            return self._normalize_timeout(value)

        return self.timeout

    def _resolve_statement_timeout(self, timeout: int | str | None) -> int | None:
        explicit_timeout = timeout is not None
        url_timeout_present = any(self.url.query.get(key) is not None for key in ("timeout", "connect_timeout"))
        if not explicit_timeout and not url_timeout_present:
            return None
        return self._resolve_timeout()

    def _build_engine_url(self):
        normalized_url = self.url
        if self._is_redshift():
            normalized_url = self.url.difference_update_query(["timeout", "connect_timeout"])

        return normalized_url.render_as_string(hide_password=False)

    @staticmethod
    def _ensure_redshift_dialect_registered():
        try:
            # Avoid relying solely on SQLAlchemy entrypoint discovery. In long-lived
            # processes, the plugin registry may not notice a dialect installed later.
            registry.register(
                "redshift",
                "sqlalchemy_redshift.dialect",
                "RedshiftDialect_psycopg2",
            )
            registry.register(
                "redshift.redshift_connector",
                "sqlalchemy_redshift.dialect",
                "RedshiftDialect_redshift_connector",
            )
        except Exception as e:
            logging.debug("Unable to pre-register Redshift SQLAlchemy dialects: %s", e)

    def _build_connect_args(self) -> dict:
        resolved_timeout = self._resolve_timeout()

        if self._is_postgres():
            return {
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 5,
                "connect_timeout": resolved_timeout,
            }
        if self._is_redshift():
            return {
                "timeout": resolved_timeout,
            }
        if self._is_mysql():
            return {
                "connect_timeout": resolved_timeout,
            }
        return {
            "connect_timeout": resolved_timeout,
        }

    def _effective_schema(self) -> str | None:
        if self.backend == 'sqlite':
            return None

        if self._is_postgres():
            return self.schema

        if self._is_redshift():
            normalized = str(self.schema or "").strip()
            return normalized or "public"

        if self._is_mysql():
            normalized = str(self.schema or "").strip()
            if normalized and normalized.lower() != "public":
                return normalized
            return self.url.database

        normalized = str(self.schema or "").strip()
        return normalized or None

    def set_search_path(self, dbapi_connection, connection_record, connection_proxy):
        # Configure the search_path for this connection
        cursor = dbapi_connection.cursor()

        # The defined schema is first, and then public by default
        try:
            cursor.execute(f"SET search_path TO {self.schema}, public")
            cursor.close()

            # commit for persist the change in the session
            dbapi_connection.commit()
        except Exception:
            # if failed, rollback to avoid invalidating the connection
            dbapi_connection.rollback()

    @staticmethod
    def on_connect(dbapi_connection, connection_record):
        """
        Esta función se ejecuta cada vez que se establece una conexión.
        dbapi_connection es la conexión psycopg2 real.

        On a database that does not have the pgvector extension yet, this is
        where a brand-new installation dies: ``register_vector`` raises "vector
        type not found in the database" on the very first connection, before
        ``create_all`` has run and long before any CLI command can help. So the
        extension is created here, once, and only after the lookup has already
        failed — a database that has it pays nothing.

        ``CREATE EXTENSION`` needs a privileged role. When the connecting role
        does not have it, the original error is raised with the statement to run
        by hand, because there is nothing this process can do about it.
        """
        try:
            register_vector(dbapi_connection)
            return
        except Exception as exc:
            logging.info("pgvector is not registered yet on this database: %s", exc)

        try:
            # The failed lookup left a transaction open, and psycopg2 refuses to
            # switch autocommit inside one — so end it and commit explicitly
            # instead of touching the connection's mode.
            dbapi_connection.rollback()
            with dbapi_connection.cursor() as cursor:
                cursor.execute("CREATE EXTENSION IF NOT EXISTS vector")
            dbapi_connection.commit()
            logging.info("Created the pgvector extension on this database.")
        except Exception as exc:
            raise RuntimeError(
                "This database does not have the pgvector extension and the "
                f"connecting role could not create it ({exc}). Run this once as "
                "a privileged role: CREATE EXTENSION IF NOT EXISTS vector;"
            ) from exc

        register_vector(dbapi_connection)

    def get_session(self):
        # Return the scoped_session proxy itself so each operation resolves
        # against the current request/thread-bound Session.
        return self.scoped_session

    def get_connection(self):
        return self._engine.connect()

    def get_dialect(self) -> str:
        return str(self.backend or "").strip().lower()

    def _apply_statement_timeout(self, session) -> None:
        if not self._is_postgres():
            return
        if self.statement_timeout_seconds is None:
            return

        timeout_ms = max(int(self.statement_timeout_seconds * 1000), 1)
        session.execute(text(f"SET LOCAL statement_timeout = {timeout_ms}"))

    #: Serializes create_all across processes booting at once (gunicorn workers, pods):
    #: two of them creating the same new table at the same time made one fail its boot.
    CREATE_ALL_LOCK_KEY = 7309001

    def create_all(self):
        if self._is_postgres():
            # One process at a time: the others wait, then find the tables already there.
            with self._engine.begin() as conn:
                conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": self.CREATE_ALL_LOCK_KEY})
                # if there is a schema defined, make sure it exists before creating tables
                if self.schema:
                    conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {self.schema}"))
                Base.metadata.create_all(conn)
        else:
            Base.metadata.create_all(self._engine)
        applied_patches = self._apply_bootstrap_patches()
        if applied_patches:
            logging.info(
                "Ensured PostgreSQL bootstrap schema compatibility (%s statements).",
                len(applied_patches),
            )

    def _apply_bootstrap_patches(self) -> list[str]:
        if not self._is_postgres():
            return []

        applied = []
        with self._engine.begin() as conn:
            if self.schema:
                conn.execute(text(f"SET search_path TO {self.schema}, public"))

            for patch_name, statement in self._POSTGRES_BOOTSTRAP_PATCHES:
                conn.execute(text(statement.format(schema=self.schema)))
                applied.append(patch_name)

        return applied

    def drop_all(self):
        Base.metadata.drop_all(self._engine)

    def remove_session(self):
        self.scoped_session.remove()

    def release_idle_transaction(self) -> bool:
        """
        Ends the current session's transaction and returns its connection to the
        pool, before a call that waits on something other than the database.

        Any read opens a transaction that lasts until the next commit, so a
        session that read config or secrets and then waited minutes on an LLM
        held its connection "idle in transaction" the whole time. A web process
        serves many requests from one small pool, and a few such waits were
        enough to time out every other request.

        Commits rather than rolls back: a rollback expires every loaded object
        and would discard writes already flushed. The session factory keeps
        objects on commit, so callers go on using what they loaded. Leaves the
        session alone when it has pending changes - committing them here would
        be the caller's decision, not ours.
        """
        try:
            if not self.scoped_session.registry.has():
                return False
            session = self.scoped_session.registry()
            if not session.in_transaction():
                return False
            if session.new or session.dirty or session.deleted:
                return False
            session.commit()
            return True
        except Exception as e:
            logging.debug("Could not release the idle database transaction: %s", e)
            return False

    # -- execution methods ----

    def _begin_read_only(self, session) -> None:
        """
        Makes the engine refuse writes until the transaction ends. PostgreSQL and
        MySQL only: Redshift, SQLite and the rest have no per-transaction
        equivalent, and depend on the SQL check and the database user's permissions.
        """
        if self._is_postgres():
            session.execute(text("SET TRANSACTION READ ONLY"))
        elif self._is_mysql():
            # Not SET TRANSACTION: with no table read it would stay pending and
            # make the connection's next transaction, someone else's, read-only.
            session.execute(text("START TRANSACTION READ ONLY"))

    def execute_query(self,
                      query: str,
                      commit: bool = False,
                      params: dict | None = None,
                      read_only: bool = False) -> list[dict] | dict:
        """
        Implementation for Direct SQLAlchemy connection.

        With read_only, the caller must end the transaction (remove_session or
        rollback) before writing on the same session.
        """
        session = self.get_session()
        if read_only:
            self._begin_read_only(session)
        if self._is_postgres() and self.schema:
            session.execute(text(f"SET search_path TO {self.schema}"))
        elif self._is_redshift():
            normalized_schema = str(self.schema or "").strip()
            if normalized_schema and normalized_schema.lower() != "public":
                session.execute(text(f"SET search_path TO {normalized_schema}, public"))
        self._apply_statement_timeout(session)

        result = session.execute(text(query), params or {})
        if commit:
            session.commit()

        if result.returns_rows:
            # Convert SQLAlchemy rows to list of dicts immediately
            cols = result.keys()
            rows = result.fetchmany(self.MAX_RESULT_ROWS + 1)
            if len(rows) > self.MAX_RESULT_ROWS:
                raise IAToolkitException(
                    IAToolkitException.ErrorType.INVALID_SQL,
                    f"Query returned more than {self.MAX_RESULT_ROWS} rows. Refine the query with filters or LIMIT.",
                )
            return [dict(zip(cols, row)) for row in rows]

        return {'rowcount': result.rowcount}

    def commit(self):
        self.get_session().commit()

    def rollback(self):
        self.get_session().rollback()

    # -- schema methods ----
    @staticmethod
    def _safe_inspector_name_list(fetcher, schema: str | None, *, required: bool = False) -> list[str]:
        """The names a listing returns. `required` (the tables) raises when it fails: an
        empty answer would read as "this source has no tables" when the connection, the
        schema or the user's grants are wrong. Views stay optional, as some engines
        cannot list them."""
        try:
            names = fetcher(schema=schema)
        except Exception as e:
            logging.warning("Could not list schema objects for schema %s: %s", schema, e)
            if required:
                raise
            return []

        if not isinstance(names, list):
            return []

        normalized: list[str] = []
        seen: set[str] = set()
        for item in names:
            name = str(item or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            normalized.append(name)
        return normalized

    def get_database_structure(self) -> dict:
        inspector = inspect(self._engine)
        structure = {}
        effective_schema = self._effective_schema()
        schema_objects: list[tuple[str, str]] = []
        schema_objects.extend(
            (table_name, "table")
            for table_name in self._safe_inspector_name_list(inspector.get_table_names, effective_schema, required=True)
        )
        schema_objects.extend(
            (view_name, "view")
            for view_name in self._safe_inspector_name_list(inspector.get_view_names, effective_schema)
        )

        for table, object_type in schema_objects:
            columns_data = []

            # get columns
            try:
                columns = inspector.get_columns(table, schema=effective_schema)
                # Obtener PKs para marcarlas
                pks = inspector.get_pk_constraint(table, schema=effective_schema).get('constrained_columns', [])

                for col in columns:
                    columns_data.append({
                        "name": col['name'],
                        "type": str(col['type']),
                        "nullable": col.get('nullable', True),
                        "pk": col['name'] in pks
                    })
            except Exception as e:
                if is_worker_timeout_signal(e):
                    raise
                logging.warning(f"Could not inspect columns for table {table}: {e}")

            structure[table] = {
                "object_type": object_type,
                "columns": columns_data
            }

        return structure
