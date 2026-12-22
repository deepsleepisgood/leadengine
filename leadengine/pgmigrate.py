"""Copy the real SQLite dataset (data/leads.db) into Postgres (Neon).

    python -m leadengine pg-migrate [--source data/leads.db] [--replace]

* The source file is opened read-only and never modified.
* Ids are preserved (every foreign reference in the data is by id), and the id sequences are moved past the
  largest copied id so new rows continue from there.
* The target must be empty unless --replace is given, which clears the copied tables first. The dummy dataset
  is refused: it must never be mixed into the real database.
* Row counts are compared per table afterwards; any difference is an error.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from . import config, dataset, db

BATCH = 400


def _source_tables(src: sqlite3.Connection) -> list[str]:
    return [r[0] for r in src.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def migrate(source: Path | None = None, replace: bool = False, log=print) -> dict[str, int]:
    source = Path(source or config.DEFAULT_DB_PATH)
    if not db.using_postgres():
        raise RuntimeError("Postgres is not configured: set LEADENGINE_DATABASE_URL (and leave LEADENGINE_DB unset)")
    if not source.exists():
        raise FileNotFoundError(source)
    src = sqlite3.connect(f"file:{source.resolve().as_posix()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    try:
        row = None
        if "settings" in _source_tables(src):
            row = src.execute("SELECT value FROM settings WHERE key='dataset'").fetchone()
        if row and "dummy" in str(row[0]):
            raise dataset.DummyDataError(f"{source} is the dummy dataset: it is never copied into the real database")

        db.init()
        from .flow import engine
        engine.init()                       # the engine's own table (flow_pending)
        from . import costs
        costs.ensure()                      # api_usage (Costs tab) is otherwise made on the first metered call

        with db.connect() as c:
            targets = {r[0] for r in c.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema()")}
        tables = [t for t in _source_tables(src) if t in targets]
        skipped = [t for t in _source_tables(src) if t not in targets]
        if skipped:
            log(f"not in the Postgres schema, skipped: {', '.join(skipped)}")

        with db.connect() as c:
            have = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
        if any(have.values()) and not replace:
            filled = ", ".join(f"{t}={n}" for t, n in have.items() if n)
            raise RuntimeError(f"the Postgres database already has data ({filled}); use --replace to overwrite it")

        # Read the Postgres columns BEFORE the truncate: TRUNCATE holds an exclusive lock until commit, and a
        # column lookup on a second connection would wait on it forever (D114: --replace hung).
        with db.connect() as tc:
            pgcols = {t: {r[1] for r in tc.execute(f"PRAGMA table_info({t})")} for t in tables}
        with db.connect() as c:
            if replace:
                c.execute("TRUNCATE " + ", ".join(tables) + " RESTART IDENTITY CASCADE")
            for t in tables:
                cols = [r[1] for r in src.execute(f"PRAGMA table_info({t})")]
                cols = [x for x in cols if x in pgcols[t]]
                rows = src.execute(f"SELECT {', '.join(cols)} FROM {t}").fetchall()
                sql = f"INSERT INTO {t}({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
                for i in range(0, len(rows), BATCH):
                    c.executemany(sql, [tuple(r) for r in rows[i:i + BATCH]])
                if "id" in cols and rows:
                    c.execute(f"SELECT setval(pg_get_serial_sequence('{t}', 'id'), (SELECT MAX(id) FROM {t}))")
                log(f"  {t}: {len(rows)} rows")

        counts = {}
        with db.connect() as c:
            for t in tables:
                n_src = src.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                n_pg = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                counts[t] = n_pg
                if n_src != n_pg:
                    raise RuntimeError(f"row count mismatch in {t}: source {n_src}, postgres {n_pg}")
        log(f"copied {sum(counts.values())} rows in {len(counts)} tables; counts match the source")
        return counts
    finally:
        src.close()
