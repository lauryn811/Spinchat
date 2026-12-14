"""SpinChat: random video/text chat (Chatroulette style).

Flask serves the pages and the account/admin routes; Flask-SocketIO (see realtime.py)
does the matchmaking and passes WebRTC connection details between two browsers. The video
itself travels directly between the browsers.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta

from flask import (Flask, abort, flash, jsonify, make_response, redirect, render_template, request,
                   send_from_directory, session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import config
import db
from extensions import socketio
from ratelimit import limiter
from utils import client_ip

app = Flask(__name__)
app.config.update(
    SECRET_KEY=config.SECRET_KEY,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=config.COOKIE_SECURE,
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    MAX_CONTENT_LENGTH=1_000_000,
)

db.init()
socketio.init_app(app, async_mode="threading")
import realtime  # noqa: E402  (importing registers the socket event handlers)

if config.TRUST_PROXY:
    # Must wrap everything (including Socket.IO) so real visitor IPs and https are seen.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=config.PROXY_HOPS, x_proto=1, x_host=1)


# ---------- helpers ----------
def current_user():
    uid = session.get("uid")
    return db.get_user(uid) if uid else None


def ice_servers():
    """STUN always; TURN too if configured (needed on strict networks)."""
    servers = [{"urls": ["stun:stun.l.google.com:19302"]}]
    turn_url = os.environ.get("TURN_URL", "")
    urls = [u.strip() for u in turn_url.split(",") if u.strip()]
    if urls:
        secret = os.environ.get("TURN_SECRET")
        if secret:  # coturn "use-auth-secret": short-lived credentials, valid for a day
            username = f"{int(time.time()) + 86400}:spinchat"
            digest = hmac.new(secret.encode(), username.encode(), hashlib.sha1).digest()
            credential = base64.b64encode(digest).decode()
        else:
            username = os.environ.get("TURN_USERNAME", "")
            credential = os.environ.get("TURN_CREDENTIAL", "")
        servers.append({"urls": urls, "username": username, "credential": credential})
    return servers


def json_body():
    data = request.get_json(silent=True) if request.is_json else None
    if not isinstance(data, dict):
        abort(400)
    return data


@app.context_processor
def asset_version():
    def v(name):
        try:
            return int(os.path.getmtime(os.path.join(app.static_folder, name)))
        except OSError:
            return 0
    return {"asset_v": v}


@app.template_filter("ts")
def format_timestamp(value):
    return datetime.fromtimestamp(int(value)).strftime("%Y-%m-%d %H:%M")


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(self), fullscreen=(self)")
    return resp


# ---------- pages ----------
@app.route("/")
def index():
    user = current_user()
    boot = {
        "iceServers": ice_servers(),
        "googleEnabled": oauth is not None,
        "user": {"username": user["username"]} if user else None,
    }
    resp = make_response(render_template("index.html", boot=boot))
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------- accounts ----------
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,20}$")
_DUMMY_HASH = generate_password_hash("not-a-real-password")


@app.post("/api/register")
def api_register():
    ip = client_ip(request.environ)
    if not limiter.allow(f"register:{ip}", 10, 3600):
        return jsonify(error="Too many sign-ups from your network. Please try again later."), 429
    data = json_body()
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))
    if not USERNAME_RE.match(username):
        return jsonify(error="Username must be 3-20 letters, numbers or underscores."), 400
    if len(password) < 8:
        return jsonify(error="Password must be at least 8 characters."), 400
    try:
        uid = db.create_user(username, generate_password_hash(password))
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    session.clear()
    session["uid"] = uid
    session.permanent = True
    return jsonify(ok=True, username=username)


@app.post("/api/login")
def api_login():
    ip = client_ip(request.environ)
    if not limiter.allow(f"login:{ip}", 10, 300):
        return jsonify(error="Too many attempts. Please wait a few minutes."), 429
    data = json_body()
    user = db.get_user_by_name(str(data.get("username", "")).strip())
    password = str(data.get("password", ""))
    stored = user["password_hash"] if user and user["password_hash"] else _DUMMY_HASH
    ok = check_password_hash(stored, password) and user is not None and user["password_hash"]
    if not ok:
        return jsonify(error="Wrong username or password."), 401
    session.clear()
    session["uid"] = user["id"]
    session.permanent = True
    return jsonify(ok=True, username=user["username"])


@app.post("/api/logout")
def api_logout():
    session.clear()
    return jsonify(ok=True)


@app.get("/api/friends")
def api_friends():
    user = current_user()
    if not user:
        return jsonify(error="Please log in."), 401
    friends = [{"username": f["username"], **realtime.user_status(f["id"])} for f in db.friends_of(user["id"])]
    return jsonify(friends=friends)


@app.delete("/api/friends/<username>")
def api_remove_friend(username):
    user = current_user()
    if not user:
        return jsonify(error="Please log in."), 401
    other = db.get_user_by_name(username)
    if other:
        db.remove_friendship(user["id"], other["id"])
    return jsonify(ok=True)


# ---------- Google login (optional) ----------
def init_google():
    if not (config.GOOGLE_CLIENT_ID and config.GOOGLE_CLIENT_SECRET):
        return None
    try:
        from authlib.integrations.flask_client import OAuth
    except ImportError:
        print("Google login is configured but Authlib isn't installed (pip install Authlib requests).")
        return None
    client = OAuth(app)
    client.register(
        name="google",
        client_id=config.GOOGLE_CLIENT_ID,
        client_secret=config.GOOGLE_CLIENT_SECRET,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )
    return client


oauth = init_google()


@app.route("/auth/google")
def google_login():
    if oauth is None:
        abort(404)
    return oauth.google.authorize_redirect(url_for("google_callback", _external=True))


@app.route("/auth/google/callback")
def google_callback():
    if oauth is None:
        abort(404)
    try:
        token = oauth.google.authorize_access_token()
    except Exception:
        return redirect("/?login=failed")
    info = token.get("userinfo") or {}
    sub = info.get("sub")
    if not sub:
        return redirect("/?login=failed")
    user = db.get_user_by_google(sub)
    if user:
        uid = user["id"]
    else:
        base = re.sub(r"[^A-Za-z0-9_]", "", str(info.get("email", "user")).split("@")[0])[:14] or "user"
        uid = None
        for attempt in range(30):
            name = base if attempt == 0 else f"{base}{secrets.randbelow(10000)}"
            try:
                uid = db.create_user(name, None, sub)
                break
            except ValueError:
                continue
        if uid is None:
            return redirect("/?login=failed")
    session.clear()
    session["uid"] = uid
    session.permanent = True
    return redirect("/")


# ---------- admin ----------
def is_admin():
    return bool(session.get("admin"))


def csrf_ok():
    token = session.get("csrf", "")
    return bool(token) and hmac.compare_digest(request.form.get("csrf", ""), token)


def admin_post():
    """Common checks for admin form posts."""
    if not is_admin() or not csrf_ok():
        abort(403)


LOCAL_IPS = {"127.0.0.1", "::1", "localhost"}


def ban_with_guard(kind, value, reason, hours):
    if kind == "ip" and value in LOCAL_IPS:
        flash("That's a local address (127.0.0.1): banning it would lock out everyone on this computer, so it was skipped.")
        return False
    realtime.apply_ban(kind, value, reason, hours)
    return True


@app.get("/admin")
def admin():
    if not is_admin():
        return render_template("admin.html", logged_in=False)
    csrf = session.setdefault("csrf", secrets.token_urlsafe(16))
    reports = []
    for r in db.list_reports():
        item = dict(r)
        item["chat_lines"] = []
        if r["chat"]:
            try:
                item["chat_lines"] = json.loads(r["chat"])
            except ValueError:
                pass
        reports.append(item)
    resp = make_response(render_template(
        "admin.html", logged_in=True, csrf=csrf, reports=reports, bans=db.list_bans(),
        stats=realtime.stats(), now=int(time.time())))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/admin/login")
def admin_login():
    ip = client_ip(request.environ)
    if not limiter.allow(f"admin-login:{ip}", 5, 300):
        flash("Too many attempts. Wait a few minutes.")
        return redirect(url_for("admin"))
    password = request.form.get("password", "")
    if hmac.compare_digest(password.encode(), config.ADMIN_PASSWORD.encode()):
        session["admin"] = True
        session["csrf"] = secrets.token_urlsafe(16)
    else:
        flash("Wrong password.")
    return redirect(url_for("admin"))


@app.post("/admin/logout")
def admin_logout():
    admin_post()
    session.pop("admin", None)
    return redirect(url_for("admin"))


@app.post("/admin/ban")
def admin_ban():
    admin_post()
    kind = request.form.get("kind")
    value = request.form.get("value", "").strip()
    reason = request.form.get("reason", "").strip()[:200] or "Banned by admin"
    try:
        hours = int(request.form.get("hours", "0"))
    except ValueError:
        hours = 0
    if kind == "user":
        user = db.get_user_by_name(value)
        if not user:
            flash(f"No user named {value!r}.")
            return redirect(url_for("admin"))
        value = str(user["id"])
    elif kind != "ip" or not value:
        flash("Enter an IP address or a username.")
        return redirect(url_for("admin"))
    if ban_with_guard(kind, value, reason, max(0, hours)):
        flash("Ban added.")
    return redirect(url_for("admin"))


@app.post("/admin/unban/<int:ban_id>")
def admin_unban(ban_id):
    admin_post()
    db.remove_ban(ban_id)
    flash("Ban removed.")
    return redirect(url_for("admin"))


@app.post("/admin/report/<int:rid>/<action>")
def admin_report(rid, action):
    admin_post()
    report = db.get_report(rid)
    if not report:
        abort(404)
    hours = {"ban24": 24, "ban7d": 168, "banperm": 0}.get(action)
    if action == "dismiss":
        db.set_report_status(rid, "dismissed")
        db.clear_report_shot(rid)
        flash(f"Report #{rid} dismissed.")
    elif hours is not None:
        reason = f"Report #{rid}: {report['reason']}"
        did = False
        if report["reported_ip"]:
            did = ban_with_guard("ip", report["reported_ip"], reason, hours) or did
        if report["reported_user"] is not None:
            did = ban_with_guard("user", report["reported_user"], reason, hours) or did
        if did:
            db.set_report_status(rid, "actioned")
            flash(f"Banned the reported person (report #{rid}).")
    else:
        abort(400)
    return redirect(url_for("admin"))


@app.get("/admin/shots/<name>")
def admin_shot(name):
    if not is_admin():
        abort(403)
    if not re.fullmatch(r"[0-9a-f]{32}\.jpg", name):
        abort(404)
    resp = send_from_directory(config.SHOT_DIR, name, mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


# ---------- run ----------
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    run_args = {}
    scheme = "http"
    if os.environ.get("HTTPS") == "1":
        # Needed to use the camera from another device (phone) on your network.
        # Requires:  pip install cryptography
        run_args["ssl_context"] = "adhoc"
        scheme = "https"
    print(f"SpinChat running at {scheme}://localhost:{port}")
    print(f"Admin panel: {scheme}://localhost:{port}/admin")
    if config.ADMIN_PASSWORD_FROM_ENV:
        print("Admin password: (from the ADMIN_PASSWORD environment variable)")
    else:
        print(f"Admin password: {config.ADMIN_PASSWORD}   (saved in data/admin_password.txt)")
    socketio.run(
        app,
        host="0.0.0.0",
        port=port,
        debug=os.environ.get("FLASK_DEBUG", "1") == "1",
        allow_unsafe_werkzeug=True,
        **run_args,
    )
