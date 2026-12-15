"""Sites' answers kept between searches and across restarts: robots.txt and Workday boards'
country filters.

Both rarely change, and each is a request: a restarted server asked every Workday site for
both again (user's report 2026-12-15: about 120 more Workday requests in the first search
after a restart, at a pace Workday's bot check watches). Stored in `data/source_kept.json`
(git-ignored) with the time each answer was read; an answer past its age is asked again.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from src.core.config import Settings

FILE = "source_kept.json"
ROBOTS = "robots"
FACETS = "facets"
_lock = threading.Lock()
# data folder -> kind -> key -> [read at (epoch seconds), answer]
_kept: dict[Path, dict[str, dict[str, list[Any]]]] = {}


def _path(settings: Settings) -> Path:
    return settings.data_dir / FILE


def _loaded(settings: Settings) -> dict[str, dict[str, list[Any]]]:
    """This data folder's kept answers, read from disk the first time (caller holds `_lock`)."""
    path = _path(settings)
    if path not in _kept:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        _kept[path] = {
            kind: {k: v for k, v in rows.items() if isinstance(v, list) and len(v) == 2}
            for kind, rows in (data.items() if isinstance(data, dict) else ())
            if isinstance(rows, dict)
        }
    return _kept[path]


def _save(path: Path, data: dict[str, dict[str, list[Any]]]) -> None:
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)


def get(settings: Settings, kind: str, key: str, max_age_s: float) -> tuple[bool, Any]:
    """(True, answer) when `key`'s answer was read within `max_age_s`, else (False, None)."""
    with _lock:
        hit = _loaded(settings).get(kind, {}).get(key)
    if hit and time.time() - float(hit[0]) < max_age_s:
        return True, hit[1]
    return False, None


def put(settings: Settings, kind: str, key: str, answer: Any, max_age_s: float) -> None:
    """Keep `key`'s answer (JSON data) from now; answers of this kind past `max_age_s` go."""
    now = time.time()
    with _lock:
        data = _loaded(settings)
        rows = data.setdefault(kind, {})
        for old in [k for k, v in rows.items() if now - float(v[0]) >= max_age_s]:
            del rows[old]
        rows[key] = [now, answer]
        _save(_path(settings), data)


def forget(kind: str) -> None:
    """Drop every kept answer of `kind`, on disk too (tests; a site's answer changed)."""
    with _lock:
        for path, data in _kept.items():
            if data.pop(kind, None) is not None:
                _save(path, data)
