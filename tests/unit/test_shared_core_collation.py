"""Shared-core Postgres provisioning renders (defect nine, roster-9 receipts).

Synapse v1.167.0 hard-refuses a database whose datcollate is not 'C'
(check_database raises IncorrectDatabaseSetup before schema prep), and
locale is only choosable at CREATE DATABASE time — so both of the
wizard's database-creation sites must carry the clause. Deterministic
byte-order collation is safe for every consumer (Moodle's requirement is
the UTF8 ENCODING, which the clause preserves).
"""

from __future__ import annotations

import subprocess

import pytest

from dokploy_wizard.core.models import SharedPostgresAllocation
from dokploy_wizard.dokploy import shared_core

_LOCALE_CLAUSE = "TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C'"


def _allocation() -> SharedPostgresAllocation:
    return SharedPostgresAllocation(
        database_name="stack-matrix",
        user_name="stack_matrix",
        password_secret_ref="stack-matrix-postgres-password",
    )


def test_init_script_creates_databases_with_c_collation() -> None:
    script = shared_core._render_postgres_init_script((_allocation(),))
    # The run_sql shell wrapper double-quotes the SQL; single quotes land
    # verbatim in the rendered script.
    assert _LOCALE_CLAUSE in script
    assert "LC_COLLATE 'C' LC_CTYPE 'C'" in script
    # The NOT EXISTS guard still echoes the marker the grep consumes.
    assert "WHERE NOT EXISTS" in script


def test_ensure_postgres_database_carries_the_clause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statements: list[str] = []

    def fake_run_psql(
        container_name: str, sql: str, *, database_name: str = "postgres"
    ) -> subprocess.CompletedProcess[str]:
        statements.append(sql)
        return subprocess.CompletedProcess(args=[sql], returncode=0, stdout="")

    def fake_scalar(container_name: str, sql: str) -> str:
        statements.append(sql)
        return ""  # database absent -> CREATE branch

    monkeypatch.setattr(shared_core, "_run_psql", fake_run_psql)
    monkeypatch.setattr(shared_core, "_run_psql_scalar", fake_scalar)

    shared_core._ensure_postgres_database("postgres-container", "stack-matrix", "stack_matrix")

    create = [statement for statement in statements if statement.startswith("CREATE DATABASE")]
    assert len(create) == 1
    assert _LOCALE_CLAUSE in create[0]


def test_ensure_postgres_database_existing_db_is_not_touched_by_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Collation cannot be ALTERed; the lane must stay non-destructive on a
    # database that already exists (the box repair of a wrong-collation
    # database is an operator action, per the ADR).
    statements: list[str] = []

    def fake_run_psql(
        container_name: str, sql: str, *, database_name: str = "postgres"
    ) -> subprocess.CompletedProcess[str]:
        statements.append(sql)
        return subprocess.CompletedProcess(args=[sql], returncode=0, stdout="")

    def fake_scalar(container_name: str, sql: str) -> str:
        return "1"  # database exists

    monkeypatch.setattr(shared_core, "_run_psql", fake_run_psql)
    monkeypatch.setattr(shared_core, "_run_psql_scalar", fake_scalar)

    shared_core._ensure_postgres_database("postgres-container", "stack-matrix", "stack_matrix")

    assert not any(statement.startswith("CREATE DATABASE") for statement in statements)
