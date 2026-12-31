"""Warehouse tables, connections and the one function that writes a snapshot. Grain is written above each table."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from .formats import Parsed

log = logging.getLogger(__name__)
SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_schema (version INTEGER PRIMARY KEY);
-- one isolate (its highest accession version). isolate_id is the accession without the version.
CREATE TABLE IF NOT EXISTS dim_isolate (
    isolate_id VARCHAR PRIMARY KEY, isolate_version INTEGER, biosample VARCHAR, organism_group VARCHAR,
    scientific_name VARCHAR, country VARCHAR, location VARCHAR, collection_year INTEGER, isolation_source VARCHAR,
    host VARCHAR, isolation_type VARCHAR, has_genotype BOOLEAN, has_ast BOOLEAN, record_hash VARCHAR NOT NULL,
    snapshot_sha VARCHAR NOT NULL
);
-- one isolate, one gene or point mutation
CREATE TABLE IF NOT EXISTS fact_gene (
    isolate_id VARCHAR, gene VARCHAR, call VARCHAR, gene_class VARCHAR, PRIMARY KEY (isolate_id, gene)
);
-- one isolate, one drug lab result
CREATE TABLE IF NOT EXISTS fact_ast (
    isolate_id VARCHAR, drug VARCHAR, result VARCHAR, raw VARCHAR, PRIMARY KEY (isolate_id, drug)
);
-- one accepted file (snapshot). rows_in = isolates + rows_without_id + older_versions
CREATE TABLE IF NOT EXISTS ops_snapshot (
    sha256 VARCHAR PRIMARY KEY, loaded_at TIMESTAMP, exported_at TIMESTAMP, rows_in INTEGER, isolates INTEGER,
    new_isolates INTEGER, changed_isolates INTEGER, rows_without_id INTEGER, older_versions INTEGER,
    unreadable_dates INTEGER, unknown_ast_codes INTEGER, ast_conflicts INTEGER, missing_year INTEGER,
    missing_country INTEGER
);
-- one received file, latest decision
CREATE TABLE IF NOT EXISTS ops_file_ledger (
    sha256 VARCHAR PRIMARY KEY, file_name VARCHAR, size_bytes BIGINT, received_at TIMESTAMP, status VARCHAR,
    kind VARCHAR, rows_loaded BIGINT, reason VARCHAR
);
-- one approved reload: who overrode the checks, when and why
CREATE TABLE IF NOT EXISTS ops_reload (sha256 VARCHAR, reloaded_at TIMESTAMP, approved_by VARCHAR, reason VARCHAR);
"""


class SchemaError(RuntimeError):
    """The warehouse file was built by a different version of this code."""


def utcnow() -> datetime:
    """Every timestamp in the warehouse is UTC, stored without a zone."""
    return datetime.now(UTC).replace(tzinfo=None)


def one(con: duckdb.DuckDBPyConnection, sql: str, params: list | None = None) -> tuple | None:
    """First row, or None. Reads the whole result, because DuckDB 2 refuses new work while one is half read."""
    rows = con.execute(sql, params or []).fetchall()
    return rows[0] if rows else None


def _is_lock_error(e: duckdb.IOException) -> bool:
    text = str(e).lower()
    return "lock" in text or "being used by another process" in text


def _open(path: Path, read_only: bool, wait_s: float) -> duckdb.DuckDBPyConnection:
    """DuckDB allows one writer or many readers. Wait briefly for the other side, then fail with its error."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            return duckdb.connect(str(path), read_only=read_only)
        except duckdb.IOException as e:
            if not _is_lock_error(e) or time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


def _check_version(con: duckdb.DuckDBPyConnection, path: Path) -> None:
    tables = {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    if not tables:
        return
    found = one(con, "SELECT max(version) FROM ops_schema")[0] if "ops_schema" in tables else 1
    if found != SCHEMA_VERSION:
        raise SchemaError(
            f"{path} uses table layout {found}; this code needs {SCHEMA_VERSION}. "
            "See README 'Upgrading an old warehouse'."
        )


def connect(path: Path | str, read_only: bool = False, wait_s: float = 30.0) -> duckdb.DuckDBPyConnection:
    path = Path(path)
    if not read_only:
        path.parent.mkdir(parents=True, exist_ok=True)
    con = _open(path, read_only, wait_s)
    try:
        _check_version(con, path)
        if not read_only:
            con.execute("BEGIN TRANSACTION")
            con.execute(SCHEMA)
            con.execute("INSERT OR IGNORE INTO ops_schema VALUES (?)", [SCHEMA_VERSION])
            con.execute("COMMIT")
    except Exception:
        con.close()
        raise
    return con


def newest_export_overlapping(con: duckdb.DuckDBPyConnection, parsed: Parsed) -> datetime | None:
    """Export time of the newest snapshot that already supplied any isolate in this file."""
    con.register("incoming", parsed.isolates[["isolate_id"]])
    try:
        return one(
            con,
            """SELECT max(s.exported_at) FROM incoming n JOIN dim_isolate d USING (isolate_id)
               JOIN ops_snapshot s ON s.sha256 = d.snapshot_sha""",
        )[0]
    finally:
        con.unregister("incoming")


def last_accepted_rows(con: duckdb.DuckDBPyConnection) -> int | None:
    row = one(con, "SELECT rows_in FROM ops_snapshot ORDER BY loaded_at DESC LIMIT 1")
    return row[0] if row else None


def known_share(con: duckdb.DuckDBPyConnection, parsed: Parsed) -> float:
    """Share of the file's isolates that the warehouse already holds."""
    con.register("incoming", parsed.isolates[["isolate_id"]])
    try:
        known = one(con, "SELECT count(*) FROM incoming SEMI JOIN dim_isolate USING (isolate_id)")[0]
    finally:
        con.unregister("incoming")
    return known / len(parsed.isolates)


def columns_that_empty(con: duckdb.DuckDBPyConnection, parsed: Parsed, max_drop: float) -> list[str]:
    """Columns where the isolates we already hold would lose more than max_drop of their filled-in values.

    A column can be present in the file and still be blank. Loading it would erase what we have.
    """
    checks = {
        "organism group": "organism_group IS NOT NULL",
        "location": "country IS NOT NULL",
        "collection date": "collection_year IS NOT NULL",
        "AMR genotypes": "has_genotype",
        "AST phenotypes": "has_ast",
    }
    counts = ", ".join(f"count(*) FILTER (WHERE {test})" for test in checks.values())
    con.register("incoming", parsed.isolates)
    try:
        now = one(con, f"SELECT {counts} FROM dim_isolate SEMI JOIN incoming USING (isolate_id)")  # noqa: S608  # nosec B608
        after = one(con, f"SELECT {counts} FROM incoming SEMI JOIN dim_isolate USING (isolate_id)")  # noqa: S608  # nosec B608
    finally:
        con.unregister("incoming")
    return [
        f"{name} (from {a} to {b} isolates)"
        for name, a, b in zip(checks, now, after, strict=True)
        if b < (1 - max_drop) * a
    ]


def write_snapshot(
    con: duckdb.DuckDBPyConnection, parsed: Parsed, sha: str, exported_at: datetime, overwrite_newer: bool = False
) -> int:
    """Replace each new or changed isolate completely. Runs inside the caller's transaction. Returns isolates written.

    An isolate whose record is unchanged only gets its snapshot updated: rewriting every gene row on each export made
    a repeat load far slower than the first one.
    """
    con.register("n_iso", parsed.isolates.assign(snapshot_sha=sha))
    con.register("n_gene", parsed.genes)
    con.register("n_ast", parsed.ast)
    con.execute(
        """CREATE OR REPLACE TEMP TABLE keep AS
           SELECT n.isolate_id, o.isolate_id IS NULL AS is_new,
                  o.isolate_id IS NOT NULL AND n.record_hash <> o.record_hash AS is_changed
           FROM n_iso n LEFT JOIN dim_isolate o USING (isolate_id)
           WHERE ? OR o.isolate_id IS NULL OR coalesce(n.isolate_version, 0) >= coalesce(o.isolate_version, 0)""",
        [overwrite_newer],
    )
    written, new, changed = one(
        con, "SELECT count(*), count(*) FILTER (WHERE is_new), count(*) FILTER (WHERE is_changed) FROM keep"
    )
    con.execute("CREATE OR REPLACE TEMP TABLE rewrite AS SELECT isolate_id FROM keep WHERE is_new OR is_changed")
    con.execute("DELETE FROM fact_gene WHERE isolate_id IN (SELECT isolate_id FROM rewrite)")
    con.execute("DELETE FROM fact_ast WHERE isolate_id IN (SELECT isolate_id FROM rewrite)")
    con.execute("DELETE FROM dim_isolate WHERE isolate_id IN (SELECT isolate_id FROM rewrite)")
    con.execute("UPDATE dim_isolate SET snapshot_sha = ? WHERE isolate_id IN (SELECT isolate_id FROM keep)", [sha])
    con.execute("INSERT INTO dim_isolate BY NAME SELECT n.* FROM n_iso n SEMI JOIN rewrite USING (isolate_id)")
    con.execute("INSERT INTO fact_gene BY NAME SELECT n.* FROM n_gene n SEMI JOIN rewrite USING (isolate_id)")
    con.execute("INSERT INTO fact_ast BY NAME SELECT n.* FROM n_ast n SEMI JOIN rewrite USING (isolate_id)")
    missing_year, missing_country = one(
        con,
        """SELECT count(*) FILTER (WHERE collection_year IS NULL), count(*) FILTER (WHERE country IS NULL)
           FROM n_iso SEMI JOIN keep USING (isolate_id)""",
    )
    older = parsed.older_versions + len(parsed.isolates) - written
    if parsed.rows_in != written + parsed.rows_without_id + older:
        raise RuntimeError(f"row count does not balance: {parsed.rows_in} in, {written} written")
    con.execute(
        """INSERT OR REPLACE INTO ops_snapshot (sha256, loaded_at, exported_at, rows_in, isolates, new_isolates,
               changed_isolates, rows_without_id, older_versions, unreadable_dates, unknown_ast_codes, ast_conflicts,
               missing_year, missing_country)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            sha, utcnow(), exported_at, parsed.rows_in, written, new, changed, parsed.rows_without_id, older,
            parsed.unreadable_dates, sum(parsed.unknown_ast_codes.values()), parsed.ast_conflicts,
            missing_year, missing_country,
        ],
    )  # fmt: skip
    con.execute("DROP TABLE keep")
    con.execute("DROP TABLE rewrite")
    for view in ("n_iso", "n_gene", "n_ast"):
        con.unregister(view)
    log.info(
        "snapshot_written sha=%s rows_in=%d isolates=%d new=%d changed=%d without_id=%d older_versions=%d "
        "genes=%d lab_results=%d null_year=%.3f null_country=%.3f",
        sha[:12], parsed.rows_in, written, new, changed, parsed.rows_without_id, older, len(parsed.genes),
        len(parsed.ast), missing_year / max(written, 1), missing_country / max(written, 1),
    )  # fmt: skip
    return written
