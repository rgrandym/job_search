import { useMutation, useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import { ChevronDown, ChevronRight, Loader2, RotateCcw } from "lucide-react";
import { Fragment, useEffect, useState } from "react";
import { api } from "../lib/api";
import type { MatchResult, OutcomeStage, TrackedJob } from "../lib/types";
import { usePrefs } from "../stores/prefsStore";
import { JobCard } from "./JobCard";
import { Empty } from "./ui";

const CLOSED_STAGES = new Set(["accepted", "rejected", "withdrawn"]);
const displayDate = (value: string | null) => value || "—";
const closureDate = (entry: TrackedJob) =>
  entry.stage && CLOSED_STAGES.has(entry.stage)
    ? [...(entry.stages ?? [])].reverse().find((event) => event.stage === entry.stage)?.at ?? null
    : null;
const responseValue = (entry: TrackedJob) => entry.stage ?? "screening";

const NO_DATE = "No date";
const yearOf = (entry: TrackedJob) => entry.applied_at?.slice(0, 4) || NO_DATE;

/** Applications by the year applied, newest first; undated ones last. */
function byYear(items: TrackedJob[]): [string, TrackedJob[]][] {
  const years = new Map<string, TrackedJob[]>();
  for (const entry of items) years.set(yearOf(entry), [...(years.get(yearOf(entry)) ?? []), entry]);
  return [...years].sort(([a], [b]) => (a === NO_DATE ? 1 : b === NO_DATE ? -1 : b.localeCompare(a)));
}

function applicationResult(entry: TrackedJob): MatchResult {
  const result: MatchResult = entry.application_result ?? {
    job: {
      id: entry.job_id ?? `manual:${entry.id}`,
      title: entry.title,
      company: entry.company,
      location: entry.location,
      url: entry.url,
      source: entry.source,
      work_arrangement: "onsite",
      description: "",
      required_skills: [],
      preferred_skills: [],
      salary_range: null,
      salary_min: null,
      salary_max: null,
      posted_at: null,
    },
    excluded: false,
    exclusion_reasons: [],
    similarity: null,
    score: null,
    verdict: null,
    passed: false,
  };
  return {
    ...result,
    tracking: {
      status: "applied",
      note: entry.note,
      first_seen: entry.first_seen,
      applied_at: entry.applied_at,
      cv_file: entry.cv_file,
      related: null,
      reason: entry.reason,
      stage: entry.stage,
    },
  };
}

/** Application register: compact by default, with the saved job card on demand. */
export function AppliedJobs({ query, focusId = null, focusAt }: { query: UseQueryResult<TrackedJob[]>; focusId?: string | null; focusAt?: number }) {
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const appliedYears = usePrefs((s) => s.appliedYears);
  const setYear = (year: string, open: boolean) =>
    usePrefs.getState().set({ appliedYears: { ...usePrefs.getState().appliedYears, [year]: open } });
  // A job picked in "Find in lists" opens expanded, in its year.
  const found = (query.data ?? []).find((entry) => focusId && (entry.job_id ?? entry.id) === focusId);
  const focusEntry = found?.id;
  const focusYear = found && yearOf(found);
  useEffect(() => {
    if (!focusEntry || !focusYear) return;
    setExpandedId(focusEntry);
    setYear(focusYear, true);
  }, [focusEntry, focusYear, focusAt]);
  const qc = useQueryClient();
  const response = useMutation({
    meta: { syncLists: true },
    mutationFn: ({ id, stage }: { id: string; stage: OutcomeStage }) => api.editTracked(id, undefined, undefined, { stage }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["tracker"] }),
  });
  const restore = useMutation({
    meta: { syncLists: true },
    mutationFn: (id: string) => api.editTracked(id, "open"),
    onSuccess: (_, id) => {
      if (expandedId === id) setExpandedId(null);
      void qc.invalidateQueries({ queryKey: ["tracker"] });
    },
  });
  if (query.isPending) return <Empty title="Loading applications…" />;
  if (query.isError) return <Empty title="Could not load applications">{(query.error as Error).message}</Empty>;
  const items = (query.data ?? []).filter((entry) => entry.status === "applied");
  if (!items.length) return <Empty title="No applied jobs yet">Mark a job Applied or add an application in the sidebar.</Empty>;
  const years = byYear(items);
  return (
    <div className="h-full overflow-auto scroll-thin p-4">
      <div className="overflow-x-auto rounded-lg border border-border bg-panel">
        {response.isError && <p role="alert" className="px-3 py-2 text-[12px] text-bad">Could not save response: {(response.error as Error).message}</p>}
        {restore.isError && <p role="alert" className="px-3 py-2 text-[12px] text-bad">Could not move job to search results: {(restore.error as Error).message}</p>}
        <table className="w-full min-w-[900px] border-collapse text-left text-[12px]">
          <thead className="bg-surface text-[11px] text-muted">
            <tr>
              <th scope="col" className="px-3 py-2 font-medium">Role</th>
              <th scope="col" className="px-3 py-2 font-medium">Company</th>
              <th scope="col" className="px-3 py-2 font-medium">Source</th>
              <th scope="col" className="whitespace-nowrap px-3 py-2 font-medium">Applied</th>
              <th scope="col" className="px-3 py-2 font-medium">Response</th>
              <th scope="col" className="whitespace-nowrap px-3 py-2 font-medium">Closed</th>
              <th scope="col" className="px-3 py-2 font-medium">Action</th>
            </tr>
          </thead>
          {years.map(([year, entries], index) => {
            const open = appliedYears[year] ?? index === 0;
            return (
              <tbody key={year} className="divide-y divide-border border-t border-border">
                <tr className="bg-surface">
                  <th scope="rowgroup" colSpan={7} className="p-0 text-left font-medium">
                    <button
                      type="button"
                      className="flex w-full items-center gap-1 px-3 py-2 text-left text-[13px] text-fg"
                      aria-expanded={open}
                      onClick={() => setYear(year, !open)}
                    >
                      {open ? <ChevronDown size={14} className="shrink-0" /> : <ChevronRight size={14} className="shrink-0" />}
                      {year}
                      <span className="ml-1 text-[11px] font-normal text-muted">
                        {entries.length} application{entries.length === 1 ? "" : "s"}
                      </span>
                    </button>
                  </th>
                </tr>
                {open && entries.map((entry) => {
                  const expanded = expandedId === entry.id;
                  const fromSearch = entry.source !== "manual" && !!entry.job_id;
                  return (
                    <Fragment key={entry.id}>
                      <tr data-job-id={entry.job_id ?? entry.id} className={expanded ? "bg-accent-bg" : "hover:bg-surface"}>
                        <td className="max-w-[280px] px-3 py-2 font-medium">
                          <button
                            type="button"
                            className="flex items-center gap-1 text-left text-accent hover:underline"
                            aria-expanded={expanded}
                            onClick={() => setExpandedId(expanded ? null : entry.id)}
                          >
                            {expanded ? <ChevronDown size={13} className="shrink-0" /> : <ChevronRight size={13} className="shrink-0" />}
                            <span>{entry.title}</span>
                          </button>
                        </td>
                        <td className="px-3 py-2 text-fg">{entry.company}</td>
                        <td className="px-3 py-2 text-muted">{entry.source === "manual" ? "Added manually" : entry.source.replaceAll("_", " ")}</td>
                        <td className="whitespace-nowrap px-3 py-2 text-muted">{displayDate(entry.applied_at)}</td>
                        <td className="px-3 py-2">
                          <div className="flex items-center gap-1">
                            <select
                              className="input min-w-[145px] py-1 text-[12px]"
                              aria-label={`Response for ${entry.title} at ${entry.company}`}
                              value={responseValue(entry)}
                              disabled={response.isPending}
                              onChange={(event) => response.mutate({ id: entry.id, stage: event.target.value as OutcomeStage })}
                            >
                              <option value="screening">Waiting</option>
                              <option value="interview">Invited for interview</option>
                              <option value="rejected">Rejected</option>
                              {entry.stage && !["screening", "interview", "rejected"].includes(entry.stage) && (
                                <option value={entry.stage}>{entry.stage.replaceAll("_", " ")}</option>
                              )}
                            </select>
                            {response.isPending && response.variables?.id === entry.id && <Loader2 size={12} className="shrink-0 animate-spin text-faint" />}
                          </div>
                        </td>
                        <td className="whitespace-nowrap px-3 py-2 text-muted">{displayDate(closureDate(entry))}</td>
                        <td className="whitespace-nowrap px-3 py-2">
                          <button
                            type="button"
                            className="btn-ghost py-1 text-[11px]"
                            title={fromSearch
                              ? "Clear Applied and return this job to search results"
                              : "Clear Applied so this role can appear in future searches"}
                            disabled={restore.isPending || response.isPending}
                            onClick={() => restore.mutate(entry.id)}
                          >
                            {restore.isPending && restore.variables === entry.id ? <Loader2 size={12} className="animate-spin" /> : <RotateCcw size={12} />}
                            {fromSearch ? "Move to search" : "Clear Applied"}
                          </button>
                        </td>
                      </tr>
                      {expanded && (
                        <tr>
                          <td colSpan={7} className="bg-bg p-3">
                            <JobCard result={applicationResult(entry)} canTailor={false} labelable={false} />
                            <p className="mt-1 px-2 text-[11px] text-faint">
                              Applied {displayDate(entry.applied_at)}
                              {entry.fit_score != null && ` · fit ${entry.fit_score}`}
                              {entry.family && ` · ${entry.family}`}
                              {!!entry.stages?.length && ` · ${entry.stages.map((event) => `${event.stage.replaceAll("_", " ")} ${event.at}`).join(" → ")}`}
                            </p>
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            );
          })}
        </table>
      </div>
    </div>
  );
}
