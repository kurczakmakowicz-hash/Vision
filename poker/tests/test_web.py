"""The website end to end, through real HTTP requests."""

import re

import pytest
from starlette.testclient import TestClient

from pokerbank import bank, db
from pokerbank.config import Settings
from pokerbank.web import create_app


@pytest.fixture
def settings(tmp_path):
    # Most tests are about money, not sign-up, so anyone may register here.
    # The invite-only default is covered by the tests at the bottom.
    return Settings(db_path=str(tmp_path / "web.db"), currency="PLN", invite_code="",
                    cookie_secure=False, open_signup=True)


@pytest.fixture
def app(settings):
    return create_app(settings)


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


class Player:
    """One person with their own browser."""

    def __init__(self, app, name):
        self.http = TestClient(app, follow_redirects=True)
        self.name = name

    def post(self, url, **data):
        page = self.http.get("/" if "pb_session" in self.http.cookies else "/login")
        data["csrf"] = csrf_of(page.text)
        return self.http.post(url, data=data)

    def register(self, password="password1", link=None, **extra):
        if link:
            extra["next"] = link
        return self.post("/register", username=self.name, password=password, password2=password, **extra)

    def balance(self) -> str:
        return re.search(r'class="big">([\d .]+)', self.http.get("/").text).group(1).strip()


@pytest.fixture
def table(app):
    """banker, ann and bob, signed up in that order. ann and bob hold 100."""
    banker, ann, bob = (Player(app, n) for n in ("banker", "ann", "bob"))
    for p in (banker, ann, bob):
        assert p.register().status_code == 200
    for p in (ann, bob):
        p.post("/deposit", amount="100")
        dep_id = re.search(r"/admin/deposits/(\d+)", banker.http.get("/admin").text).group(1)
        banker.post(f"/admin/deposits/{dep_id}", action="confirm")
    return banker, ann, bob


def test_anonymous_visitors_are_sent_to_login(app):
    http = TestClient(app, follow_redirects=False)
    for url in ("/", "/deposit", "/cashout", "/history", "/admin", "/games/new"):
        assert http.get(url).status_code == 303
    r = http.get("/g/ABC234")
    assert r.headers["location"] == "/login?next=/g/ABC234"


def test_register_login_logout(app):
    ann = Player(app, "ann")
    r = ann.register()
    assert r.status_code == 200 and "Your balance" in r.text
    ann.post("/logout")
    assert "Log in" in ann.http.get("/").text
    r = ann.post("/login", username="ann", password="nope-nope")
    assert r.status_code == 400 and "Wrong username or password" in r.text
    r = ann.post("/login", username="ann", password="password1")
    assert "Your balance" in r.text


def test_register_validation(app):
    ann = Player(app, "ann")
    r = ann.post("/register", username="ann", password="password1", password2="different1")
    assert r.status_code == 400 and "do not match" in r.text
    r = ann.post("/register", username="a", password="password1", password2="password1")
    assert r.status_code == 400


def test_invite_code(tmp_path):
    app = create_app(Settings(str(tmp_path / "i.db"), "PLN", invite_code="felt", cookie_secure=False))
    ann = Player(app, "ann")
    assert ann.register(invite="wrong").status_code == 400
    assert "Your balance" in ann.register(invite="felt").text


def test_login_is_throttled(app):
    ann = Player(app, "ann")
    ann.register()
    ann.post("/logout")
    for _ in range(8):
        assert ann.post("/login", username="ann", password="wrong-wrong").status_code == 400
    assert ann.post("/login", username="ann", password="password1").status_code == 429


def test_login_only_redirects_within_the_site(app):
    ann = Player(app, "ann")
    ann.register()
    ann.post("/logout")
    ann.http.follow_redirects = False
    for evil in ("https://evil.example", "//evil.example", "/\\evil.example"):
        page = ann.http.get("/login")
        r = ann.http.post("/login", data={"csrf": csrf_of(page.text), "username": "ann",
                                          "password": "password1", "next": evil})
        assert r.headers["location"] == "/"
        ann.http.cookies.delete("pb_session")


def test_posts_need_the_csrf_token(table):
    banker, ann, bob = table
    r = ann.http.post("/cashout", data={"amount": "50"})
    assert r.status_code == 403
    r = ann.http.post("/cashout", data={"amount": "50", "csrf": "guess"})
    assert r.status_code == 403
    assert ann.balance() == "100.00"
    # ...and anonymous forms too.
    stranger = TestClient(ann.http.app)
    assert stranger.post("/login", data={"username": "ann", "password": "password1"}).status_code == 403


def test_security_headers_and_cookie_flags(app):
    ann = Player(app, "ann")
    ann.http.follow_redirects = False
    page = ann.http.get("/register")
    assert page.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in page.headers["content-security-policy"]
    r = ann.http.post("/register", data={"csrf": csrf_of(page.text), "username": "ann",
                                         "password": "password1", "password2": "password1"})
    cookie = r.headers["set-cookie"].lower()
    assert "pb_session=" in cookie and "httponly" in cookie and "samesite=lax" in cookie


def test_deposit_needs_the_banker(table):
    banker, ann, bob = table
    assert ann.balance() == "100.00"
    r = ann.post("/deposit", amount="25,50", note="cash")
    assert "pending" in r.text and ann.balance() == "100.00"
    # A player cannot open the banker page or confirm their own deposit.
    assert ann.http.get("/admin").status_code == 403
    assert ann.post("/admin/deposits/3", action="confirm").status_code == 403
    assert ann.balance() == "100.00"
    banker.post("/admin/deposits/3", action="confirm")
    assert ann.balance() == "125.50"


def test_banker_records_a_deposit_directly(table, settings):
    banker, ann, bob = table
    conn = db.connect(settings.db_path)
    ann_id = bank.authenticate(conn, "ann", "password1")["id"]
    conn.close()
    r = banker.post("/admin/deposit", user_id=str(ann_id), amount="40")
    assert "Deposit recorded" in r.text
    assert ann.balance() == "140.00"


def test_cashout_flow(table):
    banker, ann, bob = table
    r = ann.post("/cashout", amount="500")
    assert "Not enough money" in r.text
    r = ann.post("/cashout", amount="60", details="cash please")
    assert "Cash-out requested" in r.text and ann.balance() == "40.00"
    admin = banker.http.get("/admin").text
    assert "cash please" in admin and "200.00" in admin  # still holding all deposits
    co_id = re.search(r"/admin/cashouts/(\d+)", admin).group(1)
    banker.post(f"/admin/cashouts/{co_id}", action="paid")
    assert ann.balance() == "40.00"
    assert re.search(r'class="big">140\.00', banker.http.get("/admin").text)
    # A second request can be cancelled by the player.
    ann.post("/cashout", amount="10")
    assert ann.balance() == "30.00"
    ann.post("/cashout/2/cancel")
    assert ann.balance() == "40.00"
    # bob cannot cancel ann's request.
    ann.post("/cashout", amount="10")
    assert "not your cash-out" in bob.post("/cashout/3/cancel").text
    assert ann.balance() == "30.00"


def test_a_whole_poker_night(table):
    banker, ann, bob = table
    r = ann.post("/games/new", name="Friday night", min_buy_in="20")
    code = re.search(r"/g/([A-Z0-9]{6})", str(r.url)).group(1)
    assert code in r.text

    # bob types the code in lower case with a dash.
    r = bob.post("/games/join", code=f"{code[:3].lower()}-{code[3:].lower()}")
    assert str(r.url).endswith(f"/g/{code}")
    assert "minimum buy-in is 20.00" in bob.post(f"/g/{code}/buy-in", amount="10").text
    bob.post(f"/g/{code}/buy-in", amount="20")
    ann.post(f"/g/{code}/buy-in", amount="20")
    bob.post(f"/g/{code}/buy-in", amount="30")  # rebuy
    assert bob.balance() == "50.00" and ann.balance() == "80.00"

    page = ann.http.get(f"/g/{code}").text
    assert 'data-pot="7000"' in page
    names = re.findall(r'<label>(\w+) <span class="muted">\(bought in', page)
    ids = dict(zip(names, re.findall(r'name="final_(\d+)"', page)))
    assert set(ids) == {"ann", "bob"}
    final = lambda **amounts: {f"final_{ids[n]}": v for n, v in amounts.items()}  # noqa: E731

    # bob is not the host: no settle form, and the server refuses him too.
    assert "data-settle" not in bob.http.get(f"/g/{code}").text
    assert "Only the host" in bob.post(f"/g/{code}/settle", **final(ann="70", bob="0")).text

    # A miscount is refused and nothing moves.
    r = ann.post(f"/g/{code}/settle", **final(ann="60", bob="0"))
    assert "Recount the chips" in r.text and ann.balance() == "80.00"

    r = ann.post(f"/g/{code}/settle", **final(ann="45.50", bob="24.50"))
    assert "Everyone has been paid" in r.text and "settled" in r.text
    assert "+25.50" in r.text and "-25.50" in r.text
    assert ann.balance() == "125.50" and bob.balance() == "74.50"

    # The game is over: no more buy-ins, no second payout.
    assert "closed" in bob.post(f"/g/{code}/buy-in", amount="20").text
    assert "already ended" in ann.post(f"/g/{code}/settle", **final(ann="45.50", bob="24.50")).text
    assert ann.balance() == "125.50"
    assert "Game payout" in ann.http.get("/history").text
    assert "do not add up" not in banker.http.get("/admin").text


def test_cancelled_game_refunds(table):
    banker, ann, bob = table
    r = ann.post("/games/new", name="Rained off", min_buy_in="20")
    code = re.search(r"/g/([A-Z0-9]{6})", str(r.url)).group(1)
    bob.post(f"/g/{code}/buy-in", amount="50")
    assert bob.balance() == "50.00"
    assert "Only the host" in bob.post(f"/g/{code}/cancel").text
    assert "refunded" in ann.post(f"/g/{code}/cancel").text
    assert bob.balance() == "100.00"


def test_unknown_game(table):
    banker, ann, bob = table
    assert ann.http.get("/g/NOPE22").status_code == 404
    assert "No game with that code" in ann.post("/games/join", code="NOPE22").text


def test_usernames_and_notes_are_escaped(app):
    banker = Player(app, "banker")
    banker.register()
    r = banker.post("/deposit", amount="5", note="<script>alert(1)</script>")
    assert "<script>alert(1)</script>" not in r.text
    assert "&lt;script&gt;" in r.text


# --- private games: you get in with a host's link ---------------------------


@pytest.fixture
def private_app(tmp_path):
    return create_app(Settings(str(tmp_path / "p.db"), "PLN", invite_code="", cookie_secure=False))


def new_game(host, name="Friday night"):
    r = host.post("/games/new", name=name, min_buy_in="20")
    return re.search(r"/g/([A-Z0-9]{6})", str(r.url)).group(1)


def test_strangers_cannot_sign_up(private_app):
    host = Player(private_app, "host")
    assert "Your balance" in host.register().text  # the first account (the banker) is let in
    stranger = Player(private_app, "stranger")
    page = stranger.http.get("/register")
    assert "private games" in page.text and 'name="username"' not in page.text
    assert stranger.register().status_code == 403
    assert stranger.register(link="/g/ZZZZZZ").status_code == 403  # a made-up link is no invitation
    assert stranger.post("/login", username="stranger", password="password1").status_code == 400


def test_a_game_link_is_the_invitation(private_app):
    host = Player(private_app, "host")
    host.register()
    code = new_game(host)
    page = host.http.get(f"/g/{code}").text
    assert f'value="http://testserver/g/{code}"' in page  # the link the host shares

    friend = Player(private_app, "friend")
    landing = friend.http.get(f"/g/{code}")  # opening the link while logged out
    assert str(landing.url).endswith(f"/login?next=/g/{code}")
    assert "invited to <strong>Friday night</strong>" in landing.text
    assert "invited to <strong>Friday night</strong>" in friend.http.get(f"/register?next=/g/{code}").text
    r = friend.register(link=f"/g/{code}")
    assert r.status_code == 200 and str(r.url).endswith(f"/g/{code}")  # straight into the game
    assert "Buy in" in r.text


def test_a_finished_game_link_no_longer_invites(private_app):
    host = Player(private_app, "host")
    host.register()
    code = new_game(host)
    host.post(f"/g/{code}/cancel")
    late = Player(private_app, "late")
    assert late.register(link=f"/g/{code}").status_code == 403


def test_game_link_skips_the_invite_code(tmp_path):
    app = create_app(Settings(str(tmp_path / "c.db"), "PLN", invite_code="felt", cookie_secure=False))
    host = Player(app, "host")
    host.register(invite="felt")
    code = new_game(host)
    assert Player(app, "nocode").register().status_code == 400
    assert Player(app, "linked").register(link=f"/g/{code}").status_code == 200


def test_existing_player_logs_in_through_the_link(private_app):
    host = Player(private_app, "host")
    host.register()
    code = new_game(host)
    friend = Player(private_app, "friend")
    friend.register(link=f"/g/{code}")
    friend.post("/logout")
    r = friend.post("/login", username="friend", password="password1", next=f"/g/{code}")
    assert str(r.url).endswith(f"/g/{code}")


def test_join_by_pasting_the_link(table):
    banker, ann, bob = table
    code = new_game(ann)
    for typed in (f"http://testserver/g/{code}", f"https://poker.example/g/{code}/", f"/g/{code.lower()}", code):
        assert str(bob.post("/games/join", code=typed).url).endswith(f"/g/{code}")
    assert "No game with that code or link" in bob.post("/games/join", code="http://testserver/g/NOPE22").text
