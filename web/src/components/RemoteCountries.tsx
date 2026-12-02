import { ChevronRight } from "lucide-react";
import { cn } from "../lib/utils";

/** The countries a remote posting may be done from, several at once; none ticked = any
 *  country. A collapsible section (closed by default) whose header names the choice.
 *  Remote postings stating only other countries are set aside by the search. */
export function RemoteCountries({
  value,
  countries,
  onChange,
}: {
  value: string[];
  countries: string[];
  onChange: (v: string[]) => void;
}) {
  const toggle = (c: string) => onChange(value.includes(c) ? value.filter((x) => x !== c) : [...value, c]);
  return (
    <details className="group/remote min-w-0">
      <summary
        className="flex min-w-0 cursor-pointer list-none items-center gap-1 text-[13px] text-muted [&::-webkit-details-marker]:hidden"
        title="Remote postings stated in other countries or regions are set aside. EMEA or Europe counts as a European country, Worldwide as any. None ticked: any country."
      >
        <ChevronRight size={12} className="shrink-0 transition-transform group-open/remote:rotate-90" />
        <span className="shrink-0">Remote jobs from</span>
        <span className={cn("min-w-0 flex-1 truncate text-right text-[12px]", value.length ? "text-fg" : "text-faint")}>
          {value.length ? value.join(", ") : "Any country"}
        </span>
      </summary>
      <div className="mt-2 space-y-1 rounded-md border border-border bg-panel p-2">
        <div className="grid grid-cols-2 gap-x-2 gap-y-1">
          {countries.map((c) => (
            <label key={c} className="flex min-w-0 cursor-pointer items-center gap-1.5 text-[12px] text-muted">
              <input
                type="checkbox"
                className="accent-[var(--accent)]"
                checked={value.includes(c)}
                onChange={() => toggle(c)}
              />
              <span className="min-w-0 truncate">{c}</span>
            </label>
          ))}
        </div>
        {value.length > 0 && (
          <button type="button" className="text-[11px] text-muted underline" onClick={() => onChange([])}>
            Any country
          </button>
        )}
      </div>
    </details>
  );
}
