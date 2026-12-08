import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { UseQueryResult } from "@tanstack/react-query";
import { AlertTriangle, ArrowRightLeft, Bookmark, BookmarkX, BrainCircuit, ClipboardList, Download, FileText, History, ListChecks, Loader2, Mail, Play, RotateCw, Square, X } from "lucide-react";
import { api } from "../lib/api";
import { isAdjacentPossibility, reviewScore, type ResultTab } from "../lib/resultGroups";
import { syncLists } from "../lib/queryClient";
import { useGmail } from "../lib/useGmail";
import { useSearchRunner } from "../lib/useSearchRunner";
import { useEffect, useRef, useState } from "react";
import type { MatchResult, SavedJob, SourceReport, TailoredCVView, TrackedJob } from "../lib/types";
import { cn } from "../lib/utils";
import { useActivity } from "../stores/activityStore";
import { usePrefs, type ResultsView } from "../stores/prefsStore";
import { useSearch } from "../stores/searchStore";
import { JobCard } from "./JobCard";
import { LimitOptions } from "./LimitOptions";
import { CoverLettersPanel } from "./CoverLettersPanel";
import { ProgressLog, SearchStatus } from "./ProgressLog";
import { SavedJobs } from "./SavedJobs";
import { AppliedJobs } from "./AppliedJobs";
import { FindInLists, jobsInLists, type FoundJob } from "./FindInLists";
import { TailoredCVPanel } from "./TailoredCVPanel";
import { ProgressBar, STOPPED, TaskError, TaskProgress, useTaskId } from "./TaskProgress";
import { Empty, Resizable } from "./ui";

type Tab = ResultTab;

const TAB_LABEL: Record<Tab, string> = {
  matches: "Matches",
  to_check: "To check",
  adjacent: "Adjacent possibilities",
  below_threshold: "Not selected",
  not_screened: "Not screened",
  excluded: "Excluded",
  dismissed: "Set aside",
};
const TAB_HINT: Partial<Record<Tab, string>> = {
  adjacent: "Roles with transferable evidence that may be worth an application. Check the missing requirements and any dealbreakers before applying",
  to_check:
    "Would match on the title and snippet, but the full posting could not be read yet, so its requirements were not checked. Fetch it, or paste the description",
  not_screened: "Captured jobs outside the screening shortlist. The job_matcher has made no decision about them",
  dismissed: "Jobs you marked N/A, deleted from a search or labelled (reviewed already): set aside before screening, with your reason",
};

const SOURCE_NAMES: Record<string, string> = {
  reed: "Reed",
  cv_library: "CV-Library",
  adzuna: "Adzuna",
  linkedin_search: "LinkedIn",
  totaljobs: "Totaljobs",
  jobs_ac_uk: "jobs.ac.uk",
  nhs_jobs: "NHS Jobs",
  biotechnologyjobs: "Biotechnology Jobs",
  company: "Company sites",
  inbox: "LinkedIn/Indeed inbox",
  linkedin: "LinkedIn alerts",
  indeed: "Indeed alerts",
  gmail_alerts: "Gmail alerts",
  demo: "Demo jobs",
};

/** A failure the user fixes by signing in again, not by retrying. */
const needsSignIn = (src: SourceReport) => src.status === "failed" && /reconnect|sign-in|authori[sz]/i.test(src.detail ?? "");

/** Skipped because the site itself was down (its maintenance page) or is refusing automated
 *  visits for now ("blocked: ..."): nothing is broken, but it is worth searching again once the
 *  site is back, so it keeps the retry button. */
const siteUnavailable = (src: SourceReport) => src.status === "skipped" && /^(site unavailable|blocked)/i.test(src.detail ?? "");
/** The site is refusing automated visits for now: retrying at once will not help. */
const isBlocked = (src: SourceReport) => /^blocked/i.test(src.detail ?? "");

/** What to do about failed sources: reconnect Gmail when its sign-in lapsed, then search only
 *  the failed sources again (their new jobs join these results), or the whole search. */
function FailedSourceActions({
  failed,
  onRetryFailed,
  onRunAgain,
}: {
  failed: SourceReport[];
  onRetryFailed: (() => void) | null;
  onRunAgain: () => void;
}) {
  const gmail = useGmail();
  const gmailLapsed = failed.some((src) => src.name === "gmail_alerts" && needsSignIn(src));
  const blocked = gmailLapsed && !gmail.healthy && failed.length === 1; // retrying cannot help yet
  const refusing = failed.some(isBlocked);
  const what = failed.length === 1 ? (SOURCE_NAMES[failed[0].name] ?? failed[0].name) : `the ${failed.length} sources`;
  return (
    <div className="flex flex-wrap items-center gap-2 pt-1">
      {gmailLapsed && !gmail.healthy && !gmail.waiting && (
        <button className="btn-ghost py-0.5 text-[11px]" onClick={gmail.connect}>
          <Mail size={11} /> Reconnect Gmail
        </button>
      )}
      {gmailLapsed && gmail.waiting && !gmail.healthy && (
        <span className="flex items-center gap-1 text-[11px] text-muted">
          <Loader2 size={11} className="animate-spin" /> Finish the Google sign-in in your browser…
          <button className="text-accent hover:underline" onClick={gmail.cancel}>Cancel</button>
        </span>
      )}
      {gmailLapsed && gmail.healthy && <span className="text-[11px] text-good">Gmail reconnected.</span>}
      {onRetryFailed && (
        <button
          className="btn-primary py-0.5 text-[11px]"
          disabled={blocked}
          onClick={onRetryFailed}
          title={
            blocked
              ? "Reconnect Gmail first"
              : refusing
                ? "A site here is limiting automated visits; until the time it gives, a retry skips it. Their new jobs are added to these results."
                : "Search only these sources again; their new jobs are added to these results"
          }
        >
          <RotateCw size={11} /> Retry {what}
        </button>
      )}
      <button
        className="text-[11px] text-faint hover:text-fg hover:underline"
        onClick={onRunAgain}
        title="Run the whole search again. Jobs judged before keep their verdict at no model cost."
      >
        or run the whole search again
      </button>
    </div>
  );
}

function SourcesUsed({
  sources,
  onRetryFailed,
  onRunAgain,
}: {
  sources: SourceReport[];
  onRetryFailed: (() => void) | null;
  onRunAgain: (() => void) | null;
}) {
  if (!sources.length) return null;
  const used = sources.filter((src) => src.status === "used");
  const other = sources.filter((src) => src.status !== "used");
  const failed = other.filter((src) => src.status === "failed" || siteUnavailable(src));
  const label = (name: string) => SOURCE_NAMES[name] ?? name;
  return (
    <div className="space-y-0.5 break-words text-[11px]">
      <p className="text-muted">
        <span className="font-medium text-fg">Sources used:</span>{" "}
        {used.length
          ? used.map((src, i) => (
              <span key={src.name} title={src.detail ?? undefined}>
                {i > 0 && " · "}
                {label(src.name)} <b className="text-fg">{src.fetched}</b>
                {src.detail && <span className="text-warn"> ({src.detail})</span>}
              </span>
            ))
          : "none"}
      </p>
      {other.length > 0 && (
        <p className="text-faint">
          Not used:{" "}
          {other.map((src, i) => (
            <span key={src.name}>
              {i > 0 && " · "}
              <span className={src.status === "failed" ? "text-bad" : siteUnavailable(src) ? "text-warn" : undefined}>{label(src.name)}</span>{" "}
              ({siteUnavailable(src) ? src.detail : `${src.status === "failed" ? "failed" : "skipped"}${src.detail ? `: ${src.detail}` : ""}`})
            </span>
          ))}
        </p>
      )}
      {failed.length > 0 && onRunAgain && (
        <FailedSourceActions failed={failed} onRetryFailed={onRetryFailed} onRunAgain={onRunAgain} />
      )}
    </div>
  );
}

/** The centre panel: the current search's results, or the jobs the user saved. */
export function ResultsPanel({ hasCv }: { hasCv: boolean }) {
  const view = usePrefs((s) => s.resultsView);
  const setPrefs = usePrefs((s) => s.set);
  const setView = (resultsView: ResultsView) => setPrefs({ resultsView });
  const [focus, setFocus] = useState<(FoundJob & { at: number }) | null>(null);
  const report = useSearch((st) => st.outcome?.report);
  const saved = useQuery({ queryKey: ["saved"], queryFn: api.saved });
  const tracker = useQuery({ queryKey: ["tracker"], queryFn: api.tracker });
  const documents = useQuery({ queryKey: ["tailored-cvs", "all"], queryFn: api.allTailoredCVs });
  const letters = useQuery({ queryKey: ["cover-letters"], queryFn: api.coverLetters });
  const savedAt = new Map((saved.data ?? []).map((s) => [s.result.job.id, s.saved_at]));
  const applied = (tracker.data ?? []).filter((entry) => entry.status === "applied").length;
  const views = [
    { value: "results" as const, label: "Search results", icon: <ListChecks size={13} />, count: null },
    { value: "saved" as const, label: "Saved", icon: <Bookmark size={13} />, count: saved.data?.length ?? 0 },
    { value: "applied" as const, label: "Applied", icon: <ClipboardList size={13} />, count: applied },
    { value: "documents" as const, label: "Documents", icon: <FileText size={13} />, count: documents.data?.length ?? 0 },
    { value: "cover_letters" as const, label: "Cover letters", icon: <FileText size={13} />, count: letters.data?.length ?? 0 },
  ];
  return (
    <div className="flex h-full min-w-0 flex-col">
      <nav className="flex shrink-0 flex-wrap items-center gap-1 border-b border-border px-4 py-1.5" role="tablist">
        {views.map((v) => (
          <button
            key={v.value}
            role="tab"
            aria-selected={view === v.value}
            onClick={() => setView(v.value)}
            className={cn(
              "flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md px-2.5 py-1 text-[12px]",
              view === v.value ? "bg-accent-bg text-fg" : "text-muted hover:text-fg",
            )}
          >
            {v.icon} {v.label}
            {v.count != null && <span className="text-faint">{v.count}</span>}
          </button>
        ))}
        <FindInLists
          jobs={jobsInLists(report, saved.data ?? [], tracker.data ?? [])}
          onPick={(job) => { setView(job.view); setFocus({ ...job, at: Date.now() }); }}
        />
      </nav>
      <FocusCard focus={focus} />
      {view === "results" || view === "saved" ? <SelectionBar savedIds={savedAt} saved={saved.data ?? []} hasCv={hasCv} /> : null}
      <div className="min-h-0 flex-1">
        {view === "results" ? <SearchResults hasCv={hasCv} savedAt={savedAt} tracked={tracker.data ?? []} focus={focus?.view === "results" ? focus : null} /> :
          view === "saved" ? <SavedJobs hasCv={hasCv} query={saved} /> :
          view === "applied" ? <AppliedJobs query={tracker} focusId={focus?.view === "applied" ? focus.jobId : null} focusAt={focus?.at} /> :
            view === "documents" ? <DocumentsView query={documents} /> : <CoverLettersPanel />}
      </div>
    </div>
  );
}

/** Scroll to the card of a job picked in "Find in lists" and outline it for a moment. */
function FocusCard({ focus }: { focus: { jobId: string; at: number } | null }) {
  useEffect(() => {
    if (!focus) return;
    let tries = 0;
    let timer = 0;
    const seek = () => {
      const card = [...document.querySelectorAll<HTMLElement>("[data-job-id]")].find((el) => el.dataset.jobId === focus.jobId);
      if (!card) {
        if (++tries < 20) timer = window.setTimeout(seek, 100); // the list renders after the view switch
        return;
      }
      card.scrollIntoView({ behavior: "smooth", block: "center" });
      card.classList.add("ring-2", "ring-accent");
      timer = window.setTimeout(() => card.classList.remove("ring-2", "ring-accent"), 2500);
    };
    seek();
    return () => window.clearTimeout(timer);
  }, [focus]);
  return null;
}

function DocumentsView({ query }: { query: UseQueryResult<TailoredCVView[]> }) {
  const jobs = [...new Map((query.data ?? []).map((item) => [item.job_id, item])).values()];
  return (
    <div className="h-full space-y-3 overflow-y-auto scroll-thin p-4">
      <ImportOlderCV />
      {query.isPending ? <Empty title="Loading saved documents…" /> :
        query.error ? <Empty title="Could not load documents">{(query.error as Error).message}</Empty> :
        jobs.length === 0 ? <Empty title="No saved tailored CVs">Tailor a CV from a job card or attach an older Word CV above.</Empty> :
          jobs.map((item) => <DocumentJob key={item.job_id} jobId={item.job_id} title={`${item.job_title} · ${item.job_company}`} />)}
    </div>
  );
}

function ImportOlderCV() {
  const qc = useQueryClient();
  const state = useQuery({ queryKey: ["state"], queryFn: api.state });
  const [assetId, setAssetId] = useState("");
  const [title, setTitle] = useState("");
  const [company, setCompany] = useState("");
  const [description, setDescription] = useState("");
  const wordCVs = (state.data?.cv_files.available ?? []).filter((asset) =>
    asset.filename.toLowerCase().endsWith(".docx") && !asset.filename.toLowerCase().includes("cover_letter"),
  );
  const attach = useMutation({
    mutationFn: () => api.importOlderCV(assetId, title.trim(), company.trim(), description.trim()),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["tailored-cvs"] }),
  });
  return (
    <details className="rounded-md border border-border bg-panel p-3 text-[12px]">
      <summary className="cursor-pointer font-medium">Attach a tailored Word CV from an older search</summary>
      <Resizable id="attach-cv">
      <div className="mt-3 space-y-2">
        <p className="text-muted">Choose the Word CV and enter the job details. The quality model extracts its text; review and save it before writing a letter.</p>
        <select className="input w-full" value={assetId} onChange={(e) => setAssetId(e.target.value)}>
          <option value="">Choose a Word CV from your library</option>
          {wordCVs.map((asset) => <option key={asset.id} value={asset.id}>{asset.filename}</option>)}
        </select>
        {wordCVs.length === 0 && <p className="text-muted">Upload the Word CV in the CV library first.</p>}
        <div className="grid grid-cols-2 gap-2">
          <input className="input" value={title} onChange={(e) => setTitle(e.target.value)} placeholder="Job title" aria-label="Job title" />
          <input className="input" value={company} onChange={(e) => setCompany(e.target.value)} placeholder="Company" aria-label="Company" />
        </div>
        <textarea className="input w-full" rows={5} value={description} onChange={(e) => setDescription(e.target.value)}
          placeholder="Paste the job description" aria-label="Job description" />
        <button className="btn-primary py-1 text-[12px]" disabled={!assetId || !title.trim() || !company.trim() || !description.trim() || attach.isPending}
          onClick={() => attach.mutate()}>
          {attach.isPending && <Loader2 size={12} className="animate-spin" />} Attach for review
        </button>
        {attach.error && <p className="text-bad">{(attach.error as Error).message}</p>}
        {attach.data && <p className="text-good">Attached. Open its document below, review the text, and save it to enable cover letters.</p>}
      </div>
      </Resizable>
    </details>
  );
}

function DocumentJob({ jobId, title }: { jobId: string; title: string }) {
  const [open, setOpen] = useState(false);
  const qc = useQueryClient();
  const letterTask = useTaskId();
  const letter = useMutation({
    mutationFn: (documentId?: string) => api.coverLetter(jobId, "classic", undefined, documentId, letterTask.next()),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["cover-letters"] }),
  });
  return (
    <div className="rounded-md border border-border bg-panel p-3 text-[12px]">
      <button className="font-medium text-fg hover:text-accent" onClick={() => setOpen(!open)}>{title}</button>
      {open && <TailoredCVPanel jobId={jobId} hasCv={false} letterPending={letter.isPending} onLetter={(id) => letter.mutate(id)} />}
      {letter.isPending && <TaskProgress id={letterTask.id} className="mt-2" />}
      {letter.data && <a className="mt-2 block text-accent hover:underline" href={letter.data.download_url}><Download size={11} /> Download cover letter</a>}
      <TaskError error={letter.error} className="mt-2" />
    </div>
  );
}

interface Prepared {
  jobId: string;
  title: string;
  cv?: string;
  letter?: string;
  error?: string;
}

/** Actions on the ticked jobs: save or remove them, and prepare a CV + cover letter for each. */
function SelectionBar({ savedIds, saved, hasCv }: { savedIds: Map<string, string>; saved: SavedJob[]; hasCv: boolean }) {
  const qc = useQueryClient();
  const { selected, outcome, set } = useSearch();
  const template = usePrefs((s) => s.batchTemplate);
  const setPrefs = usePrefs((s) => s.set);
  const setTemplate = (batchTemplate: string) => setPrefs({ batchTemplate });
  const [prepared, setPrepared] = useState<Prepared[]>([]);
  const [working, setWorking] = useState<string | null>(null);
  const stopBatch = useRef(false);
  const [workingIndex, setWorkingIndex] = useState(0);
  const docTask = useTaskId();
  const report = outcome?.report;
  const results: MatchResult[] = report
    ? [...report.matches, ...report.below_threshold, ...report.excluded, ...(report.dismissed ?? [])]
    : [];
  const inResults = new Set(results.map((r) => r.job.id));
  const titles = new Map([...saved.map((s) => s.result), ...results].map((r) => [r.job.id, `${r.job.title} · ${r.job.company}`]));
  const selectedResults = new Map([...saved.map((s) => s.result), ...results].map((r) => [r.job.id, r]));
  const appliedIds = new Set((qc.getQueryData<TrackedJob[]>(["tracker"]) ?? [])
    .filter((entry) => entry.status === "applied")
    .map((entry) => entry.job_id));
  const activeSelected = selected.filter((id) => !appliedIds.has(id));
  const toSave = activeSelected.filter((id) => inResults.has(id) && !savedIds.has(id));
  const toRemove = activeSelected.filter((id) => savedIds.has(id));
  const done = () => void qc.invalidateQueries({ queryKey: ["saved"] });
  const save = useMutation({
    meta: { syncLists: true },
    mutationFn: () => api.saveJobs(toSave),
    onSuccess: () => {
      set({ selected: selected.filter((id) => !toSave.includes(id)) }); // they moved to Saved
      done();
    },
  });
  const remove = useMutation({
    meta: { syncLists: true },
    mutationFn: () => api.removeSaved(toRemove),
    onSuccess: () => {
      set({ selected: selected.filter((id) => !toRemove.includes(id)) });
      done();
    },
  });
  // One job at a time: each runs the guarded tailoring and the cover letter (they share the
  // job-description analysis), and a failure on one job does not stop the others.
  const prepare = async () => {
    const out: Prepared[] = [];
    stopBatch.current = false;
    for (const [index, jobId] of activeSelected.entries()) {
      if (stopBatch.current) break; // Stop ends the whole batch, not only the current job
      const item: Prepared = { jobId, title: titles.get(jobId) ?? jobId };
      setWorking(item.title);
      setWorkingIndex(index);
      try {
        const tailored = await api.tailor(jobId, template, selectedResults.get(jobId), "auto", "auto", "auto", docTask.next());
        item.cv = tailored.download_url;
        item.letter = (await api.coverLetter(jobId, template, selectedResults.get(jobId), tailored.document_id, docTask.next())).download_url;
      } catch (e) {
        item.error = (e as Error).message === STOPPED ? "Stopped" : (e as Error).message;
      }
      out.push(item);
      setPrepared([...out]);
    }
    setWorking(null);
    set({ selected: [] });
    void qc.invalidateQueries({ queryKey: ["state"] });
    void syncLists(); // documents and statuses, in every open tab
  };
  if (!activeSelected.length && !prepared.length) return null;
  const error = (save.error ?? remove.error) as Error | null;
  return (
    <div className="shrink-0 space-y-1.5 border-b border-border bg-accent-bg px-4 py-1.5 text-[12px]">
      {activeSelected.length > 0 && (
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-medium">{activeSelected.length} selected</span>
          {toSave.length > 0 && (
            <button className="btn-primary py-0.5 text-[12px]" disabled={save.isPending} onClick={() => save.mutate()}>
              {save.isPending ? <Loader2 size={12} className="animate-spin" /> : <Bookmark size={12} />} Save {toSave.length}
            </button>
          )}
          {toRemove.length > 0 && (
            <button className="btn-ghost py-0.5 text-[12px] text-bad" disabled={remove.isPending} onClick={() => remove.mutate()}>
              <BookmarkX size={12} /> Remove {toRemove.length} from saved
            </button>
          )}
          {hasCv && (
            <>
              <select className="input w-auto py-0.5 text-[12px]" value={template} onChange={(e) => setTemplate(e.target.value)}>
                <option value="original">Design: same as my CV</option>
                <option value="classic">Classic design</option>
                <option value="modern">Modern design</option>
                <option value="compact">Compact design</option>
              </select>
              <button
                className="btn-ghost py-0.5 text-[12px]"
                disabled={!!working}
                title="For each selected job: a tailored CV (reviewed, guarded) and a cover letter."
                onClick={() => void prepare()}
              >
                {working ? <Loader2 size={12} className="animate-spin" /> : <FileText size={12} />} Tailor CV + cover letter ({activeSelected.length})
              </button>
            </>
          )}
          <button className="ml-auto flex items-center gap-1 text-faint hover:text-fg" onClick={() => set({ selected: [] })}>
            <X size={12} /> Clear
          </button>
        </div>
      )}
      {working && (
        <div className="space-y-1.5 py-1">
          <p className="text-muted">Job {workingIndex + 1} of {activeSelected.length}: preparing documents for {working}</p>
          <ProgressBar fraction={workingIndex / Math.max(activeSelected.length, 1)} />
          <TaskProgress id={docTask.id} onStop={() => { stopBatch.current = true; }} />
        </div>
      )}
      {prepared.length > 0 && (
        <div className="space-y-0.5">
          {prepared.map((p) => (
            <p key={p.jobId} className="flex flex-wrap items-center gap-2">
              <span className="min-w-0 truncate">{p.title}</span>
              {p.cv && (
                <a className="flex items-center gap-1 text-accent hover:underline" href={p.cv}>
                  <Download size={11} /> CV
                </a>
              )}
              {p.letter && (
                <a className="flex items-center gap-1 text-accent hover:underline" href={p.letter}>
                  <Download size={11} /> Cover letter
                </a>
              )}
              {p.error && <span className="text-bad">{p.error}</span>}
            </p>
          ))}
          {!working && (
            <button className="text-faint hover:text-fg" onClick={() => setPrepared([])}>
              Dismiss
            </button>
          )}
        </div>
      )}
      {error && <p className="text-bad">{error.message}</p>}
    </div>
  );
}

function SearchResults({ hasCv, savedAt, tracked, focus }: {
  hasCv: boolean;
  savedAt: Map<string, string>;
  tracked: TrackedJob[];
  /** A job picked in "Find in lists": its list opens and its card is shown. */
  focus: { jobId: string; tab?: ResultTab; at: number } | null;
}) {
  const { outcome, loading, progress, error, log, beat, startedAt, openedFrom, set, runId, selected, toggleSelected, removeJob } =
    useSearch();
  const runner = useSearchRunner();
  const removeResult = useMutation({
    meta: { syncLists: true },
    mutationFn: (jobId: string) => api.removeResult(jobId, outcome?.history_id ?? null),
    onSuccess: (_, jobId) => removeJob(jobId),
  });
  const stopButton = loading && (
    <button
      className="flex shrink-0 items-center gap-1 text-bad hover:underline disabled:opacity-50"
      disabled={!runId || progress === "Stopping…"}
      title="Stop now; what has been found and judged so far is kept"
      onClick={runner.stop}
    >
      <Square size={12} /> Stop
    </button>
  );
  const tab = usePrefs((s) => s.resultTab);
  const setPrefs = usePrefs((s) => s.set);
  const setTab = (resultTab: Tab) => setPrefs({ resultTab });
  useEffect(() => {
    if (focus?.tab) setPrefs({ resultTab: focus.tab });
  }, [focus, setPrefs]);
  const [limitDismissed, setLimitDismissed] = useState(false);
  useEffect(() => setLimitDismissed(false), [outcome?.history_id, outcome?.limit?.resets_at]);

  if (!outcome) {
    return (
      <div className="h-full overflow-y-auto scroll-thin">
        {loading ? (
          log.length ? (
            <div className="space-y-3 p-4">
              <p className="flex flex-wrap items-center gap-2 font-medium">
                <Loader2 size={14} className="animate-spin text-accent" /> Search in progress
                <span className="ml-auto text-[12px]">{stopButton}</span>
              </p>
              <SearchStatus log={log} startedAt={startedAt} beat={beat} />
              <ProgressLog log={log} running />
            </div>
          ) : (
            <Empty title={progress ?? "Searching…"}>
              <Loader2 className="mx-auto mt-2 animate-spin" size={18} />
            </Empty>
          )
        ) : error && log.length ? (
          <div className="space-y-3 p-4">
            <p className="break-words font-medium text-bad">{error}</p>
            <ProgressLog log={log} running={false} />
          </div>
        ) : (
          <Empty title={error ?? "No search yet"}>
            Set your filters on the left (leave titles empty to search your profile&apos;s role families), then{" "}
            <b>Search</b>. Tick jobs to save them or to prepare a tailored CV and cover letter.
          </Empty>
        )}
      </div>
    );
  }

  const rep = outcome.report;
  const unchecked = [...rep.matches, ...(rep.to_check ?? []), ...rep.below_threshold].filter(
    (r) => r.verdict && !r.verdict.requirements_checked,
  ).length;
  const counts: Record<Tab, number> = {
    matches: rep.matches.length,
    to_check: rep.to_check?.length ?? 0,
    adjacent: 0,
    below_threshold: rep.below_threshold.length,
    not_screened: 0,
    excluded: rep.excluded.length,
    dismissed: rep.dismissed?.length ?? 0,
  };
  const applied = tracked.filter((entry) => entry.status === "applied");
  const isApplied = (r: MatchResult) => r.tracking?.status === "applied" || applied.some((entry) =>
    entry.job_id === r.job.id || (entry.company.toLowerCase() === r.job.company.toLowerCase() && entry.title.toLowerCase() === r.job.title.toLowerCase()),
  );
  // Saved and applied jobs move to their own tabs, so the results list only shows the rest.
  const isMoved = (r: MatchResult) => savedAt.has(r.job.id) || isApplied(r);
  const movedToSaved = [...rep.matches, ...(rep.to_check ?? []), ...rep.below_threshold, ...rep.excluded, ...(rep.dismissed ?? [])]
    .filter((r) => savedAt.has(r.job.id) && !isApplied(r)).length;
  // A job the matcher actually judged is always listed: the 40-point floor only hides jobs
  // that were never screened (their pre-filter score says little). User's decision 2026-11-22.
  const below = rep.below_threshold.filter((r) => !isMoved(r) && (!!r.verdict || reviewScore(r) >= 40));
  const adjacent = rep.screened ? below.filter(isAdjacentPossibility) : [];
  const listed = tab === "adjacent" ? adjacent :
    tab === "not_screened" ? below.filter((r) => !r.verdict) :
    tab === "below_threshold" && rep.screened ? below.filter((r) => !!r.verdict && !isAdjacentPossibility(r)) :
      (rep[tab] ?? []).filter((r) => !isMoved(r));
  // A job found with "Find in lists" is shown even when its list hides it (never screened,
  // pre-filter score below 40).
  const focused = focus?.tab === tab && !listed.some((r) => r.job.id === focus.jobId)
    ? rep.below_threshold.find((r) => r.job.id === focus.jobId)
    : undefined;
  const items = focused ? [focused, ...listed] : listed;
  counts.matches = rep.matches.filter((r) => !isMoved(r)).length;
  counts.to_check = (rep.to_check ?? []).filter((r) => !isMoved(r)).length;
  counts.adjacent = adjacent.length;
  counts.below_threshold = rep.screened ? below.filter((r) => !!r.verdict && !isAdjacentPossibility(r)).length : below.length;
  counts.not_screened = rep.screened ? below.filter((r) => !r.verdict).length : 0;
  counts.excluded = rep.excluded.filter((r) => !isMoved(r)).length;
  counts.dismissed = (rep.dismissed ?? []).filter((r) => !isMoved(r)).length;
  const tabs = (Object.keys(TAB_LABEL) as Tab[]).filter(
    (t) => counts[t] > 0 || t === "matches" || t === "below_threshold" || t === "excluded" || t === tab,
  );
  const visible = [...rep.matches, ...below];
  const fresh = visible.filter((r) => !isMoved(r) && r.tracking?.status === "new").length;
  const borderline = visible.filter((r) => !isMoved(r) && r.verdict?.borderline).length;
  const problems = { ...outcome.skipped_sources, ...outcome.errors };
  const alertProblem = outcome.alert_only && !!problems.gmail_alerts;
  const emptyTitle = alertProblem
    ? "Could not read job alerts"
    : outcome.alert_only && outcome.fetched === 0
      ? "No new alerts for this CV"
      : tab === "matches" ? "No true matches" : "Nothing here";

  return (
    // One scroll container: the summary above can grow (log, notices) without hiding the list,
    // and the tabs stay pinned while scrolling.
    <div className="h-full overflow-y-auto overflow-x-hidden scroll-thin">
      <header className="space-y-2 px-4 pb-2 pt-3">
        <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1 text-[11px]">
          <span className="flex min-w-0 items-center gap-1 text-muted">
            {openedFrom ? (
              <>
                <History size={12} className="shrink-0 text-accent" />
                <span className="truncate">
                  Saved search from {new Date(openedFrom.createdAt).toLocaleString([], { dateStyle: "short", timeStyle: "short" })} ·{" "}
                  {openedFrom.label}
                  {openedFrom.models && <span className="text-faint"> · {openedFrom.models}</span>}
                </span>
              </>
            ) : (
              "Latest search"
            )}
          </span>
          {loading ? (
            stopButton
          ) : (
            <span className="flex shrink-0 items-center gap-3">
              <button
                className="flex items-center gap-1 text-faint hover:text-fg"
                title="Clear the results panel (the search stays in history)"
                onClick={() => set({ outcome: null, log: [], error: null, openedFrom: null, lastSearchId: null })}
              >
                <X size={12} /> Clear results
              </button>
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-muted">
          <span>
            <b className="text-fg">{outcome.fetched}</b> postings
          </span>
          <span>
            <b className="text-good">{counts.matches}</b> {rep.screened ? "true matches" : "above threshold"}
          </span>
          {rep.screened ? (
            <span className="flex items-center gap-1">
              <BrainCircuit size={13} className="text-accent" /> screened by job_matcher
              {outcome.summary_from_memory != null && (
                <span className="text-faint">
                  · profile summary {outcome.summary_from_memory ? "from memory" : "new"}
                </span>
              )}
            </span>
          ) : (
            <span className="text-faint">keyword pre-filter only</span>
          )}
          {fresh > 0 && (
            <span className="text-accent" title="Jobs appearing in a search for the first time (matches and not selected)">
              {fresh} new
            </span>
          )}
          {borderline > 0 && (
            <span className="text-warn" title="Within 5 points of the threshold, in either tab">
              {borderline} borderline
            </span>
          )}
          <span className="text-faint">{outcome.seconds}s</span>
          {(loading || progress) && (
            <span className="flex items-center gap-1 text-accent">
              <Loader2 size={12} className="animate-spin" /> {progress ?? "Updating…"}
            </span>
          )}
        </div>
        {outcome.cv_titles?.length > 0 && (
          <p className="break-words text-[11px] text-muted">
            <span className="font-medium text-fg">Roles from your CV profile:</span> {outcome.cv_titles.join(" · ")}
            <span className="text-faint"> (job boards searched for these; add titles on the left to override)</span>
          </p>
        )}
        {outcome.families && Object.keys(outcome.families).length > 0 && (
          <p className="break-words text-[11px] text-muted">
            <span className="font-medium text-fg">Role families:</span>{" "}
            {Object.entries(outcome.families)
              .map(([name, tier]) => `${name} (${tier})`)
              .join(" · ")}
            <span className="text-faint"> (see Profiles for their evidence and results)</span>
          </p>
        )}
        {(outcome.handovers ?? []).map((line) => (
          <p key={line} className="flex items-center gap-1.5 text-[12px] text-muted">
            <ArrowRightLeft size={12} className="shrink-0 text-warn" /> {line}
          </p>
        ))}
        {!loading && outcome.limit && outcome.history_id && !limitDismissed && (
          <LimitOptions
            what="screening"
            configured={outcome.limit.configured}
            resetsAt={outcome.limit.resets_at}
            replacement={outcome.limit.replacement}
            onSwitch={() => void runner.resume(outcome.history_id!, true)}
            onWait={() => {
              const id = outcome.history_id!;
              setLimitDismissed(true);
              useActivity.getState().wait(
                (outcome.limit!.resets_at + 60) * 1000,
                `Continue the screening on ${outcome.limit!.configured.model}`,
                () => void runner.resume(id),
              );
            }}
            onStop={() => setLimitDismissed(true)}
          />
        )}
        {!loading && (outcome.cancelled || outcome.unscreened > 0) && (!outcome.limit || limitDismissed) && (
          <div className="flex flex-wrap items-center gap-2 rounded-md border border-border bg-surface px-2 py-1.5 text-[12px]">
            <AlertTriangle size={13} className="text-warn" />
            <span className="text-muted">
              {outcome.cancelled ? "Stopped. " : "Some screening batches failed. "}
              {outcome.unscreened > 0
                ? `${outcome.unscreened} shortlisted job${outcome.unscreened === 1 ? "" : "s"} not judged yet.`
                : "Everything shortlisted was judged."}
            </span>
            {unchecked > 0 && outcome.history_id && !loading && (
              <button
                className="btn-ghost py-1 text-[12px]"
                title="Open the full postings whose requirements could not be read, and judge them again"
                onClick={() => void runner.recheck(outcome.history_id!)}
              >
                Check {unchecked} posting{unchecked === 1 ? "" : "s"} without text
              </button>
            )}
            {outcome.unscreened > 0 && outcome.history_id && (
              <button className="btn-primary ml-auto py-1 text-[12px]" onClick={() => void runner.resume(outcome.history_id!)}>
                <Play size={12} /> Continue
              </button>
            )}
          </div>
        )}
        {error && <p className="break-words text-[12px] text-bad">{error}</p>}
        <SourcesUsed
          sources={outcome.sources ?? []}
          onRetryFailed={loading || !outcome.history_id ? null : () => void runner.retry(outcome.history_id!)}
          onRunAgain={loading ? null : () => void runner.run(outcome.alert_only)}
        />
        {log.length > 0 && (
          <details className="text-[11px] text-faint">
            <summary className="cursor-pointer">Process log ({log.length} steps)</summary>
            <Resizable id="process-log">
            <div className="mt-1">
              <ProgressLog log={log} running={false} />
            </div>
            </Resizable>
          </details>
        )}
        {outcome.smart_unavailable && (
          <p className="flex items-center gap-1 text-[12px] text-warn">
            <AlertTriangle size={12} /> {outcome.smart_unavailable}
          </p>
        )}
        {Object.keys(problems).length > 0 && (
          <details className="text-[11px] text-faint">
            <summary className="cursor-pointer">{Object.keys(problems).length} source notice(s)</summary>
            {Object.entries(problems).map(([k, v]) => (
              <p key={k} className="break-words">
                <b>{k}</b>: {v}
              </p>
            ))}
          </details>
        )}
      </header>
      {/* A segmented control: a framed strip of buttons, so the lists read as clickable. */}
      <nav className="sticky top-0 z-10 border-b border-border bg-bg px-4 py-2">
        <div role="tablist" aria-label="Result lists" className="inline-flex max-w-full flex-wrap gap-1 rounded-lg border border-border bg-surface p-1">
          {tabs.map((t) => (
            <button
              key={t}
              role="tab"
              aria-selected={tab === t}
              title={TAB_HINT[t]}
              onClick={() => setTab(t)}
              className={cn(
                "flex cursor-pointer items-center gap-1.5 rounded-md border px-2.5 py-1 text-[12px] transition-colors",
                "outline-none focus-visible:ring-2 focus-visible:ring-accent",
                tab === t
                  ? "border-border bg-panel font-medium text-fg shadow-sm"
                  : "border-transparent text-muted hover:border-border hover:bg-panel hover:text-fg",
              )}
            >
              {TAB_LABEL[t]}
              <span
                className={cn(
                  "rounded-full px-1.5 text-[11px] tabular-nums",
                  tab === t ? "bg-accent-bg font-semibold text-accent" : "bg-bg text-faint",
                )}
              >
                {counts[t]}
              </span>
            </button>
          ))}
        </div>
      </nav>
      <div className="space-y-2.5 p-4">
        {TAB_HINT[tab] && items.length > 0 && <p className="text-[11px] text-faint">{TAB_HINT[tab]}.</p>}
        {movedToSaved > 0 && (
          <p className="text-[11px] text-faint">
            {movedToSaved} job{movedToSaved === 1 ? "" : "s"} from this search {movedToSaved === 1 ? "is" : "are"} in <b>Saved</b>.
          </p>
        )}
        {items.length === 0 ? (
          <Empty title={emptyTitle}>
            {tab === "matches" && outcome.fetched > 0 &&
              "Try widening to adjacent roles, a wider radius, a lower salary floor, or more sources."}
          </Empty>
        ) : (
          items.map((r) => (
            <JobCard
              key={r.job.id}
              result={r}
              notScreened={tab === "not_screened"}
              canTailor={hasCv}
              selected={selected.includes(r.job.id)}
              onSelect={() => toggleSelected(r.job.id)}
              savedAt={savedAt.get(r.job.id)}
              onRemove={() => removeResult.mutate(r.job.id)}
              onRecheck={
                outcome.history_id
                  ? (description) => void runner.recheck(outcome.history_id!, [r.job.id], description)
                  : undefined
              }
              recheckPending={loading}
              removeLabel="Delete"
              removeTitle="Delete from this list (its status, note and label are kept)"
            />
          ))
        )}
        {removeResult.error && <p className="text-[12px] text-bad">{(removeResult.error as Error).message}</p>}
      </div>
    </div>
  );
}
