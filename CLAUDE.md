# AI Job Search Engine & CV Tailor: Claude Code Instructions

## Project

**Backend:** Python 3.11+ (env runs 3.12) · FastAPI + WebSocket · Pydantic v2 · pydantic-settings · httpx · python-docx · pypdf
**Frontend (`web/`):** React 18 · TypeScript (strict) · Vite · Tailwind (CSS tokens in `index.css`) · Zustand · TanStack Query · Lucide · react-resizable-panels
**Conda env:** `job_search`. Always activate it before running Python commands.
**LLMs:** Claude (Anthropic SDK), OpenAI or OpenRouter (Chat Completions), selected in the UI. Separate
quality model (CV reading, second opinions, assistant), screening model (job matching) and optional
profile, CV writing and cover letter models (blank = quality model; a blank letter model uses the
CV model; each may use another provider, so writing is independent of search). Searches use
the quality model if they need a new summary; the profile model builds or updates profiles
when requested. Each model has its own effort. All model access goes through `src/core/llm/`.
**Scope (user preference):** keep it simple. No audit or trace infrastructure. Effort goes into
search quality and profile matching.

Read `AGENTS.md` for the data flows. Read the skill docs before touching their area:
`.agent/skills/cv_writer/SKILL.md`, `.agent/skills/job_search/SKILL.md`.

## Commands

```bash
conda activate job_search
pip install -e ".[dev]"                     # first time only

pytest                                       # all tests (offline; fake LLM + mocked HTTP)
pytest tests/test_job_search.py -k reed      # one area
ruff check src tests .agent && ruff format src tests .agent
mypy src                                     # strict mode, must stay clean

python -m src.cv.master_cv_manager validate data/master_cv.json
python -m src.cv.master_cv_manager export-schema     # after changing src/cv/models.py
python -m src.jobs.fetcher export-schema             # after changing src/jobs/models.py
python -m src.jobs.fetcher fetch --keywords "ml engineer" --out data/jobs.json
python -m src.services.company_discovery [--stale | --all]   # same pass the app runs (Update button)
python -m src.services.tailoring_tests list | run [--repeat 2] [--only ID] | remove ID
                                             # optimiser test set (cases saved from the app; calls the CV model)
python .agent/skills/job_search/scoring_engine.py --cv data/examples/master_cv.example.json \
    --jobs data/examples/jobs.example.json --show-rejected
python .agent/skills/cv_writer/docx_templates.py --cv <cv.json> --template classic --out output/cv.docx

# Web app
bash scripts/dev.sh                    # (re)start backend :18410 + frontend :18411; Ctrl-C stops both
bash scripts/dev.sh --stop             # stop both · --install forces dependency reinstall
bash scripts/install.sh                # new computer: env, deps, UI build, Dock app (macOS)
bash scripts/start.sh                  # browser web app: one server, built UI, :18410
bash scripts/desktop.sh                # the Dock app's own server, :18420 (what the Dock app runs)
bash scripts/macos/make_app.sh         # rebuild ~/Applications/Job Search.app (WKWebView wrapper)
# logs: .run/logs/{backend,frontend}.log
cd web && npm run typecheck && npm run lint && npm run build
```

## Every change goes live in both the browser and the Dock app

The author uses both. They are separate servers with separate launchers and ports
(`scripts/lib/ports.sh`, user's decision 2026-11-05): the Dock app runs only its own
(`scripts/desktop.sh`, :18420) and never starts or uses the browser web app (`scripts/start.sh`,
:18410; `dev.sh` adds Vite on :18411). Each serves the built UI (`web/dist`) and does not reload
itself, so an edit is not finished until it is running in the one the author has open:

- **UI (`web/`)**: `cd web && npm run typecheck && npm run lint && npm run build`.
- **Backend (`src/`)**: `bash scripts/desktop.sh` (Dock app) or `bash scripts/start.sh`
  (browser). Each finds its server stale, replaces it, and rebuilds the UI if that changed too.
  Reopening the Dock app does the same.
- **Dock app shell (`scripts/macos/`)**: `bash scripts/macos/make_app.sh`, then quit and reopen
  Job Search.

Then confirm `curl -s localhost:18420/api/health` (or `:18410`) reports `"stale": false`, and tell the author
to reload (Cmd+R in the Dock app, refresh in the browser). Never stop at "restart the app".

## Layout

```
src/
  core/        config.py (Settings) · llm_provider.py (protocols, embedder, factory)
               progress.py (live task steps + in-flight model calls, polled by the UI; `run` makes a
               task stoppable at once: Stop buttons)
    llm/       types.py · anthropic_backend.py · openai_backend.py (OpenAI + OpenRouter)
               claude_code_backend.py · codex_backend.py · native.py (CLI agent loops over MCP)
               usage.py (error kinds, plan windows, spend ledger) · fallback.py (plan handover)
               calls.py (call groups: Stop kills CLI calls and cuts off HTTP requests mid-call)
               claude_accounts.py (several Claude plan accounts, used in turn when one is spent;
               each saves its `claude setup-token` sign-in until user sign-out or provider refusal,
               data/claude_tokens.json)
               signin.py (CLI sign-in from Settings: its link opened, a pasted code passed on)
  cv/          models.py · master_cv_manager.py · tailor.py (requirement map, positioning, guards,
               review, trim and level rules) · fit_check.py (before/after) · claims.py · cover_letter.py
               proposals.py (optimised red layer: proposal and compression checks)
               ats_score.py (deterministic screening score) · acronyms.py (term ↔ abbreviation)
               readability.py (deterministic ease-of-reading score)
               docx_original.py (tailored CV = a copy of the original Word CV) · edits.py
               ats.py (docx read-back) · docx_exporter.py
  jobs/        models.py · fetcher.py · matcher.py + scorer.py (pre-filter)
               profile_memory.py (summary, role families, memory) · screener.py (job_matcher)
    sources/   base.py (HTTP, robots, JSON-LD) · job_boards.py (Reed, CV-Library, Adzuna)
               feeds.py (Biotechnology Jobs public feed)
               public_boards.py (LinkedIn public search, Totaljobs, jobs.ac.uk, NHS Jobs)
               companies.py (Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee, Personio,
               Teamtailor, Pinpoint, Workday, iCIMS, BambooHR, careers pages) · directories.py (BioPharmGuy)
               career_sites.py (SuccessFactors, Phenom, Oracle, Jobvite, Radancy CWS careers sites)
               inbox.py (LinkedIn/Indeed alerts, saved postings)
               pages.py (a posting's own page: JSON-LD full text, robots.txt kept)
               browser.py (headless signed-out Chrome for postings still too thin)
  tools/       search_tools.py (pure text utils) · docx_tools.py (python-docx primitives)
  services/    workspace.py (state; the selected CV is kept in data/selected_cv.json) · search_service.py (THE search pipeline) · cv_service.py
               tracker.py (applied / N/A / New / Open + outcome stages, data/job_tracker.json)
               history.py (+ source and role-family yield) · intent.py (career intent, per CV)
               calibration.py (read-only outcome review) · enrichment.py (evidence review queue)
               saved.py (saved jobs, data/saved_jobs.json; status from the tracker)
               declined.py (red proposals the user deleted, per CV, never proposed again)
               cv_versions.py (a job's tailored CV versions read side by side against the originals)
               labels.py (your yes/maybe/no per job + snapshot, data/job_labels.json; measures models;
               a labelled job is set aside in later searches: it was reviewed already)
               learning.py (preferences learned from labels and applied/N/A reasons; new reasons are
               added automatically at the start of a search, the user can remove any)
               tailoring_tests.py (CLI: the optimiser's test set, "Save to test set" button;
               measured by code: length, format, keywords kept, scores, spread across runs)
               model_compare.py (CLI: score model setups against your labels) · compare_usage.py
               (its cost per model, plan usage and progress bar)
               company_discovery.py (directory -> data/companies.json; run by searches + Update button;
               employers learned from job boards) · cv_health.py (selected CV's design and facts)
               connections.py (who serves each task, plan windows, spend, spent-plan options)
  agents/      the assistant: registry.py · runtime.py (loop; native runs) · mcp.py (tools for the Claude Code
               and Codex loops) · tools.py · definitions.py · prompts/assistant.md · chat.py
               handoff.py (+ prompts/handoff*.md: the packet when another plan's model takes over)
  web/         app.py (REST + /api/ws/chat + serves web/dist)
web/src/       App.tsx · components/ · stores/ (zustand) · lib/ (api.ts, types.ts mirror the models)
.agent/skills/ SKILL.md + generated JSON schemas + thin CLI entrypoints
.agent/agent_configs/  tool-agnostic agent definitions
.claude/       settings.json (ask/deny rules, hooks) · hooks/guard_paths.py (protected paths)
               hooks/gate.py (ruff/mypy/tsc after edits, pytest at turn end; `--all` by hand)
               mods/job-search-live (Claude Code pane: /live, /gate; reads scripts/live_status.py;
               tokens per app task and per session, Claude/Codex plan windows with % left)
data/examples/ committed fixtures · data/* and output/ are git-ignored (personal data)
```

## Architectural Constraints (MANDATORY)

1. **LLM isolation.** Only `src/core/llm/` and `src/core/llm_provider.py` talk to model APIs
   (the Anthropic SDK, or httpx for OpenAI-compatible APIs). Everything else depends on the
   `LLMProvider` / `ChatModel` / `Embedder` protocols and gets an instance passed in
   (`Workspace.structured(role)` / `.chat(role)`). Never construct a client in domain code.
2. **Structured outputs.** Domain LLM calls are `llm.generate(system=..., prompt=..., output_model=Model)`.
   Only the agent loop uses free-form chat with tool calling.
3. **Who decides what.** Hard constraints (location, arrangement, salary floor, certifications,
   seniority gap) are deterministic (`scorer.hard_exclusions`). **Whether a job truly matches is
   the job_matcher's semantic verdict** against the profile summary, not keyword
   overlap. The pre-filter score only builds the shortlist. CV tailoring stays "LLM proposes,
   code decides" (`tailor.apply_plan`).
4. **One path per action.** Search, summary, tailoring and CV import live in `src/services/`.
   REST routes, agent tools and CLIs call them. Never re-implement a pipeline in a route or tool.
5. **Models are the source of truth.** `master_cv_schema.json` and `job_schema.json` are generated.
   Change the Pydantic model, run `export-schema`, commit both. A test fails on drift.
6. **Skill scripts are thin.** `.agent/skills/**.py` only parse args and call `src/`. Logic goes in `src/`.
7. **Layering:** `tools` ← `core` ← `cv` ← `jobs` ← `services` ← `agents` ← `web`. `tools/` is pure. No upward imports.
8. **Matching contract.** Changes to exclusions, pre-filter weights, the summary or matcher prompts,
   or thresholds must update the code, `.agent/skills/job_search/SKILL.md`, the agent configs and the tests **together**.
9. **Buttons and one assistant share services.** Search, screening, tailoring, cover letters,
   saving and tracking remain implemented in `src/services/`. Buttons call them directly;
   the assistant (`src/agents/`) uses thin tools over those same services. New assistant
   actions belong in `actions.py`, `actions_more.py` or `tools.py` and are registered in
   `definitions.py`. The assistant carries out the user's instructions: it makes targeted CV edits
   (`edit_cv`, `src/cv/edits.py`) and edits profiles as asked, never adding facts the user did not give.
   Facts read from documents still go through the evidence review queue. Frontend types
   in `web/src/lib/types.ts` mirror backend events and models. Update both together.

## No-Fabrication Contract (MANDATORY)

A CV is a factual document. Tailoring may rephrase and reorder. It may never invent.
- Every tailored bullet carries `source_id` → a Master CV bullet. Unknown ids are rejected.
- `apply_plan` rejects rewrites that add numbers, or add JD skills that the Master CV doesn't evidence.
  **Do not weaken these guards** to make a test or a demo pass. Fix the prompt or the data.
- Job terms (user's decision 2026-10-13): a job keyword may name what one bullet already shows
  in other words only through a code-checked pairing (`cv/terms.py`: the bullet's exact words
  quoted, a requirement row citing that bullet as `direct`, or in optimised mode also
  `transferable`; never a named tool, acronym, number, regulated, credential or management
  term). A pairing makes the term that bullet's evidence and puts it on the relevant-skills
  line; pairings are shown to the user. All other guards are unchanged.
- Both forms of a term (user's decision 2026-10-15): a job keyword the CV lacks while a bullet
  shows its abbreviation or long form is written there once in both, "machine learning (ML)"
  (`tailor._spell_out`, pairs from `cv/acronyms.py`: bracketed in the posting or CV with
  matching initials, or known synonyms). Same term, no new fact.
- Every accept/reject is recorded in `TailoredCV.changes` with a reason. Surface rejections and
  `missing_keywords` to the user.
- New facts go into the Master CV (after the user confirms them), never straight into a tailored CV.
- The writer may put up to five unverified techniques relevant to quoted posting work in a separate red Word
  line labelled "Skills to confirm before use (not yet claimed)". Each quotes actual CV
  background as the reason to ask. These suggestions stay outside confirmed CV facts,
  comparison readings, keyword coverage and cover-letter evidence. The user edits or removes
  them before applying; confirmed facts should be added to the Master CV.
- The optional `optimised` tailoring mode also proposes red, placed experience, skills and
  numbers. Its aim is a score as close to the top as the profile credibly allows; the user
  approves every red line before applying (user's decision 2026-10-14). Its writer plans the
  factual CV and the red questions in one model call, inferring what each role very probably
  involved from its documented work, title, employer and sector, its length, the education,
  the stored profile and the user's other parsed CVs (`cv_service.library_background`).
  Proposal kinds (`proposals.check_additions`): an existing bullet rewritten in the job's
  terms (`rewording`, red below it, replacing it in that draft only when confirmed; a rewrite
  the factual checks rejected for a job skill, job term, ownership or scope becomes one, never
  for numbers), words added inside an existing bullet (`enrichment`, red at its end), a new
  bullet after the one it relates to (`experience`), a question for a number the bullet lacks
  (`metric`; never a figure), a skill in its own skills category, at most one summary
  sentence and one headline; as many as the open gaps and missing terms need (12 to 30,
  `AdditionContext.limit`), at most 8 per role, no jargon, no number the source lacks, no
  headline above the level held, never one the user deleted before (`services/declined.py`,
  per CV). Creative but realistic (user's decision 2026-10-15): each states its `basis` (what
  people with that title, employer and sector routinely do) and a `likelihood` (`likely`
  first; `possible` at most a third); nothing such a role would be unlikely to involve. Code
  checks the proposed wording. Accurate but fast (user's decision 2026-10-15): when code finds
  rejected wording, key gaps or missing terms no proposal addresses, or a score under grade A
  (80, `tailor.TARGET_ATS`), one revision (`tailor._revised_once`) addresses them all and the
  better-scoring draft is kept; then the independent grader's reading, after which proposals
  it credits with nothing are dropped and the rest ranked by gain (`_ranked`). The request
  saves one Word version.
  Each proposal quotes source-CV and posting text, is labelled CONFIRM BEFORE USE, and stays
  outside the factual CV, fit score, ATS keyword coverage and letters. The fit check reads
  the draft a second time with them in place, in the same pass, and reports that separately
  as hypothetical (`ProjectedFit`: score, requirements each proposal shows, job terms it adds)
  so the user sees which proposals are worth confirming (user's decision 2026-10-12). Confirming corrected
  wording explicitly adds it to the selected source CV (added words and numbers reword that
  bullet; a summary sentence or headline changes the draft only) and rewrites the draft's Word
  file (one file per draft, user's decision 2026-10-13); deleting it removes it and remembers it,
  with the user's reason, for that CV. A draft with pending proposals is not reviewed for
  cover-letter use.
- Optimised mode also proposes compressed versions (`compressions`, user's decision
  2026-10-14): a long bullet tightened, or overlapping bullets of one role merged; and
  (user's decision 2026-10-21: employers found the CV long and slow to scan) a shorter
  version of every role over three lines, in its own step after the plan
  (`cv/role_versions.py`: one call, one more for versions the checks rejected): the 3 roles
  the job's key and essential requirements cite most (`central_roles`, whatever their age;
  then the roles whose lines name the job's keywords most; with no evidence, the latest
  role) consolidated into 6 to 8 bullets, always two fewer than now (one of 7 lines or
  fewer keeps them), without losing information
  (every job skill their lines name kept), every other role into 2 or 3. The same call cuts
  each skills line over 6 items to what the job needs (`trim_skills`: a line with nothing
  related goes; a skill the posting names always stays; `proposals.trimmed_skills_reason`).
  Code checks each role (`proposals.shorter_role_reason`: fewer lines and words, none over
  40 words, the job terms printed nowhere else kept, every number left out listed, nothing
  added); what fails twice is listed with the changes. **The optimised CV is the short
  version (user's decision 2026-10-21):** the checked shorter roles and skills lines are
  applied (`proposals.applied`, `tailor._with_shorter_roles`) and clean in the final version.
  The draft Word file shows each such role with the user's own lines, then the label
  "[CONFIRM SHORTER VERSION OF THIS ROLE BEFORE USE: ...]" and the shorter version in red
  below it, so deleting the lines above the label leaves the short version (user's decision
  2026-10-21, `docx_original._shorter_roles_below`); a removed skills line is labelled
  "[CONFIRM REMOVAL: ...]". What each replaced is kept, and "Restore my lines"
  (`review_compression`, "restore", `proposals.restored`) brings the user's lines back. The
  scores read the short version. Gap fillers stay red questions for the user; one on a line a
  shorter version replaced sits beside the shorter line that carries it (`line_sources`,
  `proposals.covering_line`). A confirmed gap filler is never lost: lines confirmed before a
  shorter version stay after it, a fact confirmed after it joins the line carrying it
  (`tailored_documents._after_shorter_role`). Consolidation
  stays within one role: different roles are never combined (user's decision 2026-10-15; a
  `merge_roles` from an older draft is still shown but cannot be applied). A tightened or merged line keeps
  every number and job term of its sources; none adds anything they do not show. It is written in red
  below the lines it would replace, which stay; only the user's choice ("use the shorter
  version", `tailored_documents.review_compression`) replaces them in that draft. The source
  CV is never changed by any shorter version.
- Cover letters (user's decision 2026-10-11): the same checks run on every paragraph, but a
  questioned paragraph is kept and flagged in red with its reason (`CoverLetter.flags`) for the
  user to edit or keep; a letter is never refused by a check. Letters are drafted once and
  redrafted only when the checks question something (no separate review call in the app,
  user's decision 2026-10-15), and get a deterministic score (`cover_letter.score_letter`:
  the job's main terms named, company and role named, one-page length, readable sentences,
  unquestioned paragraphs).
- Plain wording (user's decision 2026-10-14): a rewrite, summary, headline, proposal or letter
  paragraph that adds corporate jargon the source does not use ("passionate",
  "results-driven", "leveraged", "robust", ...; `claims.jargon`) is rejected (letters: flagged).
- First person (user's decision 2026-10-14): the CV is written as the user would write it
  (bullets in the implied first person, summary with "I" unless the CV's own summary omits
  it); a rewrite, summary, headline, proposal or compression that adds third person ("the
  candidate", "she", "his", the user's name) the source does not use is rejected
  (`claims.third_person`).

## Tailored CV Rules (MANDATORY, user's decision 2026-10-07)

Every tailored CV is written the same way (`tailor.apply_plan`, `cv/docx_original.py`):
- **Never from a draft (user's report 2026-10-21):** when the selected CV is a draft this app
  wrote, tailoring uses the CV that draft came from (`cv_service.tailoring_source`, followed
  back through earlier drafts) and says so; a draft whose record is gone and still holds red
  "[CONFIRM" lines is refused with that reason. The selection is left as it is.
- **Same design as the original** (template `"original"`, the default). The tailored CV is a copy
  of the selected Word CV (`write_like_original`); for a PDF or text CV, of its Word version in
  the library (`cv_service.original_docx`: same name, or nearly the same text); for the
  structured Master CV, of the library Word CV holding most of its words (`_master_docx`). Layout, fonts,
  name, section headings and publications are untouched. A template (`docx_exporter.TEMPLATES`)
  is used only when the user picks one, or when no Word version exists.
- **Additions (user's decision 2026-10-10):** exactly 3 succinct "Key strengths" points
  under the summary, one or two sentences each, the experience and contributions that best
  match the job (user's decisions 2026-10-15, 2026-10-21; `tailor._key_strengths`: each
  cites the bullets it rests on and passes the same guards as a rewrite of them; one that
  repeats a number or most words of the summary or another point is rejected,
  `tailor._repeats`; red and labelled in a draft), then one short "Relevant skills for this
  role" line, in its formatting: 6 to 8 skills, the job's keywords first, only ones a bullet
  or project shows in use (user's decisions 2026-10-14, 2026-10-21). For an **academic** post
  (`audience`), the sections the CV already has move whole into the academic order
  (`docx_original.academic_order`; name and contact lines stay first). The separate red
  unverified-skills line is a review prompt, not a factual addition.
- **The CV keeps its own headline.** The model suggests up to 4 role-specific headlines
  (`headline_options`, each passing the headline guards). They are written into the Word file
  under the CV's own headline, in its formatting, for the user to delete the ones they do not
  want (user's decision 2026-10-07); picking one in the app saves a version with only that one.
  The first is the job's exact title when the level and function fit. The summary is a "who
  I am" introduction of two or three short sentences, at most 60 words (who, with the years
  of experience; the work they do best that the job needs; what they bring to this team);
  achievements are left to the key strengths: nothing is said twice (user's decision
  2026-10-21); code computes the years from the role dates and they are the only number a
  summary or headline may add (`tailor.career_years`).
  Publications are never edited.
- **Every role keeps its heading** (user's decision 2026-10-15): a role's title, employer and
  date lines are never taken for content or removed; a heading may sit above the employer's
  line (`docx_original._spans`, `heading_line`).
- **Nothing is removed.** Content is rephrased (under the no-fabrication guards) and reordered:
  the bullets that fit the post lead each role, the rest follow at the bottom of that role;
  relevant skills lead each skills list, the others follow. Nothing is dropped in standard
  mode; optimised mode's draft is the short version (shorter roles and skills lines applied,
  red and labelled, every replaced line kept for "Restore my lines"). Tailoring starts
  from the document's own wording (`docx_original.align_to_document`), and a rewrite that drops
  a number or most of its line is rejected (`tailor._loss_reason`).
- **Length is the user's choice** (`length`): "full" keeps every line, "junior" trims for a junior
  role, "auto" (default) trims only when code (`tailor.assess_trim`, never the model) finds the
  job clearly more junior: its stated level at least two steps below the highest title held, or
  one step below while asking for at most half the candidate's years; unknown level, no trim.
  When trimming, at least two bullets stay per role; roles, education and publications stay;
  every left-out line is recorded and shown to the user. Standard mode also lists length
  advice (`tailor.length_notes`: bullets over 35 words, overlapping bullets, long roles that
  ended over 10 years ago); nothing is changed by it (user's decision 2026-10-14). Standard
  mode proposes, in red, a shorter entry for each role that ended over 10 years ago with more
  than three lines (`proposals.condensed_roles`, built by code: its two most relevant lines,
  the rest listed); only the user's choice applies it (user's decision 2026-10-15).
  Relevance decides, never age (user's decision 2026-10-21): a role the job relies on
  (`tailor.relevant_roles`: a line cited for a key or essential requirement, or half its
  lines naming a job term) gets no such entry or advice; optimised mode has no code-built
  entry (its shorter versions are judged by relevance).
- **Keywords, not more (user's decision 2026-10-14):** rewrites bring one job term into at most
  two bullets (`tailor._limit_repetition`; repeating adds nothing for screening software and
  reads as stuffing); in standard mode, once 80% of the job's keywords are printed, the
  score-driven revision works on the requirements not shown instead of more keywords.
- **Level and adjacent roles:** code decides the level positioning (`tailor.level_note`): for
  a more junior job, hands-on work leads and senior experience stays as supporting strength;
  for a higher one, never claim the level. Every plan maps the job's requirements to CV
  evidence (`check_requirements`); the job's wording goes only into bullets mapped to that
  requirement, and no rewrite adds ownership or scope (`claims.escalation`).
- **Score-driven revision (user's decisions 2026-10-13, 2026-10-14):** both modes aim at the
  screening score (`TailoredCV.screening`, `cv/ats_score.py`): deterministic, computed by code
  from the printed text, so the same CV and job always score the same. Job keywords in the
  posting's own words weighted by how often it uses them (65), the job title (15), degrees the
  posting names (10), its soft skills (10); a part the posting does not ask for is left out
  and the rest scaled; terms match as an ATS search does (case, plural, hyphens). Shown first,
  original → tailored → if every red proposal is confirmed, with an A–D grade (A = 80+). A
  draft under grade A is revised once from what the score found missing; the better-scoring
  draft is kept (`tailor._revised_once`, no model reading). A deterministic readability score
  (`cv/readability.py`: bullet length, openings, active voice, a short summary, the job's
  keywords near the top) is shown beside it, original → tailored. Keywords are the posting's own words
  (`tailor.literal_terms`: a joined or labelled term is split into the parts the posting
  contains word for word). The model's reading (requirements shown, search-anchored "fit for
  the role") is shown second; wording rarely moves the fit, confirmed new experience can.
- **Every tailored CV gets a before/after fit check** (`fit_check.compare_fit`): both CVs
  read blind for the job, side by side in one call (`TAILOR_READS` = 1), once per tailoring,
  by an independent grader: the screening model, never the CV writer (`cv_service.GRADER`,
  user's decision 2026-10-15; a reading kept from another model is not reused). Its
  `impression` is a recruiter's six-second skim of the top of the CV. The
  original is read once per job and kept with its requirement list (`data/fit_baselines.json`,
  `OriginalReading`), so every draft of the job is set against the same baseline. The saved search verdict is the original score when available;
  verified changes in CV presentation adjust its five evidence dimensions with the search
  weights. Practicality stays fixed. This measures presentation, not new experience.
- **The Word file need not match the stored CV word for word (user's decision 2026-10-21).**
  Changes are placed by the file's layout (summary lines, with or without a heading; the
  headline under the name; a role's last line; a skills line by its label), red in a draft
  for the user to decide; a skill only the file lists stays on its line. Anything the Word
  writer still cannot place safely is left as in the original and reported
  (`TailoredCV.document_notes`).
- **Every change is red in the draft (user's decision 2026-10-15):** rewritten bullets, the
  summary, key strengths, the relevant-skills line, reordered skills lists and suggested
  headlines, as well as the proposals. "Write final version"
  (`tailored_documents.finalise`) writes a clean copy beside the draft: all black, its own
  headline only, nothing pending (left-out items are listed); any later edit clears it.
- **CV health check** (`services/cv_health.py`, code only): what an ATS may miss in the
  selected CV's Word design, what its facts leave out, and its readability; it can add an
  ATS-safe Word copy (classic template, same facts, no new parse) and select it as the design.
Changing these rules means updating `tailor.py`, `docx_original.py`, `fit_check.py`, the
cv_writer SKILL.md and the tests together.

## Job Sources (MANDATORY)

Personal job-search tool: public job pages may be read, within reason.

- Official APIs (Reed, CV-Library), public ATS feeds (Greenhouse, Lever, Ashby, Workable,
  SmartRecruiters, Recruitee, Personio, Teamtailor RSS, Pinpoint), JSON endpoints that a careers site's own pages call
  (Workday `/wday/cxs/`, iCIMS job lists, BambooHR `/careers/list`, SuccessFactors `/search/`, Phenom
  `search-results`, Oracle `hcmRestApi` requisitions, Jobvite job lists, the jobs API a Radancy CWS page
  names) **when that host's `robots.txt` allows them**, or
  JSON-LD from careers pages whose `robots.txt` allows us. All HTTP goes through
  `sources.base.HttpFetcher` (User-Agent, per-host delay, robots checks); careers-site endpoints
  always pass `check_robots=True`. Sources run `source_workers` (3) at a time and shortlisted
  postings open in one lane per site (`enrich_workers`, 4): parallel across sites only, each
  host keeps its delay (Workday: one board at a time, one delay for all its sites, `workday_delay_s` 3 s, `base.pace_key`, 2026-12-15; a search only
  lists its boards and opens the shortlisted postings later (`list_only`, `CompanyCareersSource.enrich`),
  robots.txt and country filters kept for hours, across restarts (`sources/kept.py`, `data/source_kept.json`); a 429 sets all of Workday aside, its boards are tried
  once more after `workday_retry_s` or its Retry-After, a Cloudflare browser check (`base.bot_check`) is
  never tried again in that search nor answered, 2026-12-09; with a date window each board is listed
  once, newest first, not per term; user's report 2026-12-03). Every planned term is searched (user's decision 2026-12-03), the role
  families with the most past matches first. Open postings one by one only for titles that fit the search (and, on a Workday board
  without a country filter, listed in the searched country: `companies.elsewhere`),
  capped by `company_max_details`.
- A shortlisted posting still too thin to check its requirements may have its own page read
  once (`sources/pages.PostingPages`: JSON-LD only, `check_robots=True`, capped by
  `page_max_details`; never LinkedIn or Indeed hosts).
- **The user's own link (user's decision 2026-10-15):** a posting link the user gives to Find one
  job, or a saved job's own link they ask to fetch, is read once even where robots.txt turns
  automated readers away (`one_job._from_link`, `check_robots=False`): one page they asked for,
  as a browser would. Searches, discovery, feeds and every other page keep robots.txt.
- Company directories (BioPharmGuy) are read once per discovery run, never per search, and only
  pages their `robots.txt` allows.
- **Employers learned from job boards (user's decision 2026-10-15):** most matches come from
  boards, and most of their employers' feeds were unknown. After a search, the employers of
  matched board jobs are queued (`company_discovery.queue_employers`: not agencies, not already
  watched) and, in the background (`learn_employers`, `learn_employers` setting per search;
  the Update button checks the whole queue), their feed is found from the posting's own apply
  link (LinkedIn names it: `public_boards.linkedin_apply_url`), else by name on the public ATS
  APIs that state the board's company name (Greenhouse, Workable, SmartRecruiters; the name
  must match; never Lever or Ashby by guess). Found feeds join the watch-list (origin
  "boards"). A thin board posting whose employer is watched is read first from that feed
  (`companies.EmployerFeedReader`), before its board page.
- **Public job boards** (`sources/public_boards.py`): LinkedIn's logged-out job search, Totaljobs,
  jobs.ac.uk, NHS Jobs. List result cards per search; open full postings only in `enrich` (the
  shortlist). LinkedIn ignores robots.txt but is slow (`linkedin_delay_s`), capped
  (`linkedin_max_pages`, `linkedin_max_details`, `linkedin_max_search_requests`,
  `linkedin_remote_search_requests` for the one remote search, in the search country only; all within
  `linkedin_max_requests`, postings opened by HTTP or Chrome and the automatic follow-up (`linkedin_followup_requests`) included; its remote filter is
  trusted for cards in that country, corrected by the advert's text, 2026-12-08); when refused (429/999) it waits once and tries again
  (`linkedin_max_cooldowns` 1, user's report 2026-12-08), then rests between
  searches (`sources/rest.py`, `data/site_rest.json`: 2 h, 6 h, 24 h for refusals in a row, LinkedIn at most 6 h, Workday 30 min, 1 h, 3 h; **only what the app starts by itself keeps these rests
  (`Settings.keep_rests`): a search or recheck the user starts always asks every site, user's report 2026-12-08**; a refused
  posting rests only LinkedIn's postings, not its search; a search it answers resets it); the
  others stay within their robots.txt.
- **Headless Chrome (user's decision, 2026-10-07; silent, 2026-10-12):** a shortlisted posting
  still too thin to check its requirements may be opened in headless Chrome. On macOS that is
  only Google's `chrome-headless-shell` (Puppeteer/Playwright caches or `chrome_path`), never
  the "Google Chrome.app" executable, whose Dock icon bounces even when headless; no shell, no
  Chrome reader. No Keychain (`--use-mock-keychain`), and `claude -p` calls pass `--no-chrome`.
  It runs through
  `sources/browser.BrowserFetcher` only: a fresh empty profile per page (signed out, never the
  user's profile or cookies), robots.txt kept except for LinkedIn and Indeed postings (opened
  slowly, `browser_delay_s`), at most `browser_max_pages` per search, Stop kills it. A
  challenge or sign-in wall ends that host for the search (the user can paste the text) and
  rests Chrome on that site between searches (`sources/rest.py`).
  Chrome CLI only: no Playwright or other new dependency without asking.
- **Never:** logins or session cookies, CAPTCHA solving, proxy rotation, disguising the
  browser's identity, or other anti-bot circumvention. Indeed search is still reached through
  the user's alert emails (`data/inbox/*.eml`, Gmail alerts) and saved postings.
- New source = new adapter in `src/jobs/sources/` implementing `fetch(SearchQuery) -> list[JobPosting]`,
  registered in `fetcher.build_sources` and listed in `fetcher.SOURCE_CATALOG` (label, category:
  job_boards / company / alerts; the UI's source panels are built from it), tested with
  `httpx.MockTransport`.
- Unverified third-party field mappings must say so in the docstring (see `CVLibrarySource`).

## Code Style

- Python 3.11+ syntax (`X | None`, `list[str]`), `from __future__ import annotations` at the top of every module.
- **Strict typing:** type hints on every signature; `mypy --strict` clean. Pydantic v2 models for all
  data crossing a module boundary, with `extra="forbid"` on domain models.
- Docstrings: module docstring stating purpose; one-line docstrings on public functions/classes
  (add Args/Returns only when non-obvious). Comments explain *why*, not *what*.
- `PascalCase` classes, `snake_case` functions/variables, `UPPER_SNAKE` module constants.
- Functions ≤ 60 lines. Refactor if a change would push past that.
- Config via `get_settings()` only. Never read `os.environ` directly (sole exception: ambient
  Anthropic credential detection in `src/core/llm/anthropic_backend.py`). Secrets are `SecretStr`.
- Ruff (line length 100) is the formatter. Match existing style exactly.
- **Frontend:** strict TS, function components and hooks, server state in TanStack Query, UI and
  session state in Zustand stores. Colours only via the tokens (`bg-panel`, `text-muted`,
  `var(--accent)` …), never hard-coded hex; the themes set them in `index.css`
  (`[data-theme]`, listed in `lib/themes.ts`). Windows use `ui.Modal` (edge-resizable,
  minimisable) and collapsible sections wrap their body in `ui.Resizable`. Every view has
  explicit loading, empty and error states.

## Editing Rules

- Minimal edits: the smallest change that solves the problem. Rewrite only when asked.
- Every behaviour change ships with a test. Tests are offline: use `tests/conftest.FakeLLM`,
  `httpx.MockTransport`, and `ScriptedChat` (in `tests/test_webapp.py`) for the agent loop.
- **Always ask before adding new dependencies.** Then add them to `pyproject.toml`.
- No commits unless explicitly instructed.

## Protected: Never Modify or Commit

`.env` · `data/master_cv.json`, `data/llm_config.json` (API keys), `data/profile_summaries.json`, `data/job_tracker.json` and anything else under `data/` except `data/examples/` · `output/` · `web/dist/` · generated schemas by hand

Never print or log CV contents, API keys, or email bodies beyond what the task needs.

## Shell Command Policy

| Category | Examples |
| --- | --- |
| Run freely | `grep`, `find`, `ls`, `git status`, `git diff`, `git log`, `pytest`, `ruff`, `mypy` |
| Run and report | `python -m src.jobs.fetcher fetch` (hits live APIs, uses quota), `python -m src.services.company_discovery` (crawls ~1,000 sites, writes `data/companies.json`; normally run from the app) |
| Always ask first | `git commit`, `git push`, `pip install`, `conda install`, `npm install <pkg>`, anything calling the paid LLM in a loop |
| Never run | `rm -rf`, `sudo`, `git push --force`, `git reset --hard` |

## Safety Checks (before finalizing any edit)

1. Does the change break existing function signatures, CLI flags, or the JSON schemas?
2. Does it introduce new dependencies? If yes, ask first.
3. Does it touch a protected path, the no-fabrication guards, or source compliance? If yes, stop and ask.
4. Do `pytest`, `ruff check`, and `mypy src` pass?

## Session Startup

1. Run `git status` to see current state.
2. Identify the relevant skill doc and files.
3. State the plan in 2–3 sentences before editing.

## Auto-Compaction Preservation

When context compacts, preserve: files being edited, error tracebacks, architecture decisions,
task description, user constraints. Drop: general conversation, acknowledgements, completed steps.
