"""FastAPI app: REST for the UI forms, a WebSocket for the agent chat, and the built SPA.

Run:  bash scripts/desktop.sh (Dock app, :18420) · scripts/start.sh (browser, :18410) · dev.sh
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import logging
import secrets
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import nullcontext
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import (
    FastAPI,
    File,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr

from src.agents import chat, mcp
from src.core import progress
from src.core.config import PROJECT_ROOT, LLMProviderName
from src.core.llm import (
    LLMConfig,
    LLMError,
    ModelUsage,
    available_models,
    claude_accounts,
    claude_code_backend,
    fallback,
)
from src.core.llm import usage as plan_usage
from src.core.llm.calls import call_group, cancel_group
from src.core.llm.catalog import ModelInfo
from src.core.llm.codex_backend import codex_status, start_login
from src.core.llm.signin import SignInStart
from src.cv.models import (
    MasterCV,
    TailoredCV,
    TailoredCVEdits,
    TailoredDocument,
    VersionComparison,
)
from src.jobs.fetcher import SELECTABLE_SOURCES, SOURCE_CATALOG, build_sources
from src.jobs.models import (
    JobPosting,
    JobTracking,
    MatchResult,
    OutcomeStage,
    ProfileSummary,
    SavedJob,
    SearchIntent,
    SearchQuery,
)
from src.jobs.profile_memory import ProfileRecord
from src.jobs.sources.base import SourceError
from src.jobs.sources.companies import CompanyBoard
from src.jobs.sources.gmail_alerts import GmailAuth
from src.services import (
    calibration,
    company_discovery,
    cover_letters,
    cv_health,
    cv_service,
    cv_versions,
    document_files,
    enrichment,
    history,
    intent,
    labels,
    learning,
    one_job,
    saved,
    search_service,
    tailored_documents,
    tailoring_tests,
    tracker,
    ui_state,
)
from src.services import connections as connections_service
from src.services.search_service import (
    SearchOutcome,
    SearchRequest,
    get_summary,
    parse_area_thresholds,
    run_search,
)
from src.services.workspace import Workspace, get_workspace

app = FastAPI(title="AI Job Search", version="0.1.0")
log = logging.getLogger(__name__)
DIST = PROJECT_ROOT / "web" / "dist"
_GMAIL_PENDING: dict[str, tuple[str, float]] = {}
# The app serves one person on this computer. "testserver" is the test client's host.
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "testserver"})


def _hostname(value: str) -> str:
    """The host part of a Host header or an Origin URL, without scheme or port."""
    netloc = urlsplit(value).netloc if "://" in value else value
    return urlsplit(f"//{netloc}").hostname or ""


def _local_request(host: str | None, origin: str | None) -> bool:
    """Sent to this computer's address (not a rebound DNS name) and, when a browser names
    the page that sent it, from one of this app's own pages: any other website the user has
    open could otherwise drive the API, and WebSockets are not covered by CORS."""
    if host is not None and _hostname(host) not in LOCAL_HOSTS:
        return False
    return origin is None or _hostname(origin) in LOCAL_HOSTS


@app.middleware("http")
async def _only_local(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    if not _local_request(request.headers.get("host"), request.headers.get("origin")):
        return JSONResponse({"detail": "Requests from other sites are refused."}, status_code=403)
    return await call_next(request)


# ------------------------------------------------------------------ state & config


STARTED_AT = time.time()
# What a restart picks up (scripts/start.sh rebuilds the UI from the same sources).
UI_SOURCES = ("src", "index.html", "package.json", "package-lock.json", "vite.config.ts")


def _newest(paths: list[Path], pattern: str = "*") -> float:
    """The latest modification time among `paths` (directories searched with `pattern`)."""
    newest = 0.0
    for path in paths:
        files = path.rglob(pattern) if path.is_dir() else [path]
        for f in files:
            try:
                newest = max(newest, f.stat().st_mtime)
            except OSError:
                continue
    return newest


@app.get("/api/health")
def health() -> dict[str, Any]:
    """Cheap check for the Dock app: is this backend ours, does it serve the built UI, and is
    it out of date (`stale`: code changed since it started, or UI sources newer than the
    build), so that reopening the app replaces it (scripts/start.sh)."""
    code = _newest([PROJECT_ROOT / "src"], "*.py") > STARTED_AT
    built = DIST / "index.html"
    ui = built.exists() and _newest([PROJECT_ROOT / "web" / n for n in UI_SOURCES]) > (
        built.stat().st_mtime
    )
    return {
        "app": "job_search",
        "ui": DIST.exists(),
        "stale": code or ui,
        "launcher": get_workspace().settings.launcher,
    }


@app.get("/api/ui-state")
def get_ui_state() -> dict[str, str]:
    """The UI's remembered settings saved on disk for this launcher (filters, layout, theme)."""
    return ui_state.load(get_workspace().settings)


@app.put("/api/ui-state")
def put_ui_state(body: dict[str, str]) -> dict[str, str]:
    """Save the UI's remembered settings, so a port change or cleared storage keeps them."""
    try:
        return ui_state.save(get_workspace().settings, body)
    except ValueError as exc:
        raise HTTPException(413, str(exc)) from exc


def _llm_view() -> dict[str, Any]:
    ws = get_workspace()
    cfg = ws.llm
    return cfg.model_dump(exclude={"api_key"}) | {
        "key_set": cfg.api_key is not None,
        "ready": ws.llm_ready(),
        "profile_ready": ws.role_ready("profile"),
        "cv_ready": ws.role_ready("cv"),
        "letter_ready": ws.role_ready("letter"),
    }


@app.get("/api/state")
def state() -> dict[str, Any]:
    ws = get_workspace()
    sources, skipped = build_sources(
        [name for name in SELECTABLE_SOURCES if name != "gmail_alerts"], settings=ws.settings
    )
    available = [s.name for s in sources]
    gmail = GmailAuth(ws.settings)
    if gmail.connected:  # the CV it is tracked against is chosen at search time
        available.append("gmail_alerts")
    else:
        skipped["gmail_alerts"] = (
            "Click Connect Gmail alerts"
            if gmail.configured
            else "Set the Gmail OAuth credentials and account in .env"
        )
    cv_files = cv_service.list_cvs(ws)  # first: it loads a selection restored after a restart
    cv = ws.master_cv
    return {
        "llm": _llm_view(),
        "cv": None
        if cv is None
        else {
            "name": cv.basics.name,
            "headline": cv.basics.headline,
            "roles": len(cv.experience),
            "skills": len(cv.all_skills()),
        },
        "cv_files": {
            "available": [item.model_dump() for item in cv_files],
            "selected": ws.active_cv_id,
        },
        "sources": {
            "available": available,
            "skipped": skipped,
            "catalog": [info.model_dump() for info in SOURCE_CATALOG],
        },
        "defaults": {"threshold": ws.settings.score_threshold},
    }


@app.get("/api/gmail/status")
def gmail_status() -> dict[str, Any]:
    """Report whether the dedicated Gmail account is ready, without exposing tokens.
    `problem` says why a stored connection no longer works (the user should reconnect)."""
    auth = GmailAuth(get_workspace().settings)
    return {
        "configured": auth.configured,
        "connected": auth.connected,
        "account": auth.settings.gmail_account,
        "problem": auth.problem(),
    }


_DISCOVERY_TASKS: set[asyncio.Task[None]] = set()
# The discovery pass the Update button started: its stop flag and call group.
_DISCOVERY_STOP: list[tuple[threading.Event, str]] = []


@app.get("/api/companies/status")
def companies_status() -> dict[str, Any]:
    """Company job boards found so far, and the progress of a running discovery pass."""
    return company_discovery.status(get_workspace().settings).model_dump(mode="json")


@app.get("/api/companies/boards")
def company_boards() -> list[company_discovery.BoardView]:
    """Every company job board, so single boards can be switched off for searches."""
    return company_discovery.list_boards(get_workspace().settings)


class CompanyRequest(BaseModel):
    name: str
    url: str  # website, careers page or ATS link


@app.get("/api/companies/mine")
def my_companies() -> list[CompanyBoard]:
    """Companies the user added by hand, kept across discovery updates."""
    return company_discovery.your_companies(get_workspace().settings)


@app.post("/api/companies/mine")
async def add_my_company(body: CompanyRequest) -> CompanyBoard:
    """Find a company's job feed now and add it to the watch-list (400 says why not)."""
    settings = get_workspace().settings
    try:
        return await asyncio.to_thread(company_discovery.add_company, settings, body.name, body.url)
    except (ValueError, SourceError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.delete("/api/companies/mine/{name}")
def remove_my_company(name: str) -> dict[str, bool]:
    if not company_discovery.remove_company(get_workspace().settings, name):
        raise HTTPException(404, "That company is not in your list")
    return {"removed": True}


@app.post("/api/companies/discover")
async def companies_discover(
    mode: Literal["new", "stale", "all"] = "stale",
) -> dict[str, Any]:
    """Start a discovery pass in the background (Update button); poll the status route."""
    settings = get_workspace().settings
    if not company_discovery.status(settings).running:
        stop = threading.Event()
        group = f"discovery-{uuid.uuid4().hex}"
        _DISCOVERY_STOP[:] = [(stop, group)]

        async def run() -> None:
            token = call_group.set(group)  # Stop cuts off its requests in flight
            try:
                await asyncio.to_thread(
                    company_discovery.discover_companies,
                    settings,
                    mode=mode,
                    should_stop=stop.is_set,
                )
                if not stop.is_set():  # and every employer queued from job boards
                    await asyncio.to_thread(
                        company_discovery.learn_employers, settings, LEARN_ON_UPDATE
                    )
            except SourceError as exc:  # recorded in the status for the UI
                if not stop.is_set():
                    log.warning("company discovery failed: %s", exc)
            finally:
                call_group.reset(token)

        task = asyncio.create_task(run())
        _DISCOVERY_TASKS.add(task)
        task.add_done_callback(_DISCOVERY_TASKS.discard)
        await asyncio.sleep(0.05)  # let the pass take its lock, so the status says running
    return company_discovery.status(settings).model_dump(mode="json")


LEARN_ON_UPDATE = 100  # employers from job boards checked by the Update button


@app.post("/api/companies/discover/stop")
def companies_discover_stop() -> dict[str, Any]:
    """Stop the running discovery pass now; the job boards found so far are kept."""
    for stop, group in _DISCOVERY_STOP:
        stop.set()
        cancel_group(group)
    return company_discovery.status(get_workspace().settings).model_dump(mode="json")


@app.get("/api/gmail/connect")
def gmail_connect() -> RedirectResponse:
    """Start a read-only Google OAuth flow for the configured account."""
    auth = GmailAuth(get_workspace().settings)
    if not auth.configured:
        raise HTTPException(422, "Configure Gmail OAuth client ID, secret, and account in .env")
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    _GMAIL_PENDING[state] = (verifier, time.time() + 600)
    response = RedirectResponse(auth.authorization_url(state, challenge.decode()))
    response.set_cookie(
        "gmail_oauth_state",
        state,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=auth.settings.gmail_redirect_uri.startswith("https://"),
    )
    return response


@app.get("/api/gmail/callback")
def gmail_callback(
    request: Request, code: str = "", state: str = "", error: str = ""
) -> HTMLResponse:
    """Verify the browser state and connected account before storing OAuth tokens.

    Runs in the tab the app opened for sign-in, so it answers with a small page (which closes
    itself on success) while the app tab keeps its state and picks up the connection.
    """
    auth = GmailAuth(get_workspace().settings)
    pending = _GMAIL_PENDING.pop(state, None)
    cookie = request.cookies.get("gmail_oauth_state", "")
    if not pending or not secrets.compare_digest(state, cookie) or time.time() > pending[1]:
        return _gmail_page(auth, "Gmail authorization state is invalid or expired.", ok=False)
    if error or not code:
        return _gmail_page(auth, "Gmail access was not granted.", ok=False)
    try:
        auth.exchange(code, pending[0])
    except SourceError as exc:
        return _gmail_page(auth, str(exc), ok=False)
    message = f"Gmail alerts connected for {auth.settings.gmail_account}."
    response = _gmail_page(auth, message, ok=True)
    response.delete_cookie("gmail_oauth_state")
    return response


def _gmail_page(auth: GmailAuth, message: str, *, ok: bool) -> HTMLResponse:
    """Result page for the sign-in tab; the app tab polls `/api/gmail/status` meanwhile."""
    next_step = (
        "This tab will close. Return to the app tab to search new alerts."
        if ok
        else "Close this tab and click Connect Gmail alerts in the app to try again."
    )
    app_url = html.escape(auth.settings.gmail_frontend_url, quote=True)
    close = "<script>setTimeout(() => window.close(), 1500)</script>" if ok else ""
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Gmail alerts</title>
<style>
:root {{ color-scheme: light dark; --bg: #f7f7f8; --fg: #1b1b1f; --muted: #5f6068; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg: #141417; --fg: #ececf1; --muted: #a0a0ab; }}
}}
body {{ margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 16px;
  background: var(--bg); color: var(--fg); font: 15px/1.5 system-ui, sans-serif; }}
main {{ max-width: 420px; }} p {{ color: var(--muted); }} a {{ color: inherit; }}
</style></head><body><main>
<h1>{"Connected" if ok else "Not connected"}</h1>
<p>{html.escape(message)}</p><p>{next_step}</p>
<p><a href="{app_url}">Back to the app</a></p>
</main>{close}</body></html>"""
    return HTMLResponse(page, status_code=200 if ok else 400)


Effort = Literal["low", "medium", "high", "xhigh", "max"]


class LLMUpdate(BaseModel):
    provider: LLMProviderName
    quality_model: str
    screening_model: str
    quality_effort: Effort = "medium"
    screening_effort: Effort = "medium"
    profile_model: str = ""  # empty: the profile uses the quality model
    profile_effort: Effort = "high"
    profile_provider: LLMProviderName | None = None  # None: the main provider
    cv_model: str = ""  # empty: tailored CVs use the quality model
    cv_effort: Effort = "high"
    cv_provider: LLMProviderName | None = None  # None: the main provider
    letter_model: str = ""  # empty: letters use the CV model, else the quality model
    letter_effort: Effort = "high"
    letter_provider: LLMProviderName | None = None  # None: the main provider
    # Left out (None): kept as they are, so the model form never resets the handover choice.
    on_limit: Literal["switch", "ask"] | None = None
    handover_threshold: int | None = Field(None, ge=50, le=100)
    fallback_models: dict[str, str] | None = None
    api_key: str | None = None
    profile_api_key: str | None = None
    cv_api_key: str | None = None
    letter_api_key: str | None = None


@app.put("/api/llm")
def update_llm(body: LLMUpdate) -> dict[str, Any]:
    keys = {"api_key", "profile_api_key", "cv_api_key", "letter_api_key"}
    update = body.model_dump(exclude=keys)
    for name in ("on_limit", "handover_threshold", "fallback_models"):
        if update[name] is None:
            del update[name]
    get_workspace().set_llm_config(
        update,
        body.api_key,
        body.profile_api_key,
        body.cv_api_key,
        body.letter_api_key,
    )
    return _llm_view()


class HandoverUpdate(BaseModel):
    on_limit: Literal["switch", "ask"] | None = None
    handover_threshold: int | None = Field(None, ge=50, le=100)
    fallback_models: dict[str, str] | None = None


@app.put("/api/llm/handover")
def update_handover(body: HandoverUpdate) -> dict[str, Any]:
    """What a spent plan does (switch or ask), the warning threshold, and model overrides."""
    get_workspace().set_llm_config(body.model_dump(exclude_none=True))
    return _llm_view()


@app.get("/api/llm/models")
def llm_models(provider: LLMProviderName) -> list[ModelInfo]:
    ws = get_workspace()
    cfg = LLMConfig.from_settings(ws.settings, provider)
    if key := ws.saved_key(provider):
        cfg = cfg.model_copy(update={"api_key": SecretStr(key)})
    try:
        return available_models(cfg)
    except Exception as exc:  # noqa: BLE001 - surface any provider failure to the UI
        raise HTTPException(502, f"Could not list {provider} models: {exc}") from exc


PROVIDER_NAMES: tuple[LLMProviderName, ...] = (
    "claude_code",
    "codex",
    "anthropic",
    "openai",
    "openrouter",
)


@app.get("/api/llm/providers")
def llm_providers() -> dict[str, dict[str, bool]]:
    """Each provider for Settings' top section: usable now, and whether a key is saved there."""
    ws = get_workspace()
    return {
        p: {"ready": ws.provider_ready(p), "key_saved": ws.saved_key(p) is not None}
        for p in PROVIDER_NAMES
    }


class ApiKey(BaseModel):
    api_key: str = Field(min_length=1, max_length=500)


@app.put("/api/llm/keys/{provider}")
def save_api_key(provider: LLMProviderName, body: ApiKey) -> dict[str, bool]:
    """Save an API provider's key (CLI plans sign in instead)."""
    if provider in ("claude_code", "codex"):
        raise HTTPException(400, "This provider signs in with its plan, not a key.")
    get_workspace().set_api_key(provider, body.api_key.strip())
    return {"saved": True}


@app.delete("/api/llm/keys/{provider}")
def remove_api_key(provider: LLMProviderName) -> dict[str, bool]:
    """Remove the key saved in the app for a provider (a key in .env stays)."""
    get_workspace().set_api_key(provider, None)
    return {"removed": True}


@app.get("/api/llm/chat-providers")
def chat_providers() -> dict[str, bool]:
    """Credential availability for providers offered in the assistant picker."""
    ws = get_workspace()
    return {provider: ws.provider_ready(provider) for provider in {ws.llm.provider, "claude_code"}}


@app.get("/api/codex/status")
def get_codex_status() -> dict[str, Any]:
    return codex_status()


@app.post("/api/codex/login")
def codex_login() -> SignInStart:
    """Open the ChatGPT sign-in page via `codex login` (the CLI stores the credentials); the
    page's link comes back for Settings to open if the browser did not."""
    try:
        return start_login()
    except LLMError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/claude-code/status")
def get_claude_code_status() -> dict[str, Any]:
    """Claude Code as one provider: signed in when any of its accounts is."""
    return claude_accounts.summary(max_age=2.0)


@app.get("/api/connections")
async def get_connections() -> connections_service.ConnectionsView:
    """Every model connection: who serves each task, plan windows, spend and handovers."""
    return await asyncio.to_thread(connections_service.connections, get_workspace())


@app.post("/api/claude-code/login")
def claude_code_login() -> SignInStart:
    """Open the claude.ai sign-in page via `claude auth login` for the first Claude account
    (the CLI stores credentials)."""
    return claude_account_login(claude_accounts.accounts()[0].id)


class NewClaudeAccount(BaseModel):
    label: str = ""
    config_dir: str | None = None  # an existing Claude Code folder; None: a new one


def _accounts_changed() -> connections_service.ClaudeAccountsView:
    claude_accounts.forget_status()
    get_workspace().forget_sign_in("claude_code")
    return connections_service.claude_accounts_view()


@app.get("/api/claude-code/accounts")
async def list_claude_accounts() -> connections_service.ClaudeAccountsView:
    """The Claude accounts in the order calls use them, with sign-in and plan windows."""
    return await asyncio.to_thread(connections_service.claude_accounts_view)


@app.post("/api/claude-code/accounts")
def add_claude_account(body: NewClaudeAccount) -> connections_service.ClaudeAccountsView:
    """Add a Claude account (used after the others when their limits are spent)."""
    try:
        claude_accounts.add(body.label, body.config_dir)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return _accounts_changed()


@app.delete("/api/claude-code/accounts/{account_id}")
def remove_claude_account(account_id: str) -> connections_service.ClaudeAccountsView:
    """Take an account out of the list and forget the app's sign-in for it; its folder is left
    as it is."""
    try:
        claude_accounts.remove(account_id)
    except KeyError as exc:
        raise HTTPException(404, "No such Claude account") from exc
    return _accounts_changed()


@app.post("/api/claude-code/accounts/{account_id}/up")
def raise_claude_account(account_id: str) -> connections_service.ClaudeAccountsView:
    """Use an account one place earlier."""
    try:
        claude_accounts.move_up(account_id)
    except KeyError as exc:
        raise HTTPException(404, "No such Claude account") from exc
    return _accounts_changed()


@app.post("/api/claude-code/accounts/{account_id}/login")
def claude_account_login(account_id: str) -> SignInStart:
    """Open the claude.ai sign-in page for one account's folder; its link comes back for
    Settings to open if the browser did not."""
    account = claude_accounts.get(account_id)
    if account is None:
        raise HTTPException(404, "No such Claude account")
    try:
        started = claude_code_backend.start_login(account.config_dir, account_id)
    except LLMError as exc:
        raise HTTPException(400, str(exc)) from exc
    claude_accounts.forget_status(account_id)
    get_workspace().forget_sign_in("claude_code")
    return started


@app.post("/api/claude-code/accounts/{account_id}/logout")
def claude_account_logout(account_id: str) -> connections_service.ClaudeAccountsView:
    """Sign an account out of the app: its long-lived sign-in is forgotten."""
    if claude_accounts.get(account_id) is None:
        raise HTTPException(404, "No such Claude account")
    claude_accounts.sign_out(account_id)
    return _accounts_changed()


class LoginCode(BaseModel):
    code: str = Field(min_length=1, max_length=500)


@app.post("/api/claude-code/accounts/{account_id}/code")
def claude_account_code(account_id: str, body: LoginCode) -> dict[str, bool]:
    """Pass on the code claude.ai shows after approving (when the link was opened by hand)."""
    try:
        claude_code_backend.send_login_code(account_id, body.code)
    except LLMError as exc:
        raise HTTPException(400, str(exc)) from exc
    claude_accounts.forget_status(account_id)
    get_workspace().forget_sign_in("claude_code")
    return {"sent": True}


# ------------------------------------------------------------------ CV


@app.get("/api/cv")
def get_cv() -> MasterCV | None:
    return get_workspace().master_cv


@app.get("/api/cv/editable")
async def get_editable_cv() -> MasterCV:
    """Load the selected CV for editing, parsing an uploaded source on first use."""
    try:
        return await cv_service.ensure_selected_cv(get_workspace(), role="cv")
    except (ValueError, LLMError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.put("/api/cv")
def put_cv(cv: MasterCV) -> MasterCV:
    cv_service.save_selected_cv(get_workspace(), cv)
    return cv


@app.post("/api/cv/upload")
async def upload_cv(file: Annotated[UploadFile, File()]) -> cv_service.CVAsset:
    ws = get_workspace()
    try:
        return cv_service.store_cv(ws, file.filename or "cv.txt", await file.read())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.put("/api/cv/selection/{asset_id:path}")
def select_cv(asset_id: str) -> cv_service.CVAsset:
    try:
        return cv_service.select_cv(get_workspace(), asset_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.delete("/api/cv/{asset_id:path}")
def delete_cv(asset_id: str) -> dict[str, bool]:
    """Delete a CV from the library and its associated profile summaries."""
    try:
        cv_service.delete_cv(get_workspace(), asset_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"deleted": True}


@app.post("/api/cv/general")
async def export_general_cv(progress_id: str | None = None) -> dict[str, Any]:
    """Export the selected CV with its full work history to an editable Word file."""
    try:
        path, roles = await progress.run(
            progress_id, "Exporting your CV", cv_service.export_general_cv(get_workspace())
        )
    except (ValueError, LLMError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"download_url": _file_url(path), "roles": roles}


@app.get("/api/cv/health")
async def cv_health_check() -> cv_health.CVHealth:
    """What to fix in the selected CV (its Word design and its facts) before tailoring."""
    try:
        return await cv_health.check(get_workspace())
    except (ValueError, LLMError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/cv/health/ats-copy")
async def cv_ats_copy() -> dict[str, Any]:
    """Add an ATS-safe Word copy of the selected CV to the library and select it."""
    try:
        asset = await cv_health.clean_template(get_workspace())
    except (ValueError, LLMError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"id": asset.id, "filename": asset.filename}


@app.get("/api/cv/source/{asset_id:path}")
def cv_source(asset_id: str) -> FileResponse:
    """The CV file exactly as stored, shown inline (PDFs render in the browser)."""
    try:
        path = cv_service.source_file(get_workspace(), asset_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return FileResponse(path, filename=path.name, content_disposition_type="inline")


@app.get("/api/cv/preview/{asset_id:path}")
async def cv_preview(asset_id: str) -> FileResponse:
    """The CV as the browser can show it: PDFs and text as stored, Word files as HTML."""
    try:
        path = await asyncio.to_thread(cv_service.preview_file, get_workspace(), asset_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return FileResponse(path, filename=path.name, content_disposition_type="inline")


@app.get("/api/cv/revision/{asset_id:path}")
def cv_revision(asset_id: str) -> dict[str, str]:
    """Let the open CV viewer notice a Word save without re-rendering unchanged files."""
    try:
        return {"revision": cv_service.preview_revision(get_workspace(), asset_id)}
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/api/cv/open/{asset_id:path}")
async def open_cv_source(
    asset_id: str, app: Literal["default", "word"] = "default"
) -> dict[str, bool]:
    """Open the CV's copy in output/cvs/ in a desktop app, so edits are saved there."""
    try:
        path = cv_service.working_copy(get_workspace(), asset_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    named = "Microsoft Word" if app == "word" else None
    opened = await asyncio.to_thread(document_files.open_in_default_app, path, named)
    return {"opened": opened}


class SummaryRequest(BaseModel):
    query: SearchQuery = SearchQuery()
    use_cv: bool = True
    refresh: bool = False


@app.post("/api/profile-summary")
async def profile_summary(body: SummaryRequest, progress_id: str | None = None) -> dict[str, Any]:
    ws = get_workspace()
    if not ws.role_ready("profile"):
        raise HTTPException(400, "Connect the profile model in Settings")

    async def build() -> tuple[Any, ProfileSummary, bool]:
        progress.step("Reading your CV")
        cv = await cv_service.ensure_selected_cv(ws, role="profile") if body.use_cv else None
        summary, cached = await get_summary(ws, cv, body.query, body.refresh)
        return cv, summary, cached

    try:
        cv, summary, cached = await progress.run(
            progress_id, "Building the profile", build(), total=4
        )
    except (ValueError, LLMError) as exc:
        raise HTTPException(502, str(exc)) from exc
    key = search_service.summary_key(ws, cv, body.query)
    return {"summary": summary, "from_memory": cached, "key": key}


@app.get("/api/profiles")
def list_profiles() -> dict[str, Any]:
    """Stored profile summaries for the selected CV (empty until the CV has been parsed), and
    those of the user's other CVs, which stay until the user deletes them."""
    ws = get_workspace()
    cv = cv_service.cached_selected_cv(ws)
    if cv is None:
        others = [r.model_copy(update={"cv_name": r.cv_name or "Another CV"})
                  for r in ws.memory.all_records()]  # fmt: skip
        return {"cv_parsed": False, "profiles": [], "other_profiles": others, "family_yield": []}
    return {
        "cv_parsed": True,
        "profiles": search_service.list_profiles(ws, cv),
        "other_profiles": search_service.other_profiles(ws, cv),
        "family_yield": history.family_yield(ws, ws.active_cv_id or ""),
    }


@app.get("/api/intent")
def get_intent() -> SearchIntent:
    """The selected CV's career intent (empty when none was stated)."""
    return intent.get_intent(get_workspace())


@app.put("/api/intent")
def put_intent(body: SearchIntent) -> SearchIntent:
    """Replace the career intent with the user's edit."""
    return intent.save_intent(get_workspace(), body)


def _profile_cv() -> Any:
    cv = cv_service.cached_selected_cv(get_workspace())
    if cv is None:
        raise HTTPException(404, "Select a CV that has been read at least once")
    return cv


@app.put("/api/profiles/{key:path}")
def edit_profile(key: str, summary: ProfileSummary) -> ProfileRecord:
    try:
        return search_service.edit_profile(get_workspace(), _profile_cv(), key, summary)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/api/profiles/refresh/{key:path}")
async def refresh_profile(key: str, progress_id: str | None = None) -> ProfileRecord:
    """Rebuild a stored profile from the CV's current content (only when the user asks)."""
    ws = get_workspace()
    if not ws.role_ready("profile"):
        raise HTTPException(400, "Connect the profile model in Settings")
    try:
        return await progress.run(
            progress_id,
            "Updating the profile",
            search_service.refresh_profile(ws, _profile_cv(), key),
            total=3,
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except LLMError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.delete("/api/profiles/{key:path}")
def delete_profile(key: str) -> dict[str, bool]:
    try:
        search_service.delete_profile(get_workspace(), key)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"deleted": True}


# ------------------------------------------------------------------ search & jobs


@app.post("/api/search")
async def search(body: SearchRequest) -> SearchOutcome:
    try:
        return await run_search(get_workspace(), body)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except LLMError as exc:
        raise HTTPException(502, str(exc)) from exc


class Activity(BaseModel):
    searches: int
    tasks: list[progress.TaskProgress]


@app.get("/api/activity")
def activity() -> Activity:
    """What the app is doing now: running searches and tasks (read by scripts/live_status.py)."""
    return Activity(searches=search_service.running_searches(), tasks=progress.active())


class ClaudeReading(BaseModel):
    """One Claude plan window as a Claude Code session reports it."""

    kind: str  # "five_hour", "seven_day", ...
    percent_used: float = Field(ge=0)
    resets_at: float | None = None  # epoch seconds
    config_dir: str | None = None  # the session's CLAUDE_CONFIG_DIR (None: default sign-in)


@app.post("/api/usage/claude")
def record_claude_usage(readings: list[ClaudeReading]) -> dict[str, int]:
    """Claude plan windows read by a Claude Code session (the dev pane passes them on): the
    CLI's own events state the share used only near a limit. A session on a folder that is
    not one of the app's accounts is left out: its plan is not one the app uses."""
    recorded = 0
    for r in readings:
        account = claude_accounts.by_dir(r.config_dir)
        if account is not None:
            plan_usage.record_claude_reading(r.kind, r.percent_used, r.resets_at, account.id)
            recorded += 1
    return {"recorded": recorded}


@app.exception_handler(progress.TaskStopped)
async def task_stopped(_: Request, exc: progress.TaskStopped) -> JSONResponse:
    """A task the user stopped ends with 409 "Stopped" (the UI shows it as stopped, not
    failed)."""
    return JSONResponse({"detail": progress.STOPPED}, status_code=409)


@app.post("/api/progress/{task_id}/stop")
def stop_task(task_id: str) -> dict[str, bool]:
    """Stop a running task now (the Stop button): tailoring, a cover letter, a profile build
    or update, a CV export. Its model calls are killed or cut off mid-request."""
    return {"stopped": progress.stop(task_id)}


@app.get("/api/progress/{task_id}")
def task_progress(task_id: str) -> progress.TaskProgress:
    """Live progress of a profile build or document being written (polled by the UI)."""
    found = progress.snapshot(task_id)
    if found is None:
        raise HTTPException(404, "No task with that id is running")
    return found


@app.get("/api/history")
def list_history() -> list[history.HistoryItem]:
    """The last searches, newest first (without their results)."""
    return history.list_history(get_workspace())


@app.get("/api/history/{entry_id}")
def open_history(entry_id: str) -> dict[str, Any]:
    """A past search's filters and results; it becomes the current report again."""
    try:
        req, outcome = history.open_entry(get_workspace(), entry_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"request": req, "outcome": outcome}


@app.delete("/api/history/{entry_id}")
def delete_history(entry_id: str) -> dict[str, bool]:
    if not history.delete_entry(get_workspace(), entry_id):
        raise HTTPException(404, "That search is no longer in the history")
    return {"deleted": True}


@app.delete("/api/history")
def clear_history() -> dict[str, bool]:
    history.clear(get_workspace())
    return {"cleared": True}


HEARTBEAT_S = 3.0  # a quiet stream sends a heartbeat this often


def _stream(work: Callable[[Any, Any], Awaitable[Any]]) -> StreamingResponse:
    """Run `work(emit, usage)` streaming NDJSON lines: `search_progress` (what each stage is
    doing), `model_usage` (tokens per model call), `heartbeat` (every few quiet seconds, with
    the model call in flight), then `search_results` or `error`."""
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    loop = asyncio.get_running_loop()

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        await queue.put({"type": kind, **payload})

    def usage(u: ModelUsage) -> None:  # called from worker threads
        item = {
            "type": "model_usage",
            "agent": "search",
            **u.model_dump(),
            "provider": u.provider or get_workspace().llm.provider,
        }
        loop.call_soon_threadsafe(queue.put_nowait, item)

    task_id = uuid.uuid4().hex

    async def run() -> None:
        try:
            with progress.track(task_id, "Search"):
                await work(emit, usage)
        except (ValueError, LLMError) as exc:
            await queue.put({"type": "error", "message": str(exc)})
        except Exception as exc:  # noqa: BLE001 - report it in the stream, not as a broken pipe
            log.exception("search failed")
            await queue.put({"type": "error", "message": f"Search failed: {exc}"})
        finally:
            await queue.put(None)

    async def lines() -> AsyncIterator[str]:
        task = asyncio.create_task(run())
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), HEARTBEAT_S)
                except TimeoutError:
                    # Quiet stretch: prove the server is alive and say what it is waiting on.
                    now = progress.snapshot(task_id)
                    beat: dict[str, Any] = {
                        "type": "heartbeat",
                        "waiting_on": now.waiting_on if now else None,
                    }
                    if now and now.waiting_since:
                        beat["waiting_s"] = round(now.now - now.waiting_since)
                    yield json.dumps(beat) + "\n"
                    continue
                if item is None:
                    break
                yield json.dumps(item, default=str) + "\n"
        finally:
            task.cancel()

    return StreamingResponse(lines(), media_type="application/x-ndjson")


@app.post("/api/search/stream")
async def search_stream(body: SearchRequest) -> StreamingResponse:
    """Run a search, streaming its progress and results (see `_stream`)."""
    return _stream(lambda emit, usage: run_search(get_workspace(), body, emit, usage))


class ContinueRequest(BaseModel):
    history_id: str
    run_id: str | None = None
    switch: bool = False  # a plan ran out: continue on the other plan's equivalent model


@app.post("/api/search/continue/stream")
async def continue_stream(body: ContinueRequest) -> StreamingResponse:
    """Judge the shortlisted jobs a stopped or partly failed search left unjudged (after a spent
    plan: on the other plan when `switch`, else on the same model once it has reset)."""

    async def work(emit: Any, usage: Any) -> SearchOutcome:
        with fallback.switching("switch") if body.switch else nullcontext():
            return await search_service.continue_search(
                get_workspace(), body.history_id, emit, usage, body.run_id
            )

    return _stream(work)


class RecheckRequest(BaseModel):
    history_id: str
    job_ids: list[str] | None = None  # None: every result whose requirements were not checked
    description: str | None = None  # the posting's text, pasted by the user (one job)
    run_id: str | None = None
    automatic: bool = False  # started by the search itself, not by the user


@app.post("/api/search/recheck/stream")
async def recheck_stream(body: RecheckRequest) -> StreamingResponse:
    """Read full postings (or take pasted text) for results whose requirements were not
    checked, and judge them again."""
    return _stream(
        lambda emit, usage: search_service.recheck_postings(
            get_workspace(),
            body.history_id,
            body.job_ids,
            body.description,
            emit,
            usage,
            body.run_id,
            body.automatic,
        )  # fmt: skip
    )


class RetryRequest(BaseModel):
    history_id: str
    sources: list[str] | None = None  # None: every source that failed in that search
    run_id: str | None = None


@app.post("/api/search/retry/stream")
async def retry_stream(body: RetryRequest) -> StreamingResponse:
    """Search again only the sources that failed in a past search, adding what they find."""
    return _stream(
        lambda emit, usage: search_service.retry_sources(
            get_workspace(), body.history_id, body.sources, emit, usage, body.run_id
        )
    )


@app.delete("/api/results/{job_id}")
def remove_result(job_id: str, history_id: str | None = None) -> dict[str, bool]:
    """Delete one posting from the results list (and from that search in the history)."""
    removed = search_service.remove_result(get_workspace(), job_id, history_id)
    if not removed:
        raise HTTPException(404, "That job is not in the results")
    return {"removed": True}


@app.post("/api/search/stop/{run_id}")
def stop_search(run_id: str) -> dict[str, bool]:
    """Stop a running search or continuation; its partial results still arrive in the stream."""
    return {"stopped": search_service.stop_search(run_id)}


class TailorRequest(BaseModel):
    template: Literal["original", "classic", "modern", "compact"] = "original"
    result: MatchResult | None = None
    tailored_cv_id: str | None = None
    emphasis: Literal["auto", "leadership", "hands_on"] = "auto"
    level: Literal["auto", "senior", "junior"] = "auto"
    length: Literal["auto", "full", "junior"] = "auto"
    audience: Literal["auto", "industry", "academic"] = "auto"
    mode: Literal["standard", "optimised"] = "standard"


def _tailor_report(tailored: TailoredCV, document_id: str | None, url: str) -> dict[str, Any]:
    """What tailoring did (coverage, keywords, headlines, rejections), shown under the job."""
    return {
        "document_id": document_id,
        "headline": tailored.cv.basics.headline,
        "headline_options": tailored.headline_options,
        "download_url": url,
        "keyword_coverage": tailored.keyword_coverage,
        "missing_keywords": tailored.missing_keywords,
        "restored_keywords": tailored.restored_keywords,
        "critique": tailored.critique,
        "ats": tailored.ats,
        "source_ats_keyword_coverage": tailored.source_ats_keyword_coverage,
        "trim": tailored.trim,
        "left_out": [c.original for c in tailored.changes if c.accepted and not c.tailored],
        "document_notes": tailored.document_notes,
        "positioning": tailored.positioning,
        "requirements": tailored.requirements,
        "role_skills": tailored.role_skills,
        "key_strengths": tailored.key_strengths,
        "skills_to_confirm": tailored.skills_to_confirm,
        "review_additions": tailored.review_additions,
        "compressions": tailored.compressions,
        "length_notes": tailored.length_notes,
        "term_bridges": tailored.term_bridges,
        "revision": tailored.revision,
        "academic": tailored.academic,
        "fit_check": tailored.fit_check,
        "screening": tailored.screening,
        "readability": tailored.readability,
        "rejected": sum(not c.accepted for c in tailored.changes),
        "rejections": [
            {"source_id": c.source_id, "reason": c.reason}
            for c in tailored.changes
            if not c.accepted
        ],
    }


def _tailored_view(
    document: TailoredDocument, names: dict[str, str] | None = None
) -> dict[str, Any]:
    """Return the editable CV, download link and tailoring report (kept with the draft, so it
    is shown again after a reload), without duplicating its source snapshot. `names`: the
    version labels (`cv_versions.labels`), read for the document's job when not given."""
    if names is None:
        names = cv_versions.labels(
            tailored_documents.list_for_job(get_workspace(), document.job_id)
        )
    cvs_dir = get_workspace().output_dir / "cvs"
    url = _file_url(
        cvs_dir / document.filename
        if (cvs_dir / document.filename).exists()
        else get_workspace().output_dir / document.filename
    )
    tailored = tailored_documents.with_screening(document)
    report = None if document.imported else _tailor_report(tailored, document.id, url)
    return {
        "id": document.id,
        "job_id": document.job_id,
        "job_title": document.job_title or document.jd.job_title,
        "job_company": document.job_company or document.jd.company or "",
        "cv_id": document.cv_id,
        "label": names.get(document.id, "Tailored CV"),
        "settings": document.settings,
        "created_at": document.created_at,
        "updated_at": document.updated_at,
        "template": document.template,
        "download_url": url,
        "cv": document.tailored.cv,
        "original_headline": document.source_cv.basics.headline,
        "headline_options": document.tailored.headline_options,
        "ats": document.tailored.ats,
        "source_ats_keyword_coverage": document.tailored.source_ats_keyword_coverage,
        "reviewed": document.reviewed,
        "imported": document.imported,
        "final_url": _file_url(cvs_dir / document.final_file) if document.final_file else None,
        "final_notes": document.final_notes,
        "report": report,
    }


@app.get("/api/jobs/{job_id}/tailored-cvs")
def tailored_cvs(job_id: str) -> list[dict[str, Any]]:
    documents = tailored_documents.list_for_job(get_workspace(), job_id)
    names = cv_versions.labels(documents)
    return [_tailored_view(d, names) for d in documents]


@app.get("/api/tailored-cvs")
def all_tailored_cvs() -> list[dict[str, Any]]:
    """Saved tailored drafts remain reachable when their job card is no longer displayed;
    drafts whose Word file is gone are forgotten first."""
    tailored_documents.prune_missing(get_workspace())
    documents = tailored_documents.list_all(get_workspace())
    names = cv_versions.labels(documents)
    return [_tailored_view(d, names) for d in documents]


class CompareVersionsRequest(BaseModel):
    document_ids: list[str] = Field(default_factory=list, description="Empty: every version")
    baseline_id: str | None = Field(
        None, description="The library CV read as the original; None: the Master or selected CV"
    )


@app.get("/api/jobs/{job_id}/cv-comparison")
def cv_comparison(job_id: str) -> dict[str, Any]:
    """The last side-by-side reading of this job's CV versions (none yet: null)."""
    ws = get_workspace()
    comparison, stale = cv_versions.saved(ws, job_id)
    return {"comparison": comparison, "stale": stale, "baseline": cv_versions.default_baseline(ws)}


@app.post("/api/jobs/{job_id}/cv-comparison")
async def compare_cv_versions(
    job_id: str, body: CompareVersionsRequest, progress_id: str | None = None
) -> VersionComparison:
    """Read the chosen tailored CVs and one original side by side for this job."""
    try:
        return await progress.run(
            progress_id,
            "Comparing CV versions",
            cv_versions.compare(
                get_workspace(), job_id, body.document_ids, baseline_id=body.baseline_id
            ),
        )
    except (ValueError, LLMError) as exc:
        raise HTTPException(422, str(exc)) from exc


class ImportOlderCVRequest(BaseModel):
    asset_id: str
    title: str = Field(min_length=1)
    company: str = Field(min_length=1)
    description: str = Field(min_length=1)


@app.post("/api/tailored-cvs/import")
async def import_older_cv(body: ImportOlderCVRequest) -> dict[str, Any]:
    """Attach a Word CV when the original posting is no longer in search history."""
    job = JobPosting(
        id=f"linked:{secrets.token_hex(8)}",
        title=body.title,
        company=body.company,
        description=body.description,
    )
    try:
        document = await cv_service.attach_existing_cv(get_workspace(), job, body.asset_id)
    except (ValueError, LLMError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return _tailored_view(document)


class ImportTailoredRequest(BaseModel):
    asset_id: str
    result: MatchResult | None = None


@app.post("/api/jobs/{job_id}/tailored-cvs/import")
async def import_tailored_cv(job_id: str, body: ImportTailoredRequest) -> dict[str, Any]:
    """Attach an older Word CV for this job, pending the user's review."""
    ws = get_workspace()
    result = _document_result(ws, job_id, TailorRequest(result=body.result))
    if result is None:
        raise HTTPException(404, "Job not found in results, saved jobs or search history")
    try:
        document = await cv_service.attach_existing_cv(ws, result.job, body.asset_id)
    except (ValueError, LLMError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return _tailored_view(document)


@app.put("/api/tailored-cvs/{document_id}")
def edit_tailored_cv(document_id: str, edits: TailoredCVEdits) -> dict[str, Any]:
    try:
        return _tailored_view(tailored_documents.edit(get_workspace(), document_id, edits))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


class ReviewAdditionRequest(BaseModel):
    decision: Literal["confirm", "delete"]
    text: str | None = None
    reason: str = ""


@app.put("/api/tailored-cvs/{document_id}/additions/{addition_id}")
def review_cv_addition(
    document_id: str, addition_id: str, body: ReviewAdditionRequest
) -> dict[str, Any]:
    try:
        document = tailored_documents.review_addition(
            get_workspace(), document_id, addition_id, body.decision, body.text, body.reason
        )
        return _tailored_view(document)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/tailored-cvs/{document_id}/final")
def final_tailored_cv(document_id: str) -> dict[str, Any]:
    """Write the clean final version (no red, nothing pending) beside the draft."""
    try:
        return _tailored_view(tailored_documents.finalise(get_workspace(), document_id))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/tailored-cvs/{document_id}/test-set")
def add_to_test_set(document_id: str) -> dict[str, Any]:
    """Save this tailored CV's CV and job to the tailoring test set."""
    ws = get_workspace()
    try:
        case = tailoring_tests.add(ws, document_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"id": case.id, "name": case.name, "count": len(tailoring_tests.cases(ws))}


@app.get("/api/tailoring-tests")
def list_tailoring_tests() -> list[dict[str, Any]]:
    """The tailoring test set (the CV and job of each case)."""
    return [
        {"id": c.id, "name": c.name, "saved_at": c.saved_at, "job_id": c.job_id}
        for c in tailoring_tests.cases(get_workspace())
    ]


@app.delete("/api/tailoring-tests/{case_id}")
def remove_tailoring_test(case_id: str) -> dict[str, Any]:
    """Take a case out of the tailoring test set."""
    ws = get_workspace()
    try:
        tailoring_tests.remove(ws, case_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"count": len(tailoring_tests.cases(ws))}


class ReviewCompressionRequest(BaseModel):
    decision: Literal["apply", "reject", "restore"]


@app.put("/api/tailored-cvs/{document_id}/compressions/{compression_id}")
def review_cv_compression(
    document_id: str, compression_id: str, body: ReviewCompressionRequest
) -> dict[str, Any]:
    try:
        document = tailored_documents.review_compression(
            get_workspace(), document_id, compression_id, body.decision
        )
        return _tailored_view(document)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _document_result(ws: Workspace, job_id: str, body: TailorRequest) -> MatchResult | None:
    """Use the displayed posting, or find it in saved jobs and retained searches."""
    if body.result is not None:
        if body.result.job.id != job_id:
            raise HTTPException(422, "The job ID does not match the posting")
        return body.result
    result = ws.result(job_id)
    if result is not None or body.tailored_cv_id is None:
        return result
    try:
        document = tailored_documents.load(ws, body.tailored_cv_id, job_id)
    except ValueError:
        return None
    return MatchResult(
        job=JobPosting(
            id=job_id,
            title=document.job_title or document.jd.job_title,
            company=document.job_company or document.jd.company or "",
            location=document.job_location,
            description=document.job_description,
        )
    )


@app.post("/api/jobs/{job_id}/tailor")
async def tailor_job(
    job_id: str, body: TailorRequest, progress_id: str | None = None
) -> dict[str, Any]:
    ws = get_workspace()
    result = _document_result(ws, job_id, body)
    if result is None:
        raise HTTPException(404, "Job not found in results, saved jobs or search history")
    try:
        tailored, path = await progress.run(
            progress_id,
            "Tailoring your CV",
            cv_service.tailor_to_job(
                ws,
                result.job,
                body.template,
                result=result,
                emphasis=body.emphasis,
                level=body.level,
                length=body.length,
                audience=body.audience,
                mode=body.mode,
            ),
        )
    except (ValueError, LLMError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return {
        **_tailor_report(tailored, tailored.document_id, _file_url(path)),
        "tracking": tracker.tracking_for(ws, result.job),
    }


@app.post("/api/jobs/{job_id}/cover-letter")
async def cover_letter(
    job_id: str, body: TailorRequest, progress_id: str | None = None
) -> dict[str, Any]:
    """A guarded cover letter for a displayed or retained job, as .docx."""
    ws = get_workspace()
    result = _document_result(ws, job_id, body)
    if result is None:
        raise HTTPException(404, "Job not found in results, saved jobs or search history")
    try:
        letter, path = await progress.run(
            progress_id,
            "Writing your cover letter",
            cv_service.write_cover_letter(
                ws, result.job, body.template, tailored_cv_id=body.tailored_cv_id
            ),
        )
    except (ValueError, LLMError) as exc:
        raise HTTPException(422, str(exc)) from exc
    saved = cover_letters.find_by_file(ws, path.name)
    return {
        "id": saved.id if saved else None,
        "download_url": _file_url(path),
        "paragraphs": len(letter.paragraphs),
        "flags": [flag.model_dump() for flag in letter.flags],
        "notes": letter.notes,
        "score": letter.score,
    }


def _letter_view(document: cover_letters.SavedLetter) -> dict[str, Any]:
    """Return saved letter text and its export links."""
    return {
        "id": document.id,
        "job_id": document.job_id,
        "title": document.title,
        "company": document.company,
        "candidate_name": document.candidate_name,
        "created_at": document.created_at,
        "updated_at": document.updated_at,
        "filename": document.filename,
        "greeting": document.letter.greeting,
        "paragraphs": document.letter.paragraphs,
        "closing": document.letter.closing,
        "flags": [flag.model_dump() for flag in document.letter.flags],
        "notes": document.letter.notes,
        "score": document.letter.score,
        "docx_url": f"/api/cover-letters/{document.id}/export/docx",
        "txt_url": f"/api/cover-letters/{document.id}/export/txt",
    }


@app.get("/api/cover-letters")
def saved_cover_letters() -> list[dict[str, Any]]:
    return [_letter_view(item) for item in cover_letters.list_all(get_workspace())]


@app.delete("/api/cover-letters")
def delete_all_cover_letters() -> dict[str, int]:
    """Remove all saved and legacy cover letters."""
    return {"deleted": cover_letters.delete_all(get_workspace())}


@app.delete("/api/cover-letters/{document_id}")
def delete_cover_letter(document_id: str) -> dict[str, int]:
    """Remove one cover letter and its saved Word versions."""
    try:
        cover_letters.delete(get_workspace(), document_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"deleted": 1}


@app.put("/api/cover-letters/{document_id}")
def edit_cover_letter(document_id: str, edits: cover_letters.LetterEdits) -> dict[str, Any]:
    try:
        return _letter_view(cover_letters.edit(get_workspace(), document_id, edits))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/cover-letters/{document_id}/preview")
def preview_cover_letter(document_id: str) -> FileResponse:
    """The letter as an HTML page view, shown in the app's viewer (Word is not started)."""
    try:
        path = cover_letters.preview(get_workspace(), document_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return FileResponse(path, filename=path.name, content_disposition_type="inline")


@app.post("/api/cover-letters/{document_id}/open")
async def open_cover_letter(
    document_id: str, app: Literal["default", "word"] = "word"
) -> dict[str, bool]:
    """Open the letter's Word file in Word (or the default app)."""
    try:
        opened = await asyncio.to_thread(
            cover_letters.open_file, get_workspace(), document_id, app == "word"
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"opened": opened}


@app.get("/api/cover-letters/{document_id}/export/{format}")
def export_cover_letter_file(document_id: str, format: Literal["docx", "txt"]) -> FileResponse:
    try:
        path = cover_letters.export(get_workspace(), document_id, format)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return FileResponse(path, filename=path.name)


class TrackingRequest(BaseModel):
    status: Literal["open", "applied", "na"] | None = None
    note: str | None = None  # None keeps the current note
    reason: str | None = None  # None keeps the current reason
    stage: OutcomeStage | None = None


@app.put("/api/jobs/{job_id}/tracking")
def track_job(job_id: str, body: TrackingRequest) -> JobTracking:
    """Mark a job of the current search as applied, N/A or open, and/or set its note."""
    ws = get_workspace()
    job = ws.job(job_id)
    if job is None:
        raise HTTPException(404, "Job not in the current search")
    current = tracker.tracking_for(ws, job)
    status = body.status or (current.status if current and current.status != "new" else "open")
    tracking = tracker.set_status(ws, job, status, body.note, reason=body.reason, stage=body.stage)
    tracker.update_result(ws, job_id, tracking)
    return tracking


@app.get("/api/tracker")
def list_tracker() -> list[tracker.TrackedJob]:
    """Applications and ruled-out jobs, most recent first."""
    return tracker.register(get_workspace())


@app.post("/api/tracker")
def add_application(body: tracker.ManualApplication) -> tracker.TrackedJob:
    """Record an application made outside the app; searches will skip that role."""
    return tracker.add_application(get_workspace(), body)


@app.put("/api/tracker/{entry_id}")
def edit_tracker(entry_id: str, body: TrackingRequest) -> tracker.TrackedJob:
    try:
        entry = tracker.load(get_workspace()).get(entry_id)
        if entry is None:
            raise ValueError("That job is not in the tracker")
        status = body.status or ("open" if entry.status == "seen" else entry.status)
        return tracker.edit_entry(
            get_workspace(), entry_id, status, body.note, body.reason, body.stage
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.delete("/api/tracker/{entry_id}")
def delete_tracker(entry_id: str) -> dict[str, bool]:
    if not tracker.delete_entry(get_workspace(), entry_id):
        raise HTTPException(404, "That job is not in the tracker")
    return {"deleted": True}


class ClearApplied(BaseModel):
    before: date


@app.post("/api/tracker/clear-applied")
def clear_applied(body: ClearApplied) -> dict[str, int]:
    """Remove applications made before a date from the register (the user asked)."""
    return {"removed": tracker.clear_applied(get_workspace(), body.before)}


class JobIds(BaseModel):
    job_ids: list[str]


@app.get("/api/saved")
def list_saved() -> list[SavedJob]:
    """Saved jobs, newest first, with their current status from the tracker."""
    return saved.list_saved(get_workspace())


@app.post("/api/saved")
def save_jobs(body: JobIds) -> list[SavedJob]:
    """Save jobs of the current search; returns the newly saved ones."""
    try:
        return saved.save(get_workspace(), body.job_ids)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/api/saved/import")
def import_outside_job(body: saved.OutsideJob) -> SavedJob:
    """Save a posting found outside the search for CV and letter actions."""
    try:
        return saved.import_job(get_workspace(), body)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/jobs/find-one")
async def find_one_job(
    body: one_job.OneJobQuery, progress_id: str | None = None
) -> one_job.OneJobResults:
    """Look for a specific posting using supplied clues, without profile matching."""
    try:
        return await progress.run(
            progress_id,
            "Finding a specific job",
            asyncio.to_thread(one_job.find, get_workspace(), body),
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/saved/found")
def save_found_job(job: JobPosting) -> SavedJob:
    try:
        return saved.save_found(get_workspace(), job)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


class PostingText(BaseModel):
    description: str | None = None  # pasted by the user; None reads the posting again


@app.post("/api/saved/{job_id:path}/posting")
async def refresh_saved_posting(
    job_id: str, body: PostingText, progress_id: str | None = None
) -> SavedJob:
    """Read a saved job's full posting again, or keep the description the user pasted."""
    try:
        return await progress.run(
            progress_id,
            "Reading the full posting",
            asyncio.to_thread(one_job.refresh_saved, get_workspace(), job_id, body.description),
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/saved/remove")
def remove_saved(body: JobIds) -> dict[str, int]:
    """Remove saved jobs (their applications stay in the tracker)."""
    return {"removed": saved.remove(get_workspace(), body.job_ids)}


class LabelRequest(BaseModel):
    label: labels.UserLabel | None  # None removes the label; the note is the tracker's


@app.put("/api/jobs/{job_id}/label")
def label_job(job_id: str, body: LabelRequest) -> dict[str, labels.UserLabel | None]:
    """Your call on a job of the current search, kept to measure the models (no effect on
    searches)."""
    if not labels.set_label(get_workspace(), job_id, body.label):
        raise HTTPException(404, "Job not in the current search")
    return {"label": body.label}


@app.get("/api/labels")
def label_review() -> labels.LabelReview:
    """Label counts, progress to a usable set, and each model setup against your labels."""
    return labels.review(get_workspace())


class PreferenceDecision(BaseModel):
    accept: bool
    text: str | None = None  # the user's wording, when they edit the proposal


@app.get("/api/learning")
def learning_state() -> learning.LearningState:
    """Preferences learned from your labels: proposals to review and those in force."""
    return learning.state(get_workspace())


@app.post("/api/learning/suggest")
async def learning_suggest() -> learning.LearningState:
    """Ask the quality model for general preferences from your labels and notes."""
    ws = get_workspace()
    if not ws.role_ready("quality"):
        raise HTTPException(400, "Connect the quality model in Settings")
    llm = ws.structured("quality", None, "Learn from your labels")
    try:
        return await asyncio.to_thread(learning.suggest, ws, llm)
    except (ValueError, LLMError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/learning/{pref_id}")
def learning_decide(pref_id: str, body: PreferenceDecision) -> learning.LearningState:
    try:
        return learning.decide(get_workspace(), pref_id, body.accept, body.text)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.delete("/api/learning/{pref_id}")
def learning_remove(pref_id: str) -> learning.LearningState:
    try:
        return learning.remove(get_workspace(), pref_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/outcomes/review")
def outcomes_review() -> calibration.OutcomeReview:
    """Funnel, quiet applications and patterns in ruled-out roles (read-only suggestions)."""
    return calibration.review_outcomes(get_workspace())


# ------------------------------------------------------------------ evidence review


class EvidenceText(BaseModel):
    source: str
    text: str


class EvidenceDecision(BaseModel):
    accept: bool
    text: str | None = None  # the user's wording, when they edit the proposal


@app.get("/api/evidence")
def evidence_queue() -> list[enrichment.QueuedEvidence]:
    """Pending proposals for the selected CV."""
    return enrichment.queue(get_workspace())


@app.post("/api/evidence/upload")
async def evidence_upload(
    file: Annotated[UploadFile, File()],
) -> list[enrichment.QueuedEvidence]:
    """Read a document (.pdf, .docx, .md, .txt) and queue what it adds to the CV."""
    ws = get_workspace()
    if not ws.role_ready("quality"):
        raise HTTPException(400, "Connect the quality model in Settings")
    data = await file.read()
    try:
        return await enrichment.propose_from_file(ws, file.filename or "document", data)
    except (ValueError, LLMError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/evidence/text")
async def evidence_text(body: EvidenceText) -> list[enrichment.QueuedEvidence]:
    """Queue what pasted text (e.g. a portfolio page) adds to the CV."""
    ws = get_workspace()
    if not ws.role_ready("quality"):
        raise HTTPException(400, "Connect the quality model in Settings")
    try:
        return await enrichment.propose(ws, body.source or "pasted text", body.text)
    except (ValueError, LLMError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/evidence/{item_id}")
def evidence_decide(item_id: str, body: EvidenceDecision) -> enrichment.QueuedEvidence:
    """Accept (writes the fact to the selected Master CV) or reject one proposal."""
    try:
        return enrichment.decide(get_workspace(), item_id, body.accept, body.text)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/sources/yield")
def source_yield() -> list[history.SourceYield]:
    """Postings and true matches per source over the recent searches."""
    return history.source_yield(get_workspace())


def _file_url(path: Path) -> str:
    """Public download URL for a document under the output directory."""
    relative = path.resolve().relative_to(get_workspace().output_dir.resolve())
    return "/api/files/" + relative.as_posix()


@app.get("/api/files/{folder}/{name}")
def download_grouped(folder: str, name: str) -> FileResponse:
    if folder not in ("cvs", "cover_letters"):
        raise HTTPException(404, "File not found")
    out = (get_workspace().output_dir / folder).resolve()
    path = (out / name).resolve()
    if path.parent != out or not path.is_file():
        raise HTTPException(404, "File not found")
    if folder == "cvs":
        tailored_documents.ensure_original_layout(get_workspace(), path)
    return FileResponse(path, filename=path.name)


@app.get("/api/files/{name}")
def download(name: str) -> FileResponse:
    out = get_workspace().output_dir.resolve()
    path = (out / name).resolve()
    if path.parent != out:
        raise HTTPException(404, "File not found")
    if not path.is_file():
        folder = "cover_letters" if "cover_letter" in path.stem.lower() else "cvs"
        path = (out / folder / name).resolve()
        if path.parent != out / folder or not path.is_file():
            raise HTTPException(404, "File not found")
    if path.parent == out / "cvs":
        tailored_documents.ensure_original_layout(get_workspace(), path)
    return FileResponse(path, filename=path.name)


# ------------------------------------------------------------------ agent chat


@app.websocket("/api/ws/chat")
async def chat_ws(websocket: WebSocket) -> None:
    if not _local_request(websocket.headers.get("host"), websocket.headers.get("origin")):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    ws = get_workspace()
    session = chat.get_session(websocket.query_params.get("session"), ws)
    await websocket.send_json(
        {"type": "session", "session_id": session.id, "history": chat.visible_history(session)}
    )
    run: asyncio.Task[None] | None = None

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        await websocket.send_json({"type": kind, **payload})

    try:
        while True:
            msg = await websocket.receive_json()
            kind = msg.get("type")
            if kind == "cancel":
                chat.cancel(session)
                if run is not None and not run.done():
                    run.cancel()  # ends a model call in flight now, not when it answers
            elif kind == "reset":
                chat.clear_session(ws, session)
            elif kind == "user_message":
                if run and not run.done():
                    await emit("error", {"message": "A run is already in progress"})
                    continue
                chat_role = msg.get("chat_role", "quality")
                if not isinstance(chat_role, str) or chat_role not in {"quality", "screening"}:
                    await emit("error", {"message": "Choose a configured chat model"})
                    continue
                selected_role: Literal["quality", "screening"] = (
                    "screening" if chat_role == "screening" else "quality"
                )
                requested_provider = msg.get("chat_provider")
                if requested_provider is not None and requested_provider != "claude_code":
                    await emit("error", {"message": "Choose an available chat provider"})
                    continue
                selected_provider: LLMProviderName = requested_provider or ws.llm.provider
                if not (
                    ws.provider_ready(selected_provider)
                    if requested_provider is not None
                    else ws.role_ready(selected_role)
                ):
                    await emit(
                        "error", {"message": "Connect the selected chat provider in Settings"}
                    )
                    continue
                chat_model = msg.get("chat_model")
                if requested_provider is not None and chat_model is None:
                    await emit("error", {"message": "Choose an available chat model"})
                    continue
                if chat_model is not None:
                    if not isinstance(chat_model, str) or not chat_model.strip():
                        await emit("error", {"message": "Choose an available chat model"})
                        continue
                    try:
                        catalogue = await asyncio.to_thread(
                            available_models, ws.provider_config(selected_provider)
                        )
                        model_info = next(
                            (item for item in catalogue if item.id == chat_model),
                            None,
                        )
                    except Exception as exc:  # noqa: BLE001 - catalogue errors go to the chat
                        await emit("error", {"message": f"Could not check chat models: {exc}"})
                        continue
                    if model_info is None or model_info.tools is not True:
                        await emit("error", {"message": "That model does not support app actions"})
                        continue
                query = SearchQuery.model_validate(msg.get("filters") or {})
                run = asyncio.create_task(
                    chat.handle_user_message(
                        ws,
                        session,
                        str(msg.get("text", "")),
                        query,
                        bool(msg.get("use_cv", True)),
                        emit,
                        selected_role,
                        chat_model,
                        requested_provider,
                        bool(msg.get("smart", True)),
                        float(msg.get("threshold", 60)),
                        bool(msg.get("widen", False)),
                        msg.get("profile_key"),
                        _mcp_base(websocket),
                        area_thresholds=parse_area_thresholds(msg.get("area_thresholds")),
                        switch=bool(msg.get("switch")),
                    )
                )
    except WebSocketDisconnect:
        chat.cancel(session)


def _mcp_base(websocket: WebSocket) -> str | None:
    """This backend's own address, where a native model reaches the app's tools."""
    server = websocket.scope.get("server")
    if not server:
        return None
    host, port = server
    host = "127.0.0.1" if host in ("0.0.0.0", "::", "localhost") else host
    return f"http://{host}:{port}/api/mcp"


@app.post("/api/mcp/{token}", response_model=None)
async def mcp_endpoint(token: str, request: Request) -> Response:
    """The assistant's tools for a native run in progress (MCP over streamable HTTP)."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse(mcp.parse_error(), status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(mcp.parse_error(), status_code=400)
    reply = await mcp.handle(token, body)
    return Response(status_code=202) if reply is None else JSONResponse(reply)


@app.api_route("/api/mcp/{token}", methods=["GET", "DELETE"], response_model=None)
async def mcp_stream(token: str) -> Response:
    """No server-initiated stream or session state: every reply is a plain JSON response."""
    return Response(status_code=405)


# ------------------------------------------------------------------ SPA

if DIST.exists():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str) -> FileResponse:
        if path.startswith("api/"):
            raise HTTPException(404, "Not found")
        target = (DIST / path).resolve()
        if path and target.is_file() and DIST.resolve() in target.parents:
            return FileResponse(target)
        # Revalidated every time, so the window loads a rebuilt UI rather than a cached one.
        return FileResponse(Path(DIST / "index.html"), headers={"Cache-Control": "no-cache"})
