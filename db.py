"""SQLite storage: accounts, friends, bans and reports."""

import json
import os
import sqlite3
import time
from contextlib import contextmanager

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password_hash TEXT,
  google_sub TEXT UNIQUE,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS friends (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  friend_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (user_id, friend_id)
);
CREATE TABLE IF NOT EXISTS bans (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK (kind IN ('ip', 'user')),
  value TEXT NOT NULL,
  reason TEXT,
  created_at INTEGER NOT NULL,
  expires_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_bans_lookup ON bans(kind, value);
CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at INTEGER NOT NULL,
  reason TEXT NOT NULL,
  reporter_ip TEXT,
  reporter_user INTEGER,
  reported_ip TEXT,
  reported_user INTEGER,
  reported_nick TEXT,
  chat TEXT,
  shot TEXT,
  status TEXT NOT NULL DEFAULT 'open'
);
"""


@contextmanager
def tx():
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init():
    with tx() as c:
        c.execute("PRAGMA journal_mode = WAL")
        c.executescript(SCHEMA)


# ---------- users ----------
def create_user(username, password_hash=None, google_sub=None):
    with tx() as c:
        try:
            cur = c.execute(
                "INSERT INTO users (username, password_hash, google_sub, created_at) VALUES (?, ?, ?, ?)",
                (username, password_hash, google_sub, int(time.time())),
            )
        except sqlite3.IntegrityError:
            raise ValueError("That username is already taken.")
        return cur.lastrowid


def get_user(uid):
    with tx() as c:
        return c.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()


def get_user_by_name(username):
    with tx() as c:
        return c.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()


def get_user_by_google(sub):
    with tx() as c:
        return c.execute("SELECT * FROM users WHERE google_sub = ?", (sub,)).fetchone()


# ---------- friends ----------
def add_friendship(a, b):
    now = int(time.time())
    with tx() as c:
        c.execute("INSERT OR IGNORE INTO friends VALUES (?, ?, ?)", (a, b, now))
        c.execute("INSERT OR IGNORE INTO friends VALUES (?, ?, ?)", (b, a, now))


def remove_friendship(a, b):
    with tx() as c:
        c.execute("DELETE FROM friends WHERE (user_id = ? AND friend_id = ?) OR (user_id = ? AND friend_id = ?)",
                  (a, b, b, a))


def are_friends(a, b):
    with tx() as c:
        return c.execute("SELECT 1 FROM friends WHERE user_id = ? AND friend_id = ?", (a, b)).fetchone() is not None


def friends_of(uid):
    with tx() as c:
        return c.execute(
            "SELECT u.id, u.username FROM friends f JOIN users u ON u.id = f.friend_id "
            "WHERE f.user_id = ? ORDER BY u.username COLLATE NOCASE", (uid,)).fetchall()


# ---------- bans ----------
def active_ban(ip, uid=None):
    now = int(time.time())
    with tx() as c:
        return c.execute(
            "SELECT * FROM bans WHERE ((kind = 'ip' AND value = ?) OR (kind = 'user' AND value = ?)) "
            "AND (expires_at IS NULL OR expires_at > ?) ORDER BY id DESC LIMIT 1",
            (ip or "", str(uid) if uid is not None else "", now)).fetchone()


def add_ban(kind, value, reason, hours):
    """hours = 0 means permanent."""
    now = int(time.time())
    expires = int(now + hours * 3600) if hours else None
    with tx() as c:
        cur = c.execute("INSERT INTO bans (kind, value, reason, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                        (kind, str(value), reason, now, expires))
        return cur.lastrowid, expires


def list_bans():
    now = int(time.time())
    with tx() as c:
        return c.execute(
            "SELECT b.*, u.username AS username FROM bans b LEFT JOIN users u "
            "ON b.kind = 'user' AND CAST(u.id AS TEXT) = b.value "
            "WHERE b.expires_at IS NULL OR b.expires_at > ? ORDER BY b.id DESC", (now,)).fetchall()


def remove_ban(ban_id):
    with tx() as c:
        c.execute("DELETE FROM bans WHERE id = ?", (ban_id,))


# ---------- reports ----------
def add_report(reason, reporter_ip, reporter_user, reported_ip, reported_user, reported_nick, chat, shot):
    with tx() as c:
        cur = c.execute(
            "INSERT INTO reports (created_at, reason, reporter_ip, reporter_user, reported_ip, reported_user, "
            "reported_nick, chat, shot) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (int(time.time()), reason, reporter_ip, reporter_user, reported_ip, reported_user, reported_nick,
             json.dumps(chat) if chat else None, shot))
        return cur.lastrowid


def list_reports(status=None, limit=200):
    with tx() as c:
        sql = ("SELECT r.*, u.username AS reported_username FROM reports r "
               "LEFT JOIN users u ON u.id = r.reported_user ")
        args = []
        if status:
            sql += "WHERE r.status = ? "
            args.append(status)
        sql += "ORDER BY r.id DESC LIMIT ?"
        args.append(limit)
        return c.execute(sql, args).fetchall()


def get_report(rid):
    with tx() as c:
        return c.execute("SELECT * FROM reports WHERE id = ?", (rid,)).fetchone()


def set_report_status(rid, status):
    with tx() as c:
        c.execute("UPDATE reports SET status = ? WHERE id = ?", (status, rid))


def clear_report_shot(rid):
    """Delete the screenshot file (if any) and forget it."""
    report = get_report(rid)
    if report and report["shot"]:
        try:
            os.remove(os.path.join(config.SHOT_DIR, report["shot"]))
        except OSError:
            pass
        with tx() as c:
            c.execute("UPDATE reports SET shot = NULL WHERE id = ?", (rid,))


def distinct_reporters_for_ip(ip, since):
    with tx() as c:
        row = c.execute(
            "SELECT COUNT(DISTINCT reporter_ip) AS n FROM reports "
            "WHERE reported_ip = ? AND reporter_ip != reported_ip AND created_at >= ?", (ip, since)).fetchone()
        return row["n"]


def distinct_reporters_for_user(uid, since):
    with tx() as c:
        row = c.execute(
            "SELECT COUNT(DISTINCT reporter_ip) AS n FROM reports "
            "WHERE reported_user = ? AND reporter_ip != COALESCE(reported_ip, '') AND created_at >= ?",
            (uid, since)).fetchone()
        return row["n"]


def purge_old_shots(days):
    """Delete screenshots older than `days` days (privacy: don't keep them forever)."""
    cutoff = time.time() - days * 86400
    removed = []
    try:
        names = os.listdir(config.SHOT_DIR)
    except OSError:
        return removed
    for name in names:
        path = os.path.join(config.SHOT_DIR, name)
        try:
            if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed.append(name)
        except OSError:
            pass
    if removed:
        with tx() as c:
            c.executemany("UPDATE reports SET shot = NULL WHERE shot = ?", [(n,) for n in removed])
    return removed
