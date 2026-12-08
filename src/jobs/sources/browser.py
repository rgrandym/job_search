"""Full postings through headless Chrome, signed out and out of sight.

The last way to read a shortlisted posting that is still too thin for the job_matcher to check
its requirements: after the posting's own source and its page's JSON-LD (`pages.py`). Chrome
renders what a visitor sees, so it reads pages that fill in with JavaScript or turn plain
scripts away, including LinkedIn's "About the job" and Indeed's description.

Rules (CLAUDE.md, "Job Sources"):
- **Signed out:** every page loads in a fresh, empty Chrome profile (a temporary directory),
  never the user's profile, cookies or accounts.
- **robots.txt** is kept for every host except LinkedIn and Indeed postings, which disallow all
  crawlers; those are opened slowly (`browser_delay_s` per host) and capped like LinkedIn search.
- **No circumvention:** a challenge ("verify you are human", CAPTCHA) or a sign-in wall is
  never solved; after `browser_host_strikes` of them (LinkedIn's come and go) that host is
  left for the rest of the search, and the user can paste the description instead. No
  disguised identity, no proxies, no solving.
- At most `browser_max_pages` pages per search; Stop kills a page that is loading.
- **Silent (user's decision, 2026-10-12):** on macOS only Google's `chrome-headless-shell` is
  used (from the Puppeteer or Playwright caches, or `chrome_path`). Starting the executable
  inside "Google Chrome.app", even headless, makes Chrome's Dock icon bounce; the shell has no
  app bundle and registers as a UI element, which macOS never shows in the Dock. Without a
  shell this reader is skipped (`npx @puppeteer/browsers install chrome-headless-shell@stable`).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from src.core.config import Settings, get_settings
from src.core.llm.calls import call_group, is_cancelled
from src.jobs.models import JobPosting
from src.jobs.sources.base import (
    HttpFetcher,
    SourceError,
    extract_jsonld_jobs,
    html_to_text,
    posting_from_jsonld,
)
from src.jobs.sources.public_boards import linkedin_details
from src.jobs.sources.rest import POSTINGS, rest, resting, site_of

# Elsewhere a headless Chrome has no Dock to show in; on macOS only a headless shell is used.
CHROME_PATHS = ("/usr/bin/google-chrome", "/usr/bin/chromium")
HEADLESS_SHELLS = (  # where Puppeteer and Playwright keep Google's chrome-headless-shell
    ".cache/puppeteer/chrome-headless-shell/*/chrome-headless-shell-*/chrome-headless-shell",
    "Library/Caches/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-*/"
    "chrome-headless-shell",
)
# Hosts whose robots.txt disallows every crawler; their postings are read slowly and capped.
NO_ROBOTS_HOSTS = ("linkedin.com", "indeed.")
_CHALLENGE = re.compile(
    r"captcha|verify (that )?you are (a )?human|are you a robot|challenge-platform|"
    r"cf-challenge|unusual traffic|authwall|sign in to view",
    re.IGNORECASE,
)
_INDEED = re.compile(r'id="jobDescriptionText"[^>]*>(.*?)</div>\s*</div>', re.S)
_MAIN = re.compile(r"<main[^>]*>(.*?)</main>", re.S | re.I)
_NOISE = re.compile(r"<(script|style|noscript|svg|nav|header|footer)[^>]*>.*?</\1>", re.S | re.I)

Runner = Callable[[list[str], float], str]


def find_chrome(settings: Settings) -> str | None:
    """The configured Chrome (`chrome_path`), else the newest chrome-headless-shell; outside
    macOS also an installed Chrome or Chromium."""
    return locate_chrome(settings.chrome_path, Path.home(), sys.platform)


def locate_chrome(chrome_path: str | None, home: Path, platform: str) -> str | None:
    """`find_chrome` for a given home folder and platform."""
    if chrome_path:
        return chrome_path if Path(chrome_path).exists() else None
    shells = [p for pattern in HEADLESS_SHELLS for p in home.glob(pattern) if p.is_file()]
    if shells:
        return str(max(shells, key=_version))
    if platform == "darwin":
        return None  # never "Google Chrome.app": its Dock icon would bounce for every page
    found = next((p for p in CHROME_PATHS if Path(p).exists()), None)
    return found or shutil.which("google-chrome") or shutil.which("chromium")


def _version(binary: Path) -> tuple[int, ...]:
    """The shell's version ("Google Chrome for Testing 151.0.7922.34"), (0,) if unreadable."""
    try:
        out = subprocess.run(
            [str(binary), "--version"], capture_output=True, text=True, timeout=10, check=False
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return (0,)
    found = re.search(r"(\d+(?:\.\d+)+)", out)
    return tuple(int(n) for n in found.group(1).split(".")) if found else (0,)


def _run_chrome(cmd: list[str], timeout: float) -> str:
    """Rendered DOM from Chrome. Chrome prints the page once rendered but may keep running
    while the page stays busy (LinkedIn does), so the output is read until the page is complete
    and Chrome is then closed. Stop (the search's call group) or the timeout close it sooner."""
    group = call_group.get()
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError as exc:
        raise SourceError(f"Chrome could not start: {exc}") from exc
    lines: list[str] = []
    complete = threading.Event()

    def read() -> None:
        for line in proc.stdout or []:
            lines.append(line)
            if "</html>" in line.lower():
                break
        complete.set()

    threading.Thread(target=read, daemon=True).start()
    deadline = time.monotonic() + timeout
    try:
        while not complete.wait(0.2):
            if is_cancelled(group):
                raise SourceError("stopped")
            if time.monotonic() > deadline:
                raise SourceError("the page did not finish loading in time")
    finally:
        proc.kill()
        proc.wait()
    return "".join(lines)


class BrowserFetcher:
    """Reads posting pages with headless Chrome in a fresh, signed-out profile."""

    name = "browser"

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        chrome: str | None = None,
        run: Runner | None = None,
        http: HttpFetcher | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.chrome = chrome or find_chrome(self.settings)
        self.run = run or _run_chrome
        self.http = http or HttpFetcher(self.settings, delay_s=self.settings.browser_delay_s)
        self._opened = 0
        self._strikes: dict[str, int] = {}
        self._count = threading.Lock()  # several sites' postings are opened at once

    @property
    def available(self) -> bool:
        return self.settings.browser_enabled and self.chrome is not None

    def page(self, url: str) -> str:
        """The rendered page at `url`; raises SourceError when it may not or cannot be read."""
        host = urlsplit(url).netloc.lower()
        if not self.available:
            raise SourceError("Chrome is not available")
        if self._strikes.get(host, 0) >= self.settings.browser_host_strikes:
            raise SourceError(f"{host} asked to verify a human earlier: paste the description")
        # The site itself resting (it refused this computer) rests Chrome there too: the same
        # address, so asking from Chrome only prolongs the refusal.
        site = site_of(host)
        keys = (_browser_key(host), site, f"{site}:{POSTINGS}")
        why = next((w for key in keys if (w := resting(self.settings, key))), None)
        if why:  # its challenge last time stands for a while (`sources.rest`)
            raise SourceError(f"Chrome on {host} is {why}: paste the description")
        if not any(h in host for h in NO_ROBOTS_HOSTS) and not self.http.allowed(url):
            raise SourceError(f"robots.txt disallows {url}")
        with self._count:
            if self._opened >= self.settings.browser_max_pages:
                raise SourceError("browser page limit for this search reached")
            self._opened += 1
        self.http.wait_turn(host)
        with tempfile.TemporaryDirectory(prefix="jobsearch-chrome-") as profile:
            cmd = [
                str(self.chrome), "--headless=new", "--disable-gpu", "--no-first-run",
                "--no-default-browser-check", "--disable-extensions",
                # No Cast/device discovery or unrelated background connections.
                "--disable-background-networking", "--disable-features=MediaRouter",
                f"--user-data-dir={profile}",
                # never the macOS Keychain ("Chrome Safe Storage" prompts) for a throwaway profile
                "--use-mock-keychain", "--password-store=basic", "--mute-audio",
                f"--virtual-time-budget={self.settings.browser_wait_ms}", "--dump-dom", url,
            ]  # fmt: skip
            dom = self.run(cmd, self.settings.browser_timeout_s)
        if _CHALLENGE.search(dom[:200_000]) and not _has_posting(dom):
            self._strikes[host] = self._strikes.get(host, 0) + 1
            if self._strikes[host] >= self.settings.browser_host_strikes:
                rest(self.settings, _browser_key(host), "asked to verify a human")
            raise SourceError(f"{host} asked to verify a human or sign in: paste the description")
        return dom

    def enrich(self, job: JobPosting) -> JobPosting:
        """`job` with the description its page shows (JSON-LD, the board's description block,
        else the page's main text); unchanged when the page shows no more."""
        if not job.url:
            return job
        dom = self.page(job.url)
        text = posting_text(dom, job)
        if len(text) <= len(job.description):
            return job
        return job.model_copy(update={"description": text})


def _has_posting(dom: str) -> bool:
    return bool(extract_jsonld_jobs(dom)) or "show-more-less-html__markup" in dom


def posting_text(dom: str, job: JobPosting) -> str:
    """The posting's text from a rendered page: JSON-LD, LinkedIn's "About the job", Indeed's
    description, else the visible text of the page's main area."""
    nodes = extract_jsonld_jobs(dom)
    if nodes:
        found = posting_from_jsonld(nodes[0], source=job.source, url=job.url)
        if found.description:
            return found.description
    if "show-more-less-html__markup" in dom:
        return str(linkedin_details(dom, job)["description"])
    if m := _INDEED.search(dom):
        return html_to_text(m.group(1))
    body = _MAIN.search(dom)
    return html_to_text(_NOISE.sub("", body.group(1) if body else dom))[:12_000]


def _browser_key(host: str) -> str:
    """Chrome's own rest per site (`sources.rest`): a sign-in wall in Chrome says nothing about
    the site's search, which keeps its own record."""
    return f"{site_of(host)}:chrome"
