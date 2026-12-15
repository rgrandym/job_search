"""Search pipeline used by the Search button, the REST API, and the agents.

1. Capture     sources (per title, location, distance, salary)  -> postings
2. Pre-filter  deterministic: hard exclusions + cheap ranking    -> shortlist
3. Enrich      full descriptions for shortlisted snippet-only postings (e.g. Reed)
4. Summarise   ProfileSummary, saved profile or search quality model on a cache miss
5. Screen      job_matcher (screening model) judges the shortlist -> true matches
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Annotated, Any, Literal, NamedTuple, TypeVar

from pydantic import BaseModel, Field, TypeAdapter

from src.core import progress
from src.core.config import Settings
from src.core.llm import UsageSink
from src.core.llm.calls import call_group, cancel_group, clear_group
from src.core.llm_provider import LLMError
from src.jobs.fetcher import (
    ALL_SOURCES,
    REMOTE_SEARCH_SOURCES,
    JobSource,
    build_sources,
    dedupe,
    fetch_all,
)
from src.jobs.matcher import JobMatcher, build_profile
from src.jobs.models import (
    JobPosting,
    JobVerdict,
    MatchReport,
    MatchResult,
    ProfileSummary,
    SearchIntent,
    SearchQuery,
)
from src.jobs.places import FILE as PLACES_FILE
from src.jobs.places import LOOKUP_DELAY_S, PlaceLookup, check_area
from src.jobs.profile_memory import (
    ProfileMemory,
    ProfileRecord,
    cv_fingerprint,
    family_of,
    family_terms,
    intent_fingerprint,
    intent_text,
    pivot_titles,
    role_family,
    searched_families,
    summarize_profile,
)
from src.jobs.screener import VerdictCache, apply_verdicts, screen_jobs
from src.jobs.sources.base import (
    BLOCKED_PREFIX,
    HttpFetcher,
    SourceError,
    is_blocked,
    plain_reason,
    site_unavailable,
)
from src.jobs.sources.browser import BrowserFetcher
from src.jobs.sources.companies import (
    ASKED_TO_WAIT,
    BOT_CHECKED,
    CompanyCareersSource,
    EmployerFeedReader,
)
from src.jobs.sources.gmail_alerts import GmailAlertSource, GmailAuth
from src.jobs.sources.pages import PostingPages
from src.jobs.sources.public_boards import LinkedInSource
from src.services import (
    company_discovery,
    connections,
    cv_service,
    history,
    labels,
    learning,
    saved,
    tracker,
)
from src.services.connections import PlanLimit
from src.services.intent import get_intent
from src.services.workspace import Workspace
from src.tools.search_tools import board_terms, company_key, shares_role_words

Emit = Callable[[str, dict[str, Any]], Awaitable[None]]
T = TypeVar("T")
# After Stop, a run gets this long to hand back its partial results before it is cancelled
# (model calls are killed or cut off at once, so a stopped pipeline returns almost at once).
STOP_GRACE_S = 0.5
# Postings with less text than this get their full posting opened before screening.
ENRICH_BELOW = 600
BOARD_TERMS = 16  # core/progression searches retained when widening
ADJACENT_TERMS = 8  # additional searches, never taken from the normal plan
# Server-side search by title.
KEYWORD_SOURCES = {
    "reed", "cv_library", "adzuna", "linkedin_search", "totaljobs", "jobs_ac_uk", "nhs_jobs",
}  # fmt: skip
# Large employer feeds (Workday, iCIMS, ...) get the same terms, or a pharma's HR and finance
# roles would fill the shortlist; they match titles loosely (`SearchQuery.is_loosely_relevant`).
TARGETED_SOURCES = KEYWORD_SOURCES | {"company"}


async def _noop(_: str, __: dict[str, Any]) -> None:
    return None


# Role areas whose listing threshold the user may set apart from the search's (core roles use
# the search's threshold).
AreaTier = Literal["progression", "adjacent"]
AreaThresholds = dict[AreaTier, Annotated[float, Field(ge=0, le=100)]]
_AREA_THRESHOLDS: TypeAdapter[AreaThresholds] = TypeAdapter(AreaThresholds)


def parse_area_thresholds(raw: object) -> AreaThresholds:
    """Per-area thresholds from an untyped message (the chat socket); invalid input raises."""
    return _AREA_THRESHOLDS.validate_python(raw or {})


class SearchRequest(BaseModel):
    query: SearchQuery
    use_cv: bool = True
    smart: bool = Field(True, description="Screen the shortlist with the job_matcher")
    threshold: float | None = None
    refresh_summary: bool = False
    profile_key: str | None = Field(
        None, description="Use this stored profile summary instead of the remembered default"
    )
    widen: bool = Field(
        False,
        description="Also search the adjacent role families the profile proposes (titles empty)",
    )
    area_thresholds: AreaThresholds = Field(
        default_factory=dict,
        description="Listing threshold per role area (e.g. lower for adjacent roles); "
        "areas left out use `threshold`",
    )
    run_id: str | None = Field(None, description="Client id, so the search can be stopped")


class SourceReport(BaseModel):
    """What one source contributed to a search."""

    name: str
    status: Literal["used", "failed", "skipped"]
    fetched: int = 0  # postings returned (before de-duplication across sources)
    detail: str | None = None


class SearchOutcome(BaseModel):
    report: MatchReport
    fetched: int
    alert_only: bool = False
    sources: list[SourceReport] = Field(default_factory=list)
    cv_titles: list[str] = Field(
        default_factory=list, description="Titles taken from the CV profile (titles left empty)"
    )
    errors: dict[str, str] = Field(default_factory=dict)
    skipped_sources: dict[str, str] = Field(default_factory=dict)
    summary_from_memory: bool | None = None
    smart_unavailable: str | None = None
    limit: PlanLimit | None = Field(
        None, description="A plan ran out with jobs left unjudged: stop, switch or wait"
    )
    handovers: list[str] = Field(
        default_factory=list, description="Tasks the other plan took over (a spent plan)"
    )
    seconds: float = 0.0
    cancelled: bool = Field(False, description="The user stopped the search")
    unscreened: int = Field(0, description="Shortlisted jobs not yet judged (continue them)")
    history_id: str | None = None
    families: dict[str, str] = Field(
        default_factory=dict, description="Role families searched: name -> tier"
    )
    progress_log: list[str] = Field(
        default_factory=list, description="The progress lines, with seconds since the start"
    )


# Running searches by run id, so a stop request (another HTTP call) can reach them.
_RUNS: dict[str, asyncio.Event] = {}
_stop: ContextVar[asyncio.Event | None] = ContextVar("search_stop", default=None)
# (start time, lines) of the running search's progress log, saved with its outcome.
_log: ContextVar[tuple[float, list[str]] | None] = ContextVar("search_log", default=None)
LOG_LINES = 600


def _stopped() -> bool:
    event = _stop.get()
    return event is not None and event.is_set()


async def _until_stopped(work: Awaitable[T], default: T) -> T:
    """`work`'s result, or `default` as soon as the user presses Stop. The abandoned worker
    thread ends on its own: HTTP requests and CLI model calls refuse to run once stopped."""
    event = _stop.get()
    if event is None:
        return await work
    task = asyncio.ensure_future(work)
    stopper = asyncio.ensure_future(event.wait())
    await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
    stopper.cancel()
    if task.done():
        return task.result()
    task.add_done_callback(lambda t: t.cancelled() or t.exception())  # nobody awaits it
    return default


class SearchStopped(ValueError):
    """The user stopped a run that could not hand back its partial results in time."""


async def _stoppable(work: Awaitable[SearchOutcome]) -> SearchOutcome:
    """`work`, ended within STOP_GRACE_S of Stop. A stopped pipeline normally returns its
    partial outcome at once; whatever is still busy after the grace is cancelled outright
    (like Ctrl+C, without restarting the app). Abandoned worker threads end on their own:
    requests, Chrome and model calls all refuse to run once the run is cancelled."""
    event = _stop.get()
    task = asyncio.ensure_future(work)
    if event is None:
        return await task
    stopper = asyncio.ensure_future(event.wait())
    await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
    if not task.done():
        await asyncio.wait({task}, timeout=STOP_GRACE_S)
    stopper.cancel()
    if task.done():
        return task.result()
    task.cancel()
    await asyncio.wait({task}, timeout=1)
    raise SearchStopped("Search stopped")


def stop_search(run_id: str) -> bool:
    """Stop a running search: skip what has not started and kill its in-flight model calls.
    Work already done (postings found, verdicts returned) is kept."""
    event = _RUNS.get(run_id)
    if event is None:
        return False
    event.set()
    cancel_group(run_id)
    return True


def running_searches() -> int:
    """How many searches (or continuations) are running now."""
    return len(_RUNS)


@asynccontextmanager
async def _running(run_id: str | None) -> AsyncIterator[str]:
    """Register a run so it can be stopped; model calls inside join its cancellable group."""
    run_id = run_id or uuid.uuid4().hex
    event = _RUNS[run_id] = asyncio.Event()
    tokens = (_stop.set(event), call_group.set(run_id), _log.set((time.monotonic(), [])))
    try:
        yield run_id
    finally:
        _RUNS.pop(run_id, None)
        if not event.is_set():  # a stopped run's group stays cancelled for threads left behind
            clear_group(run_id)
        _stop.reset(tokens[0])
        call_group.reset(tokens[1])
        _log.reset(tokens[2])


async def run_search(
    ws: Workspace,
    req: SearchRequest,
    emit: Emit = _noop,
    usage_sink: UsageSink | None = None,
) -> SearchOutcome:
    """Execute the full pipeline and store the report in the workspace.

    Every stage reports what it is doing through `emit("search_progress", ...)`, so the UI
    and the agent chat can show live, detailed progress. `stop_search(req.run_id)` stops it
    early; the partial outcome is still returned and recorded.
    """
    async with _running(req.run_id):
        return await _stoppable(_run_search(ws, req, emit, usage_sink))


async def _run_search(
    ws: Workspace, req: SearchRequest, emit: Emit, usage_sink: UsageSink | None
) -> SearchOutcome:
    t0 = time.monotonic()
    outcome, query, cv = await _collect(ws, req, emit, usage_sink)
    ws.last_query, ws.last_report = query, outcome.report
    outcome.seconds = round(time.monotonic() - t0, 2)
    _take_log(outcome)
    outcome.history_id = history.record(ws, req, outcome).id
    _learn_employers(ws, outcome.report)
    labels.attach_verdicts(ws, outcome.report, ws.last_models)  # labelled postings seen again
    history.log_family_yield(
        ws, outcome.history_id, _owner(ws, cv), outcome.families, outcome.report
    )
    return await _finish(outcome, emit)


async def _collect(
    ws: Workspace,
    req: SearchRequest,
    emit: Emit,
    usage_sink: UsageSink | None,
    known: MatchReport | None = None,
    new_alerts_only: bool | None = None,
) -> tuple[SearchOutcome, SearchQuery, Any]:
    """Fetch, pre-filter and judge: the search pipeline up to its outcome (not yet saved).
    With `known` (a retry of failed sources), jobs already among those results are left out.
    Returns (outcome, the board query searched, the CV)."""
    names, gmail_skipped = _source_names(ws, req)
    if req.smart:
        for warning in await asyncio.to_thread(connections.plan_warnings, ws):
            await _say(emit, "plan", warning)
    cv = await _load_cv(ws, req, emit, usage_sink)
    if cv is not None and req.smart and ws.llm_ready():
        await _learn_from_reasons(ws, emit, usage_sink)
    intent = get_intent(ws)
    query, profile = await _plan_query(ws, req, cv, intent, emit, usage_sink)
    cv_key = f"{ws.active_cv_id}:{cv_fingerprint(cv)}" if cv and ws.active_cv_id else None
    if "company" in names:
        await _ensure_company_boards(ws, emit)
    sources, skipped = build_sources(
        names,
        settings=ws.settings,
        cv_key=cv_key,
        # "Search new alerts for this CV"; a retry keeps what its search asked for.
        new_alerts_only=names == ["gmail_alerts"] if new_alerts_only is None else new_alerts_only,
    )
    skipped |= gmail_skipped
    relocate = bool(cv is not None and cv.preferences.willing_to_relocate)
    for src in sources:
        if hasattr(src, "open_abroad"):  # company feeds open postings abroad only then
            src.open_abroad = relocate
        if hasattr(src, "list_only"):  # Workday's postings are opened for the shortlist only
            src.list_only = True
    counts: dict[str, int] = {}
    jobs, errors = await _capture(
        sources, req.query, query, counts, emit, ws.settings.source_workers
    )
    if known is not None:
        jobs = await _unseen(known, jobs, emit)
    jobs, applied, dismissed = await _set_aside(ws, jobs, emit)

    ctx = _Context(req, cv, query, intent, profile)
    matched = await _match(ws, ctx, jobs, sources, errors, emit, usage_sink)
    matched.report.applied, matched.report.dismissed = applied, dismissed
    families = _attribute(matched.report, req.widen)
    tracker.annotate(ws, matched.report)
    outcome = SearchOutcome(
        report=matched.report,
        fetched=len(jobs),
        alert_only=query.sources == ["gmail_alerts"],
        errors=errors,
        skipped_sources=skipped,
        sources=_source_report(sources, counts, errors, skipped),
        cv_titles=list(query.titles) if profile else [],
        summary_from_memory=matched.summary_from_memory,
        smart_unavailable=matched.smart_unavailable,
        cancelled=_stopped(),
        unscreened=count_unscreened(ws, req, matched.report),
        families=families,
    )
    _note_limits(ws, outcome)
    if matched.complete:
        _mark_gmail_analysed(sources, outcome.report)
    return outcome, query, cv


async def retry_sources(
    ws: Workspace,
    history_id: str,
    names: list[str] | None = None,
    emit: Emit = _noop,
    usage_sink: UsageSink | None = None,
    run_id: str | None = None,
) -> SearchOutcome:
    """Search again only the sources that failed in a past search (`names`, or every failed
    one) with its filters, adding the new jobs they find to its results. Everything else is
    kept as it was; the history entry is updated."""
    async with _running(run_id):
        return await _stoppable(_retry(ws, history_id, names, emit, usage_sink))


async def _retry(
    ws: Workspace,
    history_id: str,
    names: list[str] | None,
    emit: Emit,
    usage_sink: UsageSink | None,
) -> SearchOutcome:
    t0 = time.monotonic()
    req, outcome = history.open_entry(ws, history_id)
    failed = [s.name for s in outcome.sources if s.status == "failed" or _unavailable(s)]
    wanted = [name for name in (names or failed) if name in failed]
    if not wanted:
        raise ValueError("No failed source to search again in this search")
    await _say(emit, "plan", f"Searching again only: {', '.join(wanted)}")
    retry = req.model_copy(update={"query": req.query.model_copy(update={"sources": wanted})})
    new, _, _ = await _collect(
        ws, retry, emit, usage_sink, known=outcome.report, new_alerts_only=outcome.alert_only
    )
    _merge(outcome, new, wanted)
    outcome.unscreened = count_unscreened(ws, req, outcome.report)
    outcome.seconds = round(outcome.seconds + time.monotonic() - t0, 2)
    _take_log(outcome)
    history.update(ws, history_id, outcome)
    labels.attach_verdicts(ws, outcome.report, ws.last_models)
    ws.last_report = outcome.report
    return await _finish(outcome, emit)


def _unavailable(src: SourceReport) -> bool:
    """A source skipped because its site was down: worth searching again when it is back."""
    return src.status == "skipped" and site_unavailable(src.detail)


async def _unseen(known: MatchReport, jobs: list[JobPosting], emit: Emit) -> list[JobPosting]:
    """`jobs` that are not already among a search's results (same id, or the same role at
    the same place), so a retry never judges or lists a job twice."""

    def keys(job: JobPosting) -> set[tuple[str, str]]:
        role = f"{tracker.role_id(job.title, job.company)}|{(job.location or '').casefold()}"
        return {("id", job.id), ("role", role)}

    seen = set().union(*(keys(r.job) for r in known.all_results()))
    fresh = [job for job in jobs if not keys(job) & seen]
    if len(fresh) < len(jobs):
        await _say(emit, "prefilter", f"{len(jobs) - len(fresh)} already in these results")
    return fresh


def _merge(outcome: SearchOutcome, new: SearchOutcome, retried: list[str]) -> None:
    """Add a retry's results to its search (in place): its jobs ranked into the buckets as
    screening ranks them, its source rows and errors in place of the failed ones."""
    rep, add = outcome.report, new.report
    rep.matches = sorted([*rep.matches, *add.matches], key=lambda r: r.rank_key(), reverse=True)
    rep.to_check = sorted([*rep.to_check, *add.to_check], key=lambda r: r.rank_key(), reverse=True)
    rep.below_threshold = sorted(
        [*rep.below_threshold, *add.below_threshold],
        key=lambda r: (r.verdict is not None, r.rank_key()),
        reverse=True,
    )
    rep.excluded += add.excluded
    rep.applied, rep.dismissed = (
        _once(rep.applied + add.applied),
        _once(rep.dismissed + add.dismissed),
    )
    rep.not_retrieved += add.not_retrieved
    rep.screened = rep.screened or add.screened
    rep.summary = rep.summary or add.summary
    rows = {s.name: s for s in new.sources}
    outcome.sources = [rows.pop(s.name, s) for s in outcome.sources] + list(rows.values())
    names = set(retried)
    errors = {k: v for k, v in outcome.errors.items() if k.split(":")[0] not in names}
    for key, value in new.errors.items():
        errors[f"{key} (retry)" if key in errors else key] = value
    outcome.errors = errors
    outcome.skipped_sources = {
        k: v for k, v in outcome.skipped_sources.items() if k not in names
    } | new.skipped_sources
    outcome.fetched += new.fetched
    outcome.smart_unavailable = outcome.smart_unavailable or new.smart_unavailable
    outcome.limit = new.limit or outcome.limit
    outcome.handovers = list(dict.fromkeys([*outcome.handovers, *new.handovers]))
    outcome.cancelled = new.cancelled


async def continue_search(
    ws: Workspace,
    history_id: str,
    emit: Emit = _noop,
    usage_sink: UsageSink | None = None,
    run_id: str | None = None,
) -> SearchOutcome:
    """Judge the shortlisted jobs a stopped (or partly failed) search left unjudged, keeping
    every verdict it already has. Nothing is fetched again; the history entry is updated."""
    async with _running(run_id):
        return await _stoppable(_continue(ws, history_id, emit, usage_sink))


async def _continue(
    ws: Workspace, history_id: str, emit: Emit, usage_sink: UsageSink | None
) -> SearchOutcome:
    t0 = time.monotonic()
    req, outcome = history.open_entry(ws, history_id)
    report = outcome.report
    judged = {r.job.id for r in report.all_results() if r.verdict}
    pending = [job for job in _shortlist(report, ws.settings) if job.id not in judged]
    if not pending:
        raise ValueError("Every shortlisted job in this search has already been judged")
    await _say(emit, "plan", f"Continuing: {len(pending)} shortlisted jobs left to judge")
    return await _rejudge(ws, history_id, req, outcome, pending, emit, usage_sink, t0)


async def recheck_postings(
    ws: Workspace,
    history_id: str,
    job_ids: list[str] | None = None,
    description: str | None = None,
    emit: Emit = _noop,
    usage_sink: UsageSink | None = None,
    run_id: str | None = None,
    automatic: bool = False,
) -> SearchOutcome:
    """Read the full posting of results whose requirements could not be checked (`job_ids`,
    or every such result) and judge them again with their requirements; or judge one job on
    the `description` the user pasted. Other verdicts are kept; the history entry is updated.
    `automatic`: the follow-up a search starts itself, within that search's LinkedIn allowance."""
    async with _running(run_id):
        return await _stoppable(
            _recheck(ws, history_id, job_ids, description, emit, usage_sink, automatic)
        )


async def _recheck(
    ws: Workspace,
    history_id: str,
    job_ids: list[str] | None,
    description: str | None,
    emit: Emit,
    usage_sink: UsageSink | None,
    automatic: bool = False,
) -> SearchOutcome:
    t0 = time.monotonic()
    req, outcome = history.open_entry(ws, history_id)
    results = outcome.report.scored()
    wanted = set(job_ids or [])
    targets = [
        r for r in results
        if r.job.id in wanted
        or (not wanted and r.verdict is not None and not r.verdict.requirements_checked)
    ]  # fmt: skip
    if not targets:
        raise ValueError("No job in this search is waiting for its full posting")
    fresh = await _read_postings(ws, targets, description, outcome.errors, emit, automatic)
    if not fresh:
        await _say(emit, "enrich", "No fuller posting could be read; paste its text instead")
        return await _finish(outcome, emit)
    for r in targets:
        if r.job.id in fresh:
            r.job, r.verdict, r.passed = fresh[r.job.id], None, False
    jobs = list(fresh.values())
    return await _rejudge(ws, history_id, req, outcome, jobs, emit, usage_sink, t0)


async def _read_postings(
    ws: Workspace,
    targets: list[MatchResult],
    description: str | None,
    errors: dict[str, str],
    emit: Emit,
    automatic: bool = False,
) -> dict[str, JobPosting]:
    """The pasted text for one job, or the full postings that could be read now."""
    if description is not None:
        text = description.strip()
        if len(targets) != 1:
            raise ValueError("Paste the description of one job at a time")
        if len(text) < 200:
            raise ValueError("Paste the whole job description, requirements included")
        job = targets[0].job
        return {job.id: job.model_copy(update={"description": text})}
    await _say(emit, "enrich", f"Opening the full posting of {len(targets)} job(s)")
    names = sorted({r.job.source for r in targets} & set(ALL_SOURCES))
    sources, _ = build_sources(names, settings=ws.settings)
    found: dict[str, str] = {}
    jobs = [r.job for r in targets]
    # Results are already on screen: this may take longer and wait out LinkedIn's slow-downs.
    settings = ws.settings.model_copy(
        update={
            "enrich_budget_s": ws.settings.recheck_budget_s,
            "linkedin_max_requests": ws.settings.linkedin_followup_requests
            if automatic
            else ws.settings.linkedin_max_requests,
            "linkedin_followup_requests": 0,  # nothing follows a recheck
            "keep_rests": automatic,
        }
    )
    read = await _until_stopped(
        asyncio.to_thread(_enrich, jobs, sources, found, settings, True, _thread_note(emit)),
        {},
    )
    errors |= found
    fresh = {k: v for k, v in read.items() if len(v.description) > ENRICH_BELOW}
    await _say(emit, "enrich", f"Read {len(fresh)} of {len(targets)} full postings")
    return fresh


async def _rejudge(
    ws: Workspace,
    history_id: str,
    req: SearchRequest,
    outcome: SearchOutcome,
    jobs: list[JobPosting],
    emit: Emit,
    usage_sink: UsageSink | None,
    t0: float,
) -> SearchOutcome:
    """Judge `jobs` within a past search, keeping its other verdicts, and save it in place."""
    report = outcome.report
    if not ws.llm_ready():
        raise ValueError("Connect an LLM in Settings to continue screening")
    previous = {r.job.id: r.verdict for r in report.all_results() if r.verdict}
    cv = await _load_cv(ws, req, emit, usage_sink)
    intent = get_intent(ws)
    summary = (
        report.summary
        or (
            pinned_profile(ws, cv, req.profile_key)
            or await get_summary(ws, cv, req.query, False, emit, usage_sink, intent, role="quality")
        )[0]
    )
    threshold = ws.settings.score_threshold if req.threshold is None else req.threshold
    errors = await _screen(
        ws, summary, jobs, req.query, report, threshold, emit, usage_sink,
        screening_base(cv, req.query), previous, intent_text(intent),
        area_thresholds(summary, req, [r.job for r in report.scored()]), _judged_cv(ws, cv),
    )  # fmt: skip
    outcome.errors = {k: v for k, v in outcome.errors.items() if not k.startswith("screening")}
    outcome.errors |= {f"screening {i}": e for i, e in enumerate(errors)}
    outcome.smart_unavailable = None
    outcome.cancelled = _stopped()
    outcome.unscreened = count_unscreened(ws, req, report)
    _note_limits(ws, outcome)
    outcome.seconds = round(outcome.seconds + time.monotonic() - t0, 2)
    outcome.history_id = history_id
    _take_log(outcome)
    history.update(ws, history_id, outcome)
    labels.attach_verdicts(ws, report, ws.last_models)
    history.log_family_yield(ws, history_id, _owner(ws, cv), outcome.families, report)
    ws.last_report = report
    return await _finish(outcome, emit)


async def _set_aside(
    ws: Workspace, jobs: list[JobPosting], emit: Emit
) -> tuple[list[JobPosting], list[MatchResult], list[MatchResult]]:
    """Jobs already applied for, ruled out (N/A), deleted from a search or labelled (reviewed
    already) leave before screening (no model calls); a label carries its note as the reason."""
    keep, applied, dismissed = tracker.set_aside(ws, jobs)
    ruled_out = len(dismissed)
    label_of = labels.labelled(ws)
    searchable, labelled = [], 0
    for job in keep:
        item = label_of(job)
        if item is None:
            searchable.append(job)
            continue
        labelled += 1
        reason = f"you labelled it {item.label}" + (f": {item.note}" if item.note else "")
        dismissed.append(MatchResult(job=job, excluded=True, exclusion_reasons=[reason]))
    if applied or dismissed:
        await _say(
            emit,
            "prefilter",
            f"Set aside {len(applied)} already applied for, {ruled_out} marked N/A or deleted "
            f"and {labelled} you labelled (reviewed already)",
        )
    return searchable, _once(applied), _once(dismissed)


def _once(results: list[MatchResult]) -> list[MatchResult]:
    """One set-aside entry per role: the same job seen on two boards is listed once."""
    seen: set[str] = set()
    out = []
    for r in results:
        key = tracker.role_id(r.job.title, r.job.company)
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


async def _finish(outcome: SearchOutcome, emit: Emit) -> SearchOutcome:
    matches = len(outcome.report.matches)
    found = "true matches" if outcome.report.screened else "above threshold"
    stopped = "Stopped" if outcome.cancelled else "Done"
    left = f"; {outcome.unscreened} shortlisted jobs not judged yet" if outcome.unscreened else ""
    unread = len(outcome.report.to_check)
    check = f" (+{unread} to check: full posting not read yet)" if unread else ""
    await _say(
        emit,
        "done",
        f"{stopped}: {matches} {found}{check} from {outcome.fetched} postings in "
        f"{outcome.seconds}s{left}",
    )
    _take_log(outcome)
    await emit("search_results", {"outcome": outcome.model_dump(mode="json")})
    return outcome


def _take_log(outcome: SearchOutcome) -> None:
    """Move the run's progress lines into its outcome (a Continue or a recheck adds its lines
    to the search's log), so a saved search shows what happened and how long each step took."""
    log = _log.get()
    if log is not None:
        outcome.progress_log = [*outcome.progress_log, *log[1]][-LOG_LINES:]
        log[1].clear()


def count_unscreened(ws: Workspace, req: SearchRequest, report: MatchReport) -> int:
    """Shortlisted jobs without a verdict (stopped or failed batches): what Continue judges."""
    if not req.smart or not ws.llm_ready():
        return 0
    judged = {r.job.id for r in report.all_results() if r.verdict}
    shortlist = _shortlist(report, ws.settings)
    return sum(1 for job in shortlist if job.id not in judged)


async def _say(emit: Emit, stage: str, message: str, **extra: Any) -> None:
    log = _log.get()
    if log is not None:
        log[1].append(f"{time.monotonic() - log[0]:7.1f}s  {message}")
    await emit("search_progress", {"stage": stage, "message": message, **extra})


log = logging.getLogger(__name__)


def _learn_employers(ws: Workspace, report: MatchReport) -> None:
    """Queue the employers of matched job-board postings and look for their own job feeds in
    the background (`company_discovery.learn_employers`), so the next search reads their jobs
    in full from the source. Never delays this search's results."""
    if ws.settings.learn_employers <= 0:
        return
    jobs = [r.job for r in [*report.matches, *report.to_check]]
    quiet = ws.settings.model_copy(update={"keep_rests": True})
    if company_discovery.queue_employers(ws.settings, jobs) or jobs:
        threading.Thread(
            target=_quietly, args=(company_discovery.learn_employers, quiet), daemon=True
        ).start()


def _quietly(task: Callable[[Settings], object], settings: Settings) -> None:
    try:
        task(settings)
    except Exception as exc:  # noqa: BLE001 - a background check never fails a search
        log.warning("learning employers' job feeds failed: %s", exc)


async def _ensure_company_boards(ws: Workspace, emit: Emit) -> None:
    """Company sites selected and directory companies not checked yet (first use, or a pass
    that was stopped): find their job boards now, so every board is searched. Takes about 10
    minutes the first time; later searches skip this (results are kept for 30 days). The
    hand-verified employers are added to the watch-list first, at no cost."""
    await asyncio.to_thread(company_discovery.add_known_boards, ws.settings)
    if _stopped() or not company_discovery.needs_discovery(ws.settings):
        return
    loop, stop = asyncio.get_running_loop(), _stop.get()

    def progress(message: str) -> None:
        line = f"Company sites: finding job boards: {message}"
        asyncio.run_coroutine_threadsafe(
            _say(emit, "capture", line, source="company", status="running"), loop
        )

    await _say(
        emit,
        "capture",
        "Company sites: first use, finding the job boards of the UK life-science companies "
        "(about 10 minutes, only once; Stop keeps what was found)",
        source="company",
        status="running",
    )
    try:
        report = await _until_stopped(
            asyncio.to_thread(
                company_discovery.discover_companies,
                ws.settings,
                mode="new",
                progress=progress,
                should_stop=lambda: stop is not None and stop.is_set(),
            ),
            None,
        )
    except SourceError as exc:
        await _say(emit, "capture", f"Company sites: discovery failed: {exc}", source="company")
        return
    if report is None:  # stopped: what was found so far is kept, the next search resumes
        return
    boards = sum(report.boards.values())
    await _say(emit, "capture", f"Company sites: {boards} job boards ready", source="company")


async def _load_cv(
    ws: Workspace, req: SearchRequest, emit: Emit, usage_sink: UsageSink | None
) -> Any:
    if not req.use_cv:
        await _say(emit, "cv", "Searching without a CV (filters only)")
        return None
    if cv_service.cached_selected_cv(ws) is None and ws.active_cv_id is not None:
        model = ws.llm.model_for("quality")
        await _say(emit, "cv", f"Reading the selected CV with {model} (first time for this file)")
    else:
        await _say(emit, "cv", "Loading the selected CV")
    cv = await cv_service.ensure_selected_cv(ws, usage_sink)
    await _say(emit, "cv", f"CV ready: {len(cv.experience)} roles, {len(cv.all_skills())} skills")
    return cv


async def _learn_from_reasons(ws: Workspace, emit: Emit, usage_sink: UsageSink | None) -> None:
    """New labels, applied and N/A reasons become profile preferences before this search uses
    the profile (one quality-model call, only when there is something new to read)."""
    await _say(emit, "summary", "Checking your labels and reasons for anything new to learn")
    llm = ws.structured("quality", usage_sink, "Learn from your labels")
    try:
        learned = await _until_stopped(asyncio.to_thread(learning.learn_new, ws, llm), None)
    except Exception as exc:  # noqa: BLE001 - learning is optional: the search goes on
        await _say(emit, "summary", f"Could not learn from your labels this time: {exc}")
        return
    if learned:
        applied = [p for p in learned if p.status == "accepted"]
        waiting = [p for p in learned if p.status == "pending"]
        if applied:
            added = "; ".join(p.text for p in applied)
            await _say(
                emit, "summary", f"Added to your profile from your labels and reasons: {added}"
            )
        if waiting:  # an exclusion hides later jobs, so the user decides it
            held = "; ".join(p.text for p in waiting)
            await _say(
                emit,
                "summary",
                f"Waiting for your yes in Your labels (these would rule roles out): {held}",
            )
    elif learned is not None:
        await _say(emit, "summary", "Read your new labels and reasons: nothing new to add")


async def _plan_query(
    ws: Workspace,
    req: SearchRequest,
    cv: Any,
    intent: SearchIntent,
    emit: Emit,
    usage_sink: UsageSink | None,
) -> tuple[SearchQuery, tuple[ProfileSummary, bool] | None]:
    """Pinned profile, and the job-board search terms: the user's titles, or (when empty) the
    CV profile's role families (budgeted per tier), split into short advertised titles."""
    query = req.query
    if note := widen_note(ws, req):
        await _say(emit, "plan", note)
    if query.titles:
        limit = min(BOARD_TERMS, ws.settings.search_max_terms)
        query = query.model_copy(update={"titles": board_terms(query.titles, limit=limit)})
    profile = pinned_profile(ws, cv, req.profile_key) if cv is not None else None
    if profile is not None:
        family = ws.memory.record(req.profile_key or "")
        label = family.role_family if family else "selected"
        await _say(emit, "summary", f"Using your selected profile ({label})")
    if cv is not None and _titles_from_cv(ws, req):
        # The summary is stored per CV, so the same CV always searches the same roles.
        try:
            profile = profile or await get_summary(
                ws, cv, query, req.refresh_summary, emit, usage_sink, intent, role="quality"
            )
        except LLMError:
            if not _stopped():
                raise
            return query, None  # stopped: the sources are skipped and the run ends at once
        summary = profile[0]
        planned = planned_family_terms(summary, req.widen)
        if planned and not any(f.tier == "core" for f in searched_families(summary, req.widen)):
            # Searching only the next level up or other functions would silently drop the
            # roles the candidate does now: fall back to the profile's target roles.
            planned = []
            await _say(emit, "plan", "No core role family can be searched in this profile "
                       "(see Profiles); using its target roles instead")  # fmt: skip
        yields = {y.family: y.matches for y in history.family_yield(ws, _owner(ws, cv))}
        planned = ranked_terms(planned, yields, ws.settings.search_max_terms)
        terms = [t for t, _ in planned] or board_terms(
            summary.target_roles, summary.search_keywords, ws.settings.search_max_terms
        )
        query = query.model_copy(update={"titles": terms})
        if query.titles:
            await _say(emit, "plan", _plan_message(summary, planned, terms, req.widen))
    return query, profile


def planned_family_terms(summary: ProfileSummary, widen: bool) -> list[tuple[str, str]]:
    """Keep the normal search intact and append terms for newly included adjacent families."""
    normal = family_terms(summary, False, BOARD_TERMS)
    if not widen:
        return normal
    extra_families = {
        f.name
        for f in summary.role_families
        if f.tier == "adjacent" and not f.requested and f.rejected is None
    }
    seen = {term.lower() for term, _ in normal}
    extra = [
        (term, family)
        for term, family in family_terms(summary, True, BOARD_TERMS + ADJACENT_TERMS)
        if family in extra_families and term.lower() not in seen
    ][:ADJACENT_TERMS]
    return [*normal, *extra]


def ranked_terms(
    planned: list[tuple[str, str]], matches: dict[str, int], limit: int
) -> list[tuple[str, str]]:
    """At most `limit` (term, family) searches (user's decision 2026-12-03: every term is one
    more request on every source, and a blocked site helps no one). Families that have found
    the most true matches before come first (`history.family_yield`), ties in the planned
    order; they take turns, so each keeps its first title before any gets a second."""
    order = list(dict.fromkeys(fam for _, fam in planned))
    order.sort(key=lambda fam: -matches.get(fam, 0))  # stable: ties keep the planned order
    queues = {fam: [p for p in planned if p[1] == fam] for fam in order}
    out: list[tuple[str, str]] = []
    while len(out) < limit and any(queues.values()):
        for fam in order:
            if queues[fam] and len(out) < limit:
                out.append(queues[fam].pop(0))
    return out


def widen_note(ws: Workspace, req: SearchRequest) -> str | None:
    """Why "Widen to adjacent roles" does not change this search, or None. Titles given are a
    deliberate choice and win: only they are searched, while the profile still judges them."""
    if not req.widen:
        return None
    if req.query.titles:
        return (
            "Titles were given, so only those titles are searched: widening to adjacent roles "
            "applies when titles are left empty (your profile still judges every job)"
        )
    if not (req.use_cv and req.smart and ws.llm_ready()):
        return "Widening to adjacent roles needs a CV, smart matching and a connected model"
    return None


def area_thresholds(
    summary: ProfileSummary, req: SearchRequest, jobs: list[JobPosting]
) -> dict[str, float]:
    """Each posting's listing threshold where its role area has its own (`area_thresholds`),
    by job id. A posting belongs to the searched family its title matches (`family_of`)."""
    if not req.area_thresholds:
        return {}
    families = searched_families(summary, req.widen)
    tiers = {f.name: f.tier for f in families}
    out: dict[str, float] = {}
    for job in jobs:
        family = family_of(job.title, families)
        tier = tiers.get(family or "")
        if (tier == "progression" or tier == "adjacent") and tier in req.area_thresholds:
            out[job.id] = req.area_thresholds[tier]
    return out


def _plan_message(
    summary: ProfileSummary, planned: list[tuple[str, str]], terms: list[str], widen: bool
) -> str:
    """What the job boards will search, grouped by role family."""
    if not planned:
        return f"Job boards will run {len(terms)} searches from your CV profile: " + " · ".join(
            terms
        )
    tiers = {f.name: f.tier for f in summary.role_families}
    groups: dict[str, list[str]] = {}
    for term, fam in planned:
        groups.setdefault(fam, []).append(term)
    parts = [f"{fam} ({tiers.get(fam, 'core')}): {', '.join(ts)}" for fam, ts in groups.items()]
    held = [f.name for f in summary.role_families if f.rejected is None and f not in
            searched_families(summary, widen)]  # fmt: skip
    extra = f"; not searched (widen to include): {', '.join(held)}" if held else ""
    return f"Job boards will run {len(terms)} searches by role family: " + " · ".join(parts) + extra


class _Context(NamedTuple):
    """What one search matches against: the request, CV, board query, intent and profile."""

    req: SearchRequest
    cv: Any
    query: SearchQuery
    intent: SearchIntent
    profile: tuple[ProfileSummary, bool] | None


def _attribute(report: MatchReport, widen: bool) -> dict[str, str]:
    """Tag every result with the role family it belongs to; returns the families searched."""
    summary = report.summary
    if summary is None:
        return {}
    families = searched_families(summary, widen)
    for result in [*report.scored(), *report.excluded]:
        result.family = family_of(result.job.title, families)
    return {f.name: f.tier for f in families}


_RULES = "location, arrangement, salary, certifications, languages, optional job-level range"


async def _check_area(
    ws: Workspace, jobs: list[JobPosting], query: SearchQuery, emit: Emit
) -> list[JobPosting]:
    """Measure each non-remote posting's stated town against the radius (`places`)."""
    http = HttpFetcher(ws.settings, delay_s=LOOKUP_DELAY_S)
    lookup = PlaceLookup(http, ws.settings.data_dir / PLACES_FILE)
    checked = await asyncio.to_thread(check_area, jobs, query, lookup)
    outside = sum(j.area_check == "outside" for j in checked)
    abroad = sum(j.area_check == "abroad" for j in checked)
    if outside or abroad:
        radius = f"{query.distance_miles:g}-mile radius"
        line = f"Location check: {outside} posting(s) outside the {radius}, {abroad} abroad"
        await _say(emit, "prefilter", f"{line} (not remote)")
    return checked


def _note_limits(ws: Workspace, outcome: SearchOutcome) -> None:
    """Record tasks the other plan took over, and a spent plan that left jobs unjudged."""
    outcome.handovers = connections.handovers(ws)
    left = outcome.unscreened or any(k.startswith("screening") for k in outcome.errors)
    outcome.limit = connections.plan_limit(ws) if left and not outcome.cancelled else None


class _Matched(NamedTuple):
    report: MatchReport
    summary_from_memory: bool | None
    smart_unavailable: str | None
    complete: bool  # every shortlisted posting was judged (or nothing needed judging)


async def _match(
    ws: Workspace,
    ctx: _Context,
    jobs: list[JobPosting],
    sources: list[JobSource],
    errors: dict[str, str],
    emit: Emit,
    usage_sink: UsageSink | None,
) -> _Matched:
    """Pre-filter, enrich the shortlist, then screen it with the job_matcher."""
    req, cv, query = ctx.req, ctx.cv, ctx.query
    settings = ws.settings
    jobs = await _check_area(ws, jobs, query, emit)
    threshold = settings.score_threshold if req.threshold is None else req.threshold
    matcher = JobMatcher(settings=settings)
    first = 0 if req.smart else threshold
    known = ctx.profile[0] if ctx.profile else ws.memory.get(_owner(ws, cv), role_family(query))
    pivots = pivot_titles(known)

    def prefilter(postings: list[JobPosting], cut: float) -> MatchReport:
        return matcher.match(
            cv, postings, threshold=cut, query=query, intent=ctx.intent, pivot_titles=pivots
        )

    report = prefilter(jobs, first)
    shortlist = _shortlist(report, settings)
    excluded = len(report.excluded)
    await _say(emit, "prefilter", f"Pre-filter: {excluded} excluded by hard rules ({_RULES}); "
               f"shortlist of {len(shortlist)} for screening")  # fmt: skip
    enriched = await _enrich_shortlist(shortlist, sources, errors, emit, settings)
    if enriched:  # re-score with full descriptions
        report = prefilter(_replace(jobs, enriched), first)
        shortlist = _shortlist(report, settings)
    from_memory = ctx.profile[1] if ctx.profile else None
    unavailable = None
    if req.smart and not ws.llm_ready():
        unavailable = "No LLM configured; showing keyword pre-filter scores only"
    elif req.smart and _stopped():
        unavailable = "Stopped before AI screening; showing keyword pre-filter scores"
    screening_errors: list[str] = []
    if req.smart and ws.llm_ready() and shortlist and not unavailable:
        try:
            from_memory, screening_errors = await _screen_shortlist(
                ws, ctx, shortlist, report, threshold, emit, usage_sink
            )
            errors |= {f"screening {i}": e for i, e in enumerate(screening_errors)}
        except LLMError as exc:
            unavailable = (
                "Stopped before AI screening; showing keyword pre-filter scores"
                if _stopped()
                else f"Smart matching failed: {exc}"
            )
            await _say(emit, "screen", unavailable, status="failed")
    if unavailable:  # fall back to deterministic buckets
        report = prefilter(_replace(jobs, enriched), threshold)
    if report.summary is None and known is not None:
        report.summary = known
    complete = not unavailable and not screening_errors and (report.screened or not shortlist)
    return _Matched(report, from_memory, unavailable, complete)


async def _screen_shortlist(
    ws: Workspace,
    ctx: _Context,
    shortlist: list[JobPosting],
    report: MatchReport,
    threshold: float,
    emit: Emit,
    usage_sink: UsageSink | None,
) -> tuple[bool, list[str]]:
    """Profile summary (pinned, remembered or built), then the job_matcher on the shortlist.
    Returns (summary from memory, screening errors)."""
    summary, from_memory = ctx.profile or await get_summary(
        ws,
        ctx.cv,
        ctx.query,
        ctx.req.refresh_summary,
        emit,
        usage_sink,
        ctx.intent,
        role="quality",
    )
    errors = await _screen(
        ws, summary, shortlist, ctx.query, report, threshold, emit, usage_sink,
        screening_base(ctx.cv, ctx.query), None, intent_text(ctx.intent),
        area_thresholds(summary, ctx.req, [r.job for r in report.scored()]),
        _judged_cv(ws, ctx.cv),
    )  # fmt: skip
    return from_memory, errors


def _judged_cv(ws: Workspace, cv: Any) -> str:
    """The library id of the CV a search judges with ('' when it uses none)."""
    return (ws.active_cv_id or "") if cv is not None else ""


def screening_base(cv: Any, query: SearchQuery) -> str:
    """Where the candidate lives and how they will work, for the matcher's practicality score."""
    if query.country and not query.locations:
        home = getattr(getattr(cv, "basics", None), "location", "")
        place = f"home: {home}; " if home else ""
        return (
            f"{place}nationwide search area; no city, commute radius or relocation "
            "limit specified by this search"
        )
    profile = build_profile(cv, query=query) if cv is not None else None
    if profile is None or not profile.locations:
        return ""
    ways = "/".join(profile.work_arrangements) or "any arrangement"
    move = "will relocate" if profile.willing_to_relocate else "will not relocate"
    return f"{'; '.join(profile.locations)} ({ways}; {move})"


async def _enrich_shortlist(
    shortlist: list[JobPosting],
    sources: list[JobSource],
    errors: dict[str, str],
    emit: Emit,
    settings: Settings,
) -> dict[str, JobPosting]:
    if not shortlist:
        return {}
    await _say(
        emit, "enrich", f"Checking full descriptions for {len(shortlist)} shortlisted postings"
    )
    found_errors: dict[str, str] = {}
    enriched = await _until_stopped(
        asyncio.to_thread(
            _enrich, shortlist, sources, found_errors, settings, False, _thread_note(emit)
        ),
        {},
    )
    errors |= found_errors
    return enriched


def _thread_note(emit: Emit) -> Callable[[str], None]:
    """A progress line from a worker thread, delivered on the event loop."""
    loop = asyncio.get_running_loop()

    def note(message: str) -> None:
        asyncio.run_coroutine_threadsafe(_say(emit, "enrich", message), loop)

    return note


async def _screen(
    ws: Workspace,
    summary: ProfileSummary,
    shortlist: list[JobPosting],
    query: SearchQuery,
    report: MatchReport,
    threshold: float,
    emit: Emit,
    usage_sink: UsageSink | None,
    base: str = "",
    previous: dict[str, JobVerdict] | None = None,
    intent: str = "",
    thresholds: dict[str, float] | None = None,
    cv_id: str = "",
) -> list[str]:
    settings = ws.settings
    model = ws.llm.model_for("screening")
    ceiling = len(shortlist) >= settings.screen_max_jobs
    await _say(
        emit,
        "screen",
        f"job_matcher ({model}) judging {len(shortlist)} postings, {settings.screen_batch_size} "
        "per worker; postings judged before for this profile keep their verdict"
        + (f" (safety ceiling of {settings.screen_max_jobs} reached)" if ceiling else ""),
        done=0,
        total=len(shortlist),
    )

    async def progress(done: int, total: int) -> None:
        await _say(emit, "screen", f"Screened {done}/{total} new postings", done=done, total=total)

    async def note(message: str) -> None:
        await _say(emit, "screen", message)

    async def review_progress(done: int, total: int) -> None:
        # Its own row and bar in the UI, so the first pass's count is not overwritten.
        message = f"Second opinions {done}/{total}"
        await _say(emit, "screen", message, done=done, total=total, phase="review")

    verdicts, screening_errors = await screen_jobs(
        summary,
        shortlist,
        ws.structured("screening", usage_sink, "Job matching"),
        query,
        settings.screen_batch_size,
        settings.screen_concurrency,
        progress,
        threshold,
        base,
        batch_timeout=settings.screen_batch_timeout_s,
        stop=_stop.get(),
        cache=VerdictCache(settings.data_dir / "verdict_cache.json"),
        model=_matcher_key(ws),
        note=note,
        review_llm=ws.structured("quality", usage_sink, "Second opinion"),
        intent=intent,
        review_progress=review_progress,
        thresholds=thresholds,
        confirmed_languages=report.profile.languages,
    )
    # Tailored CVs are scored against this verdict only when they come from the same CV.
    verdicts = {k: v.model_copy(update={"cv_id": cv_id}) for k, v in verdicts.items()}
    remembered = sum(v.from_memory for v in verdicts.values())
    if remembered:
        await _say(emit, "screen", f"{remembered} verdict(s) reused from earlier searches")
    report.summary = summary
    apply_verdicts(report, {**(previous or {}), **verdicts}, threshold, thresholds)
    return screening_errors


def _matcher_key(ws: Workspace) -> str:
    """Who judges, for the verdict memory: the screening model and the second-opinion model."""
    llm = ws.llm
    return (
        f"{llm.provider}:{llm.screening_model}:{llm.screening_effort}"
        f"|review:{llm.quality_model}:{llm.quality_effort}"
    )


def _mark_gmail_analysed(sources: list[JobSource], report: MatchReport) -> None:
    """Gmail alerts become "seen" for this CV only once they were excluded or judged."""
    analyzed_ids = {
        result.job.id for result in report.all_results() if result.excluded or result.verdict
    }
    for source in sources:
        if isinstance(source, GmailAlertSource):
            source.mark_analyzed(analyzed_ids)


async def get_summary(
    ws: Workspace,
    cv: Any,
    query: SearchQuery | None,
    refresh: bool,
    emit: Emit = _noop,
    usage_sink: UsageSink | None = None,
    intent: SearchIntent | None = None,
    *,
    role: Literal["profile", "quality"] = "profile",
) -> tuple[ProfileSummary, bool]:
    """Profile summary, reused from memory for the same CV and search type.
    A new one is oriented by the career `intent` (the selected CV's when not given). The
    preferences you accepted from your labels are applied on top (`learning`). Searches use
    their quality model; explicit profile actions use the dedicated profile model."""
    intent = intent if intent is not None else get_intent(ws)
    family = role_family(query)
    owner = _owner(ws, cv)
    if cv is not None and ws.active_cv_id:
        ws.memory.adopt(ws.active_cv_id, cv_fingerprint(cv))
    known = not refresh and ws.memory.get(owner, family) is not None
    model = ws.llm.model_for(role)
    await _say(
        emit,
        "summary",
        f"Profile summary for role family '{family}': "
        + ("loading from memory" if known else f"building a new one with {model}"),
    )
    # A new summary reads the original document, not only the parsed extract.
    progress.step("Loading the stored profile" if known else "Reading your CV document")
    source = None if known or cv is None else await asyncio.to_thread(cv_service.source_text, ws)
    if not known:
        progress.step(f"Building the profile with {model}")
    result = await _until_stopped(
        asyncio.to_thread(
            summarize_profile,
            cv,
            query,
            ws.structured(role, usage_sink, "Profile summary"),
            ws.memory,
            refresh,
            ws.active_cv_id,
            intent,
            source,
        ),
        None,
    )
    if result is None:
        raise LLMError("Search stopped before the profile summary was ready")
    progress.step("Saving the profile")
    _label_profiles(ws, cv)
    await _say(emit, "summary", "Profile summary ready" + (" (from memory)" if result[1] else ""))
    return learning.learned_for(ws, result[0], cv), result[1]


# ------------------------------------------------------------------ stored profiles


class StoredProfile(ProfileRecord):
    """A stored profile as listed to the user."""

    cv_changed: bool = False  # the CV was edited after this profile was (re)built
    intent_changed: bool = False  # the career intent changed after this profile was built


def _owner(ws: Workspace, cv: Any) -> str:
    """Profiles belong to the selected CV's id, so CV edits keep them; a new CV starts afresh."""
    return ws.active_cv_id if cv is not None and ws.active_cv_id else cv_fingerprint(cv)


def _label_profiles(ws: Workspace, cv: Any) -> None:
    """Stamp the selected CV's file name on its stored profiles."""
    if cv is None or not ws.active_cv_id:
        return
    name = cv_service.cv_name(ws, ws.active_cv_id)
    if name is not None:
        ws.memory.label(_owner(ws, cv), name)


def summary_key(ws: Workspace, cv: Any, query: SearchQuery | None) -> str:
    """Memory key of the summary `get_summary` uses for this CV and search."""
    return ProfileMemory.key(_owner(ws, cv), role_family(query))


def list_profiles(ws: Workspace, cv: Any) -> list[StoredProfile]:
    """Stored profile summaries for the selected CV, flagged when the CV changed since."""
    fp = cv_fingerprint(cv)
    if ws.active_cv_id:
        ws.memory.adopt(ws.active_cv_id, fp)
    _label_profiles(ws, cv)
    intent = get_intent(ws)
    intent_fp = intent_fingerprint(intent)
    for rec in ws.memory.records(_owner(ws, cv)):
        ws.memory.recheck(rec.key, cv, intent)  # the dialog shows what searches will use
    return [
        StoredProfile(
            **r.model_dump(),
            cv_changed=r.cv_fingerprint != fp,
            intent_changed=r.intent_fingerprint != intent_fp,
        )
        for r in ws.memory.records(_owner(ws, cv))
    ]


def other_profiles(ws: Workspace, cv: Any) -> list[ProfileRecord]:
    """The stored profiles of the user's other CVs: kept and listed whichever CV is selected
    (user's decision 2026-10-15: only the user deletes a profile), each named by its CV."""
    owner = _owner(ws, cv)
    out: list[ProfileRecord] = []
    for rec in ws.memory.all_records():
        if rec.key.startswith(f"{owner}:"):
            continue
        name = rec.cv_name or (cv_service.cv_name(ws, rec.cv_id) if rec.cv_id else None)
        out.append(rec.model_copy(update={"cv_name": name or "Another CV"}))
    return out


def _own_record(ws: Workspace, cv: Any, key: str) -> ProfileRecord:
    rec = ws.memory.record(key)
    if rec is None or not key.startswith(f"{_owner(ws, cv)}:"):
        raise ValueError("That profile does not belong to the selected CV; choose another one")
    return rec


async def refresh_profile(
    ws: Workspace, cv: Any, key: str, usage_sink: UsageSink | None = None
) -> ProfileRecord:
    """Rebuild one stored profile from the CV's current content (the user asked to update it)."""
    rec = _own_record(ws, cv, key)
    titles = [] if rec.role_family == "any" else [rec.role_family]
    await get_summary(ws, cv, SearchQuery(titles=titles), True, usage_sink=usage_sink)
    return _own_record(ws, cv, key)


def remove_result(ws: Workspace, job_id: str, history_id: str | None) -> bool:
    """Delete a posting from the current results, every retained search (`history_id`, the
    search on screen, included) and the saved jobs, so no list shows it again. Its tracker
    entry (an application, a status, a note) and its label are kept: the register of
    applications is never changed by tidying a list. The deletion is remembered, so later
    searches set the posting aside."""
    found = ws.result(job_id)
    if found is not None:
        tracker.mark_removed(ws, found.job)
    removed = ws.last_report is not None and history.drop_job(ws.last_report, job_id)
    removed = history.remove_job_everywhere(ws, job_id) > 0 or removed
    removed = saved.remove(ws, [job_id]) > 0 or removed
    return removed


def pinned_profile(ws: Workspace, cv: Any, key: str | None) -> tuple[ProfileSummary, bool] | None:
    """(summary, from_memory) for a profile the user chose, or None to use the default.
    Its role families are re-checked against the current CV and intent (`ProfileMemory.recheck`)."""
    if key is None:
        return None
    record = _own_record(ws, cv, key)
    summary = ws.memory.recheck(key, cv, get_intent(ws)) or record.summary
    return learning.learned_for(ws, summary, cv), True


def edit_profile(ws: Workspace, cv: Any, key: str, summary: ProfileSummary) -> ProfileRecord:
    """Save the user's edits to one of the selected CV's profiles."""
    _own_record(ws, cv, key)
    return ws.memory.update(key, summary)


def delete_profile(ws: Workspace, key: str) -> None:
    """Delete a stored profile of any CV: only ever on the user's request."""
    if not ws.memory.delete(key):
        raise ValueError("That profile was not found")


SOURCE_LABELS = {
    "reed": "Reed",
    "cv_library": "CV-Library",
    "adzuna": "Adzuna",
    "linkedin_search": "LinkedIn",
    "totaljobs": "Totaljobs",
    "jobs_ac_uk": "jobs.ac.uk",
    "nhs_jobs": "NHS Jobs",
    "biotechnologyjobs": "Biotechnology Jobs",
    "company": "Company career sites",
    "inbox": "LinkedIn/Indeed inbox",
    "linkedin": "LinkedIn inbox",
    "indeed": "Indeed inbox",
    "gmail_alerts": "Gmail alerts",
    "demo": "Demo jobs",
}


def _source_task(name: str, query: SearchQuery) -> str:
    """What a source is about to do, in words."""
    if name in KEYWORD_SOURCES:
        titles = ", ".join(query.titles) or "any title"
        where = "; ".join(query.place_names()) or "any location"
        radius = f" ±{query.distance_miles} mi" if query.locations and query.distance_miles else ""
        if query.remote_pass() is not None and name in REMOTE_SEARCH_SOURCES:
            radius += f", then one remote search ({query.country or 'United Kingdom'})"
        return f"searching {titles} in {where}{radius}"
    if name == "gmail_alerts":
        if query.sources == ["gmail_alerts"]:
            return "reading the inbox for alerts not yet judged for this CV"
        return "reading the inbox for alert jobs in the date window"
    if name == "company":
        titles = ", ".join(query.titles[:4]) + ("…" if len(query.titles) > 4 else "")
        return f"reading company career feeds for {titles or 'any title'}"
    if name == "biotechnologyjobs":
        return "reading the latest 50 jobs from its public feed (refreshed hourly)"
    if name in ("inbox", "linkedin", "indeed"):
        return "reading saved alert emails and postings"
    return "loading postings"


async def _capture(
    sources: list[JobSource],
    user_query: SearchQuery,
    query: SearchQuery,
    counts: dict[str, int],
    emit: Emit = _noop,
    workers: int = 3,
) -> tuple[list[JobPosting], dict[str, str]]:
    """Fetch the sources, `workers` at a time, reporting progress. Job boards and company
    feeds search `query` (which may carry the CV's target roles); small local feeds keep the
    user's own filters, since every posting they return is judged by the job_matcher. Jobs
    are combined in source order, whichever finishes first."""
    slots = asyncio.Semaphore(max(1, workers))

    async def one(i: int, src: JobSource) -> tuple[list[JobPosting], dict[str, str]]:
        async with slots:
            if _stopped():
                return [], {src.name: "stopped before searching"}
            source_query = query if src.name in TARGETED_SOURCES else user_query
            return await _fetch_source(src, i, len(sources), source_query, counts, emit)

    found = await asyncio.gather(*(one(i, src) for i, src in enumerate(sources, 1)))
    jobs = [job for listed, _ in found for job in listed]
    errors = {name: why for _, failed in found for name, why in failed.items()}
    unique = dedupe(jobs)
    window = ""
    if query.posted_within_days:
        undated = sum(1 for j in unique if j.posted_at is None)
        window = f", posted in the last {query.posted_within_days} day(s)" + (
            f"; {undated} without a date kept" if undated else ""
        )
    await _say(
        emit,
        "capture",
        f"Collected {len(unique)} unique postings{window} ({len(jobs)} before removing duplicates)",
    )
    return unique, errors


async def _fetch_source(
    src: JobSource,
    i: int,
    total: int,
    source_query: SearchQuery,
    counts: dict[str, int],
    emit: Emit,
) -> tuple[list[JobPosting], dict[str, str]]:
    """One source's postings and errors, with its progress lines."""
    label = SOURCE_LABELS.get(src.name, src.name)
    task = _source_task(src.name, source_query)
    await _say(emit, "capture", f"[{i}/{total}] {label}: {task}", source=src.name, status="running")
    found_counts: dict[str, int] = {}  # its own, so a fetch left running cannot touch ours
    found, failed = await _until_stopped(
        asyncio.to_thread(fetch_all, [src], source_query, found_counts),
        ([], {src.name: "stopped while searching"}),
    )
    counts |= found_counts
    if src.name in failed:
        why = failed[src.name]
        if site_unavailable(why):  # the host is down, not the source broken
            message, status = f"{label}: {why}", "skipped"
        else:
            message, status = f"{label} failed: {why}", "failed"
    else:
        message, status = f"{label}: {counts.get(src.name, 0)} postings", "done"
    await _say(emit, "capture", message, source=src.name, status=status)
    return found, failed


def _titles_from_cv(ws: Workspace, req: SearchRequest) -> bool:
    """No titles given: job boards search the CV profile's target roles (not needed for
    alert-only searches, whose alerts are already targeted by the user's subscriptions)."""
    query = req.query
    return not query.titles and req.smart and query.sources != ["gmail_alerts"] and ws.llm_ready()


def _has_local_inbox(ws: Workspace) -> bool:
    """Whether the user saved alert emails or postings under `data/inbox/`."""
    inbox = ws.settings.inbox_dir
    return inbox.is_dir() and any(p.is_file() for p in inbox.rglob("*"))


def _source_names(ws: Workspace, req: SearchRequest) -> tuple[list[str], dict[str, str]]:
    """Sources to query. "All sources" includes new Gmail alerts once Gmail is connected.

    Gmail alerts are tracked per CV and only marked analysed after screening, so they need a
    selected CV and smart matching; otherwise they are skipped (or rejected when alone).
    """
    names = list(req.query.sources or ALL_SOURCES)
    if not req.query.sources and GmailAuth(ws.settings).connected:
        names.append("gmail_alerts")
    if "gmail_alerts" not in names or (req.use_cv and req.smart):
        if not req.query.sources and "gmail_alerts" in names and not _has_local_inbox(ws):
            names.remove("inbox")  # Gmail already carries the LinkedIn/Indeed alerts.
        return names, {}
    if names == ["gmail_alerts"]:
        raise ValueError("New Gmail alerts require a selected CV and smart matching")
    names.remove("gmail_alerts")
    return names, {"gmail_alerts": "Needs a selected CV and smart matching"}


def _source_report(
    sources: list[JobSource],
    counts: dict[str, int],
    errors: dict[str, str],
    skipped: dict[str, str],
) -> list[SourceReport]:
    """Which sources ran, how many postings each returned, and which failed or were skipped.

    A host that served its own maintenance page, or that refuses automated visits for now, is
    reported skipped, not failed: nothing is broken here and the detail says so in plain words
    instead of quoting an HTTP error (user's decisions 2026-11-23, 2026-12-02,
    `base.plain_reason`). It stays retryable, since the site comes back.
    """
    report: list[SourceReport] = []
    for src in sources:
        if src.name in errors:
            why = plain_reason(errors[src.name])
            status = "skipped" if site_unavailable(why) else "failed"
            report.append(SourceReport(name=src.name, status=status, detail=why))
            continue
        report.append(
            SourceReport(
                name=src.name,
                status="used",
                fetched=counts.get(src.name, 0),
                detail=_partial_detail(src.name, errors),
            )
        )
    report += [
        SourceReport(name=n, status="skipped", detail=plain_reason(why))
        for n, why in skipped.items()
    ]
    return report


def _unprefixed(why: str) -> str:
    return why[len(BLOCKED_PREFIX) :].lstrip(": ") if is_blocked(why) else why


# A source's postings carry its name, or LinkedIn's, before the colon of their id; the only
# company postings opened later are Workday's.
_ID_PREFIX = {"linkedin_search": "linkedin", "company": "workday"}


def _partial_detail(name: str, errors: dict[str, str]) -> str | None:
    """What went wrong part-way for a source that still returned postings, in plain words:
    which sites refused (for company feeds, by employer), what was not asked because of it,
    postings it would not open, then the other errors by site."""
    parts = [(key[len(name) + 1 :], plain_reason(v)) for key, v in errors.items()
             if key.startswith(f"{name}:")]  # fmt: skip
    prefix = f"enrich {_ID_PREFIX.get(name, name)}:"
    unread = [plain_reason(v) for key, v in errors.items() if key.startswith(prefix)]
    blocked = [(where, why) for where, why in parts if is_blocked(why)]
    notes: list[str] = []
    if blocked and name == "company":
        notes += _company_blocks(blocked)
    elif blocked:
        notes.append(f"{BLOCKED_PREFIX} part-way: {_unprefixed(blocked[0][1])}")
    if any(is_blocked(why) for why in unread):
        notes.append(
            f"{sum(is_blocked(why) for why in unread)} posting(s) not opened: the site is "
            "blocking automated visits for now; paste their text to judge them"
        )
    failed = [(where, why) for where, why in parts if not is_blocked(why)]
    if failed:
        shown = ", ".join(f"{where} ({_short(why)})" for where, why in failed[:3])
        more = f" and {len(failed) - 3} more" if len(failed) > 3 else ""
        notes.append(f"failed: {shown}{more}")
    return "; ".join(notes) or None


def _company_blocks(blocked: list[tuple[str, str]]) -> list[str]:
    """Employers whose sites refused, then how many were not asked because of it (user's
    report 2026-12-15: sixty names "not asked" read as sixty refusals; only the refusals are
    named)."""
    held = [(where, why) for where, why in blocked if ASKED_TO_WAIT in why or "resting" in why]
    refused = sorted({where for where, why in blocked if (where, why) not in held})
    checked = any(why == BOT_CHECKED for _, why in blocked)
    notes: list[str] = []
    if refused:
        kind = "bot check" if checked else "too many requests"
        notes.append(f"{BLOCKED_PREFIX} by {', '.join(refused)} ({kind})")
    if held:
        n = len({where for where, _ in held})
        sites = f"{n} {'other ' if refused else ''}Workday site{'s' if n != 1 else ''}"
        why = "because of it" if refused else f"({_unprefixed(held[0][1])})"
        lead = "" if refused else f"{BLOCKED_PREFIX}: "
        notes.append(f"{lead}{sites} not searched {why}")
    return notes


def _short(why: str, limit: int = 60) -> str:
    """A reason cut to `limit` characters for a one-line report."""
    return why if len(why) <= limit else why[: limit - 1].rstrip() + "…"


def _shortlist(report: MatchReport, settings: Settings) -> list[JobPosting]:
    """Postings for the job_matcher, one per (employer, title): boards list the same role once
    per location (and two sources may spell the employer differently). No fixed size: every
    posting whose title shares a role-specific word with the target roles, then the
    `screen_extra` best others (a relevant role can have an odd title), up to `screen_max_jobs`.
    Ranked without AI verdicts, so it is the same list before and after screening."""
    targets = report.profile.target_titles
    ranked = sorted(
        report.scored(),
        key=lambda r: (
            not targets or shares_role_words(r.job.title, targets),
            r.score.total if r.score else 0.0,
        ),
        reverse=True,
    )
    seen: set[tuple[str, str]] = set()
    relevant: list[JobPosting] = []
    others: list[JobPosting] = []
    for r in ranked:
        key = (company_key(r.job.company), " ".join(r.job.title.lower().split()))
        if key not in seen:
            seen.add(key)
            on_target = not targets or shares_role_words(r.job.title, targets)
            (relevant if on_target else others).append(r.job)
    if not targets:
        return relevant[: min(settings.screen_untargeted, settings.screen_max_jobs)]
    return [*relevant, *others[: settings.screen_extra]][: settings.screen_max_jobs]


def _enrich(
    shortlist: list[JobPosting],
    sources: list[JobSource],
    errors: dict[str, str],
    settings: Settings,
    fresh_linkedin: bool = False,
    note: Callable[[str], None] | None = None,
) -> dict[str, JobPosting]:
    """Full text for snippet-only postings, so the job_matcher can check their requirements:
    the posting's own source first (LinkedIn also opens LinkedIn alert jobs, which share its
    ids), then the posting's own page's JSON-LD where robots.txt allows, then the page in
    headless, signed-out Chrome (`BrowserFetcher`) when Chrome is available. LinkedIn
    postings run in their own lane and every other site in its own, `enrich_workers` lanes
    at a time, so one site's slower pace does not hold the others back. Reports each posting
    through `note`; stops opening more after `enrich_budget_s` (the rest can be fetched later
    from the results)."""
    say = note or (lambda _: None)
    by_name: dict[str, Any] = {s.name: s for s in sources if hasattr(s, "enrich")}
    # A recheck later on starts a new LinkedIn client: the search's one may have been refused.
    linkedin: Any = None if fresh_linkedin else by_name.get("linkedin_search")
    if linkedin is None:
        linkedin = LinkedInSource(settings=settings)
    chrome = BrowserFetcher(settings)
    # Workday postings were only listed; the search's company reader opens them, so Workday
    # keeps one pace and one refusal state (2026-12-09). A later recheck builds its own.
    company: Any = by_name.get("company") or CompanyCareersSource([], settings=settings)
    # A shortcut: it never asks servers that just refused the search.
    feeds = EmployerFeedReader(
        settings=settings.model_copy(update={"keep_rests": True}), source=company
    )
    readers = [PostingPages(settings=settings), *([chrome] if chrome.available else [])]
    on_linkedin: list[Any] = [PostingPages(settings=settings)]
    if chrome.available:
        on_linkedin.append(_LinkedInChrome(chrome, linkedin))
    thin = [j for j in shortlist if len(j.description) <= ENRICH_BELOW]
    lanes = _lanes(thin)
    deadline = time.monotonic() + settings.enrich_budget_s

    def readers_for(job: JobPosting) -> list[Any]:
        """The employer's own feed first (the full job, no board page opened), then the
        posting's source, its page data and Chrome."""
        if job.id.startswith("linkedin:"):
            return [feeds, linkedin, *on_linkedin]
        if job.source.startswith("workday:"):
            # Its own JSON only: its page sits behind the same bot check (2026-12-09).
            return [company]
        return [feeds, by_name.get(job.source), *readers]

    runs = [(contextvars.copy_context(), n, jobs) for n, jobs in lanes.items()]
    with ThreadPoolExecutor(max_workers=max(1, settings.enrich_workers)) as pool:
        results = list(
            pool.map(lambda r: r[0].run(_open_lane, r[1], r[2], readers_for, deadline, say), runs)
        )
    out: dict[str, JobPosting] = {}
    read_by: Counter[str] = Counter()
    for found, errs, by in results:
        out |= found
        errors |= errs
        read_by += by
    if thin:
        how = ", ".join(f"{n} via {r}" for r, n in sorted(read_by.items()))
        say(f"Full text read for {len(out)} of {len(thin)} snippet-only postings"
            + (f" ({how})" if how else ""))  # fmt: skip
    return out


class _LinkedInChrome:
    """Chrome for a LinkedIn posting, counted in the search's LinkedIn allowance
    (`LinkedInSource.spend_request`): never while LinkedIn refuses or rests, or once the
    allowance is used (user's report 2026-12-03: Chrome kept asking after LinkedIn's refusal
    and met a human check)."""

    name = "browser"

    def __init__(self, chrome: BrowserFetcher, linkedin: LinkedInSource) -> None:
        self.chrome, self.linkedin = chrome, linkedin

    def enrich(self, job: JobPosting) -> JobPosting:
        if not self.linkedin.spend_request():
            return job
        return self.chrome.enrich(job)


def _lanes(thin: list[JobPosting]) -> dict[str, list[JobPosting]]:
    """Postings to open, one lane per site: LinkedIn's first (it is the slowest), then the
    other sources, the busiest first, so the longest lanes start straight away."""
    lanes: dict[str, list[JobPosting]] = {}
    for job in thin:
        name = "LinkedIn" if job.id.startswith("linkedin:") else job.source
        if name.startswith("workday:"):
            name = "Workday"  # one pace for all its employers' sites (`base.pace_key`)
        lanes.setdefault(name, []).append(job)
    others = sorted((n for n in lanes if n != "LinkedIn"), key=lambda n: -len(lanes[n]))
    order = ["LinkedIn"] * ("LinkedIn" in lanes) + others
    return {SOURCE_LABELS.get(n, n): lanes[n] for n in order}


_LaneResult = tuple[dict[str, JobPosting], dict[str, str], Counter[str]]


def _open_lane(
    name: str,
    jobs: list[JobPosting],
    readers_for: Callable[[JobPosting], list[Any]],
    deadline: float,
    say: Callable[[str], None],
) -> _LaneResult:
    """One lane of postings, opened one after another until the deadline."""
    out: dict[str, JobPosting] = {}
    errs: dict[str, str] = {}
    read_by: Counter[str] = Counter()
    for i, job in enumerate(jobs, 1):
        if time.monotonic() > deadline:
            say(f"{name}: time budget for opening postings reached; {len(jobs) - i + 1} "
                "left to fetch later from the results")  # fmt: skip
            break
        say(f"{name}: opening full posting {i}/{len(jobs)}: {job.title} ({job.company})")
        full, reader = _read_one(job, readers_for(job), errs)
        if full is not job:
            out[job.id] = full
            read_by[reader] += 1
    return out, errs, read_by


def _read_one(
    job: JobPosting, readers: list[Any], errors: dict[str, str]
) -> tuple[JobPosting, str]:
    """`job` through each reader until its text is long enough; (posting, who read it)."""
    full, by = job, ""
    for reader in readers:
        if reader is None or len(full.description) > ENRICH_BELOW:
            continue
        try:
            read = reader.enrich(full)
        except SourceError as exc:
            # The employer's feed is a shortcut: its refusal is not the
            # board's, which is asked next.
            if reader.name != EmployerFeedReader.name:
                errors[f"enrich {job.id}"] = str(exc)
            continue
        if read is not full:
            full, by = read, READER_NAMES.get(reader.name, reader.name)
    return full, by


READER_NAMES = {
    "employer_feed": "the employer's job feed",
    "company": "Workday",  # the only company postings opened later
    "linkedin_search": "LinkedIn",
    "posting_pages": "page data",
    "browser": "Chrome",
}


def _replace(jobs: list[JobPosting], enriched: dict[str, JobPosting]) -> list[JobPosting]:
    return [enriched.get(j.id, j) for j in jobs]
