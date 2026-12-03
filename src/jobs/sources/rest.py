"""Sites that refused us rest between searches, so the next search does not ask again.

LinkedIn's logged-out pages answer "too many requests" (429/999) or ask to verify a human once
they have seen enough from one address, and asking again while refused only prolongs it (user's
report 2026-12-02: back-to-back searches met a refusal at the first request, waited out every
cooldown, and got nothing). A refusal that stands after a search's own waits, or a challenge
page, rests the site for a while; each refusal in a row rests it longer (`REST_STEPS_S`), and a
search the site answers resets that. While it rests, its searches and postings are skipped with
the time it rejoins: the user can still paste a posting's text, and alert emails still arrive.
Stored in `data/site_rest.json` (git-ignored).
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from src.core.config import Settings

FILE = "site_rest.json"
REST_STEPS_S = (2 * 3600.0, 6 * 3600.0, 24 * 3600.0)
# LinkedIn and Workday remember a computer longer than 2 h (user's report 2026-12-03: a search
# 1 h 45 min after LinkedIn's refusal, and Workday's, was refused again at once).
LONG_REST_STEPS_S = (6 * 3600.0, 24 * 3600.0)
LONG_REST_SITES = frozenset({"linkedin", "workday"})
FORGET_AFTER_S = 48 * 3600.0  # refusals this far apart are not "in a row"
_lock = threading.Lock()


def site_of(host: str) -> str:
    """The site a host belongs to ("uk.linkedin.com" -> "linkedin"); else the host itself."""
    host = host.lower()
    for site in ("linkedin", "indeed"):
        if f"{site}." in host:
            return site
    return host


def _path(settings: Settings) -> Path:
    return settings.data_dir / FILE


def _load(settings: Settings) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(settings: Settings, data: dict[str, dict[str, Any]]) -> None:
    path = _path(settings)
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)


def resting(settings: Settings, site: str, now: float | None = None) -> str | None:
    """Why `site` is not to be asked now, with when it rejoins; None when it may be."""
    now = time.time() if now is None else now
    with _lock:
        entry = _load(settings).get(site) or {}
    until = float(entry.get("until") or 0)
    if until <= now:
        return None
    reason = entry.get("reason") or "too many requests"
    return f"resting until {clock(until)} after it refused ({reason})"


def clock(when: float) -> str:
    """A rejoin time as the user reads it ("Thu 12:10")."""
    return datetime.fromtimestamp(when).strftime("%a %H:%M")


def rest(settings: Settings, site: str, reason: str, now: float | None = None) -> float:
    """Rest `site` after a refusal that stood; returns when it rejoins."""
    now = time.time() if now is None else now
    with _lock:
        data = _load(settings)
        entry = data.get(site) or {}
        if now - float(entry.get("at") or 0) > FORGET_AFTER_S:
            entry = {}
        if float(entry.get("until") or 0) > now:
            return float(entry["until"])  # already resting: one refusal, one step
        strikes = int(entry.get("strikes") or 0)
        steps = rest_steps(site)
        until = now + steps[min(strikes, len(steps) - 1)]
        data[site] = {"until": until, "strikes": strikes + 1, "at": now, "reason": reason[:120]}
        _save(settings, data)
    return until


def rest_steps(site: str) -> tuple[float, ...]:
    """How long `site` rests after each refusal in a row ("linkedin:chrome" as LinkedIn,
    "workday:wd5" as Workday)."""
    return LONG_REST_STEPS_S if site.split(":")[0] in LONG_REST_SITES else REST_STEPS_S


def answered(settings: Settings, site: str) -> None:
    """The site answered a whole search: the next refusal starts from the shortest rest."""
    with _lock:
        data = _load(settings)
        if data.pop(site, None) is not None:
            _save(settings, data)
