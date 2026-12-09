---
name: job_search
description: Capture job postings (LinkedIn public search, Reed, CV-Library, Adzuna, Totaljobs, jobs.ac.uk, NHS Jobs, Biotechnology Jobs, LinkedIn/Indeed alerts and saved postings, company career sites) using title/location/radius/salary filters, pre-filter them on hard constraints, and select the ones that truly match the candidate using a remembered profile summary (with evidence-checked role families and the user's career intent) and the job_matcher's semantic judgement. Use when the user wants to find, import, score or rank jobs.
---

# job_search

Pipeline (`src/services/search_service.py::run_search`, shared by the UI, the API and the agents):

```
filters ─▶ 1 capture ─▶ 1b set aside ─▶ 2 pre-filter ─▶ 3 enrich ─▶ 4 profile summary ─▶ 5 job_matcher ─▶ ranked true matches
           sources      applied / N/A /  deterministic    full text    saved or built      semantic verdict
                        deleted/labelled (hard rules)     for short-   with quality;        per posting
                                                          list         remembered by CV
```

**Matching philosophy.** Keyword overlap is not a match. The deterministic scorer only removes
what is certainly wrong (hard constraints) and orders a shortlist cheaply. The decision about
what *truly* matches is made by the **job_matcher** (the screening model, with second opinions
near the threshold from the quality model), which reads each posting like a
senior recruiter against an evidence-based **profile summary** of the candidate.

| File | Role |
| --- | --- |
| `src/jobs/sources/` | One adapter per source (§1) |
| `src/jobs/scorer.py`, `matcher.py` | Hard exclusions + pre-filter score (§2) |
| `src/jobs/profile_memory.py` | Profile summary (saved or search quality model), role families, memory (§4) |
| `src/services/intent.py` | The user's career intent, per CV (§4) |
| `src/services/calibration.py` | Read-only outcome review (§1b) |
| `src/jobs/screener.py` | job_matcher: batch semantic screening (§5) |
| `src/services/model_compare.py` | CLI (`/compare_models`, `model_compare.toml`): re-screen your labelled jobs (or past verdicts, `reference = "history"`) with candidate setups and score them against your labels |
| `job_schema.json` | Generated JSON Schema for `JobPosting` lists |
| `scoring_engine.py` | CLI: deterministic pre-filter report for a CV + jobs file |

---

## 1. Capture (search filters)

`SearchQuery` = the UI form: `titles`, `keywords`, `locations`, `distance_miles`, `salary_min`,
`salary_max`, optional `seniority_min` / `seniority_max`, `work_arrangements`, `include_remote`, `remote_countries`,
`posted_within_days`, `sources`, `exclude_boards`.

**Source picker.** `fetcher.SOURCE_CATALOG` gives every selectable source a label and a
category (`job_boards`, `company`, `alerts`); `GET /api/state` returns it. The sidebar shows the
three categories as switches; clicking one opens its sources, each switchable (a new catalog
entry appears there by itself). The company panel lists every board (`GET /api/companies/boards`,
one row per `CompanyBoard.key`); boards switched off go in `SearchQuery.exclude_boards` and
`CompanyCareersSource` does not read them.

- Sources with server-side search (Reed, CV-Library, Adzuna, LinkedIn, Totaljobs, jobs.ac.uk,
  NHS Jobs) run **one query per title**
  (`SearchQuery.search_terms()`), with location, radius and salary passed to the API. Their
  results are marked `within_search_area` so radius-matched towns aren't mistaken for mismatches.
- Local sources (inbox, demo, Biotechnology Jobs) apply a loose recall filter (`is_relevant`):
  title-family overlap (abbreviations expanded: "Sr. ML Eng" = "senior machine learning
  engineer") or any keyword.

**Include remote jobs** (`include_remote`, the sidebar toggle under Radius; user's decisions
2026-11-26, 2026-12-02, 2026-12-03). A radius search never returns a remote posting based
elsewhere, so a source that can ask the site itself for remote postings
(`fetcher.REMOTE_SEARCH_SOURCES`: LinkedIn, through its workplace filter) runs **one** more
search for remote postings, with no city and no radius, in the **search country only**
(`SearchQuery.remote_pass()`, run by `fetcher._remote_pass`): one page per term, the first
terms first, within `linkedin_remote_search_requests` (2 pages) and the search's
`linkedin_max_requests`, keeping the main search's waits and refusals. Never a region or
"Worldwide" (user's report 2026-12-03: a worldwide remote search returned onsite jobs in
Singapore and Boston, filled the shortlist with them and got LinkedIn to block the search).
**LinkedIn's remote filter (`f_WT=2`) is taken as the arrangement for cards in the search
country** (2026-12-08): it is LinkedIn's own workplace label, which logged-out cards do not print,
so keeping only cards with the word "remote" kept none. A card located in another country is not
tagged, and an advert whose text says hybrid or on-site corrects it when opened
(`linkedin_details`). Remote postings from the other **Remote jobs from** countries are not searched
for: they come from sources that list them anyway (company feeds state each posting's own
arrangement, alert emails), and the pre-filter accepts them. Sources without a remote filter (Reed and Adzuna's APIs have none;
CV-Library, Totaljobs and NHS Jobs as read here) get no second search: it would read every
posting in the country for each term to keep the few its cards call remote (user's report
2026-12-02: searches ran far longer). Their remote postings still come through the radius
search, and company feeds state each posting's own arrangement. With no city set, the first
search already covered the country and none runs.
A remote posting is then never excluded for its arrangement or its distance
(`scorer._wrong_arrangement`, and `places.check_area` already skips remote), while an onsite
job outside the radius is still excluded. The option is off by default; its extra search needs
at least one city.

**Remote jobs from** (`remote_countries`, user's decision 2026-12-02): the countries a remote
posting may be done from, several at once; empty = any country (the behaviour before). It
applies to every remote posting from every source, company feeds included. A remote posting
whose stated location names only countries or regions none of them is in is excluded
(`countries.remote_country_ok`; regions expand: "EMEA" and "Europe" include the UK, "LATAM"
does not; "Worldwide"/"Anywhere" always pass; a US state or Canadian province counts as its
country). A location naming no country is kept, and the job_matcher's constraint line names the
countries so the advert's own wording ("must be based in the US") is judged there.

**Date posted** (`posted_within_days`: 1 = last 24 h, 3, 7, 14, 30; null = any time) is
applied in `fetch_all` to every source, and before limits in the local feeds (Gmail alerts have
no limit inside a date window: cutting at 200 dropped alert jobs unseen, 2026-12-07). Adzuna receives
it as `max_days_old`; Workday and SmartRecruiters skip older postings before opening them
(Workday's "Posted 3 Days Ago" label, SmartRecruiters' `releasedDate`). Postings without a date
are kept and counted in the capture message. Alert emails take the email's date (a job is
posted no later than the alert that lists it).

| Source | How | Setup |
| --- | --- | --- |
| **Reed** | Official API. Search returns snippets; full text is fetched lazily for the shortlist (`ReedSource.enrich`). | `JOBSEARCH_REED_API_KEY` |
| **CV-Library** | Official API (partner key). Verify the field mapping in `CVLibrarySource._to_posting`. | `JOBSEARCH_CV_LIBRARY_API_KEY` |
| **Adzuna** | Official UK API; descriptions are snippets. Its distance parameter uses kilometres, converted from the UI's miles. | `JOBSEARCH_ADZUNA_APP_ID`, `JOBSEARCH_ADZUNA_APP_KEY` |
| **Biotechnology Jobs** | Official public JSON Feed (`/jobs.json`): the latest 50 active UK biotech jobs, each with schema.org JobPosting data. CC BY 4.0: every job shows a link back to biotechnologyjobs.co.uk. Polled at most hourly (cached in `data/feed_cache/`). Filtered locally by the user's titles/keywords; UK only | none |
| **Company sites** | Public ATS feeds (Greenhouse, Lever incl. EU, Ashby, Workable, SmartRecruiters, Recruitee, Personio, Teamtailor RSS on its own or the company's domain, Pinpoint); careers-site JSON endpoints within robots.txt (Workday, used by most big pharma; iCIMS; BambooHR); careers sites read through their own search (`career_sites.py`: SuccessFactors `/search/` pages, Phenom's embedded results, Oracle Recruiting's API, Jobvite lists, Radancy CWS's jobs API), filtered by country where the site allows and otherwise by each row's location (a row with no location is kept only when the site filtered); schema.org JSON-LD for other careers pages. Boards are read in parallel (`company_workers`). Workday/iCIMS/SmartRecruiters/BambooHR and the careers sites list first, filter by country server-side where the board allows, and open at most `company_max_details` (12) postings per company whose title fits the search. Workday (user's report 2026-12-03: GSK, Pfizer, Thermo Fisher, IQVIA and BMS refused together) is read one board at a time, at one pace for all its data centres, robots.txt included (`base.pace_key`; 2026-12-07: paced per data centre, three refused within half a second); with a date window each board lists its newest postings once (empty search, at most `WORKDAY_RECENT_MAX` (100), a page with nothing recent ends it) instead of one search per term, else its first `WORKDAY_TERMS` (4) terms; in a search a board is only listed (`list_only`: title, place and age from the listing, the id its advert gives as `jobReqId`, `workday_req_id`), and only postings that reach the shortlist are opened, in one Workday lane, by the same reader (`CompanyCareersSource.enrich`; the employer-feed reader shares it and opens just the job it found); robots.txt (`base.ROBOTS_KEEP_S`, 6 h) and each board's country filter (`WORKDAY_FACETS_KEEP_S`, 12 h) are kept across searches (2026-12-09: opening up to 12 postings on each of 62 boards drew Cloudflare's browser check on all of Workday); a "too many requests" keeps what was read, asks that board nothing more and sets all of Workday aside (its limit is shared); its boards are tried once more at the end, at least `workday_retry_s` (60 s) or its Retry-After after the last refusal (none when that is over `WORKDAY_RETRY_MAX_S`, 5 min; 2026-12-08: 5 brief refusals had kept 30 more employers out, unasked, for a day); a Cloudflare browser check (`base.bot_check`, `cf-mitigated: challenge`) is never answered and gets no second try in that search; a refusal that stands rests Workday between searches (`sources/rest.py`, key `workday`: 30 min, 1 h, 3 h), which only work the app starts by itself keeps (`keep_rests`); boards not asked because of it are reported as not asked this time (never as refusing); a Workday board without a country filter never opens a posting its listing (`locationsText`) places only in other countries, or remote from none of the remote countries (`companies.elsewhere`; all are opened when the CV accepts relocation; user's report 2026-12-02). One entry per board (GSK and ViiV share one) | none: the app finds the boards (see below); add your own companies in the sidebar ("Your companies": name + website, careers page or ATS link; kept across updates) |
| **LinkedIn** (`linkedin_search`) | Public logged-out job search (`jobs-guest` fragments): per term and place up to `linkedin_max_pages` (3) pages of 10 cards, every term's first page before any second one, one request per `linkedin_delay_s` (6 s), date window as `f_TPR`, radius as `distance`; with 1-2 accepted arrangements, one pass each (`f_WT`) so cards carry LinkedIn's own workplace type. Cards only; `enrich` opens at most `linkedin_max_details` (60) shortlisted postings. At most `linkedin_max_search_requests` (12) search pages per search, plus the remote search's `linkedin_remote_search_requests` (2), all within `linkedin_max_requests` (30) requests per search, postings opened included. When refused (429/999) it waits once (Retry-After, else `linkedin_cooldown_s`, 60 s; `linkedin_max_cooldowns` 1) and tries again; a second refusal ends it, keeping what was found (2026-12-08: stopping at the first one lost a search's postings to a single 429). That rests LinkedIn between searches (`sources/rest.py`: 2 h, then 6 h for refusals in a row; other sites 2 h, 6 h, 24 h; a search it answers resets it). A refused posting rests only its postings (`linkedin:postings`): the next search still lists its jobs. Rests bind only what the app starts by itself (`Settings.keep_rests`: the automatic follow-up, background checks, employer feeds used as a shortcut); a search or recheck the user starts always asks, stopping at the first refusal without a wait when LinkedIn refused lately (user's report 2026-12-08: being told to wait hours makes the app useless). Same ids as LinkedIn alerts (`linkedin:<id>`), so they merge. | none |
| **Totaljobs** | Public search page's embedded result list, page 1 per term and place (robots.txt disallows paging a radius search). Snippets (~300 chars); `enrich` reads the posting page's JSON-LD (checked 2026-12-07) and gives up after one failure. Result links are full or relative (`_totaljobs_url`). Radius is sent as one its form offers (0, 5, 10, 20, 30 miles; wider asks for 30): any other value hangs until the timeout. Should a radius search still time out or drop, it is sent again without one (the site's default, 10 miles), the rest of that search follows and the narrower area is reported. Any other page that times out, drops the connection or answers 5xx is tried once more; a search that still fails is skipped (reported, the others kept), and two failing in a row end Totaljobs for that search. | none |
| **jobs.ac.uk** | Public search (UK-wide: its location filter needs a Google place id), 2 pages of 25 per term; cards carry "Date Placed" and "Closes" (day + month; the year is inferred). `enrich` reads the posting's JSON-LD. The parser is pinned to the page's `j-search-result__*` classes, so a first search page that answers 200 with no cards and no "no jobs found" notice fails loudly (`_jobs_ac_uk_empty`) instead of returning nothing: a layout change is reported, never silent. The site was rebuilt from 2026-11 (every URL, `robots.txt` included, served a maintenance 500) — recheck the classes and its robots.txt when it returns. | none |
| **NHS Jobs** | Public XML search API (`/api/v1/search_xml`): keyword, location, distance, up to 3 pages; carries `closeDate`. `enrich` reads the advert's overview and description sections. Hourly bank rates are not treated as salaries. | none |
| **LinkedIn, Indeed alerts** | Individually selectable alert emails (`data/inbox/*.eml`) and user-saved postings (`data/inbox/postings/`). Indeed blocks plain HTTP clients, so this (and Gmail alerts) is its only path. | none |
| **Gmail alerts** | Manual read-only fetch from a dedicated inbox. A normal search returns every alert job within the filters and date window, judged before or not (remembered verdicts make repeats free, so the same search gives the same results). **Search new alerts** (`sources == ["gmail_alerts"]`) returns only jobs this CV has not had judged (`only_new`). | `JOBSEARCH_GMAIL_ACCOUNT`, `JOBSEARCH_GMAIL_CLIENT_ID`, `JOBSEARCH_GMAIL_CLIENT_SECRET`; browser OAuth connection |
| **demo** | `data/examples/jobs.example.json` | none |

**Empty titles + selected CV + smart matching** (not alert-only): the profile
summary is built (or reused from memory, keyed by CV id and role family "any") *before*
capture, and `search_tools.board_terms` turns its `target_roles` and `search_keywords` into up
to `BOARD_TERMS` (16) short job-board searches (Reed, CV-Library, Adzuna); widening adds up
to 8 adjacent-family searches after those terms. Every planned term is searched (user's
decision 2026-12-03: keep finding every potential role; `search_max_terms`, 24, only bounds
it): the sources that refused (LinkedIn, Workday) limit themselves instead, by page count and
by one listing per board. `search_service.ranked_terms` puts the role families that found the
most true matches before first (`history.family_yield`, ties in the planned order) and lets
them take turns, so each keeps its first title before any gets a second, and LinkedIn's few
pages go to the families that pay off. Composite roles are
split ("Principal Scientist, Cell Therapy / iPSC" -> "Principal Scientist Cell Therapy",
"Principal Scientist iPSC"); the first variant of every role comes first, then the keywords,
then further variants, so a limit never drops a role family. User-typed titles go through the
same splitting (plain titles are unchanged). `SearchQuery.search_budget()` gives every
(term, location) search its own share of `limit` (at least 20), so the first term cannot use
up a board's quota. With a date window a board returns every recent posting it read, never cut
at `limit` before old ones are removed (`within_limit`), and Reed, whose API has no date filter,
reads a full page of 100 per term. Adzuna and jobs.ac.uk need every word to match, so they are
searched by each title's field ("Principal Scientist Cell Therapy" -> "Cell Therapy"); a field
with more results than are read keeps only titles naming it and adds the title without its level
(`base.search_every_word`; all 2026-12-08, measured live). Company feeds search the same terms. Local feeds (inbox, Gmail alerts, demo) keep the
user's own filters, because the job_matcher judges every posting they return. The same summary
is reused for screening, and the titles are reported as `SearchOutcome.cv_titles`. Because the
summary is remembered per CV, the same CV always searches the same roles.

An empty `sources` list means **all configured sources**: Reed, CV-Library, Adzuna, company
sites and the local inbox, plus **Gmail alerts once Gmail is connected**. When Gmail alerts run,
the local inbox is dropped unless `data/inbox/` holds files (Gmail already carries the
LinkedIn/Indeed alerts). Blank keys in `.env` count as unconfigured. Gmail alerts need a
selected CV and smart matching (alerts are only marked analysed for that CV after screening);
otherwise they are skipped with a reason, or rejected when they are the only source.
Every `SearchOutcome.sources` entry reports each source as `used` (with its posting count before
de-duplication), `failed` (with the error) or `skipped` (with the reason), and the UI shows it.

### Company discovery (BioPharmGuy), run by the app

`services/company_discovery` reads the BioPharmGuy UK list (~1,000 life-science companies) and
finds each company's job feed: a hand-verified employer (`_KNOWN`, matched by name or another
name, e.g. Abcam -> Danaher's board), else the
homepage and up to two hops of careers links (robots.txt checked; single-, double- or unquoted
links) scanned for an ATS link or embed (`detect_boards`); a homepage without a careers link gets
/careers, /jobs, /join-us and /vacancies tried. A board is kept only if it answers; a page with
schema.org JobPosting JSON-LD for at least two jobs is the fallback. Companies without a careers
page are left alone. SuccessFactors, Phenom and Radancy CWS careers sites are recognised by the
assets they load, Oracle and Jobvite by their links; a page on a platform the app cannot read
(an older SuccessFactors site, Avature, Taleo, Eightfold, Salesforce, a recruiter's talent
community) is named in the note.
**Employers learned from job boards** (user's decision 2026-10-15): in 23 searches about
55% of matches came from LinkedIn and four in five of its employers had no feed on the
watch-list. After each search the employers of matched board jobs are queued
(`queue_employers`; agencies, unknown names and watched employers skipped) and up to
`learn_employers` (8) are checked in the background (`learn_employers`; the Update button
checks up to 100): the ATS named by the posting's apply link (LinkedIn's guest page names it:
`public_boards.linkedin_apply_url`, kept as `JobPosting.apply_url`), else the employer's name
as a board slug on the APIs that state the board's company name (Greenhouse, Workable,
SmartRecruiters), kept only when that name matches (`same_company`). Lever and Ashby boards
are never guessed (their APIs name no company). Found feeds join the watch-list with origin
"boards"; one not found is tried again after 30 days. Nature Careers (robots.txt disallows its
search and RSS) and New Scientist Jobs (closed) were checked and are not sources.

**Your companies** (`add_company`, sidebar) go through the same search at
once, are kept with no `origin` (never overwritten by discovery) and can be removed. When nothing
readable is found, the error says why (platform, talent community, site refusing automated
reading) and asks for the link of the job list behind one of the company's postings.

**Hand-verified UK employers** (`_KNOWN`, ~55: big pharma, CROs, tools and diagnostics makers,
including Bayer, Boehringer, Astellas, UCB, Merck KGaA, Siemens Healthineers, Oxford Nanopore,
BioMarin and Charles River on their own careers sites;
checked 2026-10-08 to answer, allow robots.txt and list UK jobs) join the watch-list on their
own (origin `"known"`, `add_known_boards`: before each company search, after discovery, and when
the sidebar lists boards), whether or not the directory lists them. A company already on the
list with the same board or name keeps its entry. On a group's shared Workday board each posting
is labelled with its own brand from the logo's alt text (`workday_brand`: Abcam, Cytiva, Sciex
on Danaher's), so a cover letter names the right employer.

- **Search:** when "Company career sites" is on and some directory companies were never checked
  (first use, or a pass that was stopped), the search runs discovery first (`mode="new"`,
  about 10 minutes the first time) and streams its progress; Stop keeps what was found and the
  next search resumes. The source is never skipped in the UI for lack of boards.
- **Sidebar:** under the toggle, the board count and last update, and **Update job boards**
  (`POST /api/companies/discover`, `mode="stale"`: unchecked companies plus results older than
  30 days). `GET /api/companies/status` reports progress. One pass runs at a time.
- **Storage:** `data/company_discovery.json` keeps the directory listing and one result per
  company; `data/companies.json` gets the boards merged in: hand-added entries (no `origin`)
  are never replaced, each board and company appears once, and an ATS feed supersedes a
  careers-page entry for the same company.
- Most small biotechs have no readable feed (they post on LinkedIn): expect about one in
  fifteen to be found.

**A site that refuses automated visits** (429/999 "too many requests", a "verify you are human"
page) is reported in plain words, not as an HTTP error (user's request 2026-12-02,
`base.plain_reason`): `blocked: ...` with what happened (the next search asks the site
again), shown as skipped and retryable like a site that is down. A
source that returned postings but was blocked part-way says so (`_partial_detail`: "blocked
part-way", "blocked by GSK, Pfizer: their careers sites limit automated visits", "N posting(s)
not opened"); timeouts, 403s and 404s are worded too. Find one job uses the same wording.

**A host that is down for maintenance** is reported `skipped: site unavailable: <host> served
a maintenance page (HTTP n); try again later`, not `failed` (`base.maintenance_page`,
`base.maintenance_notice`, `SiteUnavailable`, `base.site_unavailable`,
`search_service._source_report`; user's decision 2026-11-23). Three shapes count: **503**
(the status means exactly that, whatever the body says — jobs.ac.uk serves one behind a
CloudFront "503 ERROR" page), another **5xx** whose own short page says "currently
unavailable", "back soon", ... , and a **200** whose HTML title or heading says the service is
down (NHS Jobs, 2026-11-26: a "planned downtime" page answered 200 for every URL, `robots.txt`
included, so its XML parser reported a syntax error instead). Only a page's own title and
headings are read for the 200 case, so a posting that merely mentions downtime stays content. Nothing is broken in the adapter, so the detail says so instead of quoting a
stack of HTTP text; `transient` does not retry it within the search, and the retry button
still offers it, since the site comes back.

**Source rules (personal tool, within reason):** public job pages only. Never log in, use
session cookies, solve CAPTCHAs, rotate proxies or disguise the client. Headless Chrome runs
only signed out, for thin shortlisted postings (§3). Rate-limit every host,
open full postings only for the shortlist, and wait (or stop) when a site asks to slow down. Careers sites,
directories, Totaljobs and jobs.ac.uk stay within robots.txt; LinkedIn's public search does not
check it (it disallows every crawler) but is slow and capped. A posting link the user gives
(Find one job, or Fetch on a saved job) is read once even where robots.txt disallows it: one page
they asked for (user's decision 2026-10-15).

## 1b. Set aside: already applied, N/A, deleted, labelled (`services/tracker.py`)

`data/job_tracker.json` keeps one entry per role. Before the pre-filter, `tracker.set_aside`
removes roles the user **applied** for (within `APPLIED_LOOKBACK_DAYS` = 365), roles marked
**N/A** and postings the user **deleted** from a search (`removed_at`): they cost no model calls
and never take a ranked place. They are returned once in `MatchReport.applied` / `.dismissed`
(UI tabs "Already applied" / "Set aside") with the reason. The employer may appear under another
name (`search_tools.same_employer`: "IQVIA" = "Iqvia IES UK Limited").

- Same role = same posting id or URL, or same employer (`company_key`) with the same title, or
  the same role words (`title_core`) at the same seniority. **Never skip on the employer
  alone:** another role there is ranked, with a one-line `related` note.
- An application older than the look-back is history: the re-advertised role is ranked again.
- Applied comes from the job card (Applied / N/A / Open), the Applications dialog (including
  applications made outside the app), the agents' `track_job`, and **tailoring a CV** for the
  job (the user's rule: a tailored CV means applied; set it back to Open if not).
- `tracker.annotate` gives every match and "not selected" job a status: **New** (first search it
  appears in) or **Open** (seen before), plus the user's **note**, which the app never rewrites.
  Jobs only seen or deleted are forgotten 180 days after they were last seen or deleted, and
  at most `MAX_SEEN` (5,000) are kept; applied / N/A entries are kept until the user clears
  them (`tracker.clear_applied`: applications before a date; the register reminds them when
  any is over six months old). The Gmail alert cache keeps at most 2,000 parsed emails.
- A job you **labelled** yes, maybe or no (`labels.labelled`: same id, link or role) has been
  reviewed already, so it is set aside with N/A, its label and note as the reason. *Delete* on
  a result card (`DELETE /api/results/{job_id}`) drops the posting from the current report and
  its history entry, keeps its status, note and label, and records `removed_at` in the tracker
  so later searches set it aside.
- `GET /api/tracker` (register), `POST /api/tracker` (manual application),
  `PUT|DELETE /api/tracker/{id}`, `PUT /api/jobs/{job_id}/tracking`.
- **Outcomes:** an application records dated `stages` (screening, interview, final_round,
  offer, accepted, rejected, no_response, withdrawn); any decision may carry the user's
  `reason` (why it was or was not suitable). The verdict's `fit_score` and the result's role
  `family` are kept at decision time.
- **Outcome review** (`calibration.review_outcomes`, `GET /api/outcomes/review`, agent tool
  `review_outcomes`): funnel by stage, applications quiet for 14+ days, and patterns with at
  least 3 cases: words recurring in the reasons for ruling out matches of fit ≥ 75, families
  ruled out repeatedly, families with 3+ answered applications and no interview. Read-only:
  it suggests intent or family edits; the user (directly, or through the assistant)
  makes them. A few rejections are noise, and the suggestions say so.

## 2. Pre-filter (deterministic)

**Hard exclusions** (never shown as matches, always reported with the reason):

| Rule | Excluded when |
| --- | --- |
| Closed | `closes_at` (JSON-LD `validThrough`, Reed `expirationDate`, jobs.ac.uk "Closes", NHS `closeDate`) is before today |
| Certification | A `required_certifications` entry the candidate doesn't hold (CV searches only) |
| Work arrangement | Not in the filter's / CV's accepted arrangements. With **Include remote jobs** on, a `remote` posting is always accepted (`scorer._wrong_arrangement`) |
| Remote country | A `remote` posting whose location names only countries or regions outside **Remote jobs from** (`remote_countries`; empty = any; `countries.remote_country_ok`). No country named: kept |
| Location | Non-remote, no relocation, and the advert's stated place is (a) in a **known different country**, or (b) measured **outside the radius** or **abroad** (`places.check_area`, UK searches with a radius around a town: each stated town is looked up once on postcodes.io and remembered in `data/places.json`; exact name, the most significant settlement type, hamlets ignored; one stated place in reach keeps it; a town with no UK place of that name is abroad). Remote postings, postings with no location, a county or region (`places.UK_AREAS`), a name only hamlets answer to, or a failed lookup are kept (the advert does not say where). Feeds that state a country add it to the town (Workable, Ashby's address: "Boston, Massachusetts, United States"; not for a posting with secondary locations) |
| Salary | The job's known maximum is below the salary floor (never an estimated salary: `salary_maybe_estimated`) |
| Seniority | Only when the user sets a minimum or maximum job level in the sidebar. With both unset, no role is excluded for its level, whatever title the CV currently holds. The job_matcher still judges scope and fit. |
| Language | The posting states a language as essential (fluent German, native Japanese speaker, ...; not "desirable" or "a plus") that the candidate has **not declared** at all. Only when languages are declared (career intent, else the CV's list); a CV read in English counts as professional English. In "one of" alternatives, any one at the required level satisfies the group. |

**Eligibility flags** (`scorer.eligibility_flags`, `MatchResult.flags`; never exclusions):
a required language above the declared level, or an undeclared one when none are declared;
right to work / no visa sponsorship, security clearance, driving licence and professional
registration, unless confirmed in the career intent's `eligibility`. Each flag quotes the
posting's sentence; the UI lists them under "Check before applying". Only explicitly stated
requirements count: the language a posting is written in is not a requirement.

**Pre-filter score (0–100)** ranks the shortlist. Weights: title 25 · skills 35 · experience 20 ·
location 10 · semantic 10. Skills come from the posting's lists or, when absent (most API and
ATS postings), are **extracted from the description** (`search_tools.extract_skills`).
Location: same town or county ("Oxford" ~ "Oxfordshire"), radius-verified by the board or
measured inside the radius 1.0, same country only 0.4, unknown 0.7, unplaced town 0.3.
Searches **without a CV** drop skills and experience and renormalise the rest.
The candidate's level (title and experience scores) is the highest held **for at least a
year in the last ten years** (`matcher.established_level`); founder and owner titles are left
out (a pre-seed "CEO" says nothing of scope) unless no other role qualifies.
Every eligible posting is scored (no retrieval cap unless `JOBSEARCH_RETRIEVAL_TOP_K` is set);
what goes to screening is described in §5.

**Role-word preference** (`search_tools.shares_role_words`): a title's role-specific words are
its `title_core` minus words every department uses (head, lead, group, global, project, data,
research, ...). A target made only of such words ("Business Development Manager") matches a
title containing all of its core words instead. "Group Leader Stem Cell Research" -> {stem, cell}; "Principal Scientist Cell
Therapy" -> {scientist, cell, therapy}. Postings whose title shares one with a target title
come first at **retrieval** (if a `retrieval_top_k` cap is set) and in the **shortlist**,
where all of them are screened; the others follow by similarity / score. So "Group Leader - Holiday Camp" or a pharma's credit
controller never takes the place of a scientist role. Capture merges postings with the same
title and near-identical full descriptions across employer labels. The shortlist keeps one
posting per (employer, title), with known acronym aliases handled by `company_key`
("UKRI" = "UK Research and Innovation", "GSK" = "GlaxoSmithKline").

**Company feeds** search the same terms as the job boards (the CV's target roles when no title
is typed). Workday, iCIMS and SmartRecruiters search them server-side (one page per term for
Workday) and only open postings that pass `SearchQuery.is_loosely_relevant` (a shared role
word, or a keyword); feed ATSs apply the same filter to their full list.

UI filters override the CV's preferences: titles become target titles, and locations,
arrangements and salary floor come from the form.

**Country** (`SearchQuery.country`, e.g. "United Kingdom"): cities in `locations` are searched
within it (`place_names()` gives "Oxford, United Kingdom", or the country alone). Adzuna searches
that country's API (19 countries); Reed and CV-Library are UK-only and report other countries as
not searched. A country-only search marks board results as inside the search area, and a town
without a country scores "unknown" (0.7), not "unverified". A country-only search is nationwide:
the matcher must not infer a home city, commute limit or relocation refusal from the country.

**History** (`src/services/history.py`): every `run_search` is recorded with its full results
and its progress log (`SearchOutcome.progress_log`: every progress line with seconds since the
start; a Continue or a recheck adds its lines), so a run can be reviewed afterwards, in
`data/search_history.json`, newest first, capped at 10. `GET /api/history`, `GET
/api/history/{id}` (reopens it as the current report, so its jobs can be tailored again),
`DELETE /api/history/{id}` and `DELETE /api/history`. Each entry records `models` (search
provider, screening and quality models and efforts, whether the profile was saved or built)
when the job_matcher ran, so runs can be compared.

**Source yield** (`history.source_yield`, `GET /api/sources/yield`): every search (and every
Continue, replacing its row) logs, per source, the unique postings it supplied and the true
matches among them in `data/source_yield.json` (last 200 searches). Company feeds count as
"company"; alert postings by origin (`linkedin_alert`, `indeed_alert`); a board searched without
result counts 0. The UI's "Source yield" table shows searches, postings, matches, match rate and
the last match per source, so sources that never produce a match can be switched off.

## 3. Enrich

The job_matcher can only check requirements it can read, so shortlisted postings with
snippet-only descriptions (< `ENRICH_BELOW` = 600 chars) get their full text before screening,
then the shortlist is re-scored (`search_service._enrich`):
0. first, when the employer is on the watch-list, the same job from the employer's own feed
   (`companies.EmployerFeedReader`: the feed posting whose title is at least 85% the same;
   user's decision 2026-10-15), so no board page is opened for it;
1. the posting's own source (`enrich`: Reed, LinkedIn, Totaljobs, jobs.ac.uk, NHS Jobs);
   LinkedIn alert jobs (Gmail, inbox) share LinkedIn's ids and are opened by `LinkedInSource`;
2. then, if still thin, the posting's own page (`sources/pages.PostingPages`): its schema.org
   JobPosting JSON-LD, **only where that host's robots.txt allows**, at most
   `page_max_details` (40) per search; LinkedIn and Indeed hosts are never read this way.
3. then, if still thin and a headless Chrome is available, the page in **headless Chrome**
   (`sources/browser.BrowserFetcher`, `--dump-dom`): a fresh empty profile per page, signed
   out; robots.txt kept except for LinkedIn and Indeed postings; `browser_delay_s` (4 s)
   between pages on one host, at most `browser_max_pages` (30) per search; it reads the
   page's JSON-LD, LinkedIn's "About the job", Indeed's description, else the main text. A
   challenge or sign-in wall is never solved; after `browser_host_strikes` (3) of them that
   host is left for the search (paste the text instead).
   It runs out of sight: on macOS only Google's `chrome-headless-shell` is used (the newest in
   the Puppeteer or Playwright caches, or `chrome_path`), never "Google Chrome.app", whose Dock
   icon bounces for every page even headless; without a shell this step is skipped
   (`npx @puppeteer/browsers install chrome-headless-shell@stable` adds one). It never uses the
   macOS Keychain (`--use-mock-keychain`). `browser_enabled = false` turns it off. Model calls
   through the Claude Code CLI pass `--no-chrome`, so Claude in Chrome never starts the user's
   Chrome either.
Postings are opened in one lane per site (LinkedIn first, then the busiest), `enrich_workers`
(4) lanes at once, so LinkedIn's slower pace (and its waits after a 429) or one slow site never
hold the others back; each site keeps its own delay. Each posting opened
is reported in the progress log ("LinkedIn: opening full posting 7/40 …", then how many were
read and by which reader). Opening postings stops after `enrich_budget_s` (180 s); the rest
stay "requirements not checked". Chrome closes as soon as the page is printed (LinkedIn pages
keep running otherwise). LinkedIn's search is capped at `linkedin_max_search_requests` (12)
result pages per search, so its patience is left for opening the shortlisted postings; search
pages and postings opened share one allowance, `linkedin_max_requests` (30), the
best-ranked shortlisted postings first, less `linkedin_followup_requests` (5) kept for the
automatic follow-up below (2026-12-07: with its own allowance it made the 31st request and
LinkedIn refused). Chrome counts in it too: it opens a LinkedIn posting
only through `LinkedInSource.spend_request` (`search_service._LinkedInChrome`), so never
after LinkedIn refused, while it rests, or once the allowance is used, and Chrome never asks
a site that is resting (`browser.page`, user's report 2026-12-03).

**Automatic follow-up:** when a search (or Continue) ends with jobs in "To check", the UI
shows the results and at once starts a recheck of those jobs (below), which may take up to
`recheck_budget_s` (600 s); it opens at most `linkedin_followup_requests` LinkedIn postings
(`automatic`), so search and follow-up stay within one allowance. Stop ends it like any run.

**Later, or by hand** (`recheck_postings`, `POST /api/search/recheck/stream`): results whose
requirements were not checked show "Requirements not checked" with **Fetch full posting** and
**Paste description**; the results header offers **Check N postings without text**. Each
reads the posting again with a fresh LinkedIn client (or takes the pasted text, at least 200
characters), judges only those jobs, keeps every other verdict and updates the search's
history entry in place (shared with Continue: `_rejudge`).

## 4. Career intent, profile summary and role families (saved or search quality model)

Search reuses the stored summary for the selected CV and role family. If none exists, search
builds one with its **quality** model, alongside the screening model on the same search
provider. Explicit **Build profile** and **Update profile** actions use the **profile** model
role (`LLMConfig.profile_model` / `profile_effort`, Settings > Profile model). Left blank,
that role uses the quality model. A separate `profile_provider` can therefore be unavailable
without stopping a search on another provider.

**Career intent** (`SearchIntent`, `services/intent.py`, `data/search_intent.json`, one per CV;
`GET/PUT /api/intent`; the Profiles dialog's "Career intent" tab; the assistant's
`update_search_intent` on the user's word): direction, work they want more / less of,
**target areas** to explore (e.g. business development, venture investment), preferred and
avoided sectors, organisation types, soft dealbreakers, working languages with levels and
confirmed eligibility. It is what the user *wants*, never evidence of what they *can do*.
It orients the summary's role families, sets each verdict's `alignment`, supplies languages
and eligibility to the pre-filter, and is the only source of a cover letter's motivation.
Profiles built before an intent change are listed with `intent_changed`.


`profile_memory.summarize_profile(cv, query, llm, memory, source_text=...)` returns a
`ProfileSummary`: headline, seniority, years, **seniority_evidence** (what sets the level,
read from the work, not titles or years alone: autonomy, decision authority, people led,
reach, budget, stakeholder level, each with ids), a **pitch** (2-3 sentences a recruiter
would remember), core expertise (direct experience), key skills with level (expert /
proficient / familiar), **recency** (current / recent / earlier) and evidence, domains and
sectors, leadership, qualifications, achievements (action, scope, contribution, outcome;
quantified only where the CV is), **transferable strengths** (6-12, kept apart from direct
experience), **capabilities** (every capability the document evidences: technical, delivery,
leadership, external and commercial, communication), **expansion** (3-6 `ExpansionRoute`s:
a capability, the fields it could open, its evidence ids, what is still missing and a
realistic bridge), **publications** (`PublicationRecord`:
counts, lead-author share, span, themes, most relevant outputs, patents / grants / talks /
awards, and what the record signals to employers; null without one), **target roles**
(3-5 obvious + 3-6 adjacent, as advertised titles), stretch roles, **not_a_fit** role types,
and a 4-6 sentence narrative. Fields added later default to empty in stored profiles until
updated.

- **Claims checked by code** (`check_claims`, when a profile is built): an achievement or
  pitch with a number the CV and its document do not have is dropped (so is a pitch with
  stock superlatives); expansion routes keep only evidence ids that exist, and a route left
  without any is dropped.
- **What the job_matcher sees** (`screener.matcher_profile`): the profile without rejected
  families, the pitch, the expansion routes and each family's `positioning`. Those are
  presentation (for the user and for CV writing), not evidence; `seniority_evidence` is
  evidence and is seen.
- **CV tailoring reads the profile** (`profile_brief`, via `cv_service.stored_profile`: the
  selected CV's general profile, else its newest): pitch, what sets the level, strengths,
  transferable experience, publication signals and the role family the job was found under
  (its positioning, rationale, gap and evidence). Never builds one.

- Built only from CV facts (and the search and career intent). The model inventories
  capabilities and the publication record first, then derives roles from them, not from past
  titles alone. It reads two views of the CV:
  - the **original document** (`<source_document>`, `cv_service.source_text`: the selected
    upload's full text, Word tables included), one `[src-N]` id per line
    (`numbered_source`). It is the authority and keeps what the parsed extract has no field
    for: publications, patents, grants, talks, awards, collaborations;
  - the **structured extract** (`profile_cv_text`), dated with each role's length and
    bracketed ids for roles, bullets and projects, so seniority and years rest on dates.
  The structured Master CV (no file) has only the second. It is the single description of the
  candidate that every screening batch sees, which keeps verdicts consistent.
- **Role families** (`ProfileSummary.role_families`): the roles to search, grouped and
  tiered: **core** (the work they do now), **progression** (the next level) and **adjacent**
  (a different function the capabilities credibly carry into: e.g. an industry-facing
  technical expert into business development, alliance management or technical sales; a
  published scientific leader into consulting, due diligence, licensing or scientific
  affairs; a founder or team, budget and partnership leader into up to two
  **leadership-level** families in a neighbouring function: head of operations, an
  early-stage COO/CSO, head of partnerships, chief of staff, at the scope the evidence shows). Missing direct experience of the new function is the family's `gap`, not a
  reason to drop it. Each has advertised titles, domain terms, `evidence` ids (CV ids or
  `[src-N]` document lines, e.g. publications), the main `gap`, a `rationale` and a
  `positioning` (how to present the candidate for these roles). Every career-intent target area becomes a
  `requested` adjacent family. **LLM proposes, code decides** (`check_families`): evidence ids
  must exist in the CV or, for `[src-N]`, in the document the summary was built from
  (re-checks without the document keep src ids verified then; adjacent ≥ 2, progression ≥ 1), non-core families must state a gap (if the model omitted it, code supplies a review reminder rather than discarding an evidenced family),
  titles are never removed solely for their distance from the CV's current title, at most
  4 core / 2 progression / 6 adjacent model-suggested families, and without a CV only
  core families. **Code never rejects a family on title words** (e.g. `not_a_fit` naming
  "Clinical Scientist" must not drop every "Scientist" family): whether a role fits is the
  job_matcher's verdict on each posting's requirements, where `not_a_fit` informs it. A
  rejected family keeps its `rejected` reason (shown to the user) and is never searched or
  shown to the job_matcher. Stored profiles are re-checked on use (`ProfileMemory.recheck`,
  no LLM call) unless the user edited them; edits are kept as they are. If no core family
  can be searched, the boards search the profile's `target_roles` and the progress log says
  so, rather than searching only the next level up.
- **Planning** (`family_terms`, used when titles are empty): job-board terms per family,
  budgeted core 60% · progression 20% · adjacent 20% (rescaled over the tiers searched),
  every family keeping its first title, then **mixed across tiers in proportion** (core
  first on ties), so a source that stops after its first few searches (LinkedIn's
  `linkedin_max_search_requests`) still covers every tier. Adjacent families run when requested.
  `SearchRequest.widen` (UI "Widen to adjacent roles") keeps all 16 normal terms in their
  original order, then adds up to 8 terms from other realistic adjacent families. **Titles given
  win**: only they are searched (the profile still judges every posting) and, with `widen`
  on, the progress log and the assistant's tool result say widening did not apply
  (`search_service.widen_note`). Summaries without families fall back to `target_roles` +
  `search_keywords`.
- **Thresholds by role area** (`SearchRequest.area_thresholds`, UI "Thresholds by role
  area"): progression and adjacent postings (by `family_of`) may be listed from their own
  threshold, e.g. 50 for adjacent roles; an area left out uses the search's threshold.
  `screen_jobs(..., thresholds=)` and `apply_verdicts(..., thresholds)` apply it per job id,
  for matching, borderline and second opinions alike.
- **Attribution and yield**: every result carries the `family` its title belongs to
  (`family_of`: the family sharing the most distinctive domain words with the title, from its
  name, titles and domain terms; job nouns such as "scientist" never decide it; a title whose
  domain words no family has is left unattributed), and each search logs found / matches per family in
  `data/family_yield.json` (`history.family_yield`, shown in the Profiles dialog). A family
  with no true match after 3 searches is flagged **not landing**: the realism check, measured
  against the job_matcher's own verdicts.
- **Memory:** keyed by the selected CV's id (`ProfileRecord.cv_id`; the content hash only for
  CVs without an id) + `role_family` (normalised title words). The same CV searched for the
  same kind of role reuses the stored summary (`data/profile_summaries.json`). Editing the CV
  does **not** rebuild it: the record keeps the `cv_fingerprint` it was built from and is listed
  with `cv_changed`. It is rebuilt only when the user asks (`refresh`, or
  `POST /api/profiles/refresh/{key}`). A different CV file has a different id, so it gets its
  own new profiles. Records stored under a content hash are adopted by the matching CV id.
  Each record shows the CV's file name (`cv_name`) and when it was created (`created_at`;
  `updated_at` after an edit or update). Every stored profile is also kept as a readable
  Markdown copy in `output/profiles/` (`<CV name>_<role family>.md`, `profile_markdown`),
  rewritten whenever a profile is built, updated or edited and removed when it is deleted.
- **User control** (Profiles dialog; `GET/PUT/DELETE /api/profiles`): the user can view the
  selected CV's stored profiles, edit one (`ProfileRecord.edited` is set; it is never rebuilt
  silently), update one from the CV, delete one, or **pin** one (`SearchRequest.profile_key`).
  A pinned profile replaces the remembered default for both the CV-derived titles and
  screening; it must belong to the selected CV, otherwise the search is rejected.
- **Learned preferences** (`services/learning.py`, `data/learned_preferences.json`, per CV):
  Evidence is your labels with their notes plus the reason and note on applied jobs (read as
  "yes") and N/A jobs (read as "no"). **At the start of each search** (`learn_new`), evidence
  not read before (a new or changed note or reason) goes to the quality model once. A proposal
  that **widens** the search (`target_role`, `transferable_strength`, `adjacent_family`,
  `requirement_gap`) and passes code's checks is accepted at once (`auto`, removable like any
  other); one that would **narrow** it (`not_a_fit`, `seniority_floor`) is left pending for the
  user's yes and is reported by the search (user's decision 2026-11-22: a wrong inclusion costs
  one job to skip, a wrong exclusion silently hides every role of that kind from every later
  search).
  "Your labels" > *Suggest profile updates* asks the quality model to turn all of it into
  general preferences for you to review: `seniority_floor` and `not_a_fit` (added to
  `not_a_fit`), `requirement_gap` (added to `evidence_gaps`: a gap the matcher states, never a
  reason to reject a role — user's decision 2026-11-22, measured: routing gaps into `not_a_fit`
  made them dealbreakers and cost 4 of 20 labelled "would apply" jobs, including roles the user
  had also accepted as targets), `target_role`, `transferable_strength`, and `adjacent_family` (a role family
  searched when widening; accepting it adds it to the intent's target areas). Code checks each
  one (cites labels pointing its way, names no employer, a gap never names a profile skill, no
  repeats, families pass `check_families`); the user accepts, rewords or rejects it. Accepted
  ones are applied by `get_summary` and `pinned_profile` to every summary a search uses
  (`learned_for`), so they survive rebuilds; changing them re-judges remembered verdicts.
  `model_compare` measures them on the labels (`learned = true`, `labels_since`).
- **Sources at once:** the sources are searched `source_workers` (3) at a time (no model
  calls, so no extra cost; each site keeps its own delay) and their postings combined in
  source order.
- **Progress:** every stage emits `search_progress` events (CV, profile, each source with its
  task and posting count, pre-filter, descriptions, screening batch by batch, done). The UI's
  Search button streams them from `POST /api/search/stream` (NDJSON, with `model_usage` events,
  and a `heartbeat` after 3 quiet seconds naming the model call in flight). The UI shows an
  overall bar (stage reached plus sources finished or postings screened), the elapsed time,
  and a warning when the server has been silent for 15 s. Profile builds, profile updates,
  the general CV export, tailored CVs and cover letters take `?progress_id=`: the code reports
  real steps and in-flight model calls through `core.progress` (a context variable, so domain
  code needs no extra parameters) and the UI polls `GET /api/progress/{id}` every second.

## 5. job_matcher: semantic screening

`screener.screen_jobs(summary, shortlist, llm, query, ..., threshold, base, cache, model)`
sends compact posting digests in small batches (`JOBSEARCH_SCREEN_BATCH_SIZE`=3,
`JOBSEARCH_SCREEN_CONCURRENCY`=6) with the candidate's base (CV/filter locations,
arrangements, relocation). Every batch is a separate worker call carrying only the profile,
the constraints and its own postings, so no context grows with the size of the search.
**LLM proposes, code decides:** the model returns a `JobAssessment` per posting (evidence
first, then levels) and `screener.finalize` computes the `JobVerdict`.

**What gets screened** (`search_service._shortlist`, no fixed size): one posting per
(employer, title); **every** posting whose title shares a role word with the target roles,
then the `JOBSEARCH_SCREEN_EXTRA` (10) best-scoring others, up to the safety ceiling
`JOBSEARCH_SCREEN_MAX_JOBS` (250; the progress log says when it is reached). Without target
roles, the best `JOBSEARCH_SCREEN_UNTARGETED` (40).
The UI separates captured postings outside that shortlist into **Not screened**, rather
than calling them **Not selected**; they have no semantic verdict.

**Rated levels, not free points.** Each dimension is rated 0-4 against level descriptions in
`MATCHER_SYSTEM` (when torn, the lower); code converts a level to `level/4` of the weight,
rounded half up (30: 0, 8, 15, 23, 30). Choosing a described level is far more repeatable than
choosing a number out of 30.

| Dimension (`FitRatings` -> `FitDimensions`) | Weight | Level 4 … level 0 |
| --- | --- | --- |
| `function` | 30 | does this work now … a different discipline |
| `domain` | 20 | same field, subject matter or technology … unrelated (cross-functional roles: the subject matter they work on) |
| `seniority` | 20 | same level and scope … far off |
| `leadership` | 10 | same kind and size … a kind never done that the role centres on |
| `sector` | 10 | the industry and organisation type of the profile's domains; 3 = another organisation type serving the same industry (supplier, consultancy, investor) … unrelated |
| `practicality` | 10 | easy from the base … unworkable under the constraints |

The prompt is **profile-driven, not tied to one industry**: sectors and domains come from the
profile. Confirmed languages are supplied separately as evidence and included in the verdict
cache key. A posting in a searched **adjacent** family is never "a different discipline": its
`function` is rated on how much of the work the family's evidence covers (usually 1-2) and
the family's gap is listed. Work done in another setting counts as transferable when the
underlying activities match; a missing past job title alone cannot block the role. Mixed essential and preferred
wording is split, so "preferably" cannot create an essential requirement. For a
**leadership-level** posting (head, director, VP, chief
officer, general manager), `leadership` is rated on all the leadership the profile evidences:
founding or running a company, teams, budgets, fundraising, partnerships and external
collaborators count, at their scale (2-3 for a comparable or one-step-larger scope; 1 only
far beyond anything evidenced); `seniority` is rated on scope, not titles. Rejected families
are removed from the profile it sees.

**Alignment** (`JobAssessment.alignment`): with a career intent, "aligned" (serves the
direction, energising work, a target area, a preferred sector or organisation type),
"against" (centres on work to avoid, an avoided sector, a soft dealbreaker) or "neutral",
with a short `alignment_note`. It never changes the levels or the fit score: "against" caps
`priority` at consider and lowers the ranking by `ALIGNMENT_PENALTY` (10); the role is
still listed. The career intent is part of the verdict cache key.

**Posting text**: digests carry up to 3,000 characters; a longer posting keeps its opening
and its requirements section (`search_tools.posting_excerpt`), because essential criteria
usually come last.

**Consistency.**
- *Remembered verdicts* (`VerdictCache`, `data/verdict_cache.json`, newest 5,000): keyed by the
  posting's text (not its source id), the profile summary, the constraints, the models
  (provider, screening model and effort, review model and effort) and `MATCHER_VERSION`. The same posting gets the same verdict on
  every search (`from_memory`, "Judged before" in the UI); presentation-only leading
  description labels and known employer aliases share a key, while changed requirements
  are judged again. Bump `MATCHER_VERSION` whenever the prompt or scale changes.
- *A spent plan* (Claude Code or Codex): the batch that hits the limit is not retried and no
  later batch starts (`_Runner.limit`); its postings stay unjudged for **Continue**. With
  `on_limit` "switch" (default), `core.llm.fallback` hands the role to the other plan's
  model of the same standing at the same effort (`claude-opus-5` -> `gpt-6-sol`), so the
  search goes on. Every verdict names the model that judged it (`JobVerdict.model`); a
  verdict from a replacement model is **not remembered**, so the configured model judges that
  posting next time. With "ask" (or no other plan signed in) the outcome carries
  `SearchOutcome.limit` and the UI offers stop / continue on the other model
  (`POST /api/search/continue/stream` with `switch`) / wait for the reset and continue.
- *Second opinion*: every first-pass match (a lenient first pass can miss an unmet essential
  and put a weak job at the top), a posting within 5 points of the threshold, one scoring 65–80 with
  ambiguous seniority and leadership (both levels 2–3), or one that would match but for an
  unmet core requirement, gets one more, single-posting assessment by the **quality model**
  (`review_llm`); each level becomes the mean of the two, rounded down, and dealbreakers from
  either reading are kept. An **unmet core requirement stands only when most readings find
  one**: if the two disagree, a third reading decides (`combine`, `reviewed`, "Checked
  twice"). Remembered, it is not asked again.
- *Fixed batches*: postings are batched in a fixed order (by cache key), and the prompt says to
  judge each posting on its own, so neighbours in a batch do not shift a score.

The assessment also carries `fit_summary` (how and how well it matches), `reasons` (direct CV
evidence), `transferable` (related experience that carries, never passed off as direct),
`gaps`, `essential_unmet`, `unknowns` (what the posting does not say; silence is not a gap),
and `dealbreakers`.

**Requirements check.** Before rating, the matcher finds each posting's core requirements:
what it states as essential, required or must-have, and the work the role is plainly built on
even when not labelled so ("you will design novel algorithms"). A core requirement with no
direct or clearly equivalent evidence in the profile goes in `essential_unmet` (function at
most level 2); desirable items are gaps. In an adjacent-family posting, a requirement the
family's transferable evidence covers is not unmet, but a core skill nothing in the profile
shows is, as for any role. There is no point applying for a role that needs what the CV
does not show.

`finalize` (code): `fit_score` = sum of dimensions. **Never a match** when a core requirement
is unmet: capped at `UNMET_CAP` = 55 (below the listing floor) and `match` false at any
threshold. **Requirements not checked** (`requirements_checked` false: under
`CHECKABLE_CHARS` (600) characters of text and no listed requirements, e.g. an alert listing
or a LinkedIn card that could not be opened): still listed when it scores, but capped at
`UNCHECKED_CAP` = 62, a low stretch under the checked matches, with no second opinion (a
second reading cannot see more) until its full posting is read (§3). Otherwise **capped at
65** when any dimension is below 40% of its weight (`cap_reason` says which). `borderline` = within 5 points of the
threshold (either side), for postings that can match, after the second opinion; the UI flags
them. `band`: 90+ exceptional ·
80-89 very_strong · 70-79 strong · 60-69 stretch · < 60 weak. `priority`: apply_now (80+) ·
worth_applying (70+) · consider (60+) · low (below, or any dealbreaker). `match` =
`fit_score` ≥ threshold (the posting's role-area threshold when set), no dealbreakers, no
unmet core requirement.

**Speed and control.** Small batches keep each answer short, so the slowest call ends sooner;
the prompt also caps every explanation list at 3 short points (`MAX_POINTS`, trimmed in code).
A batch with no answer within `JOBSEARCH_SCREEN_BATCH_TIMEOUT_S` (240) is abandoned (its CLI
process killed via `core/llm/calls.cancel_group`) and retried once. A search started with
`SearchRequest.run_id` can be stopped (`POST /api/search/stop/{run_id}`): sources not yet
searched and batches not yet started are skipped, in-flight model calls (CLI processes
killed, API requests cut off mid-call by shutting their sockets: `calls.abortable_client`),
source requests (`HttpFetcher`, same way) and Chrome pages are stopped at once, and the
partial outcome is returned and recorded with `cancelled` and `unscreened` (shortlisted jobs
without a verdict). A stopped run's call group stays cancelled, so a worker thread left
behind cannot start another call or request. Stop always acts within `STOP_GRACE_S` (0.5 s):
a step still busy then is cancelled outright (`_stoppable`; the run ends with "Search
stopped", no partial outcome), like Ctrl+C without restarting the app.
Searches, Continue and Fetch full posting all run this way. `continue_search` (`POST /api/search/continue/stream`)
judges only those, keeps the existing verdicts, and updates the history entry in place.

**Final buckets** (`apply_verdicts`): `matches` = `match` on a posting whose requirements were
checked, best fit first (threshold default **60**, the v2 listing floor). `to_check` ("To
check") = would match, but the full posting could not be read yet (capped at 62, fetched by
the automatic follow-up, **Fetch full posting** or **Paste description**).
`below_threshold` retains every other scored posting and its full explanation. In the UI,
screened postings with a fit score of at least 40 and concrete transferable evidence appear
under **Adjacent possibilities**, even when an unmet requirement prevents a strict match;
their gaps and dealbreakers stay visible. The remaining screened jobs appear under **Not
selected**. **Not selected** and **Not screened** omit scores below 40 from the review lists,
without deleting them from the report or history. `excluded` = hard exclusions. If no LLM is configured,
or screening fails, the report falls back to pre-filter scores and says so (`smart_unavailable`).

## 6. Reporting

For each true match give: title, company, location, salary, fit score and band, the
fit_summary, 1–2 direct reasons, transferable points if relevant, the main gap or unknown, and
the URL. Then counts (fetched / matches / not selected / excluded) and any source
problems worth fixing. Never present an adjacent possibility or other below-threshold job as a true match. If nothing
truly matches, say so and suggest what to relax: `widen` (the profile's realistic adjacent
families), a wider radius, a lower salary floor, or more sources. Name each match's role
family (say plainly when it is a move into a new function, with its gap), its alignment
when it goes against the career intent, and its eligibility flags.

Deterministic CLI (no LLM):
```bash
python .agent/skills/job_search/scoring_engine.py --cv data/master_cv.json --jobs data/jobs.json --show-rejected
```
