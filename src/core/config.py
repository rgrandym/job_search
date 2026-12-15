"""Application settings, loaded from environment variables and `.env`.

Every tunable (model IDs, scoring weights, thresholds, paths) lives here so that
modules never read `os.environ` directly.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]

LLMProviderName = Literal["anthropic", "openai", "openrouter", "codex", "claude_code"]


class ScoringWeights(BaseModel):
    """Relative weight of each scoring metric. Must sum to 1.0."""

    title: float = Field(0.25, ge=0, le=1)
    skills: float = Field(0.35, ge=0, le=1)
    experience: float = Field(0.20, ge=0, le=1)
    location: float = Field(0.10, ge=0, le=1)
    semantic: float = Field(0.10, ge=0, le=1)

    @model_validator(mode="after")
    def _check_sum(self) -> ScoringWeights:
        total = self.title + self.skills + self.experience + self.location + self.semantic
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"Scoring weights must sum to 1.0, got {total:.4f}")
        return self


class Settings(BaseSettings):
    """Runtime configuration. Override any field with a `JOBSEARCH_`-prefixed env var."""

    model_config = SettingsConfigDict(
        env_prefix="JOBSEARCH_",
        populate_by_name=True,
        env_file=".env",
        env_nested_delimiter="__",
        # `KEY=` in .env means "not configured", not an empty credential sent to the API.
        env_ignore_empty=True,
        extra="ignore",
    )

    # LLM (defaults; the web UI can change provider/models at runtime, see core/llm)
    llm_provider: LLMProviderName = "anthropic"
    # quality: CV and letters, second opinions, assistant · screening: job matching ·
    # profile: the profile summary (empty profile_model: the quality model and its effort).
    # cv: tailored CVs (empty cv_model: the quality model) · letter: cover letters (empty
    # letter_model: the CV model, else the quality model). Each may use another provider.
    # The pre-rename variable names (ORCHESTRATOR_MODEL, WORKER_MODEL, LLM_EFFORT) still work.
    quality_model: str = Field(
        "claude-opus-5-5",
        validation_alias=AliasChoices("JOBSEARCH_QUALITY_MODEL", "JOBSEARCH_ORCHESTRATOR_MODEL"),
    )
    screening_model: str = Field(
        "claude-opus-5-5",
        validation_alias=AliasChoices("JOBSEARCH_SCREENING_MODEL", "JOBSEARCH_WORKER_MODEL"),
    )
    quality_effort: Literal["low", "medium", "high", "xhigh", "max"] = Field(
        "medium", validation_alias=AliasChoices("JOBSEARCH_QUALITY_EFFORT", "JOBSEARCH_LLM_EFFORT")
    )
    screening_effort: Literal["low", "medium", "high", "xhigh", "max"] = Field(
        "medium",
        validation_alias=AliasChoices("JOBSEARCH_SCREENING_EFFORT", "JOBSEARCH_LLM_EFFORT"),
    )
    profile_model: str = ""
    profile_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    profile_provider: LLMProviderName | None = None  # e.g. Claude Code profiles, Codex searches
    cv_model: str = ""
    cv_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    cv_provider: LLMProviderName | None = None  # e.g. Opus through Claude Code for CVs
    letter_model: str = ""
    letter_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    letter_provider: LLMProviderName | None = None
    llm_max_tokens: int = 16000
    llm_refusal_fallback: bool = True
    anthropic_api_key: SecretStr | None = Field(
        None, validation_alias=AliasChoices("JOBSEARCH_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY")
    )
    openai_api_key: SecretStr | None = Field(
        None, validation_alias=AliasChoices("JOBSEARCH_OPENAI_API_KEY", "OPENAI_API_KEY")
    )
    openrouter_api_key: SecretStr | None = Field(
        None, validation_alias=AliasChoices("JOBSEARCH_OPENROUTER_API_KEY", "OPENROUTER_API_KEY")
    )

    # Smart matching (LLM screening of the shortlist). No fixed shortlist size: every posting
    # whose title shares a role word with the target roles is screened, plus `screen_extra`
    # others; `screen_max_jobs` only guards against a runaway search.
    screen_extra: int = Field(10, ge=0, le=100, description="Best other postings also screened")
    # Every role family the profile plans is searched (user's decision 2026-12-03: keep finding
    # every potential role); LinkedIn's page cap and Workday's one listing keep the requests
    # down, and the families with the most past matches come first, so LinkedIn's few pages
    # go to them.
    search_max_terms: int = Field(
        24, ge=1, le=24, description="Search terms per search (role families' best titles first)"
    )
    screen_max_jobs: int = Field(250, ge=1, le=1000, description="Safety ceiling per search")
    screen_untargeted: int = Field(40, ge=1, le=1000, description="Screened with no target roles")
    screen_batch_size: int = Field(3, ge=1, le=20)
    screen_concurrency: int = Field(6, ge=1, le=16)
    screen_batch_timeout_s: float = Field(240, ge=30, description="Kill and retry a batch after")

    # Matching
    score_threshold: float = Field(60.0, ge=0, le=100)  # v2 listing floor: 60 = stretch
    retrieval_top_k: int | None = Field(None, ge=1, description="None: every eligible posting")
    embedding_dim: int = Field(512, ge=32)
    weights: ScoringWeights = ScoringWeights()

    # Job sources (see src/jobs/sources/)
    reed_api_key: SecretStr | None = None
    cv_library_api_key: SecretStr | None = None
    adzuna_app_id: SecretStr | None = None
    adzuna_app_key: SecretStr | None = None
    gmail_client_id: str | None = None
    gmail_client_secret: SecretStr | None = None
    gmail_account: str | None = None
    # The launchers set both for their own port (scripts/start.sh, desktop.sh, dev.sh).
    gmail_redirect_uri: str = "http://localhost:18410/api/gmail/callback"
    gmail_frontend_url: str = "http://localhost:18411/"
    companies_path: Path = PROJECT_ROOT / "data" / "companies.json"
    company_workers: int = Field(8, ge=1, le=32, description="Company boards fetched in parallel")
    # No model calls: more at once only shortens the wait (each site keeps its own delay).
    source_workers: int = Field(3, ge=1, le=8, description="Sources searched at once")
    enrich_workers: int = Field(
        4, ge=1, le=8, description="Sites whose postings are opened at once (LinkedIn is one)"
    )
    company_max_details: int = Field(
        12, ge=1, description="Per company, postings opened one by one (Workday, iCIMS, ...)"
    )
    # A search or recheck the user starts always asks every site (user's report 2026-12-08: being
    # told to wait hours makes the app useless). What the app starts by itself leaves a site that
    # recently refused alone (`sources/rest.py`).
    keep_rests: bool = Field(False, description="Skip sites that recently refused us")
    # One pace for all of Workday (its limit is shared by every employer's site): at one
    # request a second its Cloudflare check stopped the search on 2026-12-09 and 2026-12-15.
    workday_delay_s: float = Field(
        3.0, ge=0, description="Seconds between requests to any Workday careers site"
    )
    workday_retry_s: float = Field(
        60.0, ge=0, description="After Workday's last refusal, wait before its one second try"
    )
    learn_employers: int = Field(
        8,
        ge=0,
        description="After a search, employers of matched board jobs whose public job feed is "
        "looked for (in the background); 0 turns it off",
    )
    inbox_dir: Path = PROJECT_ROOT / "data" / "inbox"
    http_user_agent: str = (
        "ai-job-search/0.1 (personal job search; contact: set JOBSEARCH_HTTP_USER_AGENT)"
    )
    http_timeout_s: float = 20.0
    request_delay_s: float = Field(1.0, ge=0, description="Politeness delay between requests")
    # LinkedIn's public (logged-out) job search: slow and capped, so a search stays a handful
    # of requests a minute. Full postings are opened only for the shortlist.
    linkedin_delay_s: float = Field(6.0, ge=0, description="Seconds between LinkedIn requests")
    linkedin_max_pages: int = Field(3, ge=1, le=10, description="Result pages per search term")
    # LinkedIn refuses (429) after a burst of requests; capping the search pages leaves room to
    # open the shortlisted postings, whose text the job_matcher needs to check requirements.
    # Titles come first (user's report 2026-12-08: 8 pages listed about a quarter fewer jobs).
    linkedin_max_search_requests: int = Field(
        12, ge=1, description="Search result pages per search, over all terms and places"
    )
    # The remote search (search country only) gets a small allowance on top of it: one page
    # per term, the most important terms first.
    linkedin_remote_search_requests: int = Field(
        2, ge=0, description="Search result pages for remote jobs per search"
    )
    # Never being blocked comes before breadth (user's decision 2026-12-03): search pages and
    # postings opened (by HTTP or Chrome) share one allowance, the best-ranked postings first.
    linkedin_max_requests: int = Field(
        30, ge=1, description="Requests to LinkedIn per search: search pages and postings opened"
    )
    # The follow-up that reads "To check" jobs starts as the search ends. With an allowance of its
    # own it made the 31st request and LinkedIn refused (2026-12-07), so it uses part of this one.
    linkedin_followup_requests: int = Field(
        5, ge=0, description="Of linkedin_max_requests, kept for the search's automatic follow-up"
    )
    # When LinkedIn asks to slow down (429/999), wait once and resume; a second refusal ends it.
    # Stopping at the first one lost every posting of a search to a single 429 (2026-12-08),
    # four waits (until 2026-12-03) kept asking a site that had made up its mind.
    linkedin_cooldown_s: float = Field(60.0, ge=0, description="Wait after a 429 (or Retry-After)")
    linkedin_max_cooldowns: int = Field(1, ge=0, description="Waits per search before giving up")
    linkedin_max_details: int = Field(
        60, ge=0, description="Shortlisted LinkedIn postings opened for the full text per search"
    )
    enrich_budget_s: float = Field(
        180.0,
        gt=0,
        description="Time a search spends opening full postings; the rest can be "
        "fetched later from the results",
    )
    recheck_budget_s: float = Field(
        600.0,
        gt=0,
        description="Time a later read of unread postings may take (results stay on "
        "screen meanwhile, so it can wait out LinkedIn's slow-downs)",
    )
    # Headless Chrome, signed out, for postings still too thin to check (sources/browser.py).
    # It runs out of sight: a background-only process, no window, Dock icon or Keychain prompt.
    browser_enabled: bool = True
    chrome_path: str | None = Field(None, description="None: an installed Chrome or Chromium")
    browser_max_pages: int = Field(30, ge=0, description="Posting pages Chrome opens per search")
    browser_host_strikes: int = Field(
        3, ge=1, description="Challenge or sign-in pages from one site before it is left"
    )
    browser_delay_s: float = Field(4.0, ge=0, description="Seconds between pages on one host")
    browser_wait_ms: int = Field(8000, ge=0, description="Time a page gets to render")
    browser_timeout_s: float = Field(45.0, gt=0, description="Give up on a page after")
    page_max_details: int = Field(
        40, ge=0, description="Posting pages opened per search for their JSON-LD (robots.txt kept)"
    )
    # LinkedIn's public pages answer browsers; a script identity gets an empty "auth wall".
    browser_user_agent: str = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/129.0 Safari/537.36"
    )

    # Which launcher started this server: the Dock app (scripts/desktop.sh) or the browser
    # web app (scripts/start.sh, dev.sh). Each keeps its own copy of the UI's settings.
    launcher: Literal["desktop", "web"] = "web"

    # Paths
    data_dir: Path = PROJECT_ROOT / "data"
    output_dir: Path = PROJECT_ROOT / "output"
    master_cv_path: Path = PROJECT_ROOT / "data" / "master_cv.json"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings singleton."""
    return Settings()
