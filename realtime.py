"""Live (Socket.IO) side of SpinChat: matchmaking, signaling, chat, friends, reports."""

import base64
import json
import os
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque

from flask import request, session
from flask_socketio import ConnectionRefusedError

import config
import db
import matching
from extensions import socketio
from ratelimit import limiter
from utils import clean, client_ip, now_hm

MAX_MESSAGE_LEN = 500
REPORT_REASONS = {"nudity", "harassment", "underage", "spam", "other"}
REACTIONS = {"laugh", "heart", "up", "fire", "wave", "wow"}
SKIP_AVOID_SECONDS = 60       # don't re-match two people who just skipped each other
REPORT_AVOID_SECONDS = 3600
INVITE_TTL = 60

# All state is in memory and resets when the server restarts.
lock = threading.RLock()
conns = {}                       # sid -> {"ip", "uid", "username", "active", "profile"}
waiting = {}                     # sid -> matching.Entry (insertion order = arrival order)
partners = {}                    # sid -> partner sid
pair_chat = {}                   # (sid, sid) -> last few chat lines (only kept for reports)
friend_votes = {}                # (sid, sid) -> set of sids who asked to be friends
avoid = {}                       # (sid, sid) -> monotonic time until which they won't be re-matched
invites = {}                     # invite id -> dict
online_users = defaultdict(set)  # user id -> set of sids

_started = False


# ---------- helpers ----------
def to(sid, event, data=None):
    socketio.emit(event, data, to=sid)


def _key(a, b):
    return tuple(sorted((a, b)))


def broadcast_online():
    socketio.emit("online", len(conns))


def limited(event, limit, window, notify=True):
    """True (and tell the user) if they are doing `event` too often."""
    if limiter.allow(f"{request.sid}:{event}", limit, window):
        return False
    if notify:
        to(request.sid, "rate_limited", {"event": event})
    return True


def _unpair(sid, avoid_secs=0):
    """Break up a pair. Returns the former partner or None. Call with the lock held."""
    partner = partners.pop(sid, None)
    if partner is not None:
        partners.pop(partner, None)
        key = _key(sid, partner)
        pair_chat.pop(key, None)
        friend_votes.pop(key, None)
        if avoid_secs:
            avoid[key] = time.monotonic() + avoid_secs
    return partner


def is_avoided(a, b):
    until = avoid.get(_key(a.sid, b.sid))
    return until is not None and until > time.monotonic()


def user_status(uid):
    with lock:
        sids = online_users.get(uid, set())
        return {"online": bool(sids), "in_chat": any(conns.get(s, {}).get("active") for s in sids)}


def stats():
    with lock:
        return {"connected": len(conns), "waiting": len(waiting), "pairs": len(partners) // 2}


# ---------- matching ----------
def announce(a, b):
    shared = sorted(matching.shared_interests(a, b))
    initiator = a if a.since >= b.since else b   # the newcomer makes the WebRTC offer
    for me, other in ((a, b), (b, a)):
        to(me.sid, "matched", {
            "initiator": me is initiator,
            "mode": a.mode,
            "shared": shared,
            "partner": {"nick": other.nick, "country": other.country,
                        "account": other.uid is not None, "interests": sorted(other.interests)},
        })


def try_match():
    now = time.monotonic()
    pairs = []
    with lock:
        for a, b in matching.find_pairs(list(waiting.values()), now, is_avoided):
            if a.sid in waiting and b.sid in waiting:
                del waiting[a.sid]
                del waiting[b.sid]
                partners[a.sid] = b.sid
                partners[b.sid] = a.sid
                pairs.append((a, b))
    for a, b in pairs:
        announce(a, b)


def force_pair(sid_a, sid_b):
    """Put two specific people together (used when a friend invite is accepted)."""
    with lock:
        a, b = conns.get(sid_a), conns.get(sid_b)
        if not a or not b or not a["profile"] or not b["profile"]:
            return False
        if partners.get(sid_a) == sid_b:
            return True
        olds = [_unpair(sid_a), _unpair(sid_b)]
        waiting.pop(sid_a, None)
        waiting.pop(sid_b, None)
        partners[sid_a] = sid_b
        partners[sid_b] = sid_a
        ea, eb = a["profile"], b["profile"]
    for old in olds:
        if old is not None and old not in (sid_a, sid_b):
            to(old, "partner_left")
    announce(ea, eb)
    return True


def _loop():
    tick = 0
    while True:
        socketio.sleep(1)
        try:
            try_match()
            tick += 1
            if tick % 30 == 0:
                housekeeping()
            if tick % 3600 == 0:
                db.purge_old_shots(config.SHOT_RETENTION_DAYS)
        except Exception as exc:  # keep the loop alive no matter what
            print("[matcher] error:", exc)


def start_background():
    global _started
    with lock:
        if _started:
            return
        _started = True
    socketio.start_background_task(_loop)


def housekeeping():
    now = time.monotonic()
    with lock:
        for key in [k for k, until in avoid.items() if until <= now]:
            del avoid[key]
        for key in [k for k, inv in invites.items() if inv["expires"] <= now]:
            del invites[key]
    limiter.cleanup()


# ---------- bans ----------
def apply_ban(kind, value, reason, hours):
    """Record a ban and immediately remove anyone currently connected who matches it."""
    ban_id, expires = db.add_ban(kind, value, reason, hours)
    with lock:
        targets = [sid for sid, c in conns.items()
                   if (kind == "ip" and c["ip"] == value) or (kind == "user" and str(c["uid"]) == str(value))]
    for sid in targets:
        to(sid, "banned", {"reason": reason, "until": expires})
        try:
            socketio.server.disconnect(sid)
        except Exception:
            pass
    return ban_id


def maybe_auto_ban(reported_ip, reported_uid):
    since = time.time() - 86400
    if reported_ip and not db.active_ban(reported_ip, None):
        n = db.distinct_reporters_for_ip(reported_ip, since)
        if n >= config.AUTO_BAN_REPORTS:
            apply_ban("ip", reported_ip, f"Automatic: reported by {n} different people", config.AUTO_BAN_HOURS)
    if reported_uid is not None:
        already = db.active_ban("", reported_uid)
        if not already:
            n = db.distinct_reporters_for_user(reported_uid, since)
            if n >= config.AUTO_BAN_REPORTS:
                apply_ban("user", reported_uid, f"Automatic: reported by {n} different people", config.AUTO_BAN_HOURS)


# ---------- connection ----------
@socketio.on("connect")
def on_connect(auth=None):
    ip = client_ip(request.environ)
    if not limiter.allow(f"conn:{ip}", 60, 60):
        raise ConnectionRefusedError("rate_limited")
    uid = session.get("uid")
    user = db.get_user(uid) if uid else None
    ban = db.active_ban(ip, user["id"] if user else None)
    if ban:
        raise ConnectionRefusedError("banned", {"reason": ban["reason"] or "", "until": ban["expires_at"]})
    with lock:
        conns[request.sid] = {"ip": ip, "uid": user["id"] if user else None,
                              "username": user["username"] if user else None,
                              "active": False, "profile": None}
        if user:
            online_users[user["id"]].add(request.sid)
    start_background()
    broadcast_online()


@socketio.on("disconnect")
def on_disconnect(reason=None):
    sid = request.sid
    with lock:
        c = conns.pop(sid, None)
        waiting.pop(sid, None)
        old = _unpair(sid)
        if c and c["uid"] is not None:
            online_users[c["uid"]].discard(sid)
            if not online_users[c["uid"]]:
                del online_users[c["uid"]]
        for key in [k for k, inv in invites.items() if inv["from_sid"] == sid]:
            del invites[key]
    limiter.forget(f"{sid}:")
    if old is not None:
        to(old, "partner_left")
    broadcast_online()


# ---------- finding strangers ----------
@socketio.on("find")
def on_find(data=None):
    """Look for a stranger. Also used for 'Next': it drops the current partner first."""
    sid = request.sid
    if limited("find", 12, 20):
        return
    c = conns.get(sid)
    if not c:
        return
    entry = matching.make_entry(data, sid, c["uid"], c["username"], time.monotonic())
    with lock:
        old = _unpair(sid, SKIP_AVOID_SECONDS)
        waiting.pop(sid, None)
        c["active"] = True
        c["profile"] = entry
        waiting[sid] = entry
    if old is not None:
        to(old, "partner_left")
    try_match()


@socketio.on("stop")
def on_stop():
    sid = request.sid
    with lock:
        c = conns.get(sid)
        if c:
            c["active"] = False
        waiting.pop(sid, None)
        old = _unpair(sid)
    if old is not None:
        to(old, "partner_left")


# ---------- relaying between the two people ----------
@socketio.on("signal")
def on_signal(data):
    """Relay WebRTC connection details (offer/answer/ICE) to the current partner."""
    if limited("signal", 300, 10, notify=False) or not isinstance(data, dict):
        return
    partner = partners.get(request.sid)
    if partner is None:
        return
    payload = {k: data[k] for k in ("sdp", "candidate") if k in data}
    if payload:
        to(partner, "signal", payload)


@socketio.on("chat")
def on_chat(data):
    sid = request.sid
    if limited("chat", 6, 5):
        return
    partner = partners.get(sid)
    c = conns.get(sid)
    if partner is None or not c or not c["profile"] or not isinstance(data, dict):
        return
    text = clean(data.get("text"), MAX_MESSAGE_LEN)
    if not text:
        return
    me = c["profile"]
    msg = {"text": text, "time": now_hm(), "nick": me.nick, "country": me.country}
    pair_chat.setdefault(_key(sid, partner), deque(maxlen=12)).append((me.nick, text, msg["time"]))
    to(sid, "chat", {**msg, "mine": True})
    to(partner, "chat", {**msg, "mine": False})


@socketio.on("typing")
def on_typing(is_typing):
    if limited("typing", 30, 5, notify=False):
        return
    partner = partners.get(request.sid)
    if partner is not None:
        to(partner, "typing", bool(is_typing))


@socketio.on("reaction")
def on_reaction(data):
    if limited("reaction", 8, 5):
        return
    partner = partners.get(request.sid)
    emoji = data.get("emoji") if isinstance(data, dict) else None
    if partner is not None and emoji in REACTIONS:
        to(partner, "reaction", {"emoji": emoji})


# ---------- reports ----------
@socketio.on("report")
def on_report(data):
    """Save a report about the current partner. The return value goes back to the reporter."""
    sid = request.sid
    c = conns.get(sid)
    ip = c["ip"] if c else client_ip(request.environ)
    if limited("report", 3, 60, notify=False) or not limiter.allow(f"report-ip:{ip}", 10, 3600):
        return {"ok": False, "error": "You're reporting too fast. Please wait a bit."}
    partner = partners.get(sid)
    other = conns.get(partner) if partner else None
    if not c or not other:
        return {"ok": False, "error": "You're not connected to anyone right now."}
    data = data if isinstance(data, dict) else {}

    reason = data.get("reason") if data.get("reason") in REPORT_REASONS else "other"
    key = _key(sid, partner)

    chat = None
    if data.get("include_chat"):
        chat = [{"nick": n, "text": t, "time": ti} for n, t, ti in pair_chat.get(key, [])]

    shot = None
    image = data.get("shot")
    prefix = "data:image/jpeg;base64,"
    if isinstance(image, str) and image.startswith(prefix) and len(image) < 700_000:
        try:
            raw = base64.b64decode(image[len(prefix):], validate=True)
        except Exception:
            raw = b""
        if raw[:3] == b"\xff\xd8\xff" and len(raw) <= 500_000:
            shot = f"{uuid.uuid4().hex}.jpg"
            with open(os.path.join(config.SHOT_DIR, shot), "wb") as f:
                f.write(raw)

    reported_profile = other["profile"]
    db.add_report(reason, c["ip"], c["uid"], other["ip"], other["uid"],
                  reported_profile.nick if reported_profile else "", chat, shot)
    with lock:
        avoid[key] = time.monotonic() + REPORT_AVOID_SECONDS
    maybe_auto_ban(other["ip"], other["uid"])
    return {"ok": True}


# ---------- friends ----------
@socketio.on("friend_request")
def on_friend_request():
    """Press once to ask, and the other person presses (Accept) to agree."""
    sid = request.sid
    if limited("friend", 6, 30):
        return
    partner = partners.get(sid)
    me, other = conns.get(sid), conns.get(partner) if partner else None
    if not me or not other:
        return
    if me["uid"] is None:
        to(sid, "toast", {"text": "Log in or sign up first to add friends.", "kind": "info"})
        return
    if other["uid"] is None:
        to(sid, "toast", {"text": "This person doesn't have an account, so they can't be added.", "kind": "info"})
        return
    if db.are_friends(me["uid"], other["uid"]):
        to(sid, "toast", {"text": "You're already friends.", "kind": "info"})
        return
    key = _key(sid, partner)
    with lock:
        votes = friend_votes.setdefault(key, set())
        mutual = partner in votes
        if mutual:
            friend_votes.pop(key, None)
        else:
            votes.add(sid)
    if mutual:
        db.add_friendship(me["uid"], other["uid"])
        to(sid, "friend_added", {"username": other["username"]})
        to(partner, "friend_added", {"username": me["username"]})
    else:
        to(sid, "toast", {"text": "Friend request sent.", "kind": "ok"})
        to(partner, "friend_requested", {"nick": me["profile"].nick if me["profile"] else "Stranger"})


@socketio.on("invite")
def on_invite(data):
    """Invite an online friend to chat directly."""
    sid = request.sid
    if limited("invite", 6, 30):
        return
    me = conns.get(sid)
    name = clean(data.get("username"), 20) if isinstance(data, dict) else ""
    if not me or me["uid"] is None or not me["profile"]:
        return
    friend = db.get_user_by_name(name) if name else None
    if not friend or not db.are_friends(me["uid"], friend["id"]):
        to(sid, "toast", {"text": "You can only invite your friends.", "kind": "info"})
        return
    with lock:
        targets = [s for s in online_users.get(friend["id"], set()) if conns.get(s, {}).get("active")]
        invite_id = secrets.token_urlsafe(8)
        if targets:
            invites[invite_id] = {"from_sid": sid, "to_uid": friend["id"], "from_name": me["username"],
                                  "expires": time.monotonic() + INVITE_TTL}
    if not targets:
        to(sid, "toast", {"text": f"{friend['username']} isn't in a chat right now.", "kind": "info"})
        return
    for s in targets:
        to(s, "invite", {"id": invite_id, "from": me["username"]})
    to(sid, "toast", {"text": f"Invite sent to {friend['username']}.", "kind": "ok"})


@socketio.on("invite_response")
def on_invite_response(data):
    sid = request.sid
    me = conns.get(sid)
    if not me or not isinstance(data, dict):
        return
    with lock:
        inv = invites.get(data.get("id"))
        valid = inv and inv["to_uid"] == me["uid"] and inv["expires"] > time.monotonic()
        if valid:
            del invites[data["id"]]
    if not valid:
        to(sid, "toast", {"text": "That invite has expired.", "kind": "info"})
        return
    inviter = conns.get(inv["from_sid"])
    if not data.get("accept"):
        if inviter:
            to(inv["from_sid"], "toast", {"text": f"{me['username']} declined your invite.", "kind": "info"})
        return
    if not inviter or not inviter["profile"] or not me["profile"]:
        to(sid, "toast", {"text": "They've left.", "kind": "info"})
        return
    if inviter["profile"].mode != me["profile"].mode:
        for s in (sid, inv["from_sid"]):
            to(s, "toast", {"text": "You're in different modes (video vs text), so you can't be connected.",
                            "kind": "info"})
        return
    force_pair(inv["from_sid"], sid)
