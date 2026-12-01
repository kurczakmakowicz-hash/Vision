"""SQLite schema and connection helpers.

The `ledger` table is the single source of truth for money. A balance is
always SUM(amount) over a user's ledger rows; it is never stored separately,
so it cannot drift. Triggers make the ledger append-only.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY,
    username    TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash     TEXT NOT NULL,
    is_admin    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash  TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    csrf        TEXT NOT NULL,
    flash       TEXT,
    expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS games (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    host_id     INTEGER NOT NULL REFERENCES users(id),
    min_buy_in  INTEGER NOT NULL CHECK (min_buy_in > 0),
    status      TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'settled', 'cancelled')),
    created_at  TEXT NOT NULL,
    ended_at    TEXT
);

CREATE TABLE IF NOT EXISTS game_players (
    game_id       INTEGER NOT NULL REFERENCES games(id),
    user_id       INTEGER NOT NULL REFERENCES users(id),
    joined_at     TEXT NOT NULL,
    final_amount  INTEGER CHECK (final_amount IS NULL OR final_amount >= 0),
    PRIMARY KEY (game_id, user_id)
);

CREATE TABLE IF NOT EXISTS deposits (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    amount      INTEGER NOT NULL CHECK (amount > 0),
    note        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'confirmed', 'rejected')),
    created_at  TEXT NOT NULL,
    decided_at  TEXT,
    decided_by  INTEGER REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS cashouts (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    amount      INTEGER NOT NULL CHECK (amount > 0),
    details     TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'paid', 'rejected', 'cancelled')),
    created_at  TEXT NOT NULL,
    decided_at  TEXT,
    decided_by  INTEGER REFERENCES users(id)
);

-- Positive amount = money added to the user's balance, negative = taken out.
CREATE TABLE IF NOT EXISTS ledger (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    amount      INTEGER NOT NULL CHECK (amount != 0),
    kind        TEXT NOT NULL CHECK (kind IN (
                    'deposit', 'cashout', 'cashout_refund',
                    'buy_in', 'payout', 'buy_in_refund')),
    game_id     INTEGER REFERENCES games(id),
    deposit_id  INTEGER REFERENCES deposits(id),
    cashout_id  INTEGER REFERENCES cashouts(id),
    actor_id    INTEGER NOT NULL REFERENCES users(id),
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ledger_user ON ledger(user_id, id);
CREATE INDEX IF NOT EXISTS ledger_game ON ledger(game_id);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);

CREATE TRIGGER IF NOT EXISTS ledger_no_update BEFORE UPDATE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;

CREATE TRIGGER IF NOT EXISTS ledger_no_delete BEFORE DELETE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def connect(path: str) -> sqlite3.Connection:
    # isolation_level=None: we manage transactions ourselves (see `tx`).
    conn = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def init(path: str) -> None:
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """A write transaction.

    BEGIN IMMEDIATE takes the write lock up front, so "check the balance, then
    spend it" cannot interleave with another request doing the same thing.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
