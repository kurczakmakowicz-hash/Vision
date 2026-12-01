# PokerBank

A shared ledger for in-person poker nights. Everyone has an account with a
balance. You join tonight's game with a code, buy in from your balance, play
with real chips at a real table, and at the end the host types in what each
player is left with. One click pays everyone into their balance.

This folder is self-contained; it does not depend on the rest of the repo.

## How money moves

**The app does not move real money.** It records who is owed what. Real money
changes hands outside the app, between the players and one person: the
**banker**.

| Step | Who | What happens |
| --- | --- | --- |
| Add money | player, then banker | The player hands the banker cash or sends a transfer and records it. The balance goes up only when the banker confirms they received it. |
| Buy in | player | The amount moves from the player's balance into the game's pot. Top-ups (rebuys) work the same way. |
| End game | host | The host enters each player's final stack. The stacks must add up to the pot exactly, or nothing is paid. |
| Cash out | player, then banker | The amount leaves the balance immediately. The banker pays the player in real money and marks it paid. |

The first account created is the banker. The banker page shows how much real
money they should be holding at any moment and where it is owed.

## Run it

```bash
cd poker
pip install -e ".[dev]"
python -m pokerbank            # http://127.0.0.1:8000
python -m pytest               # 65 tests
```

Register first: that account becomes the banker.

### Settings (environment variables)

| Variable | Default | Meaning |
| --- | --- | --- |
| `POKERBANK_DB` | `pokerbank.db` | Path of the SQLite file. This file *is* the bank: back it up. |
| `POKERBANK_CURRENCY` | `PLN` | Label shown next to amounts. |
| `POKERBANK_INVITE_CODE` | empty | If set, people need this code to register. Set it. |
| `POKERBANK_COOKIE_SECURE` | off | Set to `1` when serving over HTTPS. |
| `POKERBANK_HOST` / `POKERBANK_PORT` | `127.0.0.1` / `8000` | Where to listen. |

### Operator commands

```bash
python -m pokerbank make-admin NAME      # add another banker
python -m pokerbank remove-admin NAME
python -m pokerbank set-password NAME    # reset a forgotten password
```

## Putting it online

Run it behind a reverse proxy that terminates HTTPS (Caddy is the least work),
set `POKERBANK_COOKIE_SECURE=1` and `POKERBANK_INVITE_CODE`, and keep the
database file on a disk that survives restarts. Use a single process: the
login throttle is in memory.

## What keeps the money right

* Amounts are whole numbers of minor units (grosze). No floats anywhere.
* The `ledger` table is the only source of truth. A balance is the sum of a
  user's ledger rows and is never stored on its own, so it cannot drift.
  Database triggers reject any update or delete on the ledger.
* Every action that moves money runs in one `BEGIN IMMEDIATE` transaction:
  the balance check and the write cannot be split by another request. A test
  races twenty cash-outs against one balance and exactly one wins.
* A balance can never go below zero. A game is zero-sum by construction.
* The banker page re-derives the books on every load and warns if
  balances + open pots + pending cash-outs stop matching deposits − payouts.

## Known limits

* **Trust.** The banker holds everyone's money, and a host decides the final
  stacks alone. That is fine among friends and not fine among strangers.
* **No payment processor.** Deposits and cash-outs are confirmed by hand. See
  the note below before changing that.
* No email, so no self-service password reset (the operator command does it).
* Passwords use scrypt; sessions are server-side and revocable; forms carry
  CSRF tokens. There is no two-factor login.

## Before you take real money from the public

Holding other people's money and paying it back on request is a regulated
activity in most countries (in the EU: e-money / payment services). Poker for
money outside a licensed venue is also restricted or illegal in many places,
and mainstream payment processors refuse unlicensed gambling businesses. As a
tool for a group of friends who settle up in cash, this is bookkeeping. As a
public website with card payments, it needs a lawyer and licences first.
