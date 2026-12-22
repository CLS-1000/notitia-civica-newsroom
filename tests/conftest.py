"""Real PostgreSQL fixtures shared by every test suite.

Set NOTITIA_TEST_DSN to use an existing server; throwaway databases are created
there and dropped afterwards. Otherwise a private cluster is started for the run,
using a system pgvector or the copy from scripts/bootstrap_test_pgvector.sh.
"""

from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = sorted((REPO_ROOT / "migrations").glob("*.sql"))
LOCAL_PGVECTOR = REPO_ROOT / ".pgdev" / "pgvector"
# PostgreSQL 18 binaries; NOTITIA_PG_BIN overrides the Debian/Ubuntu default.
PG_BIN = Path(os.environ.get("NOTITIA_PG_BIN", "/usr/lib/postgresql/18/bin"))

Conn = psycopg.Connection[tuple[Any, ...]]


# Model settings a developer's checkout or shell may set (.env, ~/.bashrc).
# Tests must see the built-in defaults, not whatever model this machine runs.
MODEL_SETTING_KEYS = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "OLLAMA_CHAT_URL",
        "OLLAMA_HOST",
        "OLLAMA_MODEL",
        "SPEC1_LLM_CLAUDE_MODEL",
        "SPEC1_LLM_CLAUDE_WRITER_MODEL",
        "SPEC1_LLM_LOG_PATH",
        "SPEC1_LOCAL_CHAT_TIMEOUT",
        "SPEC1_LOCAL_TIMEOUT",
        "SPEC1_OLLAMA_CHAT_MODEL",
        "SPEC1_OLLAMA_MAX_CTX",
        "SPEC1_OLLAMA_TIMEOUT",
        "SPEC1_OLLAMA_URL",
    }
)


@pytest.fixture(autouse=True)
def _ignore_local_model_settings(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the checkout's .env and the shell's model settings out of tests.

    model_config.load(REPO_ROOT) reads <repo>/.env first, so a developer whose
    .env sets OLLAMA_MODEL saw tests fail that pass in CI. Calls anchored to the
    repo root now load from an empty home with model keys removed; tests that
    pass their own home or environ are unchanged.
    """
    from spec1_bridge import model_config

    for key in MODEL_SETTING_KEYS:
        monkeypatch.delenv(key, raising=False)
    real_load = model_config.load
    empty_home = tmp_path_factory.mktemp("no-dotenv")

    def load(
        home: Path | str, environ: dict[str, str] | None = None
    ) -> model_config.ModelSettings:
        if Path(home).expanduser().resolve() == REPO_ROOT:
            return real_load(empty_home, environ)
        return real_load(home, environ)

    monkeypatch.setattr(model_config, "load", load)


@pytest.fixture(autouse=True)
def _no_claude_on_this_computer(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's signed-in Claude Code is never called by a test."""
    from newsroom.penfield_desk import claude_plan

    monkeypatch.setattr(claude_plan, "claude_command", lambda: None)


#: The editor the test suite signs as; production lists its own in PENFIELD_EDITORS.
TEST_EDITOR = "Desk Editor"


@pytest.fixture(autouse=True)
def _test_desk_editor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sign as TEST_EDITOR, whatever PENFIELD_EDITORS the shell has."""
    monkeypatch.setenv("PENFIELD_EDITORS", TEST_EDITOR)


@pytest.fixture(autouse=True)
def _keep_local_sqlite_out_of_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point the spool and ClaimReview cache defaults at tmp_path.

    Both defaults are relative (``data/spool_fallback.db``,
    ``data/claimreview_cache.db``) and are bound into the ``__init__`` signatures,
    so an adapter built without an explicit path in a test run from the repo root
    opened the checkout's own files. Tests that pass a path still win.
    """
    from spec1_bridge.adapters import base_adapter, claim_matcher

    spool = tmp_path / "data" / "spool_fallback.db"
    cache = tmp_path / "data" / "claimreview_cache.db"
    monkeypatch.setattr(base_adapter, "DEFAULT_SPOOL_PATH", spool)
    base_defaults = base_adapter.BaseAdapter.__init__.__kwdefaults__
    matcher_defaults = claim_matcher.ClaimMatcherAdapter.__init__.__kwdefaults__
    assert base_defaults is not None and matcher_defaults is not None
    monkeypatch.setitem(base_defaults, "spool_path", spool)
    monkeypatch.setitem(matcher_defaults, "cache_path", cache)


def _pg_tool(name: str) -> str:
    return shutil.which(name) or str(PG_BIN / name)


def _pgvector_settings() -> list[str]:
    """Return server settings that make pgvector loadable, or fail with the fix."""
    sharedir = subprocess.run(
        [_pg_tool("pg_config"), "--sharedir"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if (Path(sharedir) / "extension" / "vector.control").exists():
        return []
    if (LOCAL_PGVECTOR / "share" / "extension" / "vector.control").exists():
        return [
            f"extension_control_path={LOCAL_PGVECTOR / 'share'}:$system",
            f"dynamic_library_path={LOCAL_PGVECTOR / 'lib'}:$libdir",
        ]
    pytest.fail(
        "pgvector is required: run scripts/bootstrap_test_pgvector.sh, "
        "install postgresql-18-pgvector, or set NOTITIA_TEST_DSN"
    )


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(scope="session")
def server_dsn() -> Iterator[str]:
    """Yield a superuser DSN: the configured server, or a private cluster."""
    configured = os.environ.get("NOTITIA_TEST_DSN")
    if configured:
        with psycopg.connect(configured, autocommit=True) as probe:
            row = probe.execute("SHOW server_encoding").fetchone()
        if row is None or row[0] != "UTF8":
            pytest.fail(
                f"NOTITIA_TEST_DSN server encoding is {row[0] if row else '?'}; "
                "the suite needs UTF8 (text comes back as bytes otherwise). "
                "Create the cluster with --encoding UTF8."
            )
        yield configured
        return

    settings = _pgvector_settings()
    password = secrets.token_hex(16)
    port = _free_port()
    with tempfile.TemporaryDirectory(prefix="notitia-pg-") as workdir:
        data_dir = Path(workdir) / "data"
        password_file = Path(workdir) / "password"
        password_file.write_text(password)
        initdb = subprocess.run(
            [
                _pg_tool("initdb"),
                "--pgdata",
                str(data_dir),
                "--username",
                "postgres",
                "--auth",
                "scram-sha-256",
                "--pwfile",
                str(password_file),
                "--encoding",
                "UTF8",
                "--no-sync",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if initdb.returncode != 0:
            pytest.fail(
                "initdb failed (it refuses to run as root; use a normal user or "
                f"set NOTITIA_TEST_DSN):\n{initdb.stderr}"
            )
        options = [
            "-c listen_addresses=127.0.0.1",
            f"-c port={port}",
            "-c unix_socket_directories=''",
            "-c fsync=off",
            *(f"-c '{setting}'" for setting in settings),
        ]
        log_file = Path(workdir) / "server.log"
        pg_ctl = _pg_tool("pg_ctl")
        started = subprocess.run(
            [
                pg_ctl,
                "start",
                "--wait",
                "--pgdata",
                str(data_dir),
                "--log",
                str(log_file),
                "--options",
                " ".join(options),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if started.returncode != 0:
            pytest.fail(f"test cluster failed to start:\n{log_file.read_text()}")
        try:
            yield make_conninfo(
                host="127.0.0.1",
                port=port,
                user="postgres",
                password=password,
                dbname="postgres",
            )
        finally:
            subprocess.run(
                [pg_ctl, "stop", "--pgdata", str(data_dir), "--mode", "immediate"],
                check=True,
                capture_output=True,
            )


@pytest.fixture(scope="session")
def template_database(server_dsn: str) -> Iterator[str]:
    """Yield the name of a throwaway database with the migration applied."""
    name = f"notitia_template_{secrets.token_hex(6)}"
    with psycopg.connect(server_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        dsn = make_conninfo(server_dsn, dbname=name)
        with psycopg.connect(dsn, autocommit=True) as conn:
            for migration in MIGRATIONS:
                conn.execute(migration.read_text(encoding="utf-8").encode())
        yield name
    finally:
        with psycopg.connect(server_dsn, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.fixture
def ledger_dsn(server_dsn: str, template_database: str) -> Iterator[str]:
    """Yield a DSN for a fresh clone of the migrated database.

    Each test gets its own clone because the ledger is append-only by design and
    cannot be emptied in place, and because the CLI commits on its own connection,
    which rules out rolling back a shared transaction.
    """
    name = f"notitia_test_{secrets.token_hex(6)}"
    with psycopg.connect(server_dsn, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(template_database)
            )
        )
    try:
        yield make_conninfo(server_dsn, dbname=name)
    finally:
        with psycopg.connect(server_dsn, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.fixture
def db(ledger_dsn: str) -> Iterator[Conn]:
    with psycopg.connect(ledger_dsn, autocommit=True) as conn:
        yield conn
