"""Backend tests. Run from the project folder with:   python tests/test_backend.py

Uses a throwaway data folder, so it never touches your real database.
"""

import base64
import os
import re
import sys
import tempfile
import time
import traceback

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="spinchat-test-")
os.environ["ADMIN_PASSWORD"] = "test-admin-pw"
os.environ["AUTO_BAN_REPORTS"] = "3"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import db  # noqa: E402
import matching  # noqa: E402
import realtime  # noqa: E402
from app import app, ice_servers, socketio  # noqa: E402
from ratelimit import limiter  # noqa: E402

CLIENTS = []
_ip_counter = [0]


def new_ip():
    _ip_counter[0] += 1
    return f"198.51.100.{_ip_counter[0]}"


# Socket.IO's test client doesn't pass REMOTE_ADDR through, so the tests send the "visitor IP"
# in a header and teach the app to read it (only inside this test file).
realtime.client_ip = lambda environ: environ.get("HTTP_X_TEST_IP") or environ.get("REMOTE_ADDR") or "unknown"


def web(ip=None):
    http = app.test_client()
    http.test_ip = ip or new_ip()
    http.environ_base["REMOTE_ADDR"] = http.test_ip
    return http


def sock(http=None, ip=None):
    http = http or web(ip)
    client = socketio.test_client(app, flask_test_client=http, headers={"X-Test-Ip": ip or http.test_ip})
    CLIENTS.append(client)
    return client


SENT = []
_orig_to = realtime.to


def _spy_to(sid, event, data=None):
    SENT.append((sid, event, data))
    return _orig_to(sid, event, data)


realtime.to = _spy_to


def got(client):
    out = []
    for e in client.get_received():
        a = e["args"]
        if isinstance(a, list):
            a = a[0] if a else None
        out.append((e["name"], a))
    return out


def has(events, name, pred=lambda d: True):
    return any(n == name and pred(d) for n, d in events)


def register(http, name, password="correct horse"):
    r = http.post("/api/register", json={"username": name, "password": password})
    assert r.status_code == 200, r.get_json()


def video(**kw):
    return {"mode": "video", "nick": kw.pop("nick", "N"), **kw}


def reset():
    for c in CLIENTS:
        try:
            c.disconnect()
        except Exception:
            pass
    CLIENTS.clear()
    limiter._hits.clear()
    realtime.avoid.clear()
    realtime.invites.clear()
    with db.tx() as c:
        c.execute("DELETE FROM bans")
        c.execute("DELETE FROM reports")


# ======================= matching rules (pure) =======================
def entry(**kw):
    base = dict(sid="x", uid=None, mode="video", nick="n", country="", interests=frozenset(), lang="",
                lang_only=False, gender="", looking="any", since=0.0)
    base.update(kw)
    return matching.Entry(**base)


def test_make_entry_sanitises():
    e = matching.make_entry({"mode": "weird", "nick": "  <b>Bob</b>   the   great  and very long name ",
                             "country": "ke", "interests": ["Music!!", "music", "  Foot  Ball ", "x" * 50, 5, "a", "b", "c", "d"],
                             "lang": "EN", "gender": "zzz", "looking": "f"}, "s", None, None, 1.0)
    assert e.mode == "video" and len(e.nick) <= 20 and e.country == "KE" and e.lang == "en"
    assert e.gender == "" and e.looking == "f"
    assert "music" in e.interests and len(e.interests) == 5, e.interests
    assert all(len(t) <= 20 for t in e.interests)
    anon = matching.make_entry("garbage", "s", None, None, 0)
    assert anon.nick == "Stranger"
    named = matching.make_entry({}, "s", 1, "alice", 0)
    assert named.nick == "alice"


def test_compatibility_rules():
    a, b = entry(sid="a"), entry(sid="b")
    assert matching.compatible(a, b, 0)
    assert not matching.compatible(entry(mode="text"), entry(mode="video"), 0)
    # language
    assert not matching.compatible(entry(lang_only=True, lang="en"), entry(lang="sw"), 0)
    assert matching.compatible(entry(lang_only=True, lang="en"), entry(lang="en"), 0)
    assert not matching.compatible(entry(lang_only=True, lang=""), entry(lang=""), 0)
    assert not matching.compatible(entry(lang="en"), entry(lang_only=True, lang="sw"), 0)
    # gender
    assert not matching.compatible(entry(looking="f"), entry(gender="m"), 0)
    assert not matching.compatible(entry(looking="f"), entry(gender=""), 0)
    assert matching.compatible(entry(looking="f"), entry(gender="f"), 0)
    assert not matching.compatible(entry(gender="m"), entry(looking="f"), 0)
    # interests: shared -> yes; none shared -> only after the fallback wait
    x = entry(interests=frozenset({"music"}), since=0)
    y = entry(interests=frozenset({"music", "art"}), since=0)
    z = entry(interests=frozenset({"sport"}), since=0)
    assert matching.compatible(x, y, 0)
    assert not matching.compatible(x, z, 1)
    assert matching.compatible(x, z, matching.FALLBACK_SECONDS + 1)
    assert not matching.compatible(x, entry(since=0), 1)        # interests vs none: wait first
    assert matching.compatible(x, entry(since=0), matching.FALLBACK_SECONDS + 1)


def test_best_shared_interest_wins():
    a = entry(sid="a", interests=frozenset({"music", "art"}), since=0)
    b = entry(sid="b", interests=frozenset({"music"}), since=1)
    c = entry(sid="c", interests=frozenset({"music", "art"}), since=2)
    pairs = matching.find_pairs([a, b, c], 3)
    assert len(pairs) == 1 and {pairs[0][0].sid, pairs[0][1].sid} == {"a", "c"}, pairs


# ======================= accounts =======================
def test_accounts():
    http = web()
    assert http.post("/api/register", data="x").status_code == 400            # must be JSON
    assert http.post("/api/register", json={"username": "a!", "password": "longenough"}).status_code == 400
    assert http.post("/api/register", json={"username": "okname", "password": "short"}).status_code == 400
    register(http, "Alice_01")
    r = web().post("/api/register", json={"username": "alice_01", "password": "longenough"})
    assert r.status_code == 409, "usernames should be case-insensitively unique"
    assert http.get("/api/friends").status_code == 200                           # logged in by register
    http.post("/api/logout", json={})
    assert http.get("/api/friends").status_code == 401
    assert http.post("/api/login", json={"username": "alice_01", "password": "nope nope"}).status_code == 401
    assert http.post("/api/login", json={"username": "ALICE_01", "password": "correct horse"}).status_code == 200
    stored = db.get_user_by_name("alice_01")["password_hash"]
    assert "correct horse" not in stored and stored.count("$") >= 2            # hashed
    # login throttling
    h = web()
    codes = [h.post("/api/login", json={"username": "alice_01", "password": "bad"}).status_code for _ in range(12)]
    assert 429 in codes, codes
    # the page itself
    assert b"SpinChat" in web().get("/").data


def test_google_routes_disabled_without_keys():
    assert web().get("/auth/google").status_code == 404
    assert web().get("/auth/google/callback").status_code == 404


def test_ice_servers():
    os.environ.pop("TURN_URL", None)
    assert len(ice_servers()) == 1
    os.environ.update(TURN_URL="turn:t.example.com:3478,turns:t.example.com:5349", TURN_USERNAME="u", TURN_CREDENTIAL="p")
    turn = ice_servers()[1]
    assert turn["urls"] == ["turn:t.example.com:3478", "turns:t.example.com:5349"]
    assert (turn["username"], turn["credential"]) == ("u", "p")
    os.environ["TURN_SECRET"] = "s3cret"
    turn = ice_servers()[1]
    assert re.fullmatch(r"\d+:spinchat", turn["username"]) and len(turn["credential"]) == 28
    for k in ("TURN_URL", "TURN_USERNAME", "TURN_CREDENTIAL", "TURN_SECRET"):
        os.environ.pop(k, None)


# ======================= matchmaking over sockets =======================
def test_interest_matching_and_fallback():
    u1, u2, u3 = sock(), sock(), sock()
    for c in (u1, u2, u3):
        got(c)
    u1.emit("find", video(interests=["music"]))
    u2.emit("find", video(interests=["sports"]))
    assert not has(got(u1), "matched") and not has(got(u2), "matched"), "should wait for shared interest"
    u3.emit("find", video(interests=["Music"]))
    e1, e3, e2 = got(u1), got(u3), got(u2)
    assert has(e1, "matched", lambda d: d["shared"] == ["music"]), e1
    assert has(e3, "matched", lambda d: d["shared"] == ["music"]), e3
    assert not has(e2, "matched")
    # u2 has now waited long enough: a stranger without interests can be matched
    u4 = sock(); got(u4)
    sid2 = [s for s, en in realtime.waiting.items() if en.nick == "N" and en.interests == frozenset({"sports"})][0]
    realtime.waiting[sid2].since -= matching.FALLBACK_SECONDS + 1
    u4.emit("find", video())
    realtime.try_match()
    assert has(got(u2), "matched") and has(got(u4), "matched")


def test_modes_languages_genders():
    t1, v1 = sock(), sock()
    t1.emit("find", {"mode": "text"}); v1.emit("find", {"mode": "video"})
    assert not has(got(t1), "matched") and not has(got(v1), "matched"), "text and video must not mix"
    t2 = sock(); t2.emit("find", {"mode": "text"})
    m = got(t2)
    assert has(m, "matched", lambda d: d["mode"] == "text"), m
    reset()

    en, sw, en2 = sock(), sock(), sock()
    en.emit("find", video(lang="en", lang_only=True))
    sw.emit("find", video(lang="sw"))
    assert not has(got(en), "matched"), "language filter ignored"
    en2.emit("find", video(lang="en"))
    assert has(got(en), "matched") and has(got(en2), "matched")
    reset()

    f, m1, f2 = sock(), sock(), sock()
    f.emit("find", video(gender="f", looking="f"))
    m1.emit("find", video(gender="m"))
    assert not has(got(f), "matched"), "gender filter ignored"
    f2.emit("find", video(gender="f", looking="any"))
    assert has(got(f), "matched") and has(got(f2), "matched")


def test_next_avoids_rematching_the_same_person():
    a, b = sock(), sock()
    a.emit("find", video()); b.emit("find", video())
    assert has(got(a), "matched") and has(got(b), "matched")
    a.emit("find", video())
    assert has(got(b), "partner_left")
    b.emit("find", video())
    realtime.try_match()
    assert not has(got(a), "matched") and not has(got(b), "matched"), "re-matched straight away"
    c = sock(); c.emit("find", video())
    assert has(got(c), "matched")


def test_relay_chat_typing_reaction():
    a, b, c = sock(), sock(), sock()
    a.emit("find", video(nick="Ann", country="ke")); b.emit("find", video(nick="Bob"))
    got(a); got(b); got(c)
    a.emit("signal", {"sdp": {"type": "offer"}, "evil": 1})
    assert [d for n, d in got(b) if n == "signal"] == [{"sdp": {"type": "offer"}}]
    assert not has(got(c), "signal")
    a.emit("chat", {"text": "  <b>hi</b> "})
    ea, eb = got(a), got(b)
    assert has(ea, "chat", lambda d: d["mine"] and d["text"] == "<b>hi</b>" and d["nick"] == "Ann" and d["country"] == "KE"), ea
    assert has(eb, "chat", lambda d: not d["mine"])
    a.emit("typing", True)
    assert [d for n, d in got(b) if n == "typing"] == [True]
    a.emit("reaction", {"emoji": "heart"}); a.emit("reaction", {"emoji": "<script>"})
    assert [d for n, d in got(b) if n == "reaction"] == [{"emoji": "heart"}]
    assert not has(got(c), "chat") and not has(got(c), "reaction")


def test_rate_limits():
    a, b = sock(), sock()
    a.emit("find", video()); b.emit("find", video())
    got(a); got(b)
    for i in range(9):
        a.emit("chat", {"text": f"spam {i}"})
    ea, eb = got(a), got(b)
    assert has(ea, "rate_limited", lambda d: d["event"] == "chat"), "no rate limit notice"
    assert sum(1 for n, _ in eb if n == "chat") == 6, "server should drop messages over the limit"
    f = sock()
    for _ in range(15):
        f.emit("find", video())
    assert has(got(f), "rate_limited", lambda d: d["event"] == "find")


def test_online_counter():
    got_events = []
    a = sock(); got(a)
    b = sock()
    assert has(got(a), "online", lambda n: n == 2)
    b.disconnect()
    assert has(got(a), "online", lambda n: n == 1)


# ======================= friends and invites =======================
def make_user(name):
    http = web()
    register(http, name)
    return http


def test_friend_flow():
    h1, h2, h3 = make_user("friend_one"), make_user("friend_two"), web()
    u1, u2, guest = sock(h1), sock(h2), sock(h3)
    u1.emit("find", {"mode": "text", "nick": "One"}); u2.emit("find", {"mode": "text", "nick": "Two"})
    assert has(got(u1), "matched", lambda d: d["partner"]["account"] is True)
    got(u2)
    u1.emit("friend_request")
    assert has(got(u1), "toast", lambda d: "sent" in d["text"])
    assert has(got(u2), "friend_requested", lambda d: d["nick"] == "One")
    assert not db.are_friends(db.get_user_by_name("friend_one")["id"], db.get_user_by_name("friend_two")["id"])
    u2.emit("friend_request")
    assert has(got(u2), "friend_added", lambda d: d["username"] == "friend_one")
    assert has(got(u1), "friend_added", lambda d: d["username"] == "friend_two")
    uid1, uid2 = db.get_user_by_name("friend_one")["id"], db.get_user_by_name("friend_two")["id"]
    assert db.are_friends(uid1, uid2) and db.are_friends(uid2, uid1)
    friends = h1.get("/api/friends").get_json()["friends"]
    assert friends == [{"username": "friend_two", "online": True, "in_chat": True}], friends
    u1.emit("friend_request")
    assert has(got(u1), "toast", lambda d: "already" in d["text"])
    # guests can't add / be added
    u1.emit("find", {"mode": "text"}); got(u2)
    guest.emit("find", {"mode": "text"})
    got(guest)
    got(u1)
    guest.emit("friend_request")
    assert has(got(guest), "toast", lambda d: "Log in" in d["text"])
    u1.emit("friend_request")
    assert has(got(u1), "toast", lambda d: "doesn't have an account" in d["text"])
    # removing
    assert h1.delete("/api/friends/friend_two").status_code == 200
    assert not db.are_friends(uid1, uid2)


def test_friend_invite():
    h1, h2 = make_user("invite_a"), make_user("invite_b")
    a, b, x, y = sock(h1), sock(h2), sock(), sock()
    # a and b are friends
    db.add_friendship(db.get_user_by_name("invite_a")["id"], db.get_user_by_name("invite_b")["id"])
    a.emit("find", {"mode": "text"}); x.emit("find", {"mode": "text"})     # a chats with x
    b.emit("find", {"mode": "text"}); y.emit("find", {"mode": "text"})     # b chats with y
    for c in (a, b, x, y):
        got(c)
    a.emit("invite", {"username": "invite_b"})
    inv = [d for n, d in got(b) if n == "invite"]
    assert len(inv) == 1 and inv[0]["from"] == "invite_a", inv
    got(a)
    b.emit("invite_response", {"id": inv[0]["id"], "accept": True})
    ea, eb, ex, ey = got(a), got(b), got(x), got(y)
    assert has(ea, "matched") and has(eb, "matched"), (ea, eb)
    assert has(ex, "partner_left") and has(ey, "partner_left")
    # an invite can't be reused, and strangers can't be invited
    b.emit("invite_response", {"id": inv[0]["id"], "accept": True})
    assert has(got(b), "toast", lambda d: "expired" in d["text"])
    a.emit("invite", {"username": "nobody_here"})
    assert has(got(a), "toast", lambda d: "only invite your friends" in d["text"])


# ======================= reports, bans, admin =======================
FAKE_JPEG = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 100 + b"\xff\xd9").decode()


def test_report_saves_evidence():
    ipa, ipb = new_ip(), new_ip()
    a, b = sock(ip=ipa), sock(ip=ipb)
    a.emit("find", video(nick="Reporter")); b.emit("find", video(nick="Bad<b>Guy"))
    got(a); got(b)
    b.emit("chat", {"text": "something rude"})
    ack = a.emit("report", {"reason": "harassment", "include_chat": True, "shot": FAKE_JPEG}, callback=True)
    assert ack == {"ok": True}, ack
    rows = db.list_reports()
    assert len(rows) == 1
    r = rows[0]
    assert (r["reason"], r["reported_ip"], r["reporter_ip"], r["reported_nick"]) == ("harassment", ipb, ipa, "Bad<b>Guy")
    assert "something rude" in r["chat"]
    path = os.path.join(config.SHOT_DIR, r["shot"])
    assert open(path, "rb").read(3) == b"\xff\xd8\xff"
    # no consent -> nothing attached; junk image rejected
    a.emit("find", video()); b.emit("find", video())
    realtime.avoid.clear(); realtime.try_match()
    got(a); got(b)
    ack = a.emit("report", {"reason": "weird", "include_chat": False, "shot": "data:image/jpeg;base64,AAAA"}, callback=True)
    assert ack == {"ok": True}
    newest = db.list_reports()[0]
    assert newest["reason"] == "other" and newest["shot"] is None and newest["chat"] is None
    # reporting when alone
    c = sock()
    assert c.emit("report", {"reason": "spam"}, callback=True)["ok"] is False


def test_auto_ban_after_three_reporters():
    target_ip = new_ip()
    target = sock(ip=target_ip)
    target.emit("find", video(nick="Troll"))
    for i in range(3):
        r = sock(ip=new_ip())
        r.emit("find", video()); got(r)
        assert has(got(target), "matched"), f"target not matched on round {i}"
        ack = r.emit("report", {"reason": "nudity"}, callback=True)
        assert ack["ok"]
        if i < 2:
            assert not db.active_ban(target_ip), "banned too early"
            target.emit("find", video(nick="Troll"))
    assert db.active_ban(target_ip), "no automatic ban"
    assert any(ev == "banned" for _, ev, _ in SENT), "banned user wasn't told"
    assert not target.is_connected(), "banned user was not disconnected"
    refused = sock(ip=target_ip)
    assert not refused.is_connected(), "banned IP could reconnect"
    # one person reporting the same user three times is NOT enough
    reset()
    ip2 = new_ip()
    t2, rep = sock(ip=ip2), sock(ip=new_ip())
    for _ in range(4):
        t2.emit("find", video()); rep.emit("find", video())
        realtime.avoid.clear(); realtime.try_match()
        got(t2); got(rep)
        rep.emit("report", {"reason": "spam"}, callback=True)
        limiter._hits.clear()
    assert not db.active_ban(ip2), "one reporter must not be able to ban someone"


def test_user_ban_blocks_account_everywhere():
    h = make_user("troublemaker")
    uid = db.get_user_by_name("troublemaker")["id"]
    s = sock(h)
    assert s.is_connected()
    del SENT[:]
    realtime.apply_ban("user", uid, "test", 1)
    assert any(ev == "banned" for _, ev, _ in SENT), "banned user wasn't told"
    assert not s.is_connected()
    again = sock(h)                                    # same cookies, different socket
    assert not again.is_connected()
    other_device = sock()                              # another guest is fine
    assert other_device.is_connected()


def admin_login(http):
    r = http.post("/admin/login", data={"password": "test-admin-pw"})
    assert r.status_code == 302
    page = http.get("/admin")
    token = re.search(r'name="csrf" value="([^"]+)"', page.get_data(as_text=True)).group(1)
    return token


def test_admin_panel():
    anon = web()
    assert b"Admin password" in anon.get("/admin").data
    assert anon.post("/admin/ban", data={"kind": "ip", "value": "1.2.3.4"}).status_code == 403
    assert anon.get("/admin/shots/" + "a" * 32 + ".jpg").status_code == 403
    bad = web()
    bad.post("/admin/login", data={"password": "wrong"})
    assert b"Admin password" in bad.get("/admin").data

    adm = web()
    token = admin_login(adm)
    assert adm.post("/admin/ban", data={"kind": "ip", "value": "203.0.113.5"}).status_code == 403      # no CSRF token
    # manual IP ban, then unban
    adm.post("/admin/ban", data={"csrf": token, "kind": "ip", "value": "203.0.113.5", "hours": "24", "reason": "t"})
    assert db.active_ban("203.0.113.5")
    ban_id = db.active_ban("203.0.113.5")["id"]
    assert not sock(ip="203.0.113.5").is_connected()
    adm.post(f"/admin/unban/{ban_id}", data={"csrf": token})
    assert not db.active_ban("203.0.113.5") and sock(ip="203.0.113.5").is_connected()
    # banning your own machine is refused
    adm.post("/admin/ban", data={"csrf": token, "kind": "ip", "value": "127.0.0.1", "hours": "0"})
    assert not db.active_ban("127.0.0.1")
    # ban by username
    make_user("baduser")
    adm.post("/admin/ban", data={"csrf": token, "kind": "user", "value": "baduser", "hours": "0", "reason": "x"})
    assert db.active_ban("", db.get_user_by_name("baduser")["id"])
    # report page with evidence, then ban-from-report and dismiss
    ipb = new_ip()
    a, b = sock(ip=new_ip()), sock(ip=ipb)
    a.emit("find", video()); b.emit("find", video(nick="<script>alert(1)</script>"))
    got(a); got(b); b.emit("chat", {"text": "<img src=x onerror=alert(1)>"})
    a.emit("report", {"reason": "spam", "include_chat": True, "shot": FAKE_JPEG}, callback=True)
    html = adm.get("/admin").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in html and "<img src=x" not in html, "admin page is not escaping"
    assert "&lt;script&gt;" in html
    rid = db.list_reports()[0]["id"]
    shot = db.list_reports()[0]["shot"]
    assert adm.get(f"/admin/shots/{shot}").status_code == 200
    assert adm.get("/admin/shots/../app.py").status_code == 404
    adm.post(f"/admin/report/{rid}/ban24", data={"csrf": token})
    assert db.active_ban(ipb) and db.get_report(rid)["status"] == "actioned"
    adm.post(f"/admin/report/{rid}/dismiss", data={"csrf": token})
    assert db.get_report(rid)["shot"] is None and not os.path.exists(os.path.join(config.SHOT_DIR, shot))
    # logging out
    adm.post("/admin/logout", data={"csrf": token})
    assert b"Admin password" in adm.get("/admin").data


def test_old_screenshots_are_purged():
    name = "b" * 32 + ".jpg"
    path = os.path.join(config.SHOT_DIR, name)
    open(path, "wb").write(b"\xff\xd8\xff")
    old = time.time() - 40 * 86400
    os.utime(path, (old, old))
    assert name in db.purge_old_shots(30) and not os.path.exists(path)


# ======================= runner =======================
if __name__ == "__main__":
    failures = 0
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        reset()
        try:
            fn()
            print(f"PASS  {name}")
        except Exception:
            failures += 1
            print(f"FAIL  {name}")
            traceback.print_exc()
    reset()
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    sys.exit(1 if failures else 0)
