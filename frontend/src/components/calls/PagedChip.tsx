/**
 * "Paged: Riverbend FD, Station 7" — who a call's tones paged, from the tone plan
 * (docs/TONE_PAGES.md). Pairs no entry names are left out: a chip that says "Paged: ?"
 * tells a reader nothing the tone badge did not.
 */
import { Bell } from "lucide-react";
import type { CallPage } from "../../api/types";
import { cn } from "../../lib/cn";

/** The labels the plan matched, in the order they were paged, each once. */
export function pagedLabels(pages: readonly CallPage[] | undefined): string[] {
  const out: string[] = [];
  for (const page of pages ?? []) {
    if (page.label && !out.includes(page.label)) out.push(page.label);
  }
  return out;
}

/** Every named page of the call was a scheduled pager test. */
export function pagedTest(pages: readonly CallPage[] | undefined): boolean {
  const named = (pages ?? []).filter((page) => page.label);
  return named.length > 0 && named.every((page) => page.is_test);
}

/** The tones behind the chip, for its title: "Riverbend FD 623/846 Hz". */
export function pagedTones(pages: readonly CallPage[] | undefined): string {
  return (pages ?? [])
    .map((page) => {
      const tones = page.b_hz
        ? `${Math.round(page.a_hz)}/${Math.round(page.b_hz)}`
        : `${Math.round(page.a_hz)}`;
      return `${page.label ?? "unnamed"} ${tones} Hz${page.is_test ? " (test)" : ""}`;
    })
    .join(", ");
}

/**
 * The chip itself. Plain text with a `title` rather than a tooltip anchor, because on a
 * call row it sits inside the row's select button, where a focusable child would be a
 * nested control; the words are the accessible content either way.
 */
export function PagedChip({
  pages,
  className,
}: {
  pages: readonly CallPage[] | undefined;
  className?: string;
}) {
  const labels = pagedLabels(pages);
  if (labels.length === 0) return null;
  const test = pagedTest(pages);
  return (
    <span
      title={pagedTones(pages)}
      data-paged={labels.join(",")}
      className={cn(
        "inline-flex min-w-0 shrink items-center gap-1 truncate rounded px-1 text-[11px] font-medium",
        test ? "bg-surface-2 text-muted" : "bg-warning-soft text-warning-ink",
        className,
      )}
    >
      <Bell size={10} aria-hidden="true" fill="currentColor" className="shrink-0" />
      <span className="truncate">
        Paged: {labels.join(", ")}
        {test ? " (test)" : ""}
      </span>
    </span>
  );
}
