"""Individual company career sites, read through the job feed of the ATS that hosts them.

Public feeds published for embedding (no key needed):
    Greenhouse       https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true
    Lever            https://api.lever.co/v0/postings/{token}?mode=json (EU: api.eu.lever.co)
    Ashby            https://api.ashbyhq.com/posting-api/job-board/{token}
    Workable         https://apply.workable.com/api/v1/widget/accounts/{token}?details=true
    SmartRecruiters  https://api.smartrecruiters.com/v1/companies/{token}/postings
    Recruitee        https://{token}.recruitee.com/api/offers/
    Personio         https://{token}.jobs.personio.de/xml
    Teamtailor       {careers site}/jobs.rss (on *.teamtailor.com or the company's own domain)
    BambooHR         https://{token}.bamboohr.com/careers/list + /careers/{id}/detail
    Pinpoint         https://{token}.pinpointhq.com/postings.json
JSON endpoints behind a careers site (most big pharma), used within the site's robots.txt:
    Workday          POST https://{tenant}.wdN.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs
    iCIMS            https://{host}.icims.com/jobs/search (HTML list) + JSON-LD on each job page
Careers sites read through their own search pages or JSON (`career_sites.py`), within robots.txt:
    SuccessFactors   {site}/search/ (HTML) + {site}/job/... pages
    Phenom           {site}/search-results (embedded JSON) + job pages' JSON-LD
    Oracle           https://{host}.oraclecloud.com/hcmRestApi/... (candidate site API)
    Jobvite          https://jobs.jobvite.com/{token}/jobs + job pages' JSON-LD
    Radancy CWS      the jobs API a careers page names in its `cws_opts`
For any other careers page, `careers_page` reads schema.org `JobPosting` JSON-LD
(which most sites embed for Google Jobs), after checking robots.txt.

Workday, iCIMS, SmartRecruiters and BambooHR list jobs first and open at most
`settings.company_max_details` of them per company, the ones whose title fits the search.

Workday limits a computer across all its employers' sites (user's report 2026-12-03), so its
boards are read one at a time, at one pace (`base.pace_key`), a search with a date window lists each
board's newest postings once instead of searching term by term. In a search (`list_only`) a
board is only listed: its postings are opened later, and only those on the shortlist
(`CompanyCareersSource.enrich`; 2026-12-09: opening up to 12 per board drew Cloudflare's bot
check on all of Workday). A refusal sets all of Workday aside, since its limit is shared; a
plain "slow down" is tried once more at the end (after its Retry-After), a bot check is not, and
only a refusal that stands rests Workday between searches (`sources.rest`).

Companies are listed in `data/companies.json` (see data/examples/companies.example.json):
    [{"name": "Acme", "ats": "greenhouse", "token": "acme"},
     {"name": "GSK", "ats": "workday", "url": "https://gsk.wd5.myworkdayjobs.com/GSKCareers"},
     {"name": "Foo", "ats": "careers_page", "url": "https://foo.com/careers"}]
`src/services/company_discovery.py` fills it from a company directory (BioPharmGuy); the app
runs it before the first search that includes company sites, and on request.
"""

from __future__ import annotations

import contextvars
import html
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal, NoReturn
from urllib.parse import urlsplit
from xml.etree import ElementTree

from pydantic import BaseModel, TypeAdapter, model_validator

from src.core.config import Settings, get_settings
from src.cv.models import WorkArrangement
from src.jobs.countries import ANYWHERE, countries_named, remote_country_ok
from src.jobs.models import JobPosting, SearchQuery
from src.jobs.sources.base import (
    BLOCKED_PREFIX,
    HttpFetcher,
    SourceError,
    bot_check,
    country_code,
    country_names,
    extract_jsonld_jobs,
    html_to_text,
    infer_arrangement,
    located_in,
    parse_date,
    pause,
    posting_from_jsonld,
    slow_down_status,
)
from src.jobs.sources.career_sites import CareerSiteFeeds, phenom_site
from src.jobs.sources.rest import answered, on_hold, rest

AtsKind = Literal[
    "greenhouse",
    "lever",
    "lever_eu",
    "ashby",
    "workable",
    "smartrecruiters",
    "recruitee",
    "personio",
    "teamtailor",
    "workday",
    "icims",
    "bamboohr",
    "pinpoint",
    "successfactors",
    "phenom",
    "oracle",
    "jobvite",
    "cws",
    "careers_page",
]
URL_KINDS = (
    "careers_page",
    "workday",
    "icims",
    "teamtailor",
    "successfactors",
    "phenom",
    "oracle",
    "cws",
)  # boards identified by a URL, not a slug
WORKDAY_PAGE = 20  # Workday's maximum page size
WORKDAY_MAX_LISTED = 200  # per search term; titles are shortlisted before opening any
WORKDAY_RECENT_MAX = 100  # newest postings listed per board when the search has a date window
ASKED_TO_WAIT = "asked us to slow down"  # said of boards not asked because of it
WORKDAY = "workday"  # one hold and rest for all of Workday: its limit is shared (2026-12-09)
WORKDAY_RETRY_MAX_S = 300.0  # a Retry-After longer than this skips the second try
WORKDAY_FACETS_KEEP_S = 12 * 3600.0  # a board's country filter, kept across searches
BOT_CHECKED = (
    f"{BLOCKED_PREFIX}: Workday's careers sites answered with a browser check (bot protection), "
    "so they were not asked again in this search; your next search asks them again"
)
WORKDAY_TERMS = 4  # terms searched per board when it has none
ICIMS_MAX_PAGES = 5
_WORKDAY_URL = re.compile(
    r"https://(?P<tenant>[\w-]+)\.(?P<dc>wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?"
    r"(?P<site>[\w-]+)"
)
_WORKDAY_JOB = re.compile(
    r"https://(?P<tenant>[\w-]+)\.(?P<dc>wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?"
    r"(?P<site>[\w-]+)(?P<path>/job/.+)$"
)
_N_LOCATIONS = re.compile(r"^\d+ locations?$", re.IGNORECASE)
_ICIMS_LINK = re.compile(
    r'href="(?P<url>https://[^"]+/jobs/\d+/[^"?]+/job)[^"]*"[^>]*title="\d+ - (?P<title>[^"]+)"'
)


class CompanyBoard(BaseModel):
    """One company's job feed. `origin` names the directory it was discovered from (None =
    added by hand, which discovery never overwrites)."""

    name: str
    ats: AtsKind
    token: str | None = None
    url: str | None = None
    origin: str | None = None

    @model_validator(mode="after")
    def _check(self) -> CompanyBoard:
        if self.ats in URL_KINDS and not self.url:
            raise ValueError(f"{self.name}: {self.ats} needs `url`")
        if self.ats not in URL_KINDS and not self.token:
            raise ValueError(f"{self.name}: {self.ats} needs `token` (the board slug)")
        if self.ats == "workday" and not _WORKDAY_URL.match(self.url or ""):
            raise ValueError(
                f"{self.name}: workday url must be https://<t>.wdN.myworkdayjobs.com/<site>"
            )
        return self

    @property
    def key(self) -> str:
        """Identity of the feed itself: two companies can share one board (GSK and ViiV)."""
        ref = self.token or self.url or ""
        if self.ats == "workday":
            m = _WORKDAY_URL.match(ref)
            ref = f"{m['tenant']}/{m['site']}" if m else ref
        elif self.ats in ("icims", "teamtailor"):
            ref = urlsplit(ref).netloc
        return f"{self.ats}:{ref.lower().rstrip('/')}"


def load_companies(path: Path) -> list[CompanyBoard]:
    """Read the company watch-list."""
    return TypeAdapter(list[CompanyBoard]).validate_json(path.read_bytes())


def save_companies(path: Path, companies: list[CompanyBoard]) -> None:
    """Write the company watch-list."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = TypeAdapter(list[CompanyBoard]).dump_json(companies, indent=2, exclude_none=True)
    path.write_bytes(data + b"\n")


# ------------------------------------------------------------------ ATS detection

_DETECT: list[tuple[AtsKind, re.Pattern[str]]] = [
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/([\w-]+)")),
    ("greenhouse", re.compile(
        r"(?:job-)?boards\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([\w-]+)"
    )),
    ("lever", re.compile(r"jobs\.lever\.co/([\w.-]+)")),
    ("lever_eu", re.compile(r"jobs\.eu\.lever\.co/([\w.-]+)")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)")),
    ("workable", re.compile(r"apply\.workable\.com/(?:api/v\d/widget/accounts/)?([\w-]+)")),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([\w-]+)")),
    ("recruitee", re.compile(r"([\w-]+)\.recruitee\.com")),
    ("personio", re.compile(r"([\w-]+)\.jobs\.personio\.(?:de|com)")),
    ("workday", _WORKDAY_URL),
    ("icims", re.compile(r"(https://[\w-]+\.icims\.com)")),
    ("teamtailor", re.compile(r"(https://[\w-]+\.teamtailor\.com)")),
    ("bamboohr", re.compile(r"([\w-]+)\.bamboohr\.com")),
    ("pinpoint", re.compile(r"([\w-]+)\.pinpointhq\.com")),
    ("oracle", re.compile(
        r"https://[\w-]+\.fa\.[\w-]+\.oraclecloud\.com/hcmUI/CandidateExperience/[a-z]{2}/sites/"
        r"[\w-]+"
    )),
    ("jobvite", re.compile(r"jobs\.jobvite\.com/([\w-]+)")),
]  # fmt: skip
# Path segments or subdomains that are part of the ATS's own site, never a company's board.
_NOT_A_BOARD = {
    "embed", "v1", "j", "api", "jobs", "job", "static", "assets", "widget", "careers", "www",
    "app", "cdn", "login", "wday", "js", "css", "images", "privacy", "terms", "https", "http",
    "resources", "help", "support", "status", "marketplace", "partners", "blog", "developers",
}  # fmt: skip


def detect_boards(
    page_html: str, company: str, origin: str | None = None, page_url: str | None = None
) -> list[CompanyBoard]:
    """Every ATS board a page links to or embeds, in detection order. `page_url` lets a
    Teamtailor site on the company's own domain (it loads teamtailor-cdn assets) be found."""
    text = html.unescape(page_html)
    found: dict[str, CompanyBoard] = {}
    for own in _site_boards(text, company, origin, page_url) if page_url else []:
        found[own.key] = own
    for ats, pattern in _DETECT:
        for m in pattern.finditer(text):
            if ats in ("workday", "oracle"):
                if ats == "workday" and m["site"].lower() in _NOT_A_BOARD:
                    continue
                board = CompanyBoard(name=company, ats=ats, url=m.group(0), origin=origin)
            elif ats in ("icims", "teamtailor"):
                sub = urlsplit(m.group(1)).netloc.split(".")[0]
                if sub in _NOT_A_BOARD:
                    continue
                board = CompanyBoard(name=company, ats=ats, url=m.group(1), origin=origin)
            else:
                token = m.group(1).strip(".")
                if not token or token.lower() in _NOT_A_BOARD:
                    continue
                board = CompanyBoard(name=company, ats=ats, token=token, origin=origin)
            found.setdefault(board.key, board)
    return list(found.values())


def _site_boards(text: str, company: str, origin: str | None, page_url: str) -> list[CompanyBoard]:
    """Boards a careers site serves on its own domain, known by the assets it loads."""
    parts = urlsplit(page_url)
    site = f"{parts.scheme}://{parts.netloc}"
    kinds: list[tuple[AtsKind, str]] = []
    if "teamtailor-cdn.com" in text:
        kinds.append(("teamtailor", site))
    if "rmkcdn.successfactors.com" in text:
        kinds.append(("successfactors", site))
    if "phApp.ddo" in text or "cdn.phenompeople.com" in text:
        kinds.append(("phenom", phenom_site(page_url)))
    if "cws_opts" in text and "m-cloud.io" in text:
        kinds.append(("cws", page_url))
    return [CompanyBoard(name=company, ats=a, url=u, origin=origin) for a, u in kinds]


# ------------------------------------------------------------------ the source


_LEGAL = {
    "ltd", "limited", "plc", "inc", "llc", "llp", "uk", "group", "the", "gmbh", "co", "corp",
    "corporation", "holdings", "company", "sa", "ag", "bv", "nv",
}  # fmt: skip


def company_words(name: str) -> list[str]:
    """A company's name as words, without legal suffixes ("Altos Labs Ltd" -> altos, labs)."""
    return [w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in _LEGAL]


def same_company(a: str, b: str) -> bool:
    """Two names for one employer: the same words, or one name starting the other ("GSK" and
    "GSK plc"; "Altos" and "Altos Labs" when the shorter has at least 5 letters)."""
    x, y = "".join(company_words(a)), "".join(company_words(b))
    if not x or not y:
        return False
    short, long = sorted((x, y), key=len)
    return x == y or (len(short) >= 5 and long.startswith(short))


SAME_TITLE = 0.85  # this similar, two postings of one employer are the same job


class EmployerFeedReader:
    """Full text for a board's snippet-only posting from the employer's own job feed, when
    the employer is on the watch-list (user's decision 2026-10-15): the same job, read in
    full from its source, without opening the board's page."""

    name = "employer_feed"

    def __init__(
        self,
        settings: Settings | None = None,
        http: HttpFetcher | None = None,
        source: CompanyCareersSource | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        path = self.settings.companies_path
        self.boards = load_companies(path) if path.exists() else []
        # The search's own reader when given, so Workday's pace and refusals are shared with it
        # (2026-12-09: this reader read whole Workday boards with a pace of its own).
        self.source = source or CompanyCareersSource(self.boards, http, self.settings)
        self.source.list_only = True  # list the board, then open only the job found

    def enrich(self, job: JobPosting) -> JobPosting:
        """`job` with its feed posting's text, or `job` itself when the feed lacks it."""
        board = next((b for b in self.boards if same_company(b.name, job.company)), None)
        if board is None or job.source.startswith(f"{board.ats}:"):
            return job
        query = SearchQuery(titles=[job.title], limit=WORKDAY_PAGE)
        found = self.source.fetch_board(board, query)
        title = job.title.casefold()
        best = max(
            found,
            key=lambda j: SequenceMatcher(None, j.title.casefold(), title).ratio(),
            default=None,
        )
        if best is None or SequenceMatcher(None, best.title.casefold(), title).ratio() < SAME_TITLE:
            return job
        best = self.source.enrich(best)  # a listed Workday posting is opened now
        if len(best.description) <= len(job.description):
            return job
        return job.model_copy(
            update={"description": best.description, "apply_url": job.apply_url or best.url}
        )


class CompanyCareersSource(CareerSiteFeeds):
    """Fetches every company in the watch-list via its ATS feed or careers page."""

    name = "company"

    def __init__(
        self,
        companies: list[CompanyBoard] | None = None,
        http: HttpFetcher | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.http = http or HttpFetcher(self.settings)
        path = self.settings.companies_path
        if companies is None:  # before the app's first discovery pass there is no list yet
            companies = load_companies(path) if path.exists() else []
        self.companies = companies
        self.errors: dict[str, str] = {}
        # Open postings based abroad too (the candidate would relocate): set by the search.
        self.open_abroad = False
        # List Workday boards without opening postings; the search opens its shortlist (`enrich`).
        self.list_only = False
        self._workday_turn = threading.Lock()  # one Workday board at a time
        self._forget_refusals()

    def _forget_refusals(self) -> None:
        """A new search: Workday has not refused yet."""
        self._held: set[str] = set()  # servers set aside for now (`WORKDAY`)
        self._refusals: dict[str, int] = {}
        self._again: set[str] = set()  # boards (`CompanyBoard.key`) to try once more
        self._refused_at = 0.0
        self._wait_s = self.settings.workday_retry_s  # before the second try
        self._bot_checked = False  # a browser check is not lifted within the search

    def fetch(self, query: SearchQuery) -> list[JobPosting]:
        if not self.companies:
            raise SourceError("No company job boards found yet")
        boards: dict[str, CompanyBoard] = {}
        skip = set(query.exclude_boards)
        for c in self.companies:
            if c.key not in skip:
                boards.setdefault(c.key, c)  # a board shared by two entries is read once
        if not boards:
            raise SourceError("Every company job board is switched off")
        self._forget_refusals()
        jobs = self._read_boards(list(boards.values()), query)
        if not self._bot_checked and self._wait_s <= WORKDAY_RETRY_MAX_S:
            jobs += self._second_try([c for c in boards.values() if c.key in self._again], query)
        jobs = list({j.id: j for j in jobs}.values())  # a board read twice
        jobs = [j for j in jobs if query.is_loosely_relevant(j) and query.is_recent(j)]
        if query.remote_only:
            jobs = [j for j in jobs if j.work_arrangement == "remote"]
        return jobs[: query.limit]

    def _read_boards(self, boards: list[CompanyBoard], query: SearchQuery) -> list[JobPosting]:
        # Each board runs in the caller's context, so a stopped search stops its requests.
        runs = [(contextvars.copy_context(), c) for c in boards]
        with ThreadPoolExecutor(max_workers=self.settings.company_workers) as pool:
            results = list(pool.map(lambda r: r[0].run(self._fetch_one, r[1], query), runs))
        return [j for found in results for j in found]

    def _second_try(self, boards: list[CompanyBoard], query: SearchQuery) -> list[JobPosting]:
        """Boards on Workday servers that asked us to slow down, once more after a pause (the
        time spent reading the others counts). Servers that refuse again rest."""
        if not boards:
            return []
        try:
            pause(self._refused_at + self._wait_s - time.monotonic())
        except SourceError:  # the search was stopped: keep what was read
            return []
        self._held.clear()
        for c in boards:
            self.errors.pop(c.name, None)
        return self._read_boards(boards, query)

    def fetch_board(self, company: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        """One board's postings; raises SourceError (used by discovery to verify a board)."""
        try:
            jobs: list[JobPosting] = getattr(self, f"_{company.ats}")(company, query)
        except (KeyError, ValueError, TypeError, ElementTree.ParseError) as exc:
            raise SourceError(f"unexpected {company.ats} response: {exc}") from exc
        return jobs

    def _fetch_one(self, company: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        try:
            return self.fetch_board(company, query)
        except SourceError as exc:
            self.errors[company.name] = str(exc)  # One broken board must not stop the run.
            return []

    def _shortlist(self, query: SearchQuery, listed: dict[str, str]) -> list[str]:
        """Keys of listed postings worth opening: titles sharing a role word with the search
        titles (so a pharma's HR or finance roles are never opened), at most N."""
        by_title = SearchQuery(titles=query.titles)
        keep = [
            key
            for key, title in listed.items()
            if by_title.is_loosely_relevant(JobPosting(id=key, title=title or "?", company="?"))
        ]
        return keep[: self.settings.company_max_details]

    # -------------------------------------------------------------- public ATS feeds

    def _greenhouse(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        url = f"https://boards-api.greenhouse.io/v1/boards/{c.token}/jobs"
        data = self.http.get(url, params={"content": "true"}).json()
        out = []
        for j in data.get("jobs", []):
            loc = (j.get("location") or {}).get("name")
            text = html_to_text(j.get("content", ""))
            out.append(
                JobPosting(
                    id=f"greenhouse:{c.token}:{j['id']}",
                    title=j.get("title", ""),
                    company=c.name,
                    location=loc,
                    work_arrangement=infer_arrangement(j.get("title"), loc, text[:500]),
                    description=text,
                    url=j.get("absolute_url"),
                    posted_at=parse_date(j.get("updated_at")),
                    source=f"greenhouse:{c.token}",
                )
            )
        return out

    def _lever_eu(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        return self._lever(c, query, api="https://api.eu.lever.co")

    def _lever(
        self, c: CompanyBoard, query: SearchQuery, api: str = "https://api.lever.co"
    ) -> list[JobPosting]:
        data = self.http.get(f"{api}/v0/postings/{c.token}", params={"mode": "json"}).json()
        out = []
        for j in data:
            cats = j.get("categories") or {}
            wt = {"remote": "remote", "hybrid": "hybrid", "on-site": "onsite"}.get(
                str(j.get("workplaceType", "")).lower()
            )
            text = j.get("descriptionPlain") or html_to_text(j.get("description", ""))
            lists = " ".join(html_to_text(x.get("content", "")) for x in j.get("lists", []))
            arrangement: WorkArrangement = wt or infer_arrangement(cats.get("location"), text[:500])  # type: ignore[assignment]
            out.append(
                JobPosting(
                    id=f"lever:{c.token}:{j['id']}",
                    title=j.get("text", ""),
                    company=c.name,
                    location=cats.get("location"),
                    work_arrangement=arrangement,
                    description=f"{text}\n{lists}".strip(),
                    url=j.get("hostedUrl"),
                    posted_at=parse_date(j.get("createdAt")),
                    source=f"lever:{c.token}",
                )
            )
        return out

    def _ashby(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        data = self.http.get(f"https://api.ashbyhq.com/posting-api/job-board/{c.token}").json()
        out = []
        for j in data.get("jobs", []):
            wt = str(j.get("workplaceType") or "").lower()
            arrangement: WorkArrangement = (
                "remote"
                if j.get("isRemote") or wt == "remote"
                else "hybrid"
                if wt == "hybrid"
                else "onsite"
            )
            out.append(
                JobPosting(
                    id=f"ashby:{c.token}:{j['id']}",
                    title=j.get("title", ""),
                    company=c.name,
                    location=_ashby_location(j),
                    work_arrangement=arrangement,
                    description=j.get("descriptionPlain")
                    or html_to_text(j.get("descriptionHtml", "")),
                    url=j.get("jobUrl"),
                    posted_at=parse_date(j.get("publishedAt")),
                    source=f"ashby:{c.token}",
                )
            )
        return out

    def _workable(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        data = self.http.get(
            f"https://apply.workable.com/api/v1/widget/accounts/{c.token}",
            params={"details": "true"},
        ).json()
        out = []
        for j in data.get("jobs", []):
            loc = ", ".join(x for x in (j.get("city"), j.get("country")) if x) or None
            text = html_to_text(j.get("description") or "")
            arrangement: WorkArrangement = (
                "remote" if j.get("telecommuting") else infer_arrangement(j.get("title"), loc)
            )
            out.append(
                JobPosting(
                    id=f"workable:{c.token}:{j['shortcode']}",
                    title=j.get("title", ""),
                    company=c.name,
                    location=loc,
                    work_arrangement=arrangement,
                    description=text,
                    url=j.get("url"),
                    posted_at=parse_date(j.get("published_on") or j.get("created_at")),
                    source=f"workable:{c.token}",
                )
            )
        return out

    def _recruitee(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        data = self.http.get(f"https://{c.token}.recruitee.com/api/offers/").json()
        out = []
        for j in data.get("offers", []):
            loc = j.get("location") or ", ".join(x for x in (j.get("city"), j.get("country")) if x)
            text = html_to_text(f"{j.get('description') or ''}\n{j.get('requirements') or ''}")
            arrangement: WorkArrangement = (
                "remote"
                if j.get("remote")
                else "hybrid"
                if j.get("hybrid")
                else infer_arrangement(j.get("title"), loc)
            )
            out.append(
                JobPosting(
                    id=f"recruitee:{c.token}:{j['id']}",
                    title=j.get("title", ""),
                    company=c.name,
                    location=loc or None,
                    work_arrangement=arrangement,
                    description=text,
                    url=j.get("careers_url"),
                    posted_at=parse_date(j.get("published_at")),
                    source=f"recruitee:{c.token}",
                )
            )
        return out

    def _personio(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        resp = self.http.get(f"https://{c.token}.jobs.personio.de/xml")
        out = []
        for pos in ElementTree.fromstring(resp.content).iter("position"):
            ident = (pos.findtext("id") or "").strip()
            offices = [
                pos.findtext("office"),
                *(o.text for o in pos.iterfind("additionalOffices/office")),
            ]
            loc = ", ".join(o.strip() for o in offices if o and o.strip()) or None
            text = "\n\n".join(
                f"{d.findtext('name') or ''}\n{html_to_text(d.findtext('value') or '')}".strip()
                for d in pos.iter("jobDescription")
            )
            title = (pos.findtext("name") or "").strip()
            out.append(
                JobPosting(
                    id=f"personio:{c.token}:{ident}",
                    title=title,
                    company=c.name,
                    location=loc,
                    work_arrangement=infer_arrangement(title, loc, text[:500]),
                    description=text,
                    url=f"https://{c.token}.jobs.personio.de/job/{ident}",
                    posted_at=parse_date(pos.findtext("createdAt")),
                    source=f"personio:{c.token}",
                )
            )
        return out

    def _smartrecruiters(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        api = f"https://api.smartrecruiters.com/v1/companies/{c.token}/postings"
        params: dict[str, Any] = {"limit": 100}
        if cc := country_code(query.country):
            params["country"] = cc  # server-side, so other countries' jobs are never opened
        listed: dict[str, str] = {}
        since = query.posted_since()
        for term in query.search_terms():
            data = self.http.get(api, params={**params, **({"q": term} if term else {})}).json()
            for p in data.get("content", []):
                released = parse_date(p.get("releasedDate"))
                if since is None or released is None or released >= since:
                    listed.setdefault(str(p["id"]), p.get("name", ""))
        return [self._smartrecruiters_job(c, api, pid) for pid in self._shortlist(query, listed)]

    def _smartrecruiters_job(self, c: CompanyBoard, api: str, pid: str) -> JobPosting:
        j = self.http.get(f"{api}/{pid}").json()
        sections = (j.get("jobAd") or {}).get("sections") or {}
        text = "\n\n".join(
            html_to_text(sections[k].get("text") or "")
            for k in ("jobDescription", "qualifications", "additionalInformation")
            if sections.get(k)
        )
        loc = j.get("location") or {}
        arrangement: WorkArrangement = (
            "remote" if loc.get("remote") else "hybrid" if loc.get("hybrid") else "onsite"
        )
        return JobPosting(
            id=f"smartrecruiters:{c.token}:{pid}",
            title=j.get("name", ""),
            company=c.name,
            location=loc.get("fullLocation"),
            work_arrangement=arrangement,
            description=text,
            url=j.get("postingUrl"),
            posted_at=parse_date(j.get("releasedDate")),
            source=f"smartrecruiters:{c.token}",
        )

    def _bamboohr(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        """BambooHR's careers-site JSON (the list its own page loads), within robots.txt.
        Endpoints and fields checked against live boards (2026-10-02)."""
        base = f"https://{c.token}.bamboohr.com/careers"
        data = self.http.get(f"{base}/list", check_robots=True).json()
        listed = {str(j["id"]): j.get("jobOpeningName", "") for j in data.get("result", [])}
        return [self._bamboohr_job(c, base, jid) for jid in self._shortlist(query, listed)]

    def _bamboohr_job(self, c: CompanyBoard, base: str, jid: str) -> JobPosting:
        j = self.http.get(f"{base}/{jid}/detail", check_robots=True).json()["result"]["jobOpening"]
        # `atsLocation` often comes back with every field null: take each part from either.
        both = [j.get("location") or {}, j.get("atsLocation") or {}]
        parts = [
            next((str(d[k]) for d in both for k in keys if d.get(k)), "")
            for keys in (("city",), ("state",), ("addressCountry", "country"))
        ]
        place = ", ".join(p for p in parts if p) or None
        title = j.get("jobOpeningName", "")
        text = html_to_text(j.get("description") or "")
        arrangement: WorkArrangement = (
            "remote" if j.get("isRemote") else infer_arrangement(title, place, text[:500])
        )
        return JobPosting(
            id=f"bamboohr:{c.token}:{jid}",
            title=title,
            company=c.name,
            location=place,
            work_arrangement=arrangement,
            description=text,
            url=j.get("jobOpeningShareUrl") or f"{base}/{jid}",
            posted_at=parse_date(j.get("datePosted")),
            source=f"bamboohr:{c.token}",
        )

    def _pinpoint(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        """Pinpoint's public postings feed, within robots.txt. Field mapping from public
        examples, not verified against a live board."""
        url = f"https://{c.token}.pinpointhq.com/postings.json"
        data = self.http.get(url, check_robots=True).json()
        out = []
        for j in data.get("data", []):
            loc = j.get("location") or {}
            place = loc.get("name") or loc.get("city")
            title = j.get("title", "")
            parts = ("description", "key_responsibilities", "skills_knowledge_expertise")
            text = html_to_text("\n".join(str(j.get(k) or "") for k in parts))
            workplace = str(j.get("workplace_type") or "").lower().replace("-", "_")
            arrangement: WorkArrangement = {
                "remote": "remote",
                "hybrid": "hybrid",
                "onsite": "onsite",
                "on_site": "onsite",
            }.get(workplace) or infer_arrangement(title, place, text[:500])  # type: ignore[assignment]
            out.append(
                JobPosting(
                    id=f"pinpoint:{c.token}:{j['id']}",
                    title=title,
                    company=c.name,
                    location=place,
                    work_arrangement=arrangement,
                    description=text,
                    url=j.get("url"),
                    closes_at=parse_date(j.get("deadline_at")),
                    source=f"pinpoint:{c.token}",
                )
            )
        return out

    def _teamtailor(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        parts = urlsplit(c.url or "")
        base = f"{parts.scheme}://{parts.netloc}"
        feed = self.http.get(f"{base}/jobs.rss", check_robots=True)
        out = []
        for item in ElementTree.fromstring(feed.content).iter("item"):
            link = (item.findtext("link") or "").strip()
            ident = re.search(r"/jobs/(\d+)", link)
            places = [
                ", ".join(
                    x
                    for x in (loc.findtext(f"{{{_TT}}}city"), loc.findtext(f"{{{_TT}}}country"))
                    if x
                )
                for loc in item.iter(f"{{{_TT}}}location")
            ]
            location = "; ".join(p for p in places if p) or None
            title = (item.findtext("title") or "").strip()
            status = (item.findtext("remoteStatus") or "").lower()
            arrangement: WorkArrangement = (
                "remote" if status in ("fully", "remote") else "hybrid" if status == "hybrid"
                else infer_arrangement(title, location)
            )  # fmt: skip
            out.append(
                JobPosting(
                    id=f"teamtailor:{parts.netloc}:{ident[1] if ident else item.findtext('guid')}",
                    title=title,
                    company=c.name,
                    location=location,
                    work_arrangement=arrangement,
                    description=html_to_text(item.findtext("description") or ""),
                    url=link or None,
                    posted_at=_rfc822_date(item.findtext("pubDate")),
                    source=f"teamtailor:{parts.netloc}",
                )
            )
        return out

    # -------------------------------------------------------------- careers-site endpoints

    def _workday(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        """One board at a time, so a refusal is known before the next board asks."""
        with self._workday_turn:
            return self._workday_board(c, query)

    def _workday_board(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        m = _WORKDAY_URL.match(c.url or "")
        assert m is not None  # checked by CompanyBoard
        api = (
            f"https://{m['tenant']}.{m['dc']}.myworkdayjobs.com/wday/cxs/{m['tenant']}/{m['site']}"
        )
        self._workday_asked(c)
        try:
            listed, places = self._workday_listing(api, query)
        except SourceError as exc:
            self._reraise(exc, c)
        keep = self._shortlist(query, {k: str(row.get("title") or "") for k, row in listed.items()})
        if self.list_only:
            answered(self.settings, WORKDAY)
            return [self._workday_listed(c, m, path, listed[path]) for path in keep]
        jobs: list[JobPosting] = []
        for path in keep:
            try:
                jobs.append(self._workday_job(c, api, m["tenant"], path, places))
            except SourceError as exc:
                if (why := self._refused(exc, c)) is None:
                    raise
                self.errors[c.name] = str(why)  # keep what was read; ask no more
                return jobs
        answered(self.settings, WORKDAY)
        return jobs

    def _workday_asked(self, c: CompanyBoard | None) -> None:
        """Raise when Workday is set aside: resting (work the app starts) or refused earlier in
        this search (its board, if any, is tried once more at the end)."""
        if why := on_hold(self.settings, WORKDAY):
            raise SourceError(f"{BLOCKED_PREFIX}: Workday's careers sites are {why}")
        if WORKDAY in self._held:
            if c is not None:
                self._again.add(c.key)
            raise SourceError(f"{BLOCKED_PREFIX}: Workday's careers sites {ASKED_TO_WAIT}")

    def _refused(self, exc: SourceError, c: CompanyBoard | None) -> SourceError | None:
        """The error to report when `exc` was Workday refusing (a "too many requests" or a
        browser check), else None. All of Workday is then set aside for this search; a plain
        "slow down" gets one more try after its Retry-After, a browser check does not, and
        Workday rests between searches (`sources.rest`) once a refusal stands."""
        slow = slow_down_status(exc)
        if slow is None:
            return None
        self._held.add(WORKDAY)
        if c is not None:
            self._again.add(c.key)
        self._refused_at = time.monotonic()
        self._wait_s = max(self._wait_s, slow[1] or 0.0)
        self._refusals[WORKDAY] = self._refusals.get(WORKDAY, 0) + 1
        if bot_check(exc):
            self._bot_checked = True
            rest(self.settings, WORKDAY, "browser check")
            return SourceError(BOT_CHECKED)
        if self._refusals[WORKDAY] > 1 or self._wait_s > WORKDAY_RETRY_MAX_S:
            rest(self.settings, WORKDAY, "too many requests")
        return exc

    def _reraise(self, exc: SourceError, c: CompanyBoard | None) -> NoReturn:
        """Raise `exc`, or the plainer error `_refused` gives for it."""
        why = self._refused(exc, c)
        if why is None or why is exc:
            raise exc
        raise why from exc

    def enrich(self, job: JobPosting) -> JobPosting:
        """A listed Workday posting (`list_only`) with its full text, opened on its own; any
        other posting as it is. Raises SourceError when Workday refuses or is set aside."""
        m = _WORKDAY_JOB.match(job.url or "") if job.source.startswith("workday:") else None
        if m is None or job.description:
            return job
        self._workday_asked(None)
        api = (
            f"https://{m['tenant']}.{m['dc']}.myworkdayjobs.com/wday/cxs/{m['tenant']}/{m['site']}"
        )
        board = CompanyBoard(name=job.company, ats="workday", url=job.url)
        try:
            with self._workday_turn:
                full = self._workday_job(board, api, m["tenant"], m["path"], [])
        except SourceError as exc:
            self._reraise(exc, None)
        # The listing's id stays: verdicts, labels and the tracker already know the posting by it.
        return full.model_copy(update={"id": job.id, "location": full.location or job.location})

    def _workday_listed(
        self, c: CompanyBoard, m: re.Match[str], path: str, row: dict[str, Any]
    ) -> JobPosting:
        """A posting as Workday's listing shows it: title, place and age, no text yet."""
        title = str(row.get("title") or "")
        where = str(row.get("locationsText") or "").strip()
        location = None if not where or _N_LOCATIONS.match(where) else where
        posted = row.get("postedOn")
        return JobPosting(
            id=f"workday:{m['tenant']}:{workday_req_id(path, row)}",
            title=title,
            company=c.name,
            location=location,
            work_arrangement=infer_arrangement(title, location),
            description="",
            url=f"https://{m['tenant']}.{m['dc']}.myworkdayjobs.com/{m['site']}{path}",
            posted_at=date.today() - timedelta(days=workday_age_days(posted)) if posted else None,
            source=f"workday:{m['tenant']}",
        )

    def _workday_listing(
        self, api: str, query: SearchQuery
    ) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """(externalPath -> listing row, searched places). With a date window, the board's
        newest postings once (user's decision 2026-12-03: one listing, not a search per term);
        else the first `WORKDAY_TERMS` terms, at most `query.limit` postings each (the
        employer-feed reader looks for one job)."""
        places = country_names(query.country) or [p.lower() for p in query.locations]
        facets = self._workday_facets(api, places) if places else {}
        if facets is None:
            return {}, places  # the board's country filter has no entry for the searched country
        away = None if facets or self.open_abroad else elsewhere(query)
        if query.posted_within_days:
            days = query.posted_within_days
            return self._workday_list(api, facets, "", days, WORKDAY_RECENT_MAX, away), places
        listed: dict[str, dict[str, Any]] = {}
        terms = query.search_terms()[:WORKDAY_TERMS]
        per_term = max(WORKDAY_PAGE, WORKDAY_MAX_LISTED // len(terms))
        per_term = min(per_term, max(WORKDAY_PAGE, query.limit))
        for term in terms:
            listed.update(self._workday_list(api, facets, term, None, per_term, away))
        return listed, places

    def _workday_facets(self, api: str, places: list[str]) -> dict[str, list[str]] | None:
        """The board's country filter for `places` (None: it has no entry for them), asked
        once per `WORKDAY_FACETS_KEEP_S`: it rarely changes, and each ask is a request."""
        key = (api, tuple(places))
        with _FACETS_LOCK:
            kept = _KEPT_FACETS.get(key)
        if kept and time.monotonic() - kept[0] < WORKDAY_FACETS_KEEP_S:
            return kept[1]
        first = self.http.post(
            f"{api}/jobs", json=_workday_body({}, "", 0, 1), check_robots=True
        ).json()
        facets = workday_location_facets(first.get("facets") or [], places)
        with _FACETS_LOCK:
            _KEPT_FACETS[key] = (time.monotonic(), facets)
        return facets

    def _workday_list(
        self,
        api: str,
        facets: dict[str, list[str]],
        term: str,
        max_days: int | None = None,
        max_listed: int = WORKDAY_MAX_LISTED,
        away: Callable[[str], bool] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """externalPath -> listing row for one search term ("" lists the newest postings), paging up
        to `max_listed` and skipping postings older than `max_days` (their "Posted 3 Days Ago"
        label) and, when given, those whose listed `locationsText` is `away` (based
        elsewhere). A page with nothing recent ends the listing. UNVERIFIED: an empty search
        is assumed to list newest first, as careers sites show it; if not, `max_listed`
        still bounds it."""
        listed: dict[str, dict[str, Any]] = {}
        total = max_listed
        for offset in range(0, max_listed, WORKDAY_PAGE):
            body = _workday_body(facets, term, offset, WORKDAY_PAGE)
            data = self.http.post(f"{api}/jobs", json=body, check_robots=True).json()
            if offset == 0:
                total = int(data.get("total") or 0)  # later pages report 0
            page = data.get("jobPostings") or []
            recent = [
                p
                for p in page
                if max_days is None or workday_age_days(p.get("postedOn")) <= max_days
            ]
            listed.update(
                {
                    p["externalPath"]: p
                    for p in recent
                    if not (away and away(str(p.get("locationsText") or "")))
                }
            )
            if len(page) < WORKDAY_PAGE or offset + WORKDAY_PAGE >= total or not recent:
                break
        return listed

    def _workday_job(
        self, c: CompanyBoard, api: str, tenant: str, path: str, places: list[str]
    ) -> JobPosting:
        info = self.http.get(f"{api}{path}", check_robots=True).json()["jobPostingInfo"]
        text = html_to_text(info.get("jobDescription") or "")
        locations = [info.get("location"), *(info.get("additionalLocations") or [])]
        location = _pick_location([str(x) for x in locations if x], places)
        return JobPosting(
            id=f"workday:{tenant}:{info.get('jobReqId') or info['id']}",
            title=info.get("title", ""),
            company=workday_brand(info, c.name),
            location=location,
            work_arrangement=infer_arrangement(info.get("remoteType"), info.get("title"), location),
            description=text,
            url=info.get("externalUrl"),
            posted_at=parse_date(info.get("startDate")),
            source=f"workday:{tenant}",
        )

    def _icims(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        parts = urlsplit(c.url or "")
        base = f"{parts.scheme}://{parts.netloc}"
        listed: dict[str, str] = {}
        for term in query.search_terms():
            for page in range(ICIMS_MAX_PAGES):
                params = {"ss": 1, "searchKeyword": term, "in_iframe": 1, "pr": page}
                body = self.http.get(f"{base}/jobs/search", params=params, check_robots=True).text
                found = {m["url"]: html.unescape(m["title"]) for m in _ICIMS_LINK.finditer(body)}
                if not found.keys() - listed.keys():
                    break
                listed.update(found)
        jobs = []
        for url in self._shortlist(query, listed):
            page_html = self.http.get(url, params={"in_iframe": 1}, check_robots=True).text
            for node in extract_jsonld_jobs(page_html)[:1]:
                job = posting_from_jsonld(node, source=f"icims:{parts.netloc}", url=url)
                jobs.append(job.model_copy(update={"company": c.name, "url": url}))
        return jobs

    def _careers_page(self, c: CompanyBoard, query: SearchQuery) -> list[JobPosting]:
        assert c.url is not None
        page = self.http.get(c.url, check_robots=True).text
        nodes: list[dict[str, Any]] = extract_jsonld_jobs(page)
        if not nodes:
            raise SourceError(f"no schema.org JobPosting found at {c.url}; add the ATS instead")
        jobs = [posting_from_jsonld(n, source=f"careers:{c.name}", url=c.url) for n in nodes]
        return [
            j.model_copy(update={"company": c.name}) if j.company == "unknown" else j for j in jobs
        ]


def _workday_body(
    facets: dict[str, list[str]], term: str, offset: int, limit: int
) -> dict[str, Any]:
    return {"appliedFacets": facets, "limit": limit, "offset": offset, "searchText": term}


def _leaf_facets(facets: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    """(facetParameter, values) for every facet; Workday nests some under group facets."""
    out: list[tuple[str, list[dict[str, Any]]]] = []
    for f in facets:
        values = f.get("values") or []
        nested = [v for v in values if "facetParameter" in v]
        out += _leaf_facets(nested)
        leaves = [v for v in values if "facetParameter" not in v and "id" in v]
        if leaves:
            out.append((str(f.get("facetParameter", "")), leaves))
    return out


def workday_location_facets(
    facets: list[dict[str, Any]], places: list[str]
) -> dict[str, list[str]] | None:
    """Workday filter selecting `places`. Each tenant names its location facets differently
    (Location_Country, locationCountry, locations, primarylocation), so match value labels.
    {} = no usable facet (search unfiltered); None = a country facet exists but lacks the place.
    """
    in_places = located_in(places)
    best: tuple[str, list[str]] | None = None
    country_facet = False
    for param, values in _leaf_facets(facets):
        low = param.lower()
        if "location" not in low and "country" not in low:
            continue
        ids = [str(v["id"]) for v in values if in_places(str(v.get("descriptor", "")))]
        if "country" in low:
            country_facet = True
            if ids:
                return {param: ids}
        elif ids and (best is None or len(ids) > len(best[1])):
            best = (param, ids)
    if best:
        return {best[0]: best[1]}
    return None if country_facet else {}


def elsewhere(query: SearchQuery) -> Callable[[str], bool] | None:
    """Whether a listed location is based where the search would set the posting aside, so
    it is never opened (user's report 2026-12-02: a board without a country filter opened
    postings worldwide, each one more slow request, only for the location rule to drop them).
    It names only other countries, or is remote from none of the remote countries chosen.
    "2 Locations", or a label naming no country, is opened. None without a search country.
    UNVERIFIED: Workday's `locationsText` listing field is mapped from its public responses
    as commonly seen; a board without it is unaffected."""
    code = country_code(query.country)
    if code is None:
        return None

    def away(label: str) -> bool:
        named = countries_named(label)
        if named is None or ANYWHERE in named:
            return False
        if re.search(r"\bremote\b", label, re.IGNORECASE):
            return not remote_country_ok(label, query.remote_countries)
        return code not in named

    return away


_KEPT_FACETS: dict[tuple[str, tuple[str, ...]], tuple[float, dict[str, list[str]] | None]] = {}
_FACETS_LOCK = threading.Lock()


def forget_kept_facets() -> None:
    """Drop every kept Workday country filter (tests start without them)."""
    with _FACETS_LOCK:
        _KEPT_FACETS.clear()


def workday_req_id(path: str, row: dict[str, Any]) -> str:
    """The requisition id a listed posting's own page gives as `jobReqId`, so a posting keeps
    one id whether it was listed or opened: Workday shows it in `bulletFields` and ends the
    posting's path with it ("..._R1324330-1"; checked on Danaher's and Pfizer's boards,
    2026-12-09). UNVERIFIED elsewhere: without such a field, the path's end less its "-1"."""
    tail = path.rsplit("/", 1)[-1].rsplit("_", 1)[-1]
    for field in row.get("bulletFields") or []:
        if field and str(field) in tail:
            return str(field)
    return re.sub(r"-\d+$", "", tail) or path


def workday_brand(info: dict[str, Any], company: str) -> str:
    """The employer a posting names on a group's shared board (Danaher's carries Abcam, Cytiva,
    Sciex ... jobs), read from its logo's alt text ("Abcam Logo"); else the board's company.
    Single-brand boards leave it empty; a short code ("BED Logo") is not trusted as a name."""
    alt = str((info.get("logoImage") or {}).get("alt") or "")
    brand = re.sub(r"\s*\blogo\s*$", "", alt, flags=re.IGNORECASE).strip()
    return brand if len(brand) > 3 and brand.lower() not in ("company", "careers") else company


def _pick_location(locations: list[str], places: list[str]) -> str | None:
    """The posting's location that is in the searched area, else its primary location."""
    if places:
        in_places = located_in(places)
        for loc in locations:
            if in_places(loc):
                return loc
    return locations[0] if locations else None


def _ashby_location(job: dict[str, Any]) -> str | None:
    """Ashby's location with the region and country its address states ("Boston" ->
    "Boston, Massachusetts, United States"), so a town abroad is not taken for one nearby.
    A posting with secondary locations keeps its plain location: one of them may be in reach."""
    location = str(job.get("location") or "").strip()
    address = (job.get("address") or {}).get("postalAddress") or {}
    country = str(address.get("addressCountry") or "").strip()
    if not location or not country or job.get("secondaryLocations"):
        return location or None
    if country.lower() in location.lower():
        return location
    region = str(address.get("addressRegion") or "").strip()
    extra = [region] if region and region.lower() not in location.lower() else []
    return ", ".join([location, *extra, country])


_TT = "https://teamtailor.com/locations"  # namespace of Teamtailor's RSS location fields
_POSTED_AGO = re.compile(r"(\d+)\+?\s+days?\s+ago", re.IGNORECASE)


def workday_age_days(label: str | None) -> int:
    """Days since posting from Workday's list label ("Posted Today", "Posted 30+ Days Ago").
    Unreadable labels count as new, so a posting is never skipped on a guess."""
    low = (label or "").lower()
    if "yesterday" in low:
        return 1
    m = _POSTED_AGO.search(low)
    if m:
        return int(m[1]) + (1 if "+" in low else 0)  # "30+" means more than 30
    return 0


def _rfc822_date(value: str | None) -> date | None:
    try:
        return parsedate_to_datetime(value).date() if value else None
    except (TypeError, ValueError):
        return None
