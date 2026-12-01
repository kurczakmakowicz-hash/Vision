"""Command line: run the site, or do the few things only an operator should.

    python -m pokerbank                      run the website
    python -m pokerbank make-admin NAME      make someone a banker
    python -m pokerbank remove-admin NAME
    python -m pokerbank set-password NAME    reset a forgotten password
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys

from . import bank, db
from .config import Settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pokerbank", description="PokerBank")
    sub = parser.add_subparsers(dest="command")
    serve = sub.add_parser("serve", help="run the website (default)")
    default_host = os.environ.get("POKERBANK_HOST", "127.0.0.1")
    default_port = int(os.environ.get("POKERBANK_PORT", "8000"))
    serve.add_argument("--host", default=default_host)
    serve.add_argument("--port", type=int, default=default_port)
    for name in ("make-admin", "remove-admin", "set-password"):
        sub.add_parser(name).add_argument("username")
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    if args.command in (None, "serve"):
        import uvicorn

        from .web import create_app

        uvicorn.run(
            create_app(settings),
            host=getattr(args, "host", default_host),
            port=getattr(args, "port", default_port),
            proxy_headers=True,
        )
        return 0

    db.init(settings.db_path)
    conn = db.connect(settings.db_path)
    try:
        if args.command == "make-admin":
            bank.set_admin(conn, args.username, True)
            print(f"{args.username} is now a banker.")
        elif args.command == "remove-admin":
            bank.set_admin(conn, args.username, False)
            print(f"{args.username} is no longer a banker.")
        elif args.command == "set-password":
            password = getpass.getpass("New password: ")
            if password != getpass.getpass("Again: "):
                print("The passwords do not match.", file=sys.stderr)
                return 1
            bank.set_password(conn, args.username, password)
            print(f"Password changed. {args.username} was logged out everywhere.")
    except bank.BankError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
