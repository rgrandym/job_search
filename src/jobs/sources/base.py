"""Shared plumbing for job sources: polite HTTP, robots.txt, HTML/JSON-LD parsing.

Source rules (documented in CLAUDE.md; this is a personal job-search tool):
- Official APIs, public ATS feeds, and public job pages that need no login.
- Rate-limit every host. Careers sites and directories are read within their robots.txt;
  LinkedIn's public job search is read slowly, capped, and without robots.txt.
- No logins, no CAPTCHA/anti-bot circumvention, no proxies to evade blocks.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from src.core.config import Settings, get_settings
from src.core.llm.calls import abort_scope, call_group, is_cancelled, make_abortable
from src.cv.models import WorkArrangement
from src.jobs.models import JobPosting
from src.jobs.sources import kept
from src.tools.search_tools import field_term, tokenize, without_level


class SourceError(RuntimeError):
    """A source could not be queried (missing key, HTTP error, disallowed by robots.txt)."""


#: Marks an error as the host being down rather than the source being broken. The report reads
#: it (`search_service._source_report`) to call the source skipped instead of failed.
UNAVAILABLE_PREFIX = "site unavailable"


class SiteUnavailable(SourceError):
    """The host answered, but with a maintenance page instead of results: nothing to fix here
    and nothing to retry now (jobs.ac.uk, 2026-11-23: a site rebuild behind CloudFront 500s;
    NHS Jobs, 2026-11-26: a "planned downtime" page served 200 for every URL)."""


_MAINTENANCE_RE = re.compile(
    r"currently unavailable|temporarily unavailable|under (?:going )?maintenance"
    r"|down for maintenance|scheduled maintenance|back (?:again )?soon"
    r"|site is being (?:updated|upgraded)|service unavailable"
    r"|(?:planned|unplanned) downtime|technical (?:issue|difficulties)"
    r"|request could not be satisfied",
    re.IGNORECASE,
)
#: A page's own title and first headings: what a maintenance page announces itself in. Its
#: body is not read, so a posting that merely mentions downtime is never mistaken for one.
_HEADING_RE = re.compile(r"<(title|h1|h2)[^>]*>(.*?)</\1>", re.IGNORECASE | re.DOTALL)
_BODY_LIMIT = 20_000


def _body(resp: httpx.Response) -> str | None:
    """The start of an HTML response's text, or None when it is not readable HTML."""
    if "html" not in resp.headers.get("content-type", "").lower():
        return None
    try:
        return resp.text[:_BODY_LIMIT]
    except (UnicodeDecodeError, httpx.ResponseNotRead):
        return None


def maintenance_page(resp: httpx.Response) -> bool:
    """Whether a failed response is the site's own "we are down" page: a 503 (the status means
    exactly that), or another 5xx whose short HTML body says so."""
    if not 500 <= resp.status_code < 600:
        return False
    if resp.status_code == 503:
        return True
    body = _body(resp)
    if body is None:
        return False
    return bool(_MAINTENANCE_RE.search(html_to_text(body)))


def maintenance_notice(resp: httpx.Response) -> bool:
    """Whether a response that succeeded is a maintenance page rather than content: an HTML
    page whose title or heading says the service is down. Hosts that answer 200 for every URL
    while they are down (NHS Jobs, 2026-11-26) would otherwise read as a broken adapter."""
    body = _body(resp)
    if body is None:
        return False
    return any(_MAINTENANCE_RE.search(html_to_text(m.group(2))) for m in _HEADING_RE.finditer(body))


def site_unavailable(detail: str | None) -> bool:
    """Whether a source's recorded error says the host itself was down for maintenance, or is
    refusing automated visits for now (`BLOCKED_PREFIX`): nothing is broken, try again later."""
    low = (detail or "").lstrip().lower()
    return low.startswith(UNAVAILABLE_PREFIX) or low.startswith(BLOCKED_PREFIX)


BLOCKED_PREFIX = "blocked"
RATE_LIMITED = (
    f"{BLOCKED_PREFIX}: too many requests from this computer; the site is limiting automated "
    "visits (bot protection). Your next search asks it again"
)
BOT_CHECK = (
    f"{BLOCKED_PREFIX}: the site asked to verify a human (a bot check), so the posting was not "
    "read; paste its text, or try again in a few hours"
)
_PLAIN: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(?:site unavailable|blocked)\b", re.I), ""),  # already plain
    (re.compile(r"\b(?:429|999)\b|too many requests", re.I), RATE_LIMITED),
    (re.compile(r"verify a human|captcha|sign in to view", re.I), BOT_CHECK),
    (re.compile(r"\b403\b|forbidden", re.I), "refused access (HTTP 403): the site turns "
     "automated visits away"),
    (re.compile(r"timed? ?out", re.I), "the site did not answer in time; try again later"),
    (re.compile(r"\b404\b|not found", re.I), "page not found (HTTP 404): the site may have "
     "moved its jobs"),
)  # fmt: skip


def plain_reason(detail: str) -> str:
    """What a raw source error means, in words the user can act on (user's request
    2026-12-02: "blocked due to bot behaviour, wait before retrying", not an HTTP dump).
    Unknown errors are returned as they are."""
    for pattern, words in _PLAIN:
        if pattern.search(detail):
            return words or detail
    return detail


def is_blocked(detail: str) -> bool:
    """Whether a plain reason says the site is refusing automated visits for now."""
    return detail.lstrip().lower().startswith(BLOCKED_PREFIX)


def _check_stopped() -> None:
    """Refuse new requests once the search that started them was stopped (its `call_group`
    is cancelled), so an abandoned fetch ends at its next request instead of crawling on."""
    if is_cancelled(call_group.get()):
        raise SourceError("stopped")


def pause(seconds: float) -> None:
    """Sleep that ends early (raising SourceError) when the search is stopped."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        _check_stopped()
        time.sleep(min(0.5, left))
    _check_stopped()


def search_every_word(
    terms: list[str], search: Callable[[str], tuple[list[JobPosting], bool]]
) -> Iterator[JobPosting]:
    """Postings for planned titles on a board that needs every word of a search to match, where
    "Principal Scientist Cell Therapy" finds nothing and "Cell Therapy" does (checked live
    2026-12-08: Adzuna 0 and 5, jobs.ac.uk 2 and 23). Searches the title's field; `search` also
    says whether there was more than it read. A field that broad ("Process Development") keeps
    only titles naming it, and the title itself is searched too, without its level."""
    broad: dict[str, bool] = {}  # fields searched, and whether each had more
    done: set[str] = set()
    for term in terms:
        field = (field_term(term) or "").lower()
        if field and field not in broad:
            found, broad[field] = search(field)
            words = set(tokenize(field))
            yield from (j for j in found if not broad[field] or words <= set(tokenize(j.title)))
        plain = without_level(term)
        if broad.get(field, True) and plain.lower() not in done:
            done.add(plain.lower())
            yield from search(plain)[0]


def transient(exc: Exception) -> bool:
    """A failed request worth one more try: a timeout, a dropped connection or a server
    error. A refusal, a missing page, a maintenance page or a stopped search is not."""
    if isinstance(exc, SiteUnavailable):
        return False  # the host is down on purpose; a second request changes nothing
    cause = exc.__cause__
    if isinstance(cause, httpx.HTTPStatusError):
        return cause.response.status_code >= 500
    return isinstance(cause, httpx.TransportError)


def slow_down_status(exc: Exception) -> tuple[int, float | None] | None:
    """(status, Retry-After seconds) when a failed request was the site asking us to slow
    down (429, or LinkedIn's 999); None for any other failure."""
    cause = exc.__cause__
    if not isinstance(cause, httpx.HTTPStatusError):
        return None
    status = cause.response.status_code
    if status not in (429, 999):
        return None
    after = cause.response.headers.get("retry-after", "")
    return status, float(after) if after.strip().isdigit() else None


def bot_check(exc: Exception) -> bool:
    """Whether a failed request was answered with Cloudflare's browser check (`cf-mitigated:
    challenge`, sent with 429 by Workday, checked live 2026-12-09) rather than a plain "slow
    down": it is not lifted within minutes, and it is never answered by this app."""
    cause = exc.__cause__
    if not isinstance(cause, httpx.HTTPStatusError):
        return False
    return str(cause.response.headers.get("cf-mitigated", "")).lower() == "challenge"


def _site_down(url: str, status: int) -> SiteUnavailable:
    """The error for a host that answered with its own maintenance page."""
    host = urlsplit(url).netloc or url
    return SiteUnavailable(
        f"{UNAVAILABLE_PREFIX}: {host} served a maintenance page (HTTP {status}); try again later"
    )


def _request_error(method: str, url: str, exc: httpx.HTTPError) -> SourceError:
    """The error for a failed request: `SiteUnavailable` when the host served its own
    maintenance page, otherwise a plain `SourceError` carrying the reason."""
    if isinstance(exc, httpx.HTTPStatusError) and maintenance_page(exc.response):
        return _site_down(url, exc.response.status_code)
    return SourceError(f"{method} {url} failed: {exc}")


_WORKDAY_HOST = re.compile(r"^[\w-]+\.wd\d+\.(myworkdayjobs\.com)$", re.IGNORECASE)


def pace_key(host: str) -> str:
    """The servers a host's requests are paced on: one key for all of Workday
    ("gsk.wd5.myworkdayjobs.com" -> "myworkdayjobs.com"), since it limits a computer across its
    employers' sites and data centres (2026-12-07: paced per data centre, wd1, wd3 and wd5
    refused within half a second of each other); any other host is paced on its own."""
    m = _WORKDAY_HOST.match(host)
    return m.group(1).lower() if m else host


class HttpFetcher:
    """httpx wrapper with per-host delay and robots.txt checks. Inject `client` in tests."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: httpx.Client | None = None,
        *,
        delay_s: float | None = None,
        user_agent: str | None = None,
    ):
        self.settings = settings or get_settings()
        self.delay_s = self.settings.request_delay_s if delay_s is None else delay_s
        # Workday's own, slower pace; an explicit `delay_s` sets both.
        self.workday_delay_s = self.settings.workday_delay_s if delay_s is None else delay_s
        self.client = client or httpx.Client(
            timeout=self.settings.http_timeout_s,
            headers={"User-Agent": user_agent or self.settings.http_user_agent},
            follow_redirects=True,
        )
        # Stop cuts off a request in flight (a client passed in, e.g. in tests, is left as is).
        self._abortable = None if client is not None else make_abortable(self.client)
        self._last_hit: dict[str, float] = {}
        self._robots: dict[str, RobotFileParser] = {}
        self._lock = threading.Lock()  # sources fetch boards from several threads at once

    def get(self, url: str, *, check_robots: bool = False, **kwargs: Any) -> httpx.Response:
        """GET with politeness delay. `check_robots=True` for non-API page fetches."""
        host = urlsplit(url).netloc
        if check_robots and not self._allowed(url):
            raise SourceError(f"robots.txt disallows {url}")
        self._wait_turn(host)
        _check_stopped()
        try:
            with abort_scope(self._abortable):
                resp = self.client.get(url, **kwargs)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            _check_stopped()
            raise _request_error("GET", url, exc) from exc
        if maintenance_notice(resp):
            raise _site_down(url, resp.status_code)
        return resp

    def post(self, url: str, *, check_robots: bool = False, **kwargs: Any) -> httpx.Response:
        """POST an API request with the same timeout, per-host delay and robots option as GET."""
        host = urlsplit(url).netloc
        if check_robots and not self._allowed(url):
            raise SourceError(f"robots.txt disallows {url}")
        self._wait_turn(host)
        _check_stopped()
        try:
            with abort_scope(self._abortable):
                resp = self.client.post(url, **kwargs)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            _check_stopped()
            raise _request_error("POST", url, exc) from exc
        if maintenance_notice(resp):
            raise _site_down(url, resp.status_code)
        return resp

    def _wait_turn(self, host: str) -> None:
        """Sleep until `host` may be hit again. Slots are reserved under the lock, so threads
        sharing a host (e.g. every Greenhouse board) still keep the delay between requests;
        hosts on one platform's servers share it too (`pace_key`)."""
        key = pace_key(host)
        gap = self.workday_delay_s if key != host else self.delay_s
        host = key
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._last_hit.get(host, 0.0) + gap)
            self._last_hit[host] = slot
        if slot > now:
            time.sleep(slot - now)

    def allowed(self, url: str) -> bool:
        """Whether `url`'s robots.txt lets this app read it (for fetches outside this client)."""
        return self._allowed(url)

    def wait_turn(self, host: str) -> None:
        """Keep the per-host delay for a request made outside this client (the browser)."""
        _check_stopped()
        self._wait_turn(host)
        _check_stopped()

    def _allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        root = f"{parts.scheme}://{parts.netloc}"
        with self._lock:
            cached = self._robots.get(root)
        if cached is None:
            cached = _kept_robots(self.settings, root)
        if cached is None:
            rp = RobotFileParser()
            self._wait_turn(parts.netloc)  # a request like any other to the site
            _check_stopped()
            try:
                resp = self.client.get(f"{root}/robots.txt")
                text = resp.text if resp.status_code == 200 else ""
                rp.parse(text.splitlines())
                if resp.status_code in (200, 404):  # the site's answer, not a refusal
                    kept.put(self.settings, kept.ROBOTS, root, text, ROBOTS_KEEP_S)
            except httpx.HTTPError:
                rp.parse([])
            with self._lock:
                cached = self._robots.setdefault(root, rp)
        return cached.can_fetch(self.settings.http_user_agent, url)


# robots.txt answers kept across searches and restarts (2026-12-09: each of 62 Workday sites
# asked for its robots.txt every search, a tenth of the requests that drew Workday's bot check).
ROBOTS_KEEP_S = 6 * 3600.0


def _kept_robots(settings: Settings, root: str) -> RobotFileParser | None:
    """`root`'s robots.txt as read within the last `ROBOTS_KEEP_S`, if it was."""
    found, text = kept.get(settings, kept.ROBOTS, root, ROBOTS_KEEP_S)
    if not found or not isinstance(text, str):
        return None
    rp = RobotFileParser()
    rp.parse(text.splitlines())
    return rp


def forget_kept_robots() -> None:
    """Drop every kept robots.txt (tests start without them)."""
    kept.forget(kept.ROBOTS)


# ------------------------------------------------------------------ parsing helpers

_TAG_RE = re.compile(r"<[^>]+>")
_BLOCK_RE = re.compile(r"</?(p|div|br|li|ul|ol|h[1-6]|tr)[^>]*>", re.IGNORECASE)
_JSONLD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)


def html_to_text(raw: str) -> str:
    """Crude but dependency-free HTML -> text (handles escaped HTML too)."""
    text = html.unescape(raw)
    text = _BLOCK_RE.sub("\n", text)
    text = html.unescape(_TAG_RE.sub("", text))
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


# Country names the UI offers -> ISO 3166 alpha-2 (as job APIs use, e.g. Adzuna's path).
COUNTRY_CODES: dict[str, str] = {
    "united kingdom": "gb", "uk": "gb", "great britain": "gb", "united states": "us",
    "usa": "us", "canada": "ca", "australia": "au", "new zealand": "nz", "ireland": "ie",
    "germany": "de", "france": "fr", "netherlands": "nl", "belgium": "be", "switzerland": "ch",
    "austria": "at", "spain": "es", "italy": "it", "poland": "pl", "singapore": "sg",
    "india": "in", "south africa": "za", "brazil": "br", "mexico": "mx",
}  # fmt: skip


def country_code(name: str | None) -> str | None:
    """ISO alpha-2 code for a country name ("United Kingdom" -> "gb"), None if unknown/unset."""
    return COUNTRY_CODES.get((name or "").strip().lower())


# Extra names ATS location lists use for a country ("UK - Cambridge", "London - England").
COUNTRY_ALIASES: dict[str, tuple[str, ...]] = {
    "gb": ("united kingdom", "uk", "great britain", "gb", "gbr", "england", "scotland", "wales",
           "northern ireland"),
    "us": ("united states", "usa", "us"),
}  # fmt: skip


def country_names(name: str | None) -> list[str]:
    """Lower-case names a country goes by in ATS location lists ("United Kingdom" -> uk, ...)."""
    if not name or not name.strip():
        return []
    code = country_code(name)
    return sorted({name.strip().lower(), *COUNTRY_ALIASES.get(code or "", ())})


def _names(names: Iterable[str]) -> str:
    """Regex for any of `names` as whole words, longest first ("northern ireland" before
    "ireland")."""
    ordered = sorted({n.lower() for n in names}, key=len, reverse=True)
    return r"\b(?:" + "|".join(map(re.escape, ordered)) + r")\b"


def located_in(places: list[str]) -> Callable[[str], bool]:
    """Whether a location label is in `places`: it names one and, those names taken out, no
    other country ("USA - Pennsylvania - North Wales" is not in Wales; "Belfast, Northern
    Ireland" is in the UK)."""
    place = re.compile(_names(places), re.IGNORECASE)
    every = {*COUNTRY_CODES, *(n for names in COUNTRY_ALIASES.values() for n in names)}
    other = re.compile(_names(every - {p.lower() for p in places}), re.IGNORECASE)
    return lambda label: bool(place.search(label)) and not other.search(place.sub(" ", label))


def stable_id(*parts: object) -> str:
    """Deterministic short id from arbitrary parts (process-independent, unlike hash())."""
    return hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:12]


def infer_arrangement(*texts: str | None) -> WorkArrangement:
    """Guess remote/hybrid/onsite from free text."""
    low = " ".join(t for t in texts if t).lower()
    if "hybrid" in low:
        return "hybrid"
    if re.search(r"\bremote\b|work from home|\bwfh\b|telecommute", low):
        return "remote"
    return "onsite"


def parse_date(value: Any) -> date | None:
    """Accept ISO strings, dd/mm/yyyy, or epoch milliseconds."""
    if value in (None, ""):
        return None
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value / 1000).date()
    s = str(value)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def extract_jsonld_jobs(page_html: str) -> list[dict[str, Any]]:
    """All schema.org `JobPosting` objects embedded in a page's JSON-LD."""
    found: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for n in node:
                walk(n)
        elif isinstance(node, dict):
            types = node.get("@type")
            if types == "JobPosting" or (isinstance(types, list) and "JobPosting" in types):
                found.append(node)
            for key in ("@graph", "itemListElement", "item"):
                if key in node:
                    walk(node[key])

    for block in _JSONLD_RE.findall(page_html):
        try:
            walk(json.loads(block.strip()))
        except json.JSONDecodeError:
            continue
    return found


# schema.org JobPosting fields some sites fill instead of `description` (which may then hold
# only the employer's boilerplate): appended to the description under their own heading.
JSONLD_SECTIONS = {
    "responsibilities": "Responsibilities",
    "qualifications": "Qualifications",
    "skills": "Skills",
    "experienceRequirements": "Experience",
    "educationRequirements": "Education",
}


def _section_text(value: Any) -> str:
    """A JSON-LD section as text: a string, a list of them, or an object's own text."""
    if isinstance(value, list):
        return "\n".join(filter(None, (_section_text(v) for v in value)))
    if isinstance(value, dict):
        value = value.get("description") or value.get("name") or ""
    return html_to_text(str(value)).strip() if value else ""


def _jsonld_description(node: dict[str, Any]) -> str:
    """The posting's description with the sections it does not already contain."""
    description = html_to_text(str(node.get("description", "")))
    for key, heading in JSONLD_SECTIONS.items():
        text = _section_text(node.get(key))
        if text and text[:200] not in description:
            description += f"\n\n{heading}\n{text}"
    return description


def posting_from_jsonld(node: dict[str, Any], *, source: str, url: str | None) -> JobPosting:
    """Map a schema.org JobPosting dict to our `JobPosting`."""
    org = node.get("hiringOrganization") or {}
    company = (org.get("name") if isinstance(org, dict) else str(org)) or "unknown"
    loc = node.get("jobLocation")
    loc = loc[0] if isinstance(loc, list) and loc else loc
    addr = (loc or {}).get("address", {}) if isinstance(loc, dict) else {}
    location = (
        ", ".join(
            str(addr[k])
            for k in ("addressLocality", "addressRegion", "addressCountry")
            if isinstance(addr, dict) and addr.get(k) and not isinstance(addr[k], dict)
        )
        or None
    )
    description = _jsonld_description(node)
    arrangement: WorkArrangement = (
        "remote"
        if node.get("jobLocationType") == "TELECOMMUTE"
        else infer_arrangement(node.get("title"), location, description[:500])
    )
    ident = node.get("identifier")
    ext_id = ident.get("value") if isinstance(ident, dict) else ident
    skills = node.get("skills")
    return JobPosting(
        id=f"{source}:{ext_id or stable_id(node.get('title'), company, location)}",
        title=str(node.get("title", "")).strip() or "Untitled",
        company=company,
        location=location,
        work_arrangement=arrangement,
        description=description,
        required_skills=[s.strip() for s in skills.split(",")] if isinstance(skills, str) else [],
        url=node.get("url") or url,
        posted_at=parse_date(node.get("datePosted")),
        closes_at=parse_date(node.get("validThrough")),
        source=source,
    )
