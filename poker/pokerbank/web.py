"""The website: thin HTTP handlers on top of `bank`."""

from __future__ import annotations

import hmac
import re
import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from . import bank, db, security
from .bank import BankError
from .config import Settings
from .money import MoneyError, format_amount, format_signed, parse_amount

HERE = Path(__file__).parent
SESSION_COOKIE = "pb_session"
CSRF_COOKIE = "pb_csrf"

KIND_LABELS = {
    "deposit": "Deposit",
    "cashout": "Cash-out",
    "cashout_refund": "Cash-out returned",
    "buy_in": "Buy-in",
    "payout": "Game payout",
    "buy_in_refund": "Buy-in refunded",
}


@dataclass
class Ctx:
    """Everything a handler needs for one request."""

    request: Request
    conn: sqlite3.Connection
    session: sqlite3.Row | None
    form: dict[str, str]
    csrf: str
    settings: Settings
    templates: Jinja2Templates

    @property
    def user_id(self) -> int:
        assert self.session is not None
        return self.session["user_id"]

    def render(self, name: str, status_code: int = 200, **context) -> Response:
        base = {
            "user": self.session,
            "csrf": self.csrf,
            "flash": None,
            "balance": None,
            "currency": self.settings.currency,
            "path": self.request.url.path,
        }
        if self.session is not None:
            base["flash"] = security.pop_flash(self.conn, self.session)
            base["balance"] = bank.balance(self.conn, self.user_id)
        base.update(context)
        return self.templates.TemplateResponse(self.request, name, base, status_code=status_code)

    def flash(self, kind: str, text: str) -> None:
        if self.session is not None:
            security.set_flash(self.conn, self.session["token_hash"], kind, text)

    def redirect(self, url: str) -> Response:
        # 303: the browser follows with GET, so a refresh never re-posts a payment.
        return RedirectResponse(url, status_code=303)

    def attempt(self, back: str, action: Callable[[], object], ok: str | None = None, to: str | None = None) -> Response:
        """Run a money action; on a broken rule, show why and go back."""
        try:
            action()
        except (BankError, MoneyError) as exc:
            self.flash("error", str(exc))
            return self.redirect(back)
        if ok:
            self.flash("ok", ok)
        return self.redirect(to or back)


GAME_PATH_RE = re.compile(r"^/g/([A-Za-z0-9-]{1,20})$")
GAME_LINK_RE = re.compile(r"/g/([A-Za-z0-9-]{1,20})/?(?:[?#].*)?$")


def safe_next(target: str | None) -> str:
    """Only ever redirect to a path on this site."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return "/"


class SecurityHeaders(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
        )
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response


def create_app(settings: Settings | None = None) -> Starlette:
    settings = settings or Settings.from_env()
    db.init(settings.db_path)

    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["money"] = format_amount
    templates.env.filters["signed"] = format_signed
    templates.env.globals["kind_labels"] = KIND_LABELS
    throttle = security.LoginThrottle()

    def run(request: Request, form: dict[str, str], handler, login: bool, admin: bool) -> Response:
        conn = db.connect(settings.db_path)
        try:
            session = security.load_session(conn, request.cookies.get(SESSION_COOKIE))
            if login and session is None:
                target = request.url.path if request.method == "GET" else "/"
                suffix = "" if target == "/" else "?next=" + quote(target, safe="/")
                return RedirectResponse("/login" + suffix, status_code=303)

            # CSRF: a logged-in form must carry the session's token; an anonymous
            # form (login, register) must match a cookie set on an earlier page load.
            new_cookie = None
            if session is not None:
                csrf = session["csrf"]
            else:
                csrf = request.cookies.get(CSRF_COOKIE, "")
                if not csrf:
                    csrf = new_cookie = secrets.token_urlsafe(32)

            ctx = Ctx(request, conn, session, form, csrf, settings, templates)
            if request.method == "POST":
                if new_cookie or not hmac.compare_digest(form.get("csrf", "").encode(), csrf.encode()):
                    response = ctx.render(
                        "message.html", status_code=403, title="Please try again",
                        text="This page was open too long. Go back, reload it and try again.",
                    )
                    return _with_csrf_cookie(response, new_cookie)
            if admin and not session["is_admin"]:
                return ctx.render("message.html", status_code=403, title="Banker only",
                                  text="Only the banker can open this page.")
            return _with_csrf_cookie(handler(ctx), new_cookie)
        finally:
            conn.close()

    def _with_csrf_cookie(response: Response, value: str | None) -> Response:
        if value:
            response.set_cookie(CSRF_COOKIE, value, httponly=True, samesite="lax",
                                secure=settings.cookie_secure, max_age=60 * 60 * 24 * 30)
        return response

    def route(path: str, handler, *, post: bool = False, login: bool = True, admin: bool = False) -> Route:
        async def endpoint(request: Request) -> Response:
            form: dict[str, str] = {}
            if request.method == "POST":
                data = await request.form()
                form = {k: v for k, v in data.items() if isinstance(v, str)}
            # Handlers are plain blocking code (SQLite, scrypt); keep them off the event loop.
            return await run_in_threadpool(run, request, form, handler, login, admin)

        return Route(path, endpoint, methods=["POST"] if post else ["GET"])

    def start_session(ctx: Ctx, user_id: int, target: str) -> Response:
        token = security.create_session(ctx.conn, user_id)
        response = ctx.redirect(target)
        response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax",
                            secure=settings.cookie_secure, max_age=60 * 60 * 24 * security.SESSION_DAYS)
        return response

    # --- accounts ----------------------------------------------------------

    def invitation(ctx: Ctx, target: str) -> sqlite3.Row | None:
        """The open game a link points at. A game link doubles as an invitation."""
        match = GAME_PATH_RE.match(target)
        game = bank.get_game(ctx.conn, match.group(1)) if match else None
        return game if game is not None and game["status"] == "open" else None

    def signup_mode(ctx: Ctx, invite: sqlite3.Row | None) -> str:
        """'open', 'code' (invite code needed) or 'closed'. Games are private:
        strangers who find the site cannot make an account."""
        if settings.open_signup or invite is not None:
            return "open"
        if settings.invite_code:
            return "code"
        nobody_yet = ctx.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        return "open" if nobody_yet else "closed"  # the first account is the banker

    def login_page(ctx: Ctx) -> Response:
        target = safe_next(ctx.request.query_params.get("next"))
        if ctx.session:
            return ctx.redirect(target)
        return ctx.render("login.html", next=target, error=None, username="", invite=invitation(ctx, target))

    def login_submit(ctx: Ctx) -> Response:
        username = ctx.form.get("username", "").strip()
        target = safe_next(ctx.form.get("next"))
        client = ctx.request.client.host if ctx.request.client else "?"
        key = f"{username.lower()}|{client}"
        if throttle.blocked(key):
            return ctx.render("login.html", status_code=429, next=target, username=username,
                              invite=invitation(ctx, target),
                              error="Too many attempts. Wait 15 minutes and try again.")
        user = bank.authenticate(ctx.conn, username, ctx.form.get("password", ""))
        if user is None:
            throttle.record_failure(key)
            return ctx.render("login.html", status_code=400, next=target, username=username,
                              invite=invitation(ctx, target), error="Wrong username or password.")
        throttle.reset(key)
        return start_session(ctx, user["id"], target)

    def register_page(ctx: Ctx) -> Response:
        target = safe_next(ctx.request.query_params.get("next"))
        if ctx.session:
            return ctx.redirect(target)
        invite = invitation(ctx, target)
        return ctx.render("register.html", next=target, error=None, username="",
                          invite=invite, signup=signup_mode(ctx, invite))

    def register_submit(ctx: Ctx) -> Response:
        username = ctx.form.get("username", "").strip()
        target = safe_next(ctx.form.get("next"))

        invite = invitation(ctx, target)
        mode = signup_mode(ctx, invite)

        def fail(message: str, status_code: int = 400) -> Response:
            return ctx.render("register.html", status_code=status_code, next=target, username=username,
                              error=message, invite=invite, signup=mode)

        if mode == "closed":
            return fail("You need a game link from a host to create an account.", 403)
        if mode == "code" and not hmac.compare_digest(
            ctx.form.get("invite", "").strip().encode(), settings.invite_code.encode()
        ):
            return fail("That invite code is not right.")
        if ctx.form.get("password", "") != ctx.form.get("password2", ""):
            return fail("The two passwords do not match.")
        try:
            user_id = bank.create_user(ctx.conn, username, ctx.form.get("password", ""))
        except BankError as exc:
            return fail(str(exc))
        return start_session(ctx, user_id, target)

    def logout(ctx: Ctx) -> Response:
        security.destroy_session(ctx.conn, ctx.request.cookies.get(SESSION_COOKIE))
        response = ctx.redirect("/login")
        response.delete_cookie(SESSION_COOKIE)
        return response

    # --- money -------------------------------------------------------------

    def dashboard(ctx: Ctx) -> Response:
        waiting = 0
        if ctx.session["is_admin"]:
            waiting = len(bank.pending_deposits(ctx.conn)) + len(bank.pending_cashouts(ctx.conn))
        return ctx.render(
            "dashboard.html",
            games=bank.user_games(ctx.conn, ctx.user_id, 6),
            history=bank.history(ctx.conn, ctx.user_id, 6),
            waiting=waiting,
        )

    def deposit_page(ctx: Ctx) -> Response:
        return ctx.render("deposit.html", deposits=bank.user_deposits(ctx.conn, ctx.user_id))

    def deposit_submit(ctx: Ctx) -> Response:
        return ctx.attempt(
            "/deposit",
            lambda: bank.request_deposit(ctx.conn, ctx.user_id, parse_amount(ctx.form.get("amount", "")),
                                         ctx.form.get("note", "")),
            ok="Deposit sent to the banker. It shows in your balance once they confirm it.",
        )

    def cashout_page(ctx: Ctx) -> Response:
        return ctx.render("cashout.html", cashouts=bank.user_cashouts(ctx.conn, ctx.user_id))

    def cashout_submit(ctx: Ctx) -> Response:
        return ctx.attempt(
            "/cashout",
            lambda: bank.request_cashout(ctx.conn, ctx.user_id, parse_amount(ctx.form.get("amount", "")),
                                         ctx.form.get("details", "")),
            ok="Cash-out requested. The banker will pay you and mark it done.",
        )

    def cashout_cancel(ctx: Ctx) -> Response:
        cashout_id = _int(ctx.request.path_params["id"])
        return ctx.attempt("/cashout", lambda: bank.cancel_cashout(ctx.conn, ctx.user_id, cashout_id),
                           ok="Cash-out cancelled. The money is back in your balance.")

    def history_page(ctx: Ctx) -> Response:
        return ctx.render("history.html", history=bank.history(ctx.conn, ctx.user_id, 200))

    # --- games -------------------------------------------------------------

    def game_new_page(ctx: Ctx) -> Response:
        return ctx.render("game_new.html")

    def game_new_submit(ctx: Ctx) -> Response:
        try:
            code = bank.create_game(ctx.conn, ctx.user_id, ctx.form.get("name", ""),
                                    parse_amount(ctx.form.get("min_buy_in", "")))
        except (BankError, MoneyError) as exc:
            ctx.flash("error", str(exc))
            return ctx.redirect("/games/new")
        return ctx.redirect(f"/g/{code}")

    def game_join(ctx: Ctx) -> Response:
        typed = ctx.form.get("code", "").strip()
        link = GAME_LINK_RE.search(typed)  # a pasted invite link works too
        game = bank.get_game(ctx.conn, link.group(1) if link else typed)
        if game is None:
            ctx.flash("error", "No game with that code or link. Check it with the host.")
            return ctx.redirect("/")
        return ctx.redirect(f"/g/{game['code']}")

    def _game_or_404(ctx: Ctx) -> sqlite3.Row | None:
        return bank.get_game(ctx.conn, ctx.request.path_params["code"])

    def _not_found(ctx: Ctx) -> Response:
        return ctx.render("message.html", status_code=404, title="Game not found",
                          text="There is no game with that code.")

    def game_page(ctx: Ctx) -> Response:
        game = _game_or_404(ctx)
        if game is None:
            return _not_found(ctx)
        players = bank.game_players(ctx.conn, game["id"])
        me = next((p for p in players if p["user_id"] == ctx.user_id), None)
        return ctx.render(
            "game.html",
            game=game,
            players=players,
            pot=sum(p["bought_in"] for p in players),
            me=me,
            invite_link=str(ctx.request.base_url).rstrip("/") + f"/g/{game['code']}",
            can_end=game["status"] == "open" and (game["host_id"] == ctx.user_id or ctx.session["is_admin"]),
        )

    def game_buy_in(ctx: Ctx) -> Response:
        game = _game_or_404(ctx)
        if game is None:
            return _not_found(ctx)
        return ctx.attempt(
            f"/g/{game['code']}",
            lambda: bank.buy_in(ctx.conn, ctx.user_id, game["id"], parse_amount(ctx.form.get("amount", ""))),
            ok="You're in. Chips are on the table.",
        )

    def game_settle(ctx: Ctx) -> Response:
        game = _game_or_404(ctx)
        if game is None:
            return _not_found(ctx)

        def settle() -> None:
            finals = {}
            for p in bank.game_players(ctx.conn, game["id"]):
                raw = ctx.form.get(f"final_{p['user_id']}", "")
                try:
                    finals[p["user_id"]] = parse_amount(raw, allow_zero=True)
                except MoneyError as exc:
                    raise MoneyError(f"{p['username']}: {exc}") from exc
            bank.settle_game(ctx.conn, ctx.user_id, game["id"], finals)

        return ctx.attempt(f"/g/{game['code']}", settle, ok="Game ended. Everyone has been paid.")

    def game_cancel(ctx: Ctx) -> Response:
        game = _game_or_404(ctx)
        if game is None:
            return _not_found(ctx)
        return ctx.attempt(f"/g/{game['code']}", lambda: bank.cancel_game(ctx.conn, ctx.user_id, game["id"]),
                           ok="Game cancelled. All buy-ins were refunded.")

    # --- banker ------------------------------------------------------------

    def admin_page(ctx: Ctx) -> Response:
        return ctx.render(
            "admin.html",
            books=bank.books(ctx.conn),
            deposits=bank.pending_deposits(ctx.conn),
            cashouts=bank.pending_cashouts(ctx.conn),
            users=bank.all_users(ctx.conn),
        )

    def admin_deposit_decide(ctx: Ctx) -> Response:
        deposit_id = _int(ctx.request.path_params["id"])
        confirm = ctx.form.get("action") == "confirm"
        return ctx.attempt("/admin", lambda: bank.decide_deposit(ctx.conn, ctx.user_id, deposit_id, confirm),
                           ok="Deposit confirmed." if confirm else "Deposit rejected.")

    def admin_cashout_decide(ctx: Ctx) -> Response:
        cashout_id = _int(ctx.request.path_params["id"])
        paid = ctx.form.get("action") == "paid"
        return ctx.attempt("/admin", lambda: bank.decide_cashout(ctx.conn, ctx.user_id, cashout_id, paid),
                           ok="Marked as paid." if paid else "Cash-out rejected. The money is back in their balance.")

    def admin_record_deposit(ctx: Ctx) -> Response:
        return ctx.attempt(
            "/admin",
            lambda: bank.record_deposit(ctx.conn, ctx.user_id, _int(ctx.form.get("user_id", "")),
                                        parse_amount(ctx.form.get("amount", "")), ctx.form.get("note", "")),
            ok="Deposit recorded.",
        )

    routes = [
        route("/login", login_page, login=False),
        route("/login", login_submit, post=True, login=False),
        route("/register", register_page, login=False),
        route("/register", register_submit, post=True, login=False),
        route("/logout", logout, post=True),
        route("/", dashboard),
        route("/deposit", deposit_page),
        route("/deposit", deposit_submit, post=True),
        route("/cashout", cashout_page),
        route("/cashout", cashout_submit, post=True),
        route("/cashout/{id}/cancel", cashout_cancel, post=True),
        route("/history", history_page),
        route("/games/new", game_new_page),
        route("/games/new", game_new_submit, post=True),
        route("/games/join", game_join, post=True),
        route("/g/{code}", game_page),
        route("/g/{code}/buy-in", game_buy_in, post=True),
        route("/g/{code}/settle", game_settle, post=True),
        route("/g/{code}/cancel", game_cancel, post=True),
        route("/admin", admin_page, admin=True),
        route("/admin/deposits/{id}", admin_deposit_decide, post=True, admin=True),
        route("/admin/cashouts/{id}", admin_cashout_decide, post=True, admin=True),
        route("/admin/deposit", admin_record_deposit, post=True, admin=True),
        Mount("/static", StaticFiles(directory=str(HERE / "static")), name="static"),
    ]
    return Starlette(routes=routes, middleware=[Middleware(SecurityHeaders)])


def _int(value: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1
