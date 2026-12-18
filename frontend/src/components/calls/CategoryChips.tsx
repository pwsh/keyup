import { type CSSProperties, type ReactNode, useMemo } from "react";
import { useTalkgroups } from "../../api/hooks";
import { cn } from "../../lib/cn";
import { channelEdgeColor } from "../../lib/color";
import { categoryLabel } from "../../lib/format";
import { sameCategories } from "../../state/filters";
import { useTheme } from "../../state/theme";
import { categoryGlyph } from "../ui/CategoryIcon";

/** The three a listener comes for, always first and in this order. */
const LEADING = ["fire", "ems", "law"] as const;

/** Chip-sized names; everything else uses the category's own label. */
const SHORT: Readonly<Record<string, string>> = {
  law: "Law",
  multi: "Multi-service",
  interop: "Interop",
  transit: "Transit",
  ham: "Ham",
};

/**
 * The chosen talkgroups a new category filter still lets through. A category chip that
 * would hide a chosen channel drops it from the filter rather than leaving the list empty
 * with nothing on screen saying why. A tgid the directory does not know is kept.
 */
export function talkgroupsAfterCategory(
  tgids: readonly number[],
  categories: readonly string[],
  directory: readonly { tgid: number; category: string | null }[],
): number[] {
  if (categories.length === 0) return [...tgids];
  const categoryOf = new Map(
    directory.map((talkgroup) => [talkgroup.tgid, (talkgroup.category ?? "").toLowerCase()]),
  );
  return tgids.filter((tgid) => {
    const category = categoryOf.get(tgid);
    return category === undefined || categories.includes(category);
  });
}

export const chipCategoryLabel = (category: string): string => SHORT[category] ?? categoryLabel(category);

/**
 * The categories that have channels in the directory: Fire, EMS and Law first, then the
 * rest by how much traffic their channels carry. Read from the talkgroup list the page
 * already loads, so the row costs no request of its own.
 */
export function usePresentCategories(): string[] {
  const talkgroups = useTalkgroups();
  return useMemo(() => {
    const volume = new Map<string, number>();
    for (const talkgroup of talkgroups.data?.items ?? []) {
      const category = (talkgroup.category ?? "").toLowerCase();
      if (!category) continue;
      volume.set(category, (volume.get(category) ?? 0) + talkgroup.call_count);
    }
    const rest = [...volume.entries()]
      .filter(([category]) => !(LEADING as readonly string[]).includes(category))
      .sort((a, b) => b[1] - a[1])
      .map(([category]) => category);
    return [...LEADING, ...rest];
  }, [talkgroups.data]);
}

/**
 * One tap to the traffic a listener wants: the deployment's default listen, everything,
 * or one category. A single row that scrolls sideways on a phone, each chip a 44 px
 * target, each category in its key-up edge colour so "fire" is one colour everywhere.
 *
 * It writes the same `category` filter as the Calls rail, so the URL stays the link:
 * absent is the default listen, `category=all` is everything, `category=fire` is fire.
 * Tapping the chip that is already on goes back to All.
 */
export function CategoryChips({
  selected,
  defaultCategories,
  categories,
  onChange,
  className,
}: {
  /** The current `category` filter; empty is every category. */
  selected: readonly string[];
  /** The deployment's default listen; empty hides that chip. */
  defaultCategories: readonly string[];
  /** The category chips to offer, in order (see {@link usePresentCategories}). */
  categories: readonly string[];
  onChange: (categories: string[]) => void;
  className?: string;
}) {
  const theme = useTheme();
  const listening = defaultCategories.length > 0 && sameCategories(selected, defaultCategories);
  const all = selected.length === 0;
  const only = selected.length === 1 ? selected[0] : null;
  return (
    <fieldset
      aria-label="Categories"
      // A fieldset for the group's name; its UA border, margin and min-width reset.
      className={cn(
        // Sideways on a phone; wrapped on a desk, where a mouse may have no sideways scroll.
        "m-0 flex min-w-0 flex-nowrap items-center gap-1.5 overflow-x-auto border-0 p-0 [scrollbar-width:none] md:flex-wrap",
        className,
      )}
    >
      {defaultCategories.length > 0 ? (
        <CategoryChip
          label="Default listen"
          title={defaultCategories.map(chipCategoryLabel).join(", ")}
          active={listening}
          onClick={() => onChange(listening ? [] : [...defaultCategories])}
        />
      ) : null}
      <CategoryChip label="All" active={all} onClick={() => onChange([])} />
      {categories.map((category) => {
        const Glyph = categoryGlyph(category);
        const active = only === category;
        return (
          <CategoryChip
            key={category}
            label={chipCategoryLabel(category)}
            active={active}
            color={channelEdgeColor(category, theme)}
            icon={<Glyph size={14} />}
            onClick={() => onChange(active ? [] : [category])}
          />
        );
      })}
    </fieldset>
  );
}

function CategoryChip({
  label,
  title,
  active,
  color,
  icon,
  onClick,
}: {
  label: string;
  title?: string;
  active: boolean;
  /** The category's key-up edge colour; the neutral chips use the accent. */
  color?: string;
  icon?: ReactNode;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      title={title}
      onClick={onClick}
      style={{ "--chip": color ?? "var(--accent)" } as CSSProperties}
      className={cn(
        // 44 px tall on a phone; the desk's pointer gets the ordinary chip height.
        "inline-flex h-11 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full border px-3.5 text-sm transition-colors md:h-8 md:px-3",
        active
          ? "border-[var(--chip)] shadow-[inset_0_0_0_1px_var(--chip)] bg-[color-mix(in_srgb,var(--chip)_14%,var(--surface))] font-semibold text-ink"
          : "border-line bg-surface text-ink-2 hover:bg-surface-2 hover:text-ink",
      )}
    >
      {icon ? (
        <span aria-hidden="true" className="inline-flex text-[var(--chip)]">
          {icon}
        </span>
      ) : null}
      {label}
    </button>
  );
}
