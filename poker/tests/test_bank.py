"""The money rules, tested directly against the ledger."""

import sqlite3
import threading

import pytest

from pokerbank import bank, db
from pokerbank.bank import BankError


@pytest.fixture
def path(tmp_path):
    p = str(tmp_path / "test.db")
    db.init(p)
    return p


@pytest.fixture
def conn(path):
    c = db.connect(path)
    yield c
    c.close()


@pytest.fixture
def people(conn):
    """banker (admin) plus three players, each holding 100.00."""
    banker = bank.create_user(conn, "banker", "password1")
    ids = {"banker": banker}
    for name in ("ann", "bob", "cat"):
        ids[name] = bank.create_user(conn, name, "password1")
        bank.record_deposit(conn, banker, ids[name], 100_00)
    return ids


def assert_books(conn):
    assert bank.books(conn)["consistent"]


# --- users -----------------------------------------------------------------


def test_first_user_is_the_banker(conn):
    first = bank.create_user(conn, "first", "password1")
    second = bank.create_user(conn, "second", "password1")
    admins = {r["id"]: r["is_admin"] for r in bank.all_users(conn)}
    assert admins == {first: 1, second: 0}


def test_usernames_are_unique_ignoring_case(conn):
    bank.create_user(conn, "Ann", "password1")
    with pytest.raises(BankError):
        bank.create_user(conn, "ann", "password1")


@pytest.mark.parametrize("name, pw", [("ab", "password1"), ("has space", "password1"), ("ok_name", "short")])
def test_bad_signups(conn, name, pw):
    with pytest.raises(BankError):
        bank.create_user(conn, name, pw)


def test_authenticate(conn):
    bank.create_user(conn, "ann", "password1")
    assert bank.authenticate(conn, "ANN", "password1")["username"] == "ann"
    assert bank.authenticate(conn, "ann", "wrong-password") is None
    assert bank.authenticate(conn, "nobody", "password1") is None
    stored = conn.execute("SELECT pw_hash FROM users").fetchone()[0]
    assert "password1" not in stored


# --- deposits --------------------------------------------------------------


def test_deposit_counts_only_after_banker_confirms(conn, people):
    dep = bank.request_deposit(conn, people["ann"], 50_00)
    assert bank.balance(conn, people["ann"]) == 100_00
    bank.decide_deposit(conn, people["banker"], dep, confirm=True)
    assert bank.balance(conn, people["ann"]) == 150_00
    assert_books(conn)


def test_rejected_deposit_adds_nothing(conn, people):
    dep = bank.request_deposit(conn, people["ann"], 50_00)
    bank.decide_deposit(conn, people["banker"], dep, confirm=False)
    assert bank.balance(conn, people["ann"]) == 100_00


def test_deposit_cannot_be_confirmed_twice(conn, people):
    dep = bank.request_deposit(conn, people["ann"], 50_00)
    bank.decide_deposit(conn, people["banker"], dep, confirm=True)
    with pytest.raises(BankError):
        bank.decide_deposit(conn, people["banker"], dep, confirm=True)
    assert bank.balance(conn, people["ann"]) == 150_00


def test_players_cannot_confirm_deposits(conn, people):
    dep = bank.request_deposit(conn, people["ann"], 50_00)
    with pytest.raises(BankError):
        bank.decide_deposit(conn, people["ann"], dep, confirm=True)
    with pytest.raises(BankError):
        bank.record_deposit(conn, people["ann"], people["ann"], 50_00)
    assert bank.balance(conn, people["ann"]) == 100_00


@pytest.mark.parametrize("amount", [0, -100, 10**12, 1.5, True])
def test_bad_amounts(conn, people, amount):
    with pytest.raises(BankError):
        bank.request_deposit(conn, people["ann"], amount)
    with pytest.raises(BankError):
        bank.request_cashout(conn, people["ann"], amount)


# --- cash-outs -------------------------------------------------------------


def test_cashout_holds_the_money_immediately(conn, people):
    co = bank.request_cashout(conn, people["ann"], 60_00)
    assert bank.balance(conn, people["ann"]) == 40_00
    with pytest.raises(BankError):  # the held money cannot be requested again
        bank.request_cashout(conn, people["ann"], 60_00)
    bank.decide_cashout(conn, people["banker"], co, paid=True)
    assert bank.balance(conn, people["ann"]) == 40_00
    books = bank.books(conn)
    assert books["should_hold"] == 240_00 and books["consistent"]


def test_cashout_cannot_exceed_balance(conn, people):
    with pytest.raises(BankError):
        bank.request_cashout(conn, people["ann"], 100_01)
    assert bank.balance(conn, people["ann"]) == 100_00
    assert conn.execute("SELECT COUNT(*) FROM cashouts").fetchone()[0] == 0


def test_rejected_or_cancelled_cashout_returns_the_money(conn, people):
    co = bank.request_cashout(conn, people["ann"], 60_00)
    bank.decide_cashout(conn, people["banker"], co, paid=False)
    assert bank.balance(conn, people["ann"]) == 100_00
    co = bank.request_cashout(conn, people["ann"], 60_00)
    bank.cancel_cashout(conn, people["ann"], co)
    assert bank.balance(conn, people["ann"]) == 100_00
    with pytest.raises(BankError):  # already closed: no second refund
        bank.cancel_cashout(conn, people["ann"], co)
    with pytest.raises(BankError):
        bank.decide_cashout(conn, people["banker"], co, paid=False)
    assert bank.balance(conn, people["ann"]) == 100_00
    assert_books(conn)


def test_cannot_cancel_someone_elses_cashout(conn, people):
    co = bank.request_cashout(conn, people["ann"], 60_00)
    with pytest.raises(BankError):
        bank.cancel_cashout(conn, people["bob"], co)
    with pytest.raises(BankError):
        bank.decide_cashout(conn, people["bob"], co, paid=False)


# --- games -----------------------------------------------------------------


def start_game(conn, people, min_buy_in=20_00):
    code = bank.create_game(conn, people["ann"], "Friday", min_buy_in)
    return bank.get_game(conn, code)


def test_full_game(conn, people):
    game = start_game(conn, people)
    for name in ("ann", "bob", "cat"):
        bank.buy_in(conn, people[name], game["id"], 20_00)
    bank.buy_in(conn, people["bob"], game["id"], 5_00)  # a top-up below the minimum is fine
    assert bank.game_pot(conn, game["id"]) == 65_00
    assert bank.balance(conn, people["bob"]) == 75_00
    assert_books(conn)

    bank.settle_game(conn, people["ann"], game["id"],
                     {people["ann"]: 65_00, people["bob"]: 0, people["cat"]: 0})
    assert bank.balance(conn, people["ann"]) == 145_00
    assert bank.balance(conn, people["bob"]) == 75_00
    assert bank.balance(conn, people["cat"]) == 80_00
    assert bank.get_game(conn, game["code"])["status"] == "settled"
    # Nothing was created or destroyed.
    assert sum(u["balance"] for u in bank.all_users(conn)) == 300_00
    assert_books(conn)


def test_first_buy_in_must_meet_the_minimum(conn, people):
    game = start_game(conn, people)
    with pytest.raises(BankError):
        bank.buy_in(conn, people["bob"], game["id"], 19_99)
    assert bank.game_players(conn, game["id"]) == []
    assert bank.balance(conn, people["bob"]) == 100_00


def test_cannot_buy_in_with_money_you_do_not_have(conn, people):
    game = start_game(conn, people)
    with pytest.raises(BankError):
        bank.buy_in(conn, people["bob"], game["id"], 100_01)
    assert bank.game_players(conn, game["id"]) == []


def test_final_stacks_must_match_the_pot(conn, people):
    game = start_game(conn, people)
    bank.buy_in(conn, people["ann"], game["id"], 20_00)
    bank.buy_in(conn, people["bob"], game["id"], 20_00)
    for finals in (
        {people["ann"]: 30_00, people["bob"]: 20_00},   # too much
        {people["ann"]: 10_00, people["bob"]: 20_00},   # too little
        {people["ann"]: 40_00},                         # someone missing
        {people["ann"]: 40_00, people["bob"]: 0, people["cat"]: 0},  # someone who never played
        {people["ann"]: 50_00, people["bob"]: -10_00},  # negative stack
    ):
        with pytest.raises(BankError):
            bank.settle_game(conn, people["ann"], game["id"], finals)
    assert bank.get_game(conn, game["code"])["status"] == "open"
    assert bank.balance(conn, people["ann"]) == 80_00


def test_game_cannot_be_settled_twice(conn, people):
    game = start_game(conn, people)
    bank.buy_in(conn, people["ann"], game["id"], 20_00)
    bank.buy_in(conn, people["bob"], game["id"], 20_00)
    finals = {people["ann"]: 0, people["bob"]: 40_00}
    bank.settle_game(conn, people["ann"], game["id"], finals)
    for action in (
        lambda: bank.settle_game(conn, people["ann"], game["id"], finals),
        lambda: bank.cancel_game(conn, people["ann"], game["id"]),
        lambda: bank.buy_in(conn, people["cat"], game["id"], 20_00),
    ):
        with pytest.raises(BankError):
            action()
    assert bank.balance(conn, people["bob"]) == 120_00
    assert_books(conn)


def test_only_host_or_banker_can_end_a_game(conn, people):
    game = start_game(conn, people)
    bank.buy_in(conn, people["bob"], game["id"], 20_00)
    with pytest.raises(BankError):
        bank.settle_game(conn, people["bob"], game["id"], {people["bob"]: 20_00})
    with pytest.raises(BankError):
        bank.cancel_game(conn, people["cat"], game["id"])
    bank.settle_game(conn, people["banker"], game["id"], {people["bob"]: 20_00})
    assert bank.balance(conn, people["bob"]) == 100_00


def test_cancel_refunds_every_buy_in(conn, people):
    game = start_game(conn, people)
    bank.buy_in(conn, people["bob"], game["id"], 20_00)
    bank.buy_in(conn, people["bob"], game["id"], 30_00)
    bank.buy_in(conn, people["cat"], game["id"], 20_00)
    bank.cancel_game(conn, people["ann"], game["id"])
    assert bank.balance(conn, people["bob"]) == 100_00
    assert bank.balance(conn, people["cat"]) == 100_00
    assert_books(conn)


def test_game_codes_are_forgiving(conn, people):
    game = start_game(conn, people)
    messy = f" {game['code'][:3].lower()}-{game['code'][3:].lower()} "
    assert bank.get_game(conn, messy)["id"] == game["id"]
    assert bank.get_game(conn, "ZZZZZZ9") is None


# --- integrity -------------------------------------------------------------


def test_ledger_is_append_only(conn, people):
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE ledger SET amount = 999999")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM ledger")


def test_failed_action_leaves_no_trace(conn, people):
    game = start_game(conn, people)
    rows = conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
    with pytest.raises(BankError):
        bank.buy_in(conn, people["bob"], game["id"], 500_00)
    assert conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == rows
    assert not conn.in_transaction


def test_simultaneous_spending_cannot_overdraw(path, conn, people):
    """Twenty requests race to cash out 60 of a 100 balance: exactly one wins."""
    results = []

    def spend():
        c = db.connect(path)
        try:
            bank.request_cashout(c, people["ann"], 60_00)
            results.append("ok")
        except BankError:
            results.append("refused")
        finally:
            c.close()

    threads = [threading.Thread(target=spend) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1 and results.count("refused") == 19
    assert bank.balance(conn, people["ann"]) == 40_00
    assert_books(conn)
