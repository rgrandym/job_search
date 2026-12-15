// Mirrors the backend Pydantic models (src/jobs/models.py, src/services/*). Keep in sync.

export type WorkArrangement = "remote" | "hybrid" | "onsite";
export type Provider = "anthropic" | "openai" | "openrouter" | "codex" | "claude_code";
export type Effort = "low" | "medium" | "high" | "xhigh" | "max";

export interface ModelInfo {
  id: string;
  name: string;
  group: string;
  context_length: number | null;
  input_price: number | null;
  output_price: number | null;
  tools: boolean | null;
  structured: boolean | null;
  note: string | null;
}

export interface CodexStatus {
  installed: boolean;
  logged_in: boolean;
  path: string | null;
  message: string;
}

export interface ClaudeCodeStatus extends CodexStatus {
  subscription: string | null;
}

/** One plan window ("5h", "7d"), the same shape for every provider (backend `usage.UsageWindow`). */
export interface PlanWindow {
  name: string;
  /** null: the plan did not say (Claude reports it only near the limit). */
  used_percent: number | null;
  resets_at: number | null;
  status: string | null;
  /** This app's tokens (input + output) inside the window so far. */
  tokens: number | null;
  /** What those calls would cost at API prices (USD); null when no call stated it. */
  cost?: number | null;
}

export interface PlanWindows {
  windows: PlanWindow[];
  updated_at: number | null;
  note: string;
}

export interface SpendRow {
  provider: string;
  model: string;
  calls: number;
  input_tokens: number;
  output_tokens: number;
  estimated: boolean;
}

/** A model on a provider at an effort (backend `connections.Route`). */
export interface ModelRoute {
  provider: Provider;
  model: string;
  effort: string | null;
}

/** Who serves a task now, and who takes over when its plan is spent. */
export interface RoleView {
  role: "quality" | "screening" | "profile" | "cv" | "letter";
  label: string;
  configured: ModelRoute;
  replacement: ModelRoute | null;
  /** The configured plan is spent and the replacement serves. */
  switched: boolean;
}

/** One Claude account: a Claude Code folder, in the order calls use them (backend
 *  `connections.ClaudeAccountView`). */
export interface ClaudeAccount {
  id: string;
  label: string;
  /** null: the Claude Code CLI's default sign-in (~/.claude). */
  config_dir: string | null;
  signed_in: boolean;
  /** Who the folder is signed in as. */
  email: string | null;
  subscription: string | null;
  message: string;
  /** Signed in from the app: saved until signed out or Claude refuses the token. */
  lasting: boolean;
  /** When that sign-in was made (epoch seconds). */
  token_saved_at: number | null;
  /** Calls run on this account now. */
  active: boolean;
  /** An earlier account signed in as the same person (so this one adds no usage). */
  same_as: string | null;
  windows: PlanWindows | null;
  exhausted_until: number | null;
}

/** A Claude Code folder on this computer that is not one of the app's accounts yet. */
export interface FoundFolder {
  folder: string;
  signed_in: boolean;
  email: string | null;
  subscription: string | null;
}

/** `GET /api/claude-code/accounts`: the accounts and Claude folders not added yet. */
export interface ClaudeAccountsView {
  accounts: ClaudeAccount[];
  found: FoundFolder[];
}

/** A CLI sign-in just started (backend `signin.SignInStart`). */
export interface SignInStart {
  started: boolean;
  /** The provider's sign-in page, as the CLI printed it. */
  url: string | null;
  /** The CLI says it opened the browser itself. */
  opened: boolean;
  /** The page ends on a code to paste back (Claude). */
  needs_code: boolean;
}

export interface Connection {
  id: Provider;
  label: string;
  billing: "plan" | "key";
  ready: boolean;
  roles: string[];
  windows: PlanWindows | null;
  exhausted_until: number | null;
  spend_today: SpendRow[];
  cost_today: number | null;
  cost_month: number | null;
  /** Claude Code only: each Claude account. */
  accounts: ClaudeAccount[];
}

/** `GET /api/connections`: every model connection in one view. */
export interface ConnectionsView {
  connections: Connection[];
  roles: RoleView[];
  on_limit: OnLimit;
  handover_threshold: number;
  updated_at: number;
}

export type OnLimit = "switch" | "ask";

/** A plan ran out with work left undone: stop, continue on `replacement`, or wait. */
export interface PlanLimit {
  role: RoleView["role"];
  label: string;
  configured: ModelRoute;
  resets_at: number;
  replacement: ModelRoute | null;
}

/** Company job-board discovery (backend `company_discovery.DiscoveryStatus`). */
export interface CompanyBoardsStatus {
  directory: string;
  running: boolean;
  message: string;
  companies: number;
  checked: number;
  /** Companies not checked yet; -1 = the directory has never been read. */
  unchecked: number;
  stale: number;
  boards: number;
  by_ats: Record<string, number>;
  updated_on: string | null;
  error: string | null;
}

export interface SearchQuery {
  titles: string[];
  keywords: string[];
  locations: string[];
  /** Country to search in (e.g. "United Kingdom"); cities in `locations` are within it. */
  country?: string | null;
  distance_miles: number | null;
  salary_min: number | null;
  salary_max: number | null;
  /** Optional hard limits on the advertised job level; null means no level filter. */
  seniority_min?: number | null;
  seniority_max?: number | null;
  work_arrangements: WorkArrangement[];
  /** Also search the whole country for remote postings, whatever the radius, and never
   *  exclude one for its arrangement. */
  include_remote?: boolean;
  /** Countries a remote posting may be done from, several allowed; empty = any country. */
  remote_countries?: string[];
  /** Only postings from the last N days (1 = 24 h); null = any time. Undated postings are kept. */
  posted_within_days?: number | null;
  sources: string[];
  /** Company job boards (`BoardView.key`) switched off for searches. */
  exclude_boards?: string[];
  limit?: number;
}

export type SourceCategory = "job_boards" | "company" | "alerts";

/** A selectable source and its UI group (backend `fetcher.SOURCE_CATALOG`). */
export interface SourceInfo {
  name: string;
  label: string;
  category: SourceCategory;
  note: string;
}

/** One company job board (several companies can share one). */
/** A company job feed on the watch-list (backend `companies.CompanyBoard`); `origin` is
 * absent for companies the user added by hand. */
export interface CompanyBoard {
  name: string;
  ats: string;
  token?: string | null;
  url?: string | null;
  origin?: string | null;
}

export interface BoardView {
  key: string;
  ats: string;
  companies: string[];
}

export interface JobPosting {
  id: string;
  title: string;
  company: string;
  location: string | null;
  work_arrangement: WorkArrangement;
  description: string;
  required_skills: string[];
  preferred_skills: string[];
  salary_range: string | null;
  salary_min: number | null;
  salary_max: number | null;
  /** The board may have estimated the salary; it is shown but never filtered on. */
  salary_maybe_estimated?: boolean;
  url: string | null;
  posted_at: string | null;
  /** Last day to apply, when the source states one. Closed postings are excluded. */
  closes_at?: string | null;
  /** The stated town against the search radius (place lookup); null: unchecked or not placeable. */
  area_check?: "inside" | "outside" | "abroad" | null;
  /** Miles from the nearest searched place to the stated town. */
  distance_miles?: number | null;
  source: string;
}

export interface OneJobQuery {
  title: string;
  company: string;
  job_id: string;
  keywords: string;
  description: string;
  posted_at: string | null;
  url: string;
}

export interface OneJobResults {
  jobs: JobPosting[];
  errors: Record<string, string>;
}

export interface ScoreBreakdown {
  title: number;
  skills: number;
  experience: number;
  location: number;
  semantic: number;
  total: number;
  matched_skills: string[];
  missing_required_skills: string[];
  notes: string[];
  metrics_used: string[];
}

/** Points per dimension; maxima in FIT_WEIGHTS (they sum to the 0-100 fit score). */
export interface FitDimensions {
  function: number;
  domain: number;
  seniority: number;
  leadership: number;
  sector: number;
  practicality: number;
}

/** The matcher's level (0-4) per dimension; code turns levels into points. */
export type FitRatings = Record<keyof FitDimensions, number>;

export interface JobVerdict {
  job_id: string;
  /** null for searches made before levels were introduced. */
  ratings?: FitRatings | null;
  dimensions: FitDimensions;
  /** A match or near the threshold, so a second independent assessment was averaged in. */
  reviewed?: boolean;
  /** Judged in an earlier search (same posting, profile and model): the same verdict again. */
  from_memory?: boolean;
  fit_summary: string;
  reasons: string[];
  transferable: string[];
  gaps: string[];
  essential_unmet: string[];
  unknowns: string[];
  dealbreakers: string[];
  fit_score: number;
  band: "exceptional" | "very_strong" | "strong" | "stretch" | "weak";
  priority: "apply_now" | "worth_applying" | "consider" | "low";
  match: boolean;
  /** Within 5 points of the threshold (after the second opinion, if any). */
  borderline: boolean;
  cap_reason: string | null;
  /** False: too little posting text to check its requirements (fetch or paste it). */
  requirements_checked: boolean;
  /** "provider:model" that judged it (the other plan's when its own was spent). */
  model?: string;
  /** Fit with the career intent (never changes the score; "against" caps priority). */
  alignment?: Alignment;
  alignment_note?: string;
}

export type Alignment = "against" | "neutral" | "aligned";

/** new: first seen in this search · open: seen before · applied · na: ruled out by the user. */
export type JobStatus = "new" | "open" | "applied" | "na";

/** How an application went (backend `OutcomeStage`). */
export type OutcomeStage =
  | "screening"
  | "interview"
  | "final_round"
  | "offer"
  | "accepted"
  | "rejected"
  | "no_response"
  | "withdrawn";

/** Where the user stands with a job across searches (backend `JobTracking`). */
export interface JobTracking {
  status: JobStatus;
  /** The user's own note; the app never rewrites it. */
  note: string;
  first_seen: string;
  applied_at: string | null;
  cv_file: string | null;
  /** An application to another role at the same employer. */
  related: string | null;
  /** The user's reason it was (or was not) suitable. */
  reason?: string;
  stage?: OutcomeStage | null;
}

export interface MatchResult {
  job: JobPosting;
  excluded: boolean;
  exclusion_reasons: string[];
  similarity: number | null;
  score: ScoreBreakdown | null;
  verdict: JobVerdict | null;
  passed: boolean;
  tracking?: JobTracking | null;
  /** Role family whose search found it. */
  family?: string | null;
  /** Eligibility points to check (language level, right to work, clearance), with evidence. */
  flags?: string[];
}

/** A job the user saved from a search (backend `SavedJob`); tracking is read live. */
export interface SavedJob {
  result: MatchResult;
  saved_at: string;
}

/** A role in the applications register (backend `tracker.TrackedJob`). */
export interface TrackedJob {
  id: string;
  title: string;
  company: string;
  location: string | null;
  url: string | null;
  job_id: string | null;
  source: string;
  /** Stored status: "seen" jobs show as New/Open in results. */
  status: "seen" | "applied" | "na";
  note: string;
  first_seen: string;
  last_seen: string;
  applied_at: string | null;
  /** The user deleted it from a search's results (ISO date); later searches set it aside. */
  removed_at?: string | null;
  cv_file: string | null;
  reason?: string;
  stage?: OutcomeStage | null;
  stages?: { stage: OutcomeStage; at: string }[];
  fit_score?: number | null;
  family?: string | null;
  /** Posting snapshots retained for document regeneration. */
  document_postings?: Record<string, JobPosting>;
  /** Posting and match details retained when this application was recorded. */
  application_result?: MatchResult | null;
}

/** Read-only outcome review (backend `calibration.OutcomeReview`). */
export interface OutcomePattern {
  kind: "dismissal_reason" | "dismissed_family" | "family_outcome";
  label: string;
  count: number;
  examples: string[];
  suggestion: string;
}

export interface OutcomeReview {
  applications: number;
  by_stage: Record<string, number>;
  high_fit_dismissals: number;
  patterns: OutcomePattern[];
  quiet: string[];
}

/** Your own call on a job (backend `labels.UserLabel`): measures the models, never filters. */
export type UserLabel = "yes" | "maybe" | "no";

/** One model setup's verdicts against your labels (backend `labels.SetupAgreement`). */
export interface SetupAgreement {
  models: string;
  yes: number;
  no: number;
  kept_yes: number;
  passed_no: number;
  agreement: number | null;
  ranking: number | null;
  misses: string[];
  false_accepts: string[];
}

/** Two setups on the same labelled jobs (backend `labels.HeadToHead`). */
export interface HeadToHead {
  first: SetupAgreement;
  second: SetupAgreement;
  shared: number;
  split: string[];
}

/** Backend `learning.Kind`: what a preference learned from your labels changes. */
export type PreferenceKind =
  | "requirement_gap"
  | "seniority_floor"
  | "not_a_fit"
  | "target_role"
  | "transferable_strength"
  | "adjacent_family";

/** Backend `learning.LearnedPreference`. */
export interface LearnedPreference {
  id: string;
  kind: PreferenceKind;
  text: string;
  /** The model's wording, when you reworded it before accepting. */
  proposed: string;
  rationale: string;
  label_ids: string[];
  family: RoleFamily | null;
  status: "pending" | "accepted" | "rejected";
  /** Accepted automatically from new labels or applied / N/A reasons. */
  auto: boolean;
  created_at: string;
  decided_at: string | null;
}

/** Backend `learning.LearningState`. */
export interface LearningState {
  pending: LearnedPreference[];
  accepted: LearnedPreference[];
  rejected: number;
  set_aside: string[];
}

/** Backend `labels.LabelReview`. */
export interface LabelReview {
  total: number;
  yes: number;
  maybe: number;
  no: number;
  target_total: number;
  target_each: number;
  ready: boolean;
  setups: SetupAgreement[];
  head_to_head: HeadToHead[];
  by_job: Record<string, UserLabel>;
}

/** Role-family results over the logged searches (backend `history.FamilyYield`). */
export interface FamilyYield {
  family: string;
  tier: string;
  searches: number;
  found: number;
  matches: number;
  /** false: no match after 3 searches; null: too early to tell. */
  landing: boolean | null;
}

/** Postings and true matches one source produced over the logged searches. */
export interface SourceYield {
  source: string;
  searches: number;
  found: number;
  matches: number;
  last_match: string | null;
}

export interface SkillEvidence {
  skill: string;
  level: "expert" | "proficient" | "familiar";
  evidence: string;
  /** current: present role · recent: about five years · earlier ("" on older profiles). */
  recency?: "current" | "recent" | "earlier" | "";
}

/** How a capability could carry the candidate into other fields (backend `ExpansionRoute`). */
export interface ExpansionRoute {
  capability: string;
  opens: string[];
  evidence: string[];
  missing: string;
  bridge: string;
}

export type FamilyTier = "core" | "progression" | "adjacent";

/** A group of equivalent roles to search, with the CV evidence that makes it realistic. */
export interface RoleFamily {
  name: string;
  tier: FamilyTier;
  titles: string[];
  domain_terms: string[];
  /** Master CV ids (bullets, roles, projects) proving the work transfers. */
  evidence: string[];
  gap: string;
  rationale: string;
  /** How to present the candidate for these roles. */
  positioning?: string;
  /** The user asked to explore this area (career intent). */
  requested: boolean;
  /** Set by code: why it is not searched. */
  rejected: string | null;
}

export type LanguageLevel = "basic" | "conversational" | "professional" | "native";

export interface LanguageSkill {
  language: string;
  level: LanguageLevel;
}

/** What the user wants from the next role, kept apart from CV facts (backend `SearchIntent`). */
export interface SearchIntent {
  direction: string;
  energising_work: string[];
  avoid_work: string[];
  target_areas: string[];
  preferred_sectors: string[];
  avoided_sectors: string[];
  organisation_types: string[];
  soft_dealbreakers: string[];
  languages: LanguageSkill[];
  eligibility: string[];
  updated_at: string | null;
}

/** A proposed Master CV addition waiting for the user (backend `enrichment.QueuedEvidence`). */
export interface QueuedEvidence {
  id: string;
  owner: string;
  source: string;
  kind: "skill" | "certification" | "project" | "bullet";
  text: string;
  name: string | null;
  attach_to: string | null;
  quote: string;
  confidence: "high" | "medium" | "low";
  status: "pending" | "accepted" | "rejected";
  created_at: string;
}

/** What an ATS reads from the exported .docx. */
export interface ATSReport {
  words: number;
  est_pages: number;
  contact_missing: string[];
  keyword_coverage: number;
  missing_keywords: string[];
  warnings: string[];
}

export interface TailoredCVView {
  id: string;
  job_id: string;
  job_title: string;
  job_company: string;
  /** The library CV it was tailored from ("master": the structured Master CV). */
  cv_id: string;
  /** "V1 · Automatic", "V2 · Level: more senior" … numbered per job (backend `cv_versions.labels`). */
  label: string;
  /** The choices it was tailored with (null: imported or made before they were kept). */
  settings: TailoringSettings | null;
  created_at: string;
  updated_at: string;
  template: string;
  download_url: string;
  cv: {
    basics: { name: string; headline: string | null; summary: string | null; email: string | null; phone: string | null; location: string | null };
    experience: { id: string; title: string; company: string; start: string; end: string | null; bullets: { id: string; text: string }[] }[];
    skills: { category: string; items: string[] }[];
    education: { institution: string; degree: string; field: string | null }[];
    certifications: { name: string; issuer: string | null }[];
    projects: { id: string; name: string; description: string; skills: string[] }[];
    languages: string[];
  };
  original_headline: string | null;
  headline_options: string[];
  ats: ATSReport | null;
  source_ats_keyword_coverage: number | null;
  reviewed: boolean;
  imported: boolean;
  /** The clean final version (all black, nothing pending), once written; null after any edit. */
  final_url: string | null;
  /** What the final version left out, and its ATS read-back warnings. */
  final_notes: string[];
  /** What tailoring did; kept with the draft (null for an imported Word CV). */
  report: TailorReport | null;
}

/** A red proposal of an optimised CV (backend `ReviewAddition`). enrichment: words added inside
 * the bullet `anchor_id`; rewording: that bullet in the job's terms; metric: a question for that bullet's number; experience: a new
 * bullet after it; skill: into `skill_group`; summary: one sentence; headline: one option. */
export interface ReviewAddition {
  id: string;
  kind: "skill" | "experience" | "enrichment" | "rewording" | "metric" | "summary" | "headline";
  text: string;
  role_id: string | null;
  anchor_id?: string | null;
  skill_group?: string | null;
  requirement: string;
  background_quote: string;
  job_quote: string;
  reason: string;
  /** What makes it typical for the role (title, employer, sector, documented work). */
  basis?: string;
  /** likely: such a role routinely involves it; possible: plausible but less certain. */
  likelihood?: "likely" | "possible";
  status: "pending" | "confirmed" | "deleted";
  /** enrichment, metric: the bullet as it was. */
  original_text?: string;
}

/** A shorter version of lines, shown in red below them; only the user applies it (backend
 * `CompressionProposal`). */
export interface CompressionProposal {
  id: string;
  kind: "tighten" | "merge_bullets" | "merge_roles" | "condense_role" | "shorter_role" | "trim_skills";
  role_ids: string[];
  source_ids: string[];
  bullets: string[];
  removed: string[];
  reason: string;
  /** merge_roles: the merged entry's heading, every institution with its dates. */
  heading: string;
  /** trim_skills: the skills line's category (`bullets` are the skills it keeps). */
  category?: string;
  /** Applied (optimised mode's default): the replaced lines' text, or the line's skills. */
  before?: string[];
  /** Applied shorter_role: the replaced lines' ids. */
  before_ids?: string[];
  status: "pending" | "applied" | "rejected";
}

export type MatchClass = "direct" | "transferable" | "adjacent" | "needs_confirmation" | "not_evidenced";

/** One job requirement and the CV evidence for it (backend `RequirementEvidence`). */
export interface RequirementEvidence {
  requirement: string;
  priority: "essential" | "desirable";
  importance: "key" | "supporting";
  match: MatchClass;
  evidence: string[];
  note: string;
}

/** How the CV presents the candidate for this job (backend `Positioning`). */
export interface Positioning {
  thesis: string;
  differentiators: string[];
  transfer: string;
  level: string;
}

export type FitDimension = "function" | "domain" | "seniority" | "leadership" | "sector" | "practicality";

/** A requirement the draft shows only with its proposals in place (backend `ProposalGain`). */
export interface ProposalGain {
  requirement: string;
  /** The proposal whose wording the reader quoted; null: another line of the CV. */
  addition_id: string | null;
  quote: string;
}

/** An optimised draft read again with its pending proposals in place, in the same pass.
 * Hypothetical: what confirming them would show (backend `ProjectedFit`). */
export interface ProjectedFit {
  confirmed: number;
  projected: number;
  proposals: number;
  /** before = the draft as it is, after = with the proposals. */
  dimensions: { name: FitDimension; before: number; after: number }[];
  requirements_total: number;
  requirements_confirmed: number;
  requirements_projected: number;
  gained: ProposalGain[];
  lost: string[];
  /** Proposal ids behind no newly shown requirement. */
  no_effect: string[];
  keywords_confirmed: number;
  keywords_projected: number;
  /** Job terms only the proposals name: what an ATS or recruiter search would now find. */
  keywords_added: string[];
  /** ATS match (keywords and requirements shown) of the draft as it is, and with proposals. */
  ats_confirmed?: number;
  ats_projected?: number;
  impression: string;
}

/** The original and the tailored CV read for the same job (backend `FitComparison`). */
export interface FitComparison {
  before: number;
  after: number;
  search_anchored?: boolean;
  dimensions: { name: FitDimension; before: number; after: number }[];
  requirements_total: number;
  requirements_before: number;
  requirements_after: number;
  keywords_before: number;
  keywords_after: number;
  first_page_before: number;
  first_page_after: number;
  impression_before: string;
  impression_after: string;
  worse: string[];
  /** ATS match: the share of job keywords and requirements shown, 0-100. */
  ats_before?: number;
  ats_after?: number;
  requirements_missing?: string[];
  if_confirmed?: ProjectedFit | null;
}

/** A job keyword used for what a CV bullet shows in its own words (checked by code). */
export interface TermBridge {
  term: string;
  source_id: string;
  quote: string;
  requirement: string;
}

export type Audience = "auto" | "industry" | "academic";

/** The choices one tailored CV was written with (backend `TailoringSettings`). */
export interface TailoringSettings {
  template: string;
  emphasis: string;
  level: string;
  length: string;
  audience: string;
  mode?: "standard" | "optimised";
}

/** One area of a tailored version against its original (backend `AreaChange`). */
export interface AreaChange {
  area: string;
  before: string;
  after: string;
  change: "better" | "worse" | "same";
}

/** One CV read for the job beside the others (backend `VersionReading`). */
export interface VersionReading {
  id: string;
  kind: "original" | "tailored";
  label: string;
  baseline_id: string | null;
  created_at: string | null;
  filename: string | null;
  settings: TailoringSettings | null;
  score: number;
  /** before = its original's rating, after = this CV's (the same for an original). */
  dimensions: { name: FitDimension; before: number; after: number }[];
  /** 1-based numbers into `VersionComparison.requirements`. */
  requirements_shown: number[];
  keywords_found: string[];
  keyword_coverage: number;
  first_page_coverage: number;
  impression: string;
  words: number;
  rejected_changes: number;
  left_out: number;
  /** Lines whose wording tailoring changed. */
  rewritten: number;
  areas: AreaChange[];
  /** Dimension -> the CV line behind its rating (checked to be in this CV). */
  evidence: Record<string, string>;
  /** Requirement number -> the CV line that shows it (checked). */
  requirement_quotes: Record<string, string>;
  /** Against its original, by fixed margins ("" for an original). */
  verdict: "better" | "worse" | "mixed" | "same" | "";
  verdict_reason: string;
  if_confirmed?: ProjectedFit | null;
}

/** Two versions that differ in one setting only: what that setting changed (backend `SettingEffect`). */
export interface SettingEffect {
  setting: string;
  from_id: string;
  to_id: string;
  from_value: string;
  to_value: string;
  score_change: number;
  requirements_change: number;
  keyword_change: number;
  dimensions: { name: FitDimension; before: number; after: number }[];
  effect: "clear" | "none";
  text: string;
}

/** A job's CV versions and originals read side by side (backend `VersionComparison`). */
export interface VersionComparison {
  job_id: string;
  job_title: string;
  job_company: string;
  search_fit_score?: number | null;
  search_fit_note?: string;
  created_at: string;
  requirements: string[];
  keywords: string[];
  readings: VersionReading[];
  best_id: string | null;
  summary: string;
  setting_effects: SettingEffect[];
  /** Independent readings per CV; the median counts. */
  reads: number;
  /** Score points below which two CVs read the same. */
  margin: number;
}

/** What tailoring did, shown under the job: coverage, keywords, headlines, rejections. */
/** One job term the deterministic screening score looks for (backend `TermCheck`). */
export interface TermCheck {
  term: string;
  weight: number;
  found: boolean;
}

/** A deterministic screening (ATS) score of one CV's text (backend `ScreeningScore`). */
export interface ScreeningScore {
  score: number;
  grade: string;
  keywords: TermCheck[];
  title: string;
  title_match: number;
  education: TermCheck[];
  soft_skills: TermCheck[];
  points: Record<string, number>;
}

/** How easily a person reads a CV (backend `cv/readability.py`): computed by code. */
export interface ReadabilityScore {
  score: number;
  grade: string;
  /** What to fix, most points first. */
  notes: string[];
  words: number;
  bullets: number;
}

/** What to fix in the selected CV before tailoring from it (backend `services/cv_health.py`). */
export interface CVHealth {
  cv_name: string;
  /** The Word file used as the design (null: tailored CVs use the classic template). */
  word_file: string | null;
  /** What an ATS parser may miss or misread in the Word file. */
  design: string[];
  /** What the CV's facts leave out (tailoring cannot add these). */
  knowledge: string[];
  readability: ReadabilityScore;
}

export interface Readability {
  before: ReadabilityScore;
  after: ReadabilityScore;
}

/** The original, the tailored CV and, with red proposals, the CV with all confirmed. */
export interface Screening {
  before: ScreeningScore;
  after: ScreeningScore;
  if_confirmed: ScreeningScore | null;
}

export interface TailorReport {
  document_id: string;
  headline: string | null;
  headline_options: string[];
  download_url: string;
  keyword_coverage: number;
  missing_keywords: string[];
  restored_keywords: string[];
  critique: string[];
  ats: ATSReport | null;
  source_ats_keyword_coverage: number | null;
  trim: { allowed: boolean; reason: string } | null;
  left_out: string[];
  document_notes: string[];
  positioning?: Positioning | null;
  requirements?: RequirementEvidence[];
  role_skills?: string[];
  /** The checked "Key strengths" lines under the summary. */
  key_strengths?: string[];
  skills_to_confirm?: { skill: string; background_quote: string; reason: string }[];
  review_additions?: ReviewAddition[];
  compressions?: CompressionProposal[];
  /** Standard mode: lines that could be merged or tightened (advice; nothing is changed). */
  length_notes?: string[];
  term_bridges?: TermBridge[];
  /** What the score-driven revision did, if it ran. */
  revision?: string;
  academic?: boolean;
  fit_check?: FitComparison | null;
  screening?: Screening | null;
  readability?: Readability | null;
  rejected: number;
  rejections: { source_id: string; reason: string | null }[];
}

/** What the candidate's publications (and patents, grants, talks, awards) show employers. */
export interface PublicationRecord {
  count: number;
  lead_author: number;
  years: string;
  themes: string[];
  notable: string[];
  other_outputs: string[];
  signals: string[];
  summary: string;
}

export interface ProfileSummary {
  headline: string;
  seniority: string;
  years_experience: number;
  /** What sets the level (autonomy, authority, people led, reach), with CV ids. */
  seniority_evidence?: string[];
  /** 2-3 sentences a recruiter would remember. */
  pitch?: string;
  core_expertise: string[];
  key_skills: SkillEvidence[];
  domains: string[];
  leadership: string[];
  qualifications: string[];
  achievements: string[];
  transferable_strengths: string[];
  /** Every capability the CV evidences (technical, delivery, leadership, commercial, communication). */
  capabilities: string[];
  /** Where the strongest capabilities could lead. */
  expansion?: ExpansionRoute[];
  publications?: PublicationRecord | null;
  target_roles: string[];
  stretch_roles: string[];
  not_a_fit: string[];
  search_keywords: string[];
  summary: string;
  role_families?: RoleFamily[];
}

export interface ProfileRecord {
  key: string;
  cv_fingerprint: string;
  cv_id: string | null;
  /** File name of the CV the profile was built from. */
  cv_name: string | null;
  /** The CV was edited after this profile was built; it is only rebuilt when the user asks. */
  cv_changed?: boolean;
  /** The career intent changed after this profile was built. */
  intent_changed?: boolean;
  role_family: string;
  created_at: string;
  summary: ProfileSummary;
  edited: boolean;
  updated_at: string | null;
}

export interface ProgressEvent {
  stage: string;
  message: string;
  source?: string;
  status?: string;
  done?: number;
  total?: number;
  /** "review" = the second opinions, a live row of their own after the first pass. */
  phase?: string;
  at: number;
}

export type ModelUsageEvent = Extract<ChatEvent, { type: "model_usage" }>;

/** Live progress of a profile build or a document being written (`GET /api/progress/{id}`). */
export interface TaskProgress {
  id: string;
  title: string;
  step: string;
  done: number;
  total: number;
  started_at: number;
  step_started_at: number;
  updated_at: number;
  /** The model call in flight, e.g. "CV tailoring (claude-opus-5-5)". */
  waiting_on: string | null;
  waiting_since: number | null;
  completed: string[];
  /** Model calls finished so far and their tokens (input includes cache reads and writes). */
  calls: number;
  input_tokens: number;
  output_tokens: number;
  /** Some calls only had an estimate. */
  tokens_estimated: boolean;
  finished: boolean;
  error: string | null;
  /** Server clock at snapshot time (seconds), for elapsed times. */
  now: number;
}

/** Sent by a search stream after a few quiet seconds: the server is alive and waiting on this. */
export interface Heartbeat {
  waiting_on: string | null;
  waiting_s?: number;
  at: number;
}

export type SearchStreamEvent =
  | ({ type: "search_progress" } & Omit<ProgressEvent, "at">)
  | ({ type: "heartbeat" } & Omit<Heartbeat, "at">)
  | ModelUsageEvent
  | { type: "search_results"; outcome: SearchOutcome }
  | { type: "error"; message: string };

export interface MatchReport {
  threshold: number;
  matches: MatchResult[];
  /** Would match on what could be read, but the full posting (its requirements) was not read yet. */
  to_check?: MatchResult[];
  below_threshold: MatchResult[];
  excluded: MatchResult[];
  /** Already applied for: set aside before screening, never ranked. */
  applied?: MatchResult[];
  /** Marked N/A by the user: set aside before screening. */
  dismissed?: MatchResult[];
  not_retrieved: string[];
  screened: boolean;
  summary: ProfileSummary | null;
}

export interface SourceReport {
  name: string;
  status: "used" | "failed" | "skipped";
  fetched: number;
  detail: string | null;
}

/** A past search as listed in the history (results are loaded on open). */
export interface HistoryItem {
  id: string;
  created_at: string;
  label: string;
  query: SearchQuery;
  fetched: number;
  matches: number;
  screened: boolean;
  /** Provider, models and efforts (when the AI matcher ran). */
  models: string | null;
}

export interface SearchOutcome {
  report: MatchReport;
  fetched: number;
  alert_only: boolean;
  sources: SourceReport[];
  cv_titles: string[];
  errors: Record<string, string>;
  skipped_sources: Record<string, string>;
  summary_from_memory: boolean | null;
  smart_unavailable: string | null;
  seconds: number;
  /** The user stopped the search; what was done is kept. */
  cancelled: boolean;
  /** Shortlisted jobs not judged yet (stopped or failed batches): Continue judges them. */
  unscreened: number;
  history_id: string | null;
  /** A plan ran out with jobs left unjudged: stop, switch or wait. */
  limit?: PlanLimit | null;
  /** Tasks the other plan took over because their own plan was spent. */
  handovers?: string[];
  /** The progress lines, with seconds since the start (saved with the search). */
  progress_log?: string[];
  /** Role families searched: name -> tier. */
  families?: Record<string, FamilyTier>;
}

export interface LLMView {
  provider: Provider;
  /** CV and letters, second opinions, the assistant. */
  quality_model: string;
  /** First-pass job matching. */
  screening_model: string;
  quality_effort: Effort;
  screening_effort: Effort;
  /** The profile summary; empty means the quality model (and its effort) builds it. */
  profile_model: string;
  profile_effort: Effort;
  /** The profile model's own provider (null: `provider`). Used only with a profile model. */
  profile_provider: Provider | null;
  /** Tailored CVs ("": the quality model). */
  cv_model: string;
  cv_effort: Effort;
  /** The CV model's own provider (null: `provider`). Used only with a CV model. */
  cv_provider: Provider | null;
  /** Cover letters ("": the CV model, else the quality model). */
  letter_model: string;
  letter_effort: Effort;
  /** The letter model's own provider (null: `provider`). Used only with a letter model. */
  letter_provider: Provider | null;
  /** A spent plan: switch to the other plan's equivalent model, or ask. */
  on_limit: OnLimit;
  /** Warn before a search once a plan window is this % used. */
  handover_threshold: number;
  /** Model id -> replacement on the other plan (overrides the automatic choice). */
  fallback_models: Record<string, string>;
  key_set: boolean;
  ready: boolean;
  /** Credentials available for the provider that builds the profile. */
  profile_ready: boolean;
  /** Credentials available for the providers that write CVs and letters. */
  cv_ready: boolean;
  letter_ready: boolean;
}

export interface CVAsset {
  id: string;
  filename: string;
  size: number;
  kind: "master" | "uploaded" | "generated";
  parsed: boolean;
  selected: boolean;
}

export interface MasterCV {
  schema_version: string;
  basics: {
    name: string;
    headline: string | null;
    email: string | null;
    phone: string | null;
    location: string | null;
    links: { label: string; url: string }[];
    summary: string | null;
  };
  experience: {
    id: string;
    company: string;
    title: string;
    location: string | null;
    start: string;
    end: string | null;
    bullets: { id: string; text: string; skills: string[]; metrics: string[] }[];
  }[];
  education: {
    institution: string;
    degree: string;
    field: string | null;
    start: string | null;
    end: string | null;
    details: string[];
  }[];
  skills: { category: string; items: string[] }[];
  certifications: { name: string; issuer: string | null; year: number | null }[];
  projects: { id: string; name: string; description: string; skills: string[]; url: string | null }[];
  languages: string[];
  preferences: {
    target_titles: string[];
    locations: string[];
    work_arrangements: WorkArrangement[];
    willing_to_relocate: boolean;
    min_salary: number | null;
  };
}

/** A cover-letter paragraph a check questions (backend `LetterFlag`). */
export interface LetterFlag {
  /** 0-based index into the paragraphs. */
  paragraph: number;
  reason: string;
}

/** How well a letter makes the case, computed by code (backend `cover_letter.score_letter`). */
export interface LetterScore {
  score: number;
  grade: string;
  /** What to improve, most points first. */
  notes: string[];
  words: number;
  terms: string[];
}

export interface CoverLetterView {
  id: string;
  /** Null for letters written before the score existed. */
  score?: LetterScore | null;
  /** The job it was written for ("" for older letters). */
  job_id: string;
  /** Paragraphs a check questions (red in Word and here) until edited or kept as written. */
  flags: LetterFlag[];
  /** Letter-level issues for the user to review (structure, length). */
  notes: string[];
  title: string;
  company: string;
  candidate_name: string;
  created_at: string;
  updated_at: string;
  filename: string;
  greeting: string;
  paragraphs: string[];
  closing: string;
  docx_url: string;
  txt_url: string;
}

export interface AppState {
  llm: LLMView;
  cv: { name: string; headline: string | null; roles: number; skills: number } | null;
  cv_files: { available: CVAsset[]; selected: string | null };
  sources: { available: string[]; skipped: Record<string, string>; catalog: SourceInfo[] };
  defaults: { threshold: number };
}

/** Events streamed over /api/ws/chat. */
export type ChatEvent =
  | { type: "session"; session_id: string; history: { role: "user" | "assistant"; text: string }[] }
  | { type: "agent_status"; agent: string; depth: number; status: string }
  | {
      type: "model_usage";
      agent: string;
      depth: number;
      model: string;
      provider?: Provider;
      input_tokens: number;
      output_tokens: number;
      estimated: boolean;
      purpose: string;
      /** "provider:model" whose spent plan handed this call over. */
      switched_from?: string | null;
    }
  | { type: "agent_message"; agent: string; depth: number; text: string; final: boolean }
  | { type: "tool_call"; agent: string; depth: number; id: string; tool: string; args: Record<string, unknown> }
  | { type: "tool_result"; agent: string; depth: number; id: string; tool: string; ok: boolean; preview: string }
  | { type: "cv_updated"; reason: string }
  | { type: "profile_updated"; key: string; reason: string }
  | { type: "intent_updated"; intent: SearchIntent; changes: string[] }
  | { type: "evidence_proposed"; count: number }
  | { type: "search_progress"; stage: string; message: string }
  | { type: "search_filters_updated"; query: SearchQuery }
  | { type: "search_results"; outcome: SearchOutcome }
  | { type: "saved_updated"; count: number }
  | { type: "tracking_updated"; job_id: string; tracking: JobTracking }
  | { type: "tracker_updated" }
  | { type: "label_updated"; job_id: string; label: "yes" | "maybe" | "no" | null }
  | { type: "documents_updated"; job_id?: string }
  | { type: "cv_selected"; id: string }
  | { type: "learning_updated" }
  | { type: "companies_updated" }
  | { type: "history_updated" }
  | { type: "result_removed"; job_id: string }
  | { type: "models_updated" }
  | { type: "handover"; from: { provider: Provider; model: string }; to: { provider: Provider; model: string }; reason: string }
  | {
      type: "limit_reached";
      provider: Provider;
      model: string;
      resets_at: number;
      replacement: { provider: Provider; model: string } | null;
      /** The message the turn was answering, to send again. */
      text: string;
    }
  | { type: "done"; tokens: { input: number; output: number }; cancelled?: boolean }
  | { type: "error"; message: string };
