import pytest

from iatoolkit.common.sql_guard import SqlNotReadOnly, assert_read_only


VALID_EVERYWHERE = [
    "SELECT 1",
    "SELECT 1;",
    "SELECT 1; -- listo",
    "select id from t where note = 'delete; drop -- no es un comentario'",
    "SELECT 'it''s' AS a /* update de ayer */ FROM t",
    "SELECT 1 AS a -- insert into\nFROM t",
    'SELECT "id" FROM t WHERE a = \'x\'',
    "WITH x AS (SELECT 1 AS a) SELECT a FROM x",
    "SELECT replace(a, 'x', 'y'), created_at, updated_at FROM t",
    "SELECT d.kind AS use FROM documents d",
]


@pytest.mark.parametrize("dialect", ["postgresql", "redshift", "mysql", "sqlite", "mssql", "", None, "otro"])
@pytest.mark.parametrize("query", VALID_EVERYWHERE)
def test_accepts_valid_reads(query, dialect):
    assert_read_only(query, dialect)


@pytest.mark.parametrize("dialect,query", [
    ("postgresql", "SELECT a FROM t -- la fecha del cliente's\nWHERE id = 1"),
    ("postgresql", "SELECT tags[1], ARRAY[1, 2], '{1}'::int[] FROM t"),
    ("postgresql", "SELECT data #>> '{a,b}', data -> 'x' FROM t WHERE a ~ '^\\d+$'"),
    ("postgresql", "SELECT a FROM t WHERE a LIKE '10\\%' ESCAPE '\\'"),
    ("postgresql", "SELECT E'una\\nlinea', $$texto; delete$$ FROM t"),
    ("postgresql", 'SELECT "update", "a;b" FROM t'),
    ("mysql", "SELECT `update`, 'it\\'s; ok', \"texto; delete\" FROM t # nota"),
    ("mysql", "SELECT /*+ NO_INDEX_MERGE(t) */ a FROM t"),
    ("sqlite", "SELECT [update], [a;b] FROM t"),
    ("mssql", "SELECT TOP 5 [Order; Details], [a]]b] FROM t"),
])
def test_accepts_the_syntax_of_each_engine(dialect, query):
    assert_read_only(query, dialect)


@pytest.mark.parametrize("dialect", ["postgresql", "mysql", "sqlite", "mssql", None])
@pytest.mark.parametrize("query,reason", [
    ("", "SQL query is required"),
    ("  -- nada", "SQL query is required"),
    (";", "SQL query is required"),
    ("SELECT 1; SELECT 2", "Only a single"),
    ("DELETE FROM t", "Blocked SQL keyword detected: DELETE"),
    ("SELECT * INTO copia FROM t", "Blocked SQL keyword detected: INTO"),
    ("WITH x AS (DELETE FROM t RETURNING id) SELECT * FROM x", "Blocked SQL keyword detected: DELETE"),
    ("EXPLAIN SELECT 1", "Only read-only SELECT"),
    ("WITH x AS (VALUES (1)) TABLE x", "WITH queries must resolve"),
    ("SELECT 'sin cerrar", "not closed"),
    ("SELECT 1 /* sin cerrar", "not closed"),
    ("SELECT pg_terminate_backend(1)", "Blocked SQL function"),
])
def test_rejects_what_is_not_a_single_read(query, reason, dialect):
    with pytest.raises(SqlNotReadOnly, match=reason):
        assert_read_only(query, dialect)


def test_parameters_are_values_of_the_query():
    assert_read_only("SELECT a::text FROM t WHERE id = :id AND hora = '12:30'", "postgresql", has_params=True)
    with pytest.raises(SqlNotReadOnly, match="parameters cannot be inside"):
        assert_read_only("SELECT a FROM t WHERE a = ':id'", "postgresql", has_params=True)
