"""Sites that refused us, so what the app starts by itself leaves them alone for a while.

LinkedIn's logged-out pages answer "too many requests" (429/999) or ask to verify a human once
they have seen enough from one address, and asking again while refused only prolongs it (user's
report 2026-12-02: back-to-back searches met a refusal at the first request, waited out every
cooldown, and got nothing). A refusal that stands after a search's own waits, or a challenge
page, rests the site for a while; each refusal in a row rests it longer (`REST_STEPS_S`), and a
search the site answers resets that.

A search or recheck the user starts asks anyway (`on_hold`, user's report 2026-12-08: hours of
waiting made the app useless): one refused request per site tells it to stop. Only the automatic
follow-up, employers' feeds used as a shortcut and background checks (`Settings.keep_rests`) keep
the rest; so does Chrome, always, after a human check.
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
POSTINGS = "postings"  # "linkedin:postings": its postings rest, its search does not
REST_STEPS_S = (2 * 3600.0, 6 * 3600.0, 24 * 3600.0)
# At most 6 h for LinkedIn: a refusal one day must not cost the next day's search its job list.
LINKEDIN_STEPS_S = (2 * 3600.0, 6 * 3600.0)
# Workday's refusals are brief and come after few requests (2026-12-08: 5 refusals while 27 other
# boards answered in the same minutes, one of them the only board on its servers, unasked for a
# day). Resting them for 6 h, then 24 h, kept 30 more employers out of that search unasked.
WORKDAY_STEPS_S = (1800.0, 3600.0, 3 * 3600.0)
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
    until = _until(site, entry)
    if until <= now:
        return None
    reason = entry.get("reason") or "too many requests"
    return f"resting until {clock(until)} after it refused ({reason})"


def on_hold(settings: Settings, site: str) -> str | None:
    """`resting`, for work the app started by itself; None for what the user asked for."""
    return resting(settings, site) if settings.keep_rests else None


def _until(site: str, entry: dict[str, Any]) -> float:
    """When a recorded rest ends: never later than today's steps allow, so a rest saved under
    longer ones is shortened too."""
    steps = rest_steps(site)
    step = steps[min(max(int(entry.get("strikes") or 1), 1), len(steps)) - 1]
    return min(float(entry.get("until") or 0), float(entry.get("at") or 0) + step)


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
        if (until := _until(site, entry)) > now:
            return until  # already resting: one refusal, one step
        strikes = int(entry.get("strikes") or 0)
        steps = rest_steps(site)
        until = now + steps[min(strikes, len(steps) - 1)]
        data[site] = {"until": until, "strikes": strikes + 1, "at": now, "reason": reason[:120]}
        _save(settings, data)
    return until


def rest_steps(site: str) -> tuple[float, ...]:
    """How long `site` rests after each refusal in a row ("workday:wd5" as Workday,
    "linkedin:postings" as LinkedIn)."""
    steps = {"linkedin": LINKEDIN_STEPS_S, "workday": WORKDAY_STEPS_S}
    return steps.get(site.split(":")[0], REST_STEPS_S)


def answered(settings: Settings, site: str) -> None:
    """The site answered a whole search: the next refusal starts from the shortest rest."""
    with _lock:
        data = _load(settings)
        if data.pop(site, None) is not None:
            _save(settings, data)
