# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

"""Read-only check of the SQL that agents and users send to a tenant's database.

The query is read once, left to right, the way the engine's own lexer reads it:
string literals, quoted identifiers and comments are recognized together, and
only what the engine would execute is checked. Anything whose limits are not
certain is rejected.

This is the first barrier, not the only one: the provider also runs the query in
a read-only transaction where the engine has one, and the connection should use a
database user without write permissions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

ALLOWED_FIRST_WORDS = ("SELECT", "WITH")

# Keywords that can turn a single SELECT/WITH statement into a write. USE is not
# one: a bare `USE db` is already stopped by the first-word and single-statement
# checks, and inside a SELECT the word can only be a column or alias (or MySQL's
# `USE INDEX` hint), so blocking it only rejected valid reads.
BLOCKED_WORDS = frozenset({
    "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "TRUNCATE", "MERGE", "CALL", "COPY",
    "GRANT", "REVOKE", "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE", "VACUUM", "ANALYZE",
    "CLUSTER", "REFRESH", "EXEC", "EXECUTE", "DO", "SET", "RESET", "PRAGMA", "ATTACH", "DETACH",
    "REINDEX", "LOCK", "UNLOCK", "INTO",
})

# Functions a SELECT can call that act outside the transaction: they reach the
# server's files, other sessions, its settings, or run SQL given as text. A
# read-only transaction does not stop them. Best effort: the permissions of the
# database user are what really limits functions.
BLOCKED_FUNCTIONS = frozenset({
    "set_config", "pg_terminate_backend", "pg_cancel_backend", "pg_reload_conf", "pg_rotate_logfile",
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file", "lo_import", "lo_export",
    "query_to_xml", "query_to_xmlschema", "query_to_xml_and_xmlschema", "load_file", "load_extension",
})
BLOCKED_FUNCTION_PREFIXES = ("dblink",)


class SqlNotReadOnly(ValueError):
    """The query is not a single read-only statement; the message says why."""


@dataclass(frozen=True)
class _Lexer:
    """How an engine reads literals, quoted identifiers and comments."""
    backslash_strings: bool = False   # '\'' is one string
    double_quoted_strings: bool = False  # "..." follows the rules of '...'
    dollar_quotes: bool = False       # $$...$$, $tag$...$tag$ and E'...'
    backticks: bool = False           # `name`
    brackets: bool = False            # [name]
    bracket_doubling: bool = False    # ]] inside [name]
    hash_comments: bool = False       # comment from # to the end of the line
    dash_needs_space: bool = False    # -- opens a comment only before whitespace
    nested_comments: bool = False     # /* /* */ */
    executable_comments: bool = False  # /*! ... */ is code


_POSTGRES = _Lexer(dollar_quotes=True, nested_comments=True)
_MYSQL = _Lexer(backslash_strings=True, double_quoted_strings=True, backticks=True, hash_comments=True,
                dash_needs_space=True, executable_comments=True)
_SQLITE = _Lexer(backticks=True, brackets=True)
_TSQL = _Lexer(brackets=True, bracket_doubling=True, nested_comments=True)

# Redshift reads a backslash inside '...' as an escape or as text depending on
# its settings, so a query has to be safe both ways.
_REDSHIFT = (_POSTGRES, _Lexer(backslash_strings=True, dollar_quotes=True, nested_comments=True))

_LEXERS = {
    "postgresql": (_POSTGRES,),
    "postgres": (_POSTGRES,),
    "redshift": _REDSHIFT,
    "mysql": (_MYSQL,),
    "mariadb": (_MYSQL,),
    "sqlite": (_SQLITE,),
    "mssql": (_TSQL,),
    "sqlserver": (_TSQL,),
    "sql_server": (_TSQL,),
    "tsql": (_TSQL,),
}
# An engine we do not know: the query has to be safe under every reading.
_UNKNOWN = (*_REDSHIFT, _MYSQL, _SQLITE, _TSQL)

# Only ASCII spaces separate: a character above ASCII, even a Unicode space, is
# part of an identifier for the engines.
_SPACES = " \t\n\r\f\v"
_WORD_RE = re.compile(r"[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_$\u0080-\U0010ffff]*")
_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_\u0080-\U0010ffff]*)?\$")
# A named parameter, as SQLAlchemy's text() finds it (anywhere, quoted or not).
_PARAMETER_RE = re.compile(r"(?<![:\w\\]):\w")
PARAMETER_IN_TEXT = "Query parameters cannot be inside a quoted text, a quoted name or a comment."

_WORD, _QUOTED_NAME, _STRING, _ESCAPE_STRING, _SYMBOL = "word", "name", "string", "escape string", "symbol"


def _unclosed(what: str) -> SqlNotReadOnly:
    return SqlNotReadOnly(f"The query has {what} that is not closed.")


def _quoted_end(sql: str, start: int, closing: str, *, doubling: bool, backslash: bool) -> int:
    """Index right after the closing quote of what opens at `start`."""
    index = start + 1
    while index < len(sql):
        char = sql[index]
        if backslash and char == "\\":
            index += 2
        elif char == closing:
            if doubling and sql[index + 1:index + 2] == closing:
                index += 2
            else:
                return index + 1
        else:
            index += 1
    raise _unclosed("a quoted text or name")


def _block_comment_end(sql: str, start: int, *, nested: bool) -> int:
    depth, index = 1, start + 2
    while index < len(sql):
        pair = sql[index:index + 2]
        if pair == "*/":
            depth -= 1
            index += 2
            if depth == 0:
                return index
        elif nested and pair == "/*":
            depth += 1
            index += 2
        else:
            index += 1
    raise _unclosed("a comment")


def _line_comment_end(sql: str, start: int) -> int:
    index = start
    while index < len(sql) and sql[index] not in "\r\n":
        index += 1
    # Engines disagree on whether a carriage return alone ends the line.
    if sql[index:index + 1] == "\r" and sql[index + 1:index + 2] != "\n":
        raise SqlNotReadOnly("The query has a comment with an ambiguous end of line.")
    return index


def _opens_line_comment(sql: str, index: int, lexer: _Lexer) -> bool:
    if lexer.hash_comments and sql[index] == "#":
        return True
    if not sql.startswith("--", index):
        return False
    following = sql[index + 2:index + 3]
    return not lexer.dash_needs_space or not following or following <= " "


def _tokens(sql: str, lexer: _Lexer, *, has_params: bool) -> list[tuple[str, str]]:
    """What the engine executes: comments are left out, and strings carry no text."""
    tokens: list[tuple[str, str]] = []
    index = start = 0
    while index < len(sql):
        # What was just read as one piece (a text, a name, a comment) cannot hold a
        # parameter: its value is written into the query with quotes of its own.
        if has_params and index - start > 1 and _PARAMETER_RE.search(sql[start:index]):
            raise SqlNotReadOnly(PARAMETER_IN_TEXT)
        start = index
        char = sql[index]
        if char in _SPACES:
            index += 1
        elif _opens_line_comment(sql, index, lexer):
            index = _line_comment_end(sql, index)
        elif sql.startswith("/*", index):
            if lexer.executable_comments and re.match(r"/\*M?!", sql[index:index + 4], re.IGNORECASE):
                raise SqlNotReadOnly("Executable comments are not allowed.")
            index = _block_comment_end(sql, index, nested=lexer.nested_comments)
        elif char == "'":
            if tokens and tokens[-1][0] == _ESCAPE_STRING:
                raise SqlNotReadOnly("Consecutive text literals are not allowed; join them with ||.")
            index = _quoted_end(sql, index, "'", doubling=True, backslash=lexer.backslash_strings)
            tokens.append((_STRING, ""))
        elif char == '"' or (char == "`" and lexer.backticks):
            is_string = char == '"' and lexer.double_quoted_strings
            end = _quoted_end(sql, index, char, doubling=True, backslash=is_string and lexer.backslash_strings)
            tokens.append((_STRING, "") if is_string else (_QUOTED_NAME, sql[index + 1:end - 1]))
            index = end
        elif char == "[" and lexer.brackets:
            end = _quoted_end(sql, index, "]", doubling=lexer.bracket_doubling, backslash=False)
            tokens.append((_QUOTED_NAME, sql[index + 1:end - 1]))
            index = end
        elif lexer.dollar_quotes and (tag := _DOLLAR_TAG_RE.match(sql, index)):
            closing = sql.find(tag.group(0), tag.end())
            if closing < 0:
                raise _unclosed("a quoted text or name")
            index = closing + len(tag.group(0))
            tokens.append((_STRING, ""))
        elif word := _WORD_RE.match(sql, index):
            index = word.end()
            if lexer.dollar_quotes and word.group(0) in ("e", "E") and sql[index:index + 1] == "'":
                index = _quoted_end(sql, index, "'", doubling=True, backslash=True)
                tokens.append((_ESCAPE_STRING, ""))
            else:
                # Some engines take Unicode spaces as spaces, others as letters.
                tokens.extend((_WORD, part) for part in word.group(0).split())
        else:
            tokens.append((_SYMBOL, char))
            index += 1
    if has_params and index - start > 1 and _PARAMETER_RE.search(sql[start:index]):
        raise SqlNotReadOnly(PARAMETER_IN_TEXT)
    return tokens


def _check(tokens: list[tuple[str, str]]) -> None:
    while tokens and tokens[-1] == (_SYMBOL, ";"):
        tokens.pop()
    if not tokens:
        raise SqlNotReadOnly("SQL query is required.")
    if (_SYMBOL, ";") in tokens:
        raise SqlNotReadOnly("Only a single read-only SQL statement is allowed.")

    words = [text.upper() for kind, text in tokens if kind == _WORD]
    for word in words:
        if word in BLOCKED_WORDS:
            raise SqlNotReadOnly(f"Blocked SQL keyword detected: {word}.")

    if tokens[0][0] != _WORD or words[0] not in ALLOWED_FIRST_WORDS:
        raise SqlNotReadOnly("Only read-only SELECT statements are allowed.")
    if words[0] == "WITH" and "SELECT" not in words:
        raise SqlNotReadOnly("WITH queries must resolve to a read-only SELECT statement.")

    for (kind, text), following in zip(tokens, tokens[1:]):
        if kind not in (_WORD, _QUOTED_NAME) or following != (_SYMBOL, "("):
            continue
        name = text.lower()
        if name in BLOCKED_FUNCTIONS or name.startswith(BLOCKED_FUNCTION_PREFIXES):
            raise SqlNotReadOnly(f"Blocked SQL function detected: {name}.")


def assert_read_only(query: str, dialect: str | None = None, *, has_params: bool = False) -> None:
    """Raise SqlNotReadOnly unless `query` is a single SELECT/WITH that only reads.

    `dialect` is the engine's name as the provider reports it. Without it, or with
    an engine not listed here, the query must be safe for all of them.
    `has_params` says that values will be bound to its named parameters.
    """
    sql = str(query or "")
    if "\x00" in sql:
        raise SqlNotReadOnly("The query has characters that are not allowed.")
    for lexer in _LEXERS.get(str(dialect or "").strip().lower(), _UNKNOWN):
        _check(_tokens(sql, lexer, has_params=has_params))
