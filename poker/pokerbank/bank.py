"""The money rules. Everything that moves a balance lives here.

Rules that hold at all times:

* A balance is SUM(ledger.amount) for that user, and can never go below zero.
* A game is zero-sum: what is paid out at the end equals what was bought in.
* A cash-out request takes the money out of the balance immediately (a hold),
  so the same money cannot be requested twice or gambled while it is pending.

Every function that writes runs in a single BEGIN IMMEDIATE transaction, so
the checks and the writes cannot be split by another request.
"""

from __future__ import annotations

import re
import secrets
import sqlite3

from . import security
from .db import now, tx
from .money import MAX_AMOUNT, format_amount

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,20}$")
MIN_PASSWORD = 8
# No 0/O or 1/I/L: these get read out loud across a poker table.
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 6


class BankError(Exception):
    """A rule was broken. The message is safe to show to the user."""


# --- users -----------------------------------------------------------------


def create_user(conn: sqlite3.Connection, username: str, password: str) -> int:
    username = (username or "").strip()
    if not USERNAME_RE.match(username):
        raise BankError("Username must be 3-20 characters: letters, numbers, dot, dash or underscore.")
    if len(password or "") < MIN_PASSWORD:
        raise BankError(f"Password must be at least {MIN_PASSWORD} characters.")
    pw_hash = security.hash_password(password)
    with tx(conn):
        if conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
            raise BankError("That username is taken.")
        # The first account is the banker (admin): somebody has to hold the money.
        first = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        cur = conn.execute(
            "INSERT INTO users (username, pw_hash, is_admin, created_at) VALUES (?, ?, ?, ?)",
            (username, pw_hash, 1 if first else 0, now()),
        )
        return cur.lastrowid


def authenticate(conn: sqlite3.Connection, username: str, password: str) -> sqlite3.Row | None:
    row = conn.execute("SELECT * FROM users WHERE username = ?", ((username or "").strip(),)).fetchone()
    if row is None:
        # Burn the same CPU either way so timing does not reveal who has an account.
        security.hash_password(password or "")
        return None
    return row if security.verify_password(password or "", row["pw_hash"]) else None


def set_password(conn: sqlite3.Connection, username: str, password: str) -> None:
    if len(password or "") < MIN_PASSWORD:
        raise BankError(f"Password must be at least {MIN_PASSWORD} characters.")
    with tx(conn):
        row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if row is None:
            raise BankError("No such user.")
        conn.execute("UPDATE users SET pw_hash = ? WHERE id = ?", (security.hash_password(password), row["id"]))
        security.destroy_user_sessions(conn, row["id"])


def set_admin(conn: sqlite3.Connection, username: str, is_admin: bool) -> None:
    with tx(conn):
        cur = conn.execute("UPDATE users SET is_admin = ? WHERE username = ?", (1 if is_admin else 0, username))
        if cur.rowcount == 0:
            raise BankError("No such user.")


def _require_admin(conn: sqlite3.Connection, user_id: int) -> None:
    row = conn.execute("SELECT is_admin FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None or not row["is_admin"]:
        raise BankError("Only the banker can do that.")


# --- balances --------------------------------------------------------------


def balance(conn: sqlite3.Connection, user_id: int) -> int:
    return conn.execute("SELECT COALESCE(SUM(amount), 0) FROM ledger WHERE user_id = ?", (user_id,)).fetchone()[0]


def _post(
    conn: sqlite3.Connection,
    *,
    user_id: int,
    amount: int,
    kind: str,
    actor_id: int,
    game_id: int | None = None,
    deposit_id: int | None = None,
    cashout_id: int | None = None,
) -> None:
    """Append one ledger row. Must be called inside a transaction."""
    if amount < 0 and balance(conn, user_id) + amount < 0:
        raise BankError("Not enough money in the balance.")
    conn.execute(
        """INSERT INTO ledger (user_id, amount, kind, game_id, deposit_id, cashout_id, actor_id, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (user_id, amount, kind, game_id, deposit_id, cashout_id, actor_id, now()),
    )


def _check_amount(amount: int) -> None:
    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        raise BankError("The amount must be more than zero.")
    if amount > MAX_AMOUNT:
        raise BankError("That amount is too large.")


def history(conn: sqlite3.Connection, user_id: int, limit: int = 100) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT l.id, l.amount, l.kind, l.created_at, g.name AS game_name, g.code AS game_code
           FROM ledger l LEFT JOIN games g ON g.id = l.game_id
           WHERE l.user_id = ? ORDER BY l.id DESC LIMIT ?""",
        (user_id, limit),
    ).fetchall()


# --- deposits --------------------------------------------------------------
# Real money moves outside the app (cash, bank transfer, BLIK...). The app only
# records it once the banker confirms they actually received it.


def request_deposit(conn: sqlite3.Connection, user_id: int, amount: int, note: str = "") -> int:
    _check_amount(amount)
    with tx(conn):
        pending = conn.execute(
            "SELECT COUNT(*) FROM deposits WHERE user_id = ? AND status = 'pending'", (user_id,)
        ).fetchone()[0]
        if pending >= 5:
            raise BankError("You already have several deposits waiting. Ask the banker to confirm them first.")
        cur = conn.execute(
            "INSERT INTO deposits (user_id, amount, note, created_at) VALUES (?, ?, ?, ?)",
            (user_id, amount, (note or "").strip()[:200], now()),
        )
        return cur.lastrowid


def decide_deposit(conn: sqlite3.Connection, admin_id: int, deposit_id: int, confirm: bool) -> None:
    with tx(conn):
        _require_admin(conn, admin_id)
        dep = conn.execute("SELECT * FROM deposits WHERE id = ?", (deposit_id,)).fetchone()
        if dep is None or dep["status"] != "pending":
            raise BankError("That deposit was already handled.")
        conn.execute(
            "UPDATE deposits SET status = ?, decided_at = ?, decided_by = ? WHERE id = ?",
            ("confirmed" if confirm else "rejected", now(), admin_id, deposit_id),
        )
        if confirm:
            _post(conn, user_id=dep["user_id"], amount=dep["amount"], kind="deposit",
                  actor_id=admin_id, deposit_id=deposit_id)


def record_deposit(conn: sqlite3.Connection, admin_id: int, user_id: int, amount: int, note: str = "") -> int:
    """The banker got money in hand and credits the player directly."""
    _check_amount(amount)
    with tx(conn):
        _require_admin(conn, admin_id)
        if conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
            raise BankError("No such player.")
        ts = now()
        cur = conn.execute(
            """INSERT INTO deposits (user_id, amount, note, status, created_at, decided_at, decided_by)
               VALUES (?, ?, ?, 'confirmed', ?, ?, ?)""",
            (user_id, amount, (note or "").strip()[:200], ts, ts, admin_id),
        )
        _post(conn, user_id=user_id, amount=amount, kind="deposit", actor_id=admin_id, deposit_id=cur.lastrowid)
        return cur.lastrowid


# --- cash-outs -------------------------------------------------------------


def request_cashout(conn: sqlite3.Connection, user_id: int, amount: int, details: str = "") -> int:
    _check_amount(amount)
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO cashouts (user_id, amount, details, created_at) VALUES (?, ?, ?, ?)",
            (user_id, amount, (details or "").strip()[:200], now()),
        )
        # The hold: the money leaves the balance now, not when the banker pays.
        _post(conn, user_id=user_id, amount=-amount, kind="cashout", actor_id=user_id, cashout_id=cur.lastrowid)
        return cur.lastrowid


def _close_cashout(conn: sqlite3.Connection, cashout_id: int, status: str, actor_id: int) -> sqlite3.Row:
    co = conn.execute("SELECT * FROM cashouts WHERE id = ?", (cashout_id,)).fetchone()
    if co is None or co["status"] != "pending":
        raise BankError("That cash-out was already handled.")
    conn.execute(
        "UPDATE cashouts SET status = ?, decided_at = ?, decided_by = ? WHERE id = ?",
        (status, now(), actor_id, cashout_id),
    )
    if status != "paid":
        _post(conn, user_id=co["user_id"], amount=co["amount"], kind="cashout_refund",
              actor_id=actor_id, cashout_id=cashout_id)
    return co


def cancel_cashout(conn: sqlite3.Connection, user_id: int, cashout_id: int) -> None:
    with tx(conn):
        co = conn.execute("SELECT user_id FROM cashouts WHERE id = ?", (cashout_id,)).fetchone()
        if co is None or co["user_id"] != user_id:
            raise BankError("That is not your cash-out.")
        _close_cashout(conn, cashout_id, "cancelled", user_id)


def decide_cashout(conn: sqlite3.Connection, admin_id: int, cashout_id: int, paid: bool) -> None:
    with tx(conn):
        _require_admin(conn, admin_id)
        _close_cashout(conn, cashout_id, "paid" if paid else "rejected", admin_id)


# --- games -----------------------------------------------------------------


def _new_code(conn: sqlite3.Connection) -> str:
    for _ in range(50):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        if conn.execute("SELECT 1 FROM games WHERE code = ?", (code,)).fetchone() is None:
            return code
    raise BankError("Could not create a game code. Try again.")  # pragma: no cover


def create_game(conn: sqlite3.Connection, host_id: int, name: str, min_buy_in: int) -> str:
    name = (name or "").strip()[:60]
    if not name:
        raise BankError("Give the game a name.")
    _check_amount(min_buy_in)
    with tx(conn):
        code = _new_code(conn)
        conn.execute(
            "INSERT INTO games (code, name, host_id, min_buy_in, created_at) VALUES (?, ?, ?, ?, ?)",
            (code, name, host_id, min_buy_in, now()),
        )
        return code


def normalize_code(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())


def get_game(conn: sqlite3.Connection, code: str) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT g.*, u.username AS host_name FROM games g JOIN users u ON u.id = g.host_id
           WHERE g.code = ?""",
        (normalize_code(code),),
    ).fetchone()


def game_players(conn: sqlite3.Connection, game_id: int) -> list[sqlite3.Row]:
    """Each player with their total buy-in for this game."""
    return conn.execute(
        """SELECT p.user_id, u.username, p.final_amount,
                  COALESCE((SELECT -SUM(l.amount) FROM ledger l
                            WHERE l.game_id = p.game_id AND l.user_id = p.user_id
                              AND l.kind = 'buy_in'), 0) AS bought_in
           FROM game_players p JOIN users u ON u.id = p.user_id
           WHERE p.game_id = ? ORDER BY p.joined_at, p.user_id""",
        (game_id,),
    ).fetchall()


def game_pot(conn: sqlite3.Connection, game_id: int) -> int:
    return conn.execute(
        "SELECT COALESCE(-SUM(amount), 0) FROM ledger WHERE game_id = ? AND kind = 'buy_in'", (game_id,)
    ).fetchone()[0]


def buy_in(conn: sqlite3.Connection, user_id: int, game_id: int, amount: int) -> None:
    """Join a game, or add more chips (rebuy) if already in it."""
    _check_amount(amount)
    with tx(conn):
        game = conn.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
        if game is None or game["status"] != "open":
            raise BankError("This game is closed.")
        already_in = conn.execute(
            "SELECT 1 FROM game_players WHERE game_id = ? AND user_id = ?", (game_id, user_id)
        ).fetchone()
        if not already_in:
            # Only the first buy-in has a minimum; top-ups can be any size.
            if amount < game["min_buy_in"]:
                raise BankError(f"The minimum buy-in is {format_amount(game['min_buy_in'])}.")
            conn.execute(
                "INSERT INTO game_players (game_id, user_id, joined_at) VALUES (?, ?, ?)",
                (game_id, user_id, now()),
            )
        _post(conn, user_id=user_id, amount=-amount, kind="buy_in", actor_id=user_id, game_id=game_id)


def _open_game_for_host(conn: sqlite3.Connection, actor_id: int, game_id: int) -> sqlite3.Row:
    game = conn.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
    if game is None:
        raise BankError("No such game.")
    if game["host_id"] != actor_id:
        # The banker can step in, so a pot is never stuck if the host disappears.
        actor = conn.execute("SELECT is_admin FROM users WHERE id = ?", (actor_id,)).fetchone()
        if actor is None or not actor["is_admin"]:
            raise BankError("Only the host can end this game.")
    if game["status"] != "open":
        raise BankError("This game has already ended.")
    return game


def settle_game(conn: sqlite3.Connection, host_id: int, game_id: int, finals: dict[int, int]) -> None:
    """End the game: pay every player what they finished with.

    `finals` maps user_id -> final stack, for every player in the game. The
    stacks must add up to exactly what was bought in; otherwise somebody
    miscounted and nothing is paid until it is fixed.
    """
    with tx(conn):
        _open_game_for_host(conn, host_id, game_id)
        players = game_players(conn, game_id)
        ids = {p["user_id"] for p in players}
        if set(finals) != ids:
            raise BankError("Enter a final amount for every player.")
        for amount in finals.values():
            if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
                raise BankError("Final amounts cannot be negative.")
        pot = sum(p["bought_in"] for p in players)
        total = sum(finals.values())
        if total != pot:
            diff = total - pot
            word = "more" if diff > 0 else "less"
            raise BankError(
                f"The final amounts add up to {format_amount(total)}, but {format_amount(pot)} was bought in "
                f"({format_amount(abs(diff))} {word}). Recount the chips."
            )
        for user_id, amount in finals.items():
            conn.execute(
                "UPDATE game_players SET final_amount = ? WHERE game_id = ? AND user_id = ?",
                (amount, game_id, user_id),
            )
            if amount > 0:
                _post(conn, user_id=user_id, amount=amount, kind="payout", actor_id=host_id, game_id=game_id)
        conn.execute("UPDATE games SET status = 'settled', ended_at = ? WHERE id = ?", (now(), game_id))


def cancel_game(conn: sqlite3.Connection, host_id: int, game_id: int) -> None:
    """Call the game off and give everyone their buy-ins back."""
    with tx(conn):
        _open_game_for_host(conn, host_id, game_id)
        for p in game_players(conn, game_id):
            if p["bought_in"] > 0:
                _post(conn, user_id=p["user_id"], amount=p["bought_in"], kind="buy_in_refund",
                      actor_id=host_id, game_id=game_id)
        conn.execute("UPDATE games SET status = 'cancelled', ended_at = ? WHERE id = ?", (now(), game_id))


def user_games(conn: sqlite3.Connection, user_id: int, limit: int = 20) -> list[sqlite3.Row]:
    """Games the user hosts or plays in, open ones first."""
    return conn.execute(
        """SELECT g.*, u.username AS host_name,
                  (SELECT COUNT(*) FROM game_players p WHERE p.game_id = g.id) AS player_count,
                  (SELECT COALESCE(-SUM(l.amount), 0) FROM ledger l
                   WHERE l.game_id = g.id AND l.kind = 'buy_in') AS pot
           FROM games g JOIN users u ON u.id = g.host_id
           WHERE g.host_id = ?
              OR EXISTS (SELECT 1 FROM game_players p WHERE p.game_id = g.id AND p.user_id = ?)
           ORDER BY (g.status = 'open') DESC, g.id DESC LIMIT ?""",
        (user_id, user_id, limit),
    ).fetchall()


# --- the banker's books ----------------------------------------------------


def books(conn: sqlite3.Connection) -> dict[str, int | bool]:
    """How much real money the banker should be holding, and where it is owed."""
    one = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
    deposited = one("SELECT COALESCE(SUM(amount), 0) FROM deposits WHERE status = 'confirmed'")
    paid_out = one("SELECT COALESCE(SUM(amount), 0) FROM cashouts WHERE status = 'paid'")
    balances = one("SELECT COALESCE(SUM(amount), 0) FROM ledger")
    in_games = one(
        """SELECT COALESCE(-SUM(l.amount), 0) FROM ledger l JOIN games g ON g.id = l.game_id
           WHERE l.kind = 'buy_in' AND g.status = 'open'"""
    )
    pending_cashouts = one("SELECT COALESCE(SUM(amount), 0) FROM cashouts WHERE status = 'pending'")
    should_hold = deposited - paid_out
    return {
        "deposited": deposited,
        "paid_out": paid_out,
        "should_hold": should_hold,
        "balances": balances,
        "in_games": in_games,
        "pending_cashouts": pending_cashouts,
        "consistent": balances + in_games + pending_cashouts == should_hold,
    }


def all_users(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT u.id, u.username, u.is_admin,
                  COALESCE((SELECT SUM(amount) FROM ledger l WHERE l.user_id = u.id), 0) AS balance
           FROM users u ORDER BY u.username COLLATE NOCASE"""
    ).fetchall()


def pending_deposits(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT d.*, u.username FROM deposits d JOIN users u ON u.id = d.user_id
           WHERE d.status = 'pending' ORDER BY d.id"""
    ).fetchall()


def pending_cashouts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT c.*, u.username FROM cashouts c JOIN users u ON u.id = c.user_id
           WHERE c.status = 'pending' ORDER BY c.id"""
    ).fetchall()


def user_deposits(conn: sqlite3.Connection, user_id: int, limit: int = 10) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM deposits WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit)
    ).fetchall()


def user_cashouts(conn: sqlite3.Connection, user_id: int, limit: int = 10) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM cashouts WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit)
    ).fetchall()
