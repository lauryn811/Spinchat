"""Matchmaking rules. Pure Python (no Flask, no sockets) so it is easy to test.

A person waiting for a stranger is an `Entry`. Two entries can be paired when:
  * they chose the same mode (video with video, text with text)
  * language filter: if someone ticked "only my language", the other speaks it too
  * gender filter: if someone is "looking for" a gender, the other declared that gender
  * interests: they share at least one interest, OR nobody has interests, OR somebody with
    interests has waited FALLBACK_SECONDS (so people are never stuck forever)
Among the people who fit, the one sharing the most interests wins.
"""

import re
from dataclasses import dataclass
from typing import Optional

FALLBACK_SECONDS = 6
MAX_INTERESTS = 5
_INTEREST_JUNK = re.compile(r"[^\w +#-]", re.UNICODE)


@dataclass
class Entry:
    sid: str
    uid: Optional[int]
    mode: str          # "video" | "text"
    nick: str
    country: str       # 2 letters, or ""
    interests: frozenset
    lang: str          # e.g. "en", or ""
    lang_only: bool
    gender: str        # "m" | "f" | "o" | "" (not said)
    looking: str       # "any" | "m" | "f" | "o"
    since: float       # time.monotonic() when this person started waiting


def _clean(text, limit):
    return " ".join(str(text or "").split())[:limit]


def make_entry(data, sid, uid, username, now):
    """Turn whatever the browser sent into a safe, validated Entry."""
    data = data if isinstance(data, dict) else {}
    mode = "text" if data.get("mode") == "text" else "video"
    nick = _clean(data.get("nick"), 20) or username or "Stranger"

    country = str(data.get("country") or "").upper()
    if not re.fullmatch(r"[A-Z]{2}", country):
        country = ""

    raw = data.get("interests") if isinstance(data.get("interests"), list) else []
    interests = []
    for item in raw:
        tag = _clean(_INTEREST_JUNK.sub("", str(item).lower()), 20)
        if tag and tag not in interests:
            interests.append(tag)
        if len(interests) >= MAX_INTERESTS:
            break

    lang = str(data.get("lang") or "").lower()
    if not re.fullmatch(r"[a-z]{2,3}", lang):
        lang = ""
    gender = data.get("gender") if data.get("gender") in ("m", "f", "o") else ""
    looking = data.get("looking") if data.get("looking") in ("m", "f", "o") else "any"

    return Entry(sid=sid, uid=uid, mode=mode, nick=nick, country=country,
                 interests=frozenset(interests), lang=lang, lang_only=bool(data.get("lang_only")),
                 gender=gender, looking=looking, since=now)


def shared_interests(a, b):
    return a.interests & b.interests


def compatible(a, b, now):
    if a.mode != b.mode:
        return False
    if a.lang_only and (not a.lang or a.lang != b.lang):
        return False
    if b.lang_only and (not b.lang or b.lang != a.lang):
        return False
    if a.looking != "any" and b.gender != a.looking:
        return False
    if b.looking != "any" and a.gender != b.looking:
        return False
    if shared_interests(a, b):
        return True
    if not a.interests and not b.interests:
        return True
    waited_a = now - a.since if a.interests else 0
    waited_b = now - b.since if b.interests else 0
    return max(waited_a, waited_b) >= FALLBACK_SECONDS


def find_pairs(entries, now, avoided=lambda a, b: False):
    """Pair people up. `entries` is in arrival order. Returns a list of (a, b)."""
    used = set()
    pairs = []
    for i, a in enumerate(entries):
        if a.sid in used:
            continue
        best, best_score = None, -1
        for b in entries[i + 1:]:
            if b.sid in used or avoided(a, b) or not compatible(a, b, now):
                continue
            score = len(shared_interests(a, b))
            if score > best_score:
                best, best_score = b, score
        if best is not None:
            used.update((a.sid, best.sid))
            pairs.append((a, best))
    return pairs
