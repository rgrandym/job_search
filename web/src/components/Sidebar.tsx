import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronRight, Download, Eraser, FileUp, Loader2, Search, Sparkles, Square, Trash2, UserRound } from "lucide-react";
import { useEffect, useState, type DragEvent } from "react";
import { api } from "../lib/api";
import type { AppState, CVAsset, MasterCV } from "../lib/types";
import { useGmail } from "../lib/useGmail";
import { useSearchRunner } from "../lib/useSearchRunner";
import { EMPTY_QUERY, useSearch } from "../stores/searchStore";
import { useFindJob } from "../stores/findJobStore";
import { AreaThresholds } from "./AreaThresholds";
import { RemoteCountries } from "./RemoteCountries";
import { SourcePicker } from "./SourcePicker";
import { ProfileDetails } from "./ProfileDetails";
import { SummaryDialog } from "./SummaryDialog";
import { TaskError, TaskProgress, useTaskId } from "./TaskProgress";
import { SearchHistory } from "./SearchHistory";
import { TrackerPanel } from "./TrackerPanel";
import { CVDocument } from "./CVDocument";
import { CVEditor } from "./CVEditor";
import { CVHealthPanel } from "./CVHealthPanel";
import { ChipInput, Field, Modal, Toggle, Resizable } from "./ui";

const DISTANCES = [5, 10, 20, 25, 30, 40, 50, 60, 70, 80, 90, 100];
const POSTED_WINDOWS: { days: number | null; label: string }[] = [
  { days: null, label: "Any time" },
  { days: 1, label: "Last 24 hours" },
  { days: 3, label: "Last 3 days" },
  { days: 7, label: "Last week" },
  { days: 14, label: "Last 2 weeks" },
  { days: 30, label: "Last month" },
];
const SENIORITY_LEVELS = ["Intern", "Junior", "Mid", "Senior", "Staff / Lead", "Principal", "Manager", "Director", "Executive"];
// Countries the job boards can search (Adzuna's list; Reed and CV-Library are UK-only).
const COUNTRIES = [
  "United Kingdom", "United States", "Canada", "Australia", "New Zealand", "Germany", "France",
  "Netherlands", "Belgium", "Switzerland", "Austria", "Spain", "Italy", "Poland", "Singapore", "India",
  "South Africa", "Brazil", "Mexico",
];
const CV_EXTENSIONS = [".pdf", ".docx", ".md", ".txt"];
const MAX_CV_BYTES = 10 * 1024 * 1024;
function cvFileError(file: File): string | null {
  const lower = file.name.toLowerCase();
  if (!CV_EXTENSIONS.some((extension) => lower.endsWith(extension))) {
    return "Choose a PDF, DOCX, Markdown, or text CV.";
  }
  if (!file.size) return "The selected CV file is empty.";
  if (file.size > MAX_CV_BYTES) return "The CV must be smaller than 10 MB.";
  return null;
}

export function Sidebar({ state, onShowSummary }: { state: AppState | undefined; onShowSummary: (key?: string) => void }) {
  const s = useSearch();
  const q = s.query;
  const remoteCountries = q.remote_countries ?? [];
  const qc = useQueryClient();
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [uploadedName, setUploadedName] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const [expandedProfileKey, setExpandedProfileKey] = useState<string | null>(null);
  const [editingProfile, setEditingProfile] = useState(false);
  const showFindJob = useFindJob((st) => st.show);
  const [editingCV, setEditingCV] = useState<CVAsset | null>(null);
  const [editableCV, setEditableCV] = useState<MasterCV | null>(null);
  const { status: gmail, healthy: gmailHealthy, waiting: gmailWaiting, connect: connectGmail, cancel: cancelGmail } = useGmail();
  const profiles = useQuery({ queryKey: ["profiles"], queryFn: api.profiles, enabled: !!state?.cv_files.selected });
  useEffect(() => { setExpandedProfileKey(null); setEditingProfile(false); }, [state?.cv_files.selected]);
  useEffect(() => {
    if (editingCV && state && !state.cv_files.available.some((item) => item.id === editingCV.id)) {
      const replacementName = editingCV.filename.replace(/\.docx$/i, "_format_repaired.docx");
      const replacement = state.cv_files.available.find((item) => item.filename === replacementName);
      setEditingCV(replacement ?? null); // follow a repaired output file while its viewer is open
    }
  }, [editingCV, state]);

  const cacheSelection = (asset: CVAsset) => {
    qc.setQueryData<AppState>(["state"], (current) => {
      if (!current) return current;
      const available = current.cv_files.available.some((item) => item.id === asset.id)
        ? current.cv_files.available.map((item) => (item.id === asset.id ? asset : item))
        : [...current.cv_files.available, asset];
      return {
        ...current,
        cv: null,
        cv_files: {
          selected: asset.id,
          available: available.map((item) => ({ ...item, selected: item.id === asset.id })),
        },
      };
    });
  };

  const upload = useMutation({
    mutationFn: (f: File) => api.uploadCV(f),
    onSuccess: (asset) => {
      setUploadError(null);
      setUploadedName(asset.filename);
      s.set({ useCv: true, profileKey: null });
      cacheSelection(asset);
      void qc.invalidateQueries({ queryKey: ["state"] });
      void qc.invalidateQueries({ queryKey: ["profiles"] });
    },
    onError: (e: Error) => setUploadError(e.message),
  });

  const openCV = useMutation({
    mutationFn: async (item: CVAsset) => {
      const asset = item.id === state?.cv_files.selected ? item : await api.selectCV(item.id);
      return { asset, cv: await api.editableCV() };
    },
    onSuccess: ({ asset, cv }) => {
      // The pinned profile stays until another CV is selected.
      if (asset.id !== state?.cv_files.selected) s.set({ useCv: true, summary: null, profileKey: null });
      cacheSelection(asset);
      setEditableCV(cv);
      void qc.invalidateQueries({ queryKey: ["profiles"] });
    },
    onError: () => { void qc.invalidateQueries({ queryKey: ["state"] }); },
  });
  // Viewing a CV selects it but never parses it; the extracted details load on request.
  const showCV = useMutation({
    mutationFn: (item: CVAsset) => item.id === state?.cv_files.selected ? Promise.resolve(item) : api.selectCV(item.id),
    onSuccess: (asset) => {
      if (asset.id !== state?.cv_files.selected) s.set({ useCv: true, summary: null, profileKey: null });
      cacheSelection(asset);
      void qc.invalidateQueries({ queryKey: ["profiles"] });
    },
  });
  const viewCV = (item: CVAsset) => {
    setEditingCV(item);
    setEditableCV(null);
    openCV.reset();
    // Only the legacy Master CV (structured data, no file) opens in the editor.
    if (item.kind === "master") openCV.mutate(item);
    else showCV.mutate(item);
  };
  const saveCV = useMutation({
    mutationFn: api.saveCV,
    onSuccess: (cv) => {
      setEditableCV(cv);
      s.set({ summary: null, outcome: null });
      void qc.invalidateQueries({ queryKey: ["state"] });
      void qc.invalidateQueries({ queryKey: ["profiles"] });
    },
  });
  const deleteCV = useMutation({
    meta: { syncLists: true }, // its tailored drafts leave the job cards
    mutationFn: (item: CVAsset) => api.deleteCV(item.id),
    onSuccess: (_, item) => {
      if (item.id === state?.cv_files.selected) {
        s.set({ profileKey: null, summary: null, outcome: null });
        setExpandedProfileKey(null);
      }
      void qc.invalidateQueries({ queryKey: ["state"] });
      void qc.invalidateQueries({ queryKey: ["profiles"] });
    },
  });
  const deleteProfile = useMutation({
    mutationFn: (key: string) => api.deleteProfile(key),
    onSuccess: (_, key) => {
      if (s.profileKey === key) s.set({ profileKey: null, summary: null });
      if (expandedProfileKey === key) setExpandedProfileKey(null);
      void qc.invalidateQueries({ queryKey: ["profiles"] });
    },
  });
  const generalTask = useTaskId();
  const buildTask = useTaskId();
  const generalCV = useMutation({
    mutationFn: () => api.exportGeneralCV(generalTask.next()),
    onSuccess: () => { void qc.invalidateQueries({ queryKey: ["state"] }); },
  });
  const buildProfile = useMutation({
    mutationFn: () => api.profileSummary(EMPTY_QUERY, true, false, buildTask.next()),
    onSuccess: (result) => {
      s.set({ useCv: true, summary: { summary: result.summary, fromMemory: result.from_memory }, profileKey: result.key });
      void qc.invalidateQueries({ queryKey: ["profiles"] });
      void qc.invalidateQueries({ queryKey: ["state"] });
      onShowSummary(result.key);
    },
  });

  const submitCV = (file: File) => {
    setUploadedName(null);
    const error = cvFileError(file);
    if (error) {
      setUploadError(error);
      return;
    }
    setUploadError(null);
    upload.mutate(file);
  };

  const dropCV = (event: DragEvent<HTMLLabelElement>) => {
    event.preventDefault();
    setDragging(false);
    if (!upload.isPending && !buildProfile.isPending && event.dataTransfer.files[0]) submitCV(event.dataTransfer.files[0]);
  };

  const runner = useSearchRunner();

  const cv = state?.cv;
  const cvFiles = state?.cv_files.available ?? [];
  const selectedCv = cvFiles.find((item) => item.id === state?.cv_files.selected);
  const hasCv = !!selectedCv;
  const otherProfiles = profiles.data?.other_profiles ?? [];
  const expandedOwn = profiles.data?.profiles.find((record) => record.key === expandedProfileKey);
  const expandedProfile = expandedOwn ?? otherProfiles.find((record) => record.key === expandedProfileKey);
  return (
    <aside className="flex h-full min-w-0 flex-col gap-3 overflow-x-hidden overflow-y-auto p-3 scroll-thin">
      {/* Profile */}
      <details className="card group p-3" open>
        <summary className="label flex cursor-pointer list-none items-center justify-between [&::-webkit-details-marker]:hidden">
          <span className="flex items-center gap-1"><ChevronRight size={13} className="group-open:rotate-90" /> Profile</span>
        </summary>
        <Resizable id="sidebar-cv">
        <div className="mt-3 space-y-3">
        <div className="flex items-center justify-end">
          {hasCv && (
            <button className="flex items-center gap-1 text-[11px] text-accent hover:underline" onClick={() => onShowSummary()}>
              <Sparkles size={12} /> Profiles
            </button>
          )}
        </div>
        {selectedCv ? (
          <div className="flex items-start gap-2">
            <UserRound size={28} className="mt-0.5 shrink-0 rounded-full bg-surface p-1 text-muted" />
            <div className="min-w-0">
              <p className="truncate font-semibold">{selectedCv.filename}</p>
              <p className="truncate text-[12px] text-muted">
                {cv?.headline ?? `${selectedCv.kind} CV · ready when requested`}
              </p>
              {cv && <p className="text-[11px] text-faint">{cv.roles} roles · {cv.skills} skills</p>}
            </div>
          </div>
        ) : (
          <p className="text-[12px] text-muted">No CV selected. Upload one or choose from the library.</p>
        )}
        <label
          className={`flex min-h-12 flex-col items-center justify-center rounded-md border border-dashed px-2 py-1.5 text-center transition-colors ${
            dragging ? "border-accent bg-accent-bg" : "border-border bg-surface hover:border-accent"
          } ${upload.isPending || buildProfile.isPending ? "cursor-wait opacity-70" : "cursor-pointer"}`}
          onDragEnter={(event) => {
            event.preventDefault();
            if (!upload.isPending && !buildProfile.isPending) setDragging(true);
          }}
          onDragOver={(event) => event.preventDefault()}
          onDragLeave={(event) => {
            if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false);
          }}
          onDrop={dropCV}
        >
          <input
            type="file"
            accept=".pdf,.docx,.md,.txt"
            className="sr-only"
            disabled={upload.isPending || buildProfile.isPending}
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) submitCV(file);
              event.target.value = "";
            }}
          />
          <span className="flex items-center gap-1.5 text-[11px] font-medium text-fg">
            {upload.isPending ? <Loader2 size={14} className="animate-spin text-accent" /> : <FileUp size={14} className="text-accent" />}
            {upload.isPending ? "Saving CV…" : "Drop a CV or browse files"}
          </span>
          <span className="text-[10px] text-faint">PDF, DOCX, MD, TXT · up to 10 MB</span>
        </label>
        {uploadedName && <p className="text-[11px] text-good">Saved {uploadedName}</p>}
        {uploadError && <p className="text-[12px] text-bad">{uploadError}</p>}
        {cvFiles.length > 0 && (
          <div className="space-y-1">
            <span className="label">Available CVs · {cvFiles.length}</span>
            <ul className="max-h-40 space-y-1 overflow-y-auto pr-1 scroll-thin" aria-label="Available CVs">
              {cvFiles.map((item) => (
                <li key={item.id} className="flex items-stretch gap-1">
                  <button
                    type="button"
                    aria-current={item.id === state?.cv_files.selected ? "true" : undefined}
                    title={item.filename}
                    disabled={openCV.isPending || deleteCV.isPending || buildProfile.isPending}
                    onClick={() => viewCV(item)}
                    className={`block min-w-0 flex-1 rounded-md border px-2 py-1 text-left text-[11px] disabled:opacity-50 ${
                      item.id === state?.cv_files.selected ? "border-accent bg-accent-bg" : "border-border bg-surface hover:border-accent"
                    }`}
                  >
                    <span className="block truncate font-medium text-fg">{item.filename}</span>
                    <span className="text-faint">{item.kind} CV</span>
                  </button>
                  <button
                    type="button"
                    className="btn-ghost shrink-0 px-2 text-bad disabled:opacity-50"
                    aria-label={`Delete ${item.filename}`}
                    title={`Delete ${item.filename} and its stored profiles`}
                    disabled={deleteCV.isPending || openCV.isPending || buildProfile.isPending}
                    onClick={() => {
                      if (window.confirm(`Delete "${item.filename}" and its stored profiles? Saved applications and cover letters remain.`))
                        deleteCV.mutate(item);
                    }}
                  >
                    <Trash2 size={13} />
                  </button>
                </li>
              ))}
            </ul>
            {deleteCV.error && <p className="text-[11px] text-bad">{deleteCV.error.message}</p>}
          </div>
        )}
        {hasCv && (
          <div className="space-y-1">
            <span className="flex items-center justify-between">
              <span className="label">Available profiles · {(profiles.data?.profiles.length ?? 0) + otherProfiles.length}</span>
              <button type="button" className="text-[11px] text-accent hover:underline" onClick={() => onShowSummary()}>Open all profiles</button>
            </span>
            <button
              type="button"
              className="btn-ghost w-full justify-center py-1 text-[11px]"
              disabled={buildProfile.isPending || openCV.isPending || deleteCV.isPending}
              title="Build a general profile from this CV, or open its saved profile for editing"
              onClick={() => buildProfile.mutate()}
            >
              {buildProfile.isPending ? <Loader2 size={12} className="animate-spin" /> : <Sparkles size={12} />}
              {buildProfile.isPending ? "Building profile…" : profiles.data?.profiles.some((record) => record.role_family === "any") ? "Edit general profile" : "Build profile from selected CV"}
            </button>
            {buildProfile.isPending && <TaskProgress id={buildTask.id} />}
            <TaskError error={buildProfile.error} className="text-[11px]" />
            {profiles.isPending ? (
              <p className="text-[11px] text-faint">Loading profiles…</p>
            ) : profiles.isError ? (
              <p className="text-[11px] text-bad">Could not load profiles.</p>
            ) : !profiles.data?.profiles.length ? (
              <p className="text-[11px] text-muted">Build a profile to review and edit it before searching.</p>
            ) : (
              <ul className="max-h-40 space-y-1 overflow-y-auto pr-1 scroll-thin" aria-label="Available profiles">
                {profiles.data.profiles.map((record) => (
                  <li key={record.key} className={`flex items-center rounded-md border ${
                    expandedProfileKey === record.key ? "border-accent bg-accent-bg" : "border-border bg-surface"
                  }`}>
                    <button
                      type="button"
                      title={record.summary.headline}
                      onClick={() => setExpandedProfileKey(expandedProfileKey === record.key ? null : record.key)}
                      className="flex min-w-0 flex-1 items-center gap-1 px-2 py-1 text-left text-[11px]"
                    >
                      <ChevronRight size={12} className="shrink-0" />
                      <span className="min-w-0">
                        <span className="block truncate font-medium text-fg">{record.role_family === "any" ? "General profile" : record.role_family}</span>
                        <span className="block truncate text-faint">{record.summary.headline}</span>
                      </span>
                    </button>
                    <button
                      type="button"
                      aria-label={`${s.profileKey === record.key ? "Unpin" : "Pin"} ${record.role_family === "any" ? "General profile" : record.role_family} for searches`}
                      aria-pressed={s.profileKey === record.key}
                      title={s.profileKey === record.key ? "Unpin profile" : "Pin for searches"}
                      onClick={() => s.set({ profileKey: s.profileKey === record.key ? null : record.key })}
                      className="shrink-0 px-2 text-[10px] text-accent hover:underline"
                    >
                      {s.profileKey === record.key ? "Pinned" : "Pin"}
                    </button>
                    <button
                      type="button"
                      className="shrink-0 px-2 text-bad disabled:opacity-50"
                      aria-label={`Delete ${record.role_family === "any" ? "General profile" : record.role_family} profile`}
                      title="Delete profile"
                      disabled={deleteProfile.isPending}
                      onClick={() => {
                        const name = record.role_family === "any" ? "General profile" : record.role_family;
                        if (window.confirm(`Delete the "${name}" profile? It will be rebuilt on the next matching search.`))
                          deleteProfile.mutate(record.key);
                      }}
                    >
                      <Trash2 size={13} />
                    </button>
                  </li>
                ))}
              </ul>
            )}
            {otherProfiles.length > 0 && (
              <div className="space-y-1 pt-1">
                <span className="label">Profiles of your other CVs · {otherProfiles.length}</span>
                <p className="text-[10px] text-faint">Kept until you delete them. Select that CV to search, pin or edit with one.</p>
                <ul className="max-h-40 space-y-1 overflow-y-auto pr-1 scroll-thin" aria-label="Profiles of your other CVs">
                  {otherProfiles.map((record) => {
                    const name = record.role_family === "any" ? "General profile" : record.role_family;
                    return (
                      <li key={record.key} className={`flex items-center rounded-md border ${
                        expandedProfileKey === record.key ? "border-accent bg-accent-bg" : "border-border bg-surface"
                      }`}>
                        <button
                          type="button"
                          title={record.summary.headline}
                          onClick={() => setExpandedProfileKey(expandedProfileKey === record.key ? null : record.key)}
                          className="flex min-w-0 flex-1 items-center gap-1 px-2 py-1 text-left text-[11px]"
                        >
                          <ChevronRight size={12} className="shrink-0" />
                          <span className="min-w-0">
                            <span className="block truncate font-medium text-fg">{name}</span>
                            <span className="block truncate text-faint">{record.cv_name}</span>
                          </span>
                        </button>
                        <button
                          type="button"
                          className="shrink-0 px-2 text-bad disabled:opacity-50"
                          aria-label={`Delete ${name} profile of ${record.cv_name}`}
                          title="Delete profile"
                          disabled={deleteProfile.isPending}
                          onClick={() => {
                            if (window.confirm(`Delete the "${name}" profile of ${record.cv_name}?`)) deleteProfile.mutate(record.key);
                          }}
                        >
                          <Trash2 size={13} />
                        </button>
                      </li>
                    );
                  })}
                </ul>
              </div>
            )}
            {deleteProfile.error && <p className="text-[11px] text-bad">{deleteProfile.error.message}</p>}
          </div>
        )}
        {hasCv && (
          <div className="space-y-1">
            <button className="btn-ghost py-1 text-[11px]" disabled={generalCV.isPending} onClick={() => generalCV.mutate()}>
              {generalCV.isPending ? <Loader2 size={12} className="animate-spin" /> : <Download size={12} />}
              Export CV
            </button>
            <p className="text-[10px] text-faint">Includes every role in the selected CV. Review parsed facts and edit the Word file before applying.</p>
            {generalCV.isPending && <TaskProgress id={generalTask.id} />}
            {generalCV.data && <a className="block text-[11px] text-accent hover:underline" href={generalCV.data.download_url}>Download CV · {generalCV.data.roles} roles</a>}
            <TaskError error={generalCV.error} className="text-[11px]" />
            <CVHealthPanel />
          </div>
        )}
        <Toggle checked={s.useCv && hasCv} onChange={(v) => s.set({ useCv: v })} label="Match against my CV" />
        </div>
        </Resizable>
      </details>

      {/* Filters */}
      <details className="card group min-w-0 p-3" open>
        <summary className="label flex cursor-pointer list-none items-center gap-1 [&::-webkit-details-marker]:hidden"><ChevronRight size={13} className="group-open:rotate-90" /> Search</summary>
        <Resizable id="sidebar-search">
        <div className="mt-3 space-y-3">
        <Field label="Sources" hint="Switch a category on or off; click its name to choose its sources.">
          <SourcePicker state={state} hasCv={hasCv} />
        </Field>
        <Field label={`Match threshold · ${s.threshold}`}>
          <input
            type="range"
            min={40}
            max={95}
            step={5}
            value={s.threshold}
            onChange={(e) => s.set({ threshold: Number(e.target.value) })}
            className="block w-full max-w-full accent-[var(--accent)]"
          />
        </Field>
        <Toggle
          checked={s.smart}
          onChange={(v) => s.set({ smart: v })}
          label="Smart match (AI screening)"
        />
        <Toggle
          checked={s.widen}
          disabled={!s.useCv || !s.smart}
          onChange={(v) => s.set({ widen: v })}
          label="Widen to adjacent roles"
          title="Also search the adjacent role families your profile proposes (each backed by CV evidence), including leadership roles in neighbouring functions. Areas you asked for in your career intent are always searched."
        />
        <AreaThresholds disabled={!s.useCv || !s.smart} />
        <Field label="Country" hint={q.country ? "Cities below are searched within this country" : undefined}>
          <select
            className="input"
            value={q.country ?? ""}
            onChange={(e) => s.setQuery({ country: e.target.value || null })}
          >
            <option value="">Any country</option>
            {COUNTRIES.map((c) => (
              <option key={c} value={c}>{c}</option>
            ))}
          </select>
        </Field>
        <div className="grid min-w-0 grid-cols-[minmax(0,1fr)_minmax(0,88px)] gap-2">
          <Field label="Cities">
            <ChipInput
              value={q.locations}
              onChange={(locations) => s.setQuery({ locations })}
              placeholder={q.country ? "Optional: city ⏎" : "City ⏎"}
            />
          </Field>
          <Field label="Radius">
            <select
              className="input"
              value={q.distance_miles ?? 25}
              onChange={(e) => s.setQuery({ distance_miles: Number(e.target.value) })}
            >
              {DISTANCES.map((d) => (
                <option key={d} value={d}>
                  {d} mi
                </option>
              ))}
            </select>
          </Field>
        </div>
        <Toggle
          checked={q.include_remote ?? false}
          disabled={!q.locations.length && !remoteCountries.some((c) => c !== q.country)}
          onChange={(v) => s.setQuery({ include_remote: v })}
          label="Include remote jobs"
          title="Also run one remote search in the search country (on LinkedIn, whose own remote filter does it; only postings that say remote are kept), and never set a remote posting aside for being outside the radius. Remote postings from the other countries under Remote jobs from come through company feeds and alert emails. The extra search needs a city."
        />
        <RemoteCountries
          value={remoteCountries}
          countries={COUNTRIES}
          onChange={(remote_countries) => s.setQuery({ remote_countries })}
        />
        <Field label="Date posted">
          <select
            className="input"
            value={q.posted_within_days ?? ""}
            onChange={(e) => s.setQuery({ posted_within_days: e.target.value ? Number(e.target.value) : null })}
            title="Postings without a date (e.g. saved pages) are always kept"
          >
            {POSTED_WINDOWS.map((w) => (
              <option key={w.label} value={w.days ?? ""}>
                {w.label}
              </option>
            ))}
          </select>
        </Field>
        <div className="grid grid-cols-2 gap-2">
          <Field label="Minimum job level">
            <select
              className="input"
              value={q.seniority_min ?? ""}
              onChange={(e) => {
                const minimum = e.target.value ? Number(e.target.value) : null;
                s.setQuery({ seniority_min: minimum, seniority_max: minimum !== null && q.seniority_max !== null && q.seniority_max !== undefined && q.seniority_max < minimum ? null : q.seniority_max ?? null });
              }}
              title="Optional. Jobs below this level are excluded before matching."
            >
              <option value="">Any level</option>
              {SENIORITY_LEVELS.map((label, level) => <option key={label} value={level}>{label}</option>)}
            </select>
          </Field>
          <Field label="Maximum job level">
            <select
              className="input"
              value={q.seniority_max ?? ""}
              onChange={(e) => {
                const maximum = e.target.value ? Number(e.target.value) : null;
                s.setQuery({ seniority_max: maximum, seniority_min: maximum !== null && q.seniority_min !== null && q.seniority_min !== undefined && q.seniority_min > maximum ? null : q.seniority_min ?? null });
              }}
              title="Optional. Jobs above this level are excluded before matching."
            >
              <option value="">Any level</option>
              {SENIORITY_LEVELS.map((label, level) => <option key={label} value={level}>{label}</option>)}
            </select>
          </Field>
        </div>
        <div className="grid grid-cols-2 gap-2 pt-1">
          {s.loading ? (
            <button className="btn-ghost w-full min-w-0 justify-center px-2 text-bad" disabled={!s.runId} onClick={runner.stop} title="Stop the search; results so far are kept">
              <Square size={14} className="shrink-0" /> <span className="truncate">Stop</span>
            </button>
          ) : (
            <button
              className="btn-primary w-full min-w-0 justify-center px-2"
              title="Search the sources, then the job_matcher screens the shortlist against your profile"
              onClick={() => void runner.run()}
            >
              <Search size={14} /> <span className="truncate">Search</span>
            </button>
          )}
          <button
            type="button"
            className="btn-ghost flex min-w-0 items-center justify-center gap-1 px-2"
            title="Look online for a posting you found yourself (link, or title and company), to save it for CV and letter writing"
            onClick={() => showFindJob()}
          >
            <Search size={14} /> <span className="truncate">Find one job</span>
          </button>
        </div>
        <button
          type="button"
          className="flex w-full items-center justify-center gap-1 text-[11px] text-faint hover:text-fg"
          disabled={s.loading}
          title="Reset search filters, thresholds and matching options; clear results (history is kept)"
          onClick={s.resetSearch}
        >
          <Eraser size={12} /> Reset search settings and results
        </button>
        </div>
        </Resizable>
      </details>
      <SearchHistory />
      <TrackerPanel />
      <details className="card group p-3" open>
        <summary className="label flex cursor-pointer list-none items-center gap-1 [&::-webkit-details-marker]:hidden"><ChevronRight size={13} className="group-open:rotate-90" /> Job alerts</summary>
        <Resizable id="sidebar-alerts">
        <div className="mt-2 space-y-2">
        <p className="text-[11px] text-muted">
          The Search button above includes Gmail alert jobs in the selected date window. Jobs judged before
          keep their verdict at no extra model cost.
        </p>
        {gmail.isPending && <p className="text-[11px] text-faint">Checking Gmail connection…</p>}
        {gmail.isError && <p className="text-[11px] text-bad">Could not check Gmail connection.</p>}
        {gmail.data && !gmail.data.configured && (
          <p className="text-[11px] text-faint">Set Gmail OAuth credentials and the alert account in .env first.</p>
        )}
        {gmail.data?.configured && !gmail.data.connected && (
          <button type="button" className="btn-ghost inline-flex text-[12px]" onClick={connectGmail}>
            Connect Gmail alerts
          </button>
        )}
        {gmailWaiting && !gmailHealthy && (
          <p className="flex items-center gap-1 text-[11px] text-muted">
            <Loader2 size={12} className="animate-spin" /> Finish the Google sign-in in your browser…
            <button type="button" className="text-accent hover:underline" onClick={cancelGmail}>
              Cancel
            </button>
          </p>
        )}
        {gmail.data?.connected && gmail.data.problem && (
          <div className="space-y-1 text-[11px]">
            <p className="text-bad">Gmail needs reconnecting: {gmail.data.problem}</p>
            <button type="button" className="btn-primary py-1 text-[12px]" onClick={connectGmail}>
              Reconnect Gmail
            </button>
          </div>
        )}
        {gmailHealthy && gmail.data && (
          <div className="flex items-center justify-between gap-2 text-[11px]">
            <span className="truncate text-good">Connected: {gmail.data.account}</span>
            <button type="button" className="shrink-0 text-accent hover:underline" onClick={connectGmail}>
              Reconnect
            </button>
          </div>
        )}
        </div>
        </Resizable>
      </details>
      <Modal
        open={!!editingCV}
        onClose={() => { setEditingCV(null); setEditableCV(null); openCV.reset(); showCV.reset(); saveCV.reset(); }}
        title={editingCV?.filename ?? "CV"}
        document
      >
        {editingCV && editingCV.kind !== "master" ? (
          showCV.error ? <p className="p-5 text-[12px] text-bad">{showCV.error.message}</p> : <CVDocument asset={editingCV} />
        ) : openCV.isPending ? (
          <p className="flex items-center gap-2 p-5 text-[12px] text-muted"><Loader2 size={14} className="animate-spin" /> Reading this CV…</p>
        ) : openCV.error ? (
          <p className="p-5 text-[12px] text-bad">{openCV.error.message}</p>
        ) : editableCV ? (
          <CVEditor cv={editableCV} saving={saveCV.isPending} error={saveCV.error?.message ?? null} onSave={(cv) => saveCV.mutate(cv)} />
        ) : null}
      </Modal>
      <Modal
        open={!!expandedProfile}
        onClose={() => { setExpandedProfileKey(null); setEditingProfile(false); }}
        title={expandedProfile?.role_family === "any" ? "General profile" : expandedProfile?.role_family ?? "Profile"}
        resizable
        headerAction={!editingProfile && expandedOwn && <button type="button" className="text-[12px] text-accent hover:underline" onClick={() => setEditingProfile(true)}>Edit profile</button>}
      >
        {editingProfile && expandedProfileKey ? (
          <SummaryDialog open onClose={() => setEditingProfile(false)} initialProfileKey={expandedProfileKey} embedded />
        ) : (
          <>
            <p className="mb-2 text-[11px] text-faint">Drag the lower-right corner to resize this panel.</p>
            {expandedProfile && <ProfileDetails record={expandedProfile} />}
          </>
        )}
      </Modal>
    </aside>
  );
}
