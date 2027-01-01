import { CheckIcon } from "./icons";

export const linkClass = "text-accent underline focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none";
export const field = "h-8 rounded border border-line bg-surface px-2 text-sm focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none";

export const chip =
  "inline-flex h-8 items-center gap-1.5 rounded-full border px-3 text-sm font-medium focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none";

export function Chip({ pressed, onClick, title, children }: { pressed: boolean; onClick: () => void; title?: string; children: string }) {
  return (
    <button
      type="button"
      title={title}
      aria-pressed={pressed}
      onClick={onClick}
      className={`${chip} ${pressed ? "border-accent bg-raised text-fg" : "border-line text-muted hover:bg-raised"}`}
    >
      {pressed && <CheckIcon />}
      {children}
    </button>
  );
}

export function Segmented<T extends string>({
  label,
  value,
  options,
  onChange,
}: {
  label: string;
  value: T;
  // `name` is the accessible name where the visible label is a short form. `title` is the hover text and never names the option.
  options: { value: T; label: string; name?: string; title?: string }[];
  onChange: (value: T) => void;
}) {
  return (
    <div role="radiogroup" aria-label={label} className="inline-flex max-w-full flex-wrap overflow-hidden rounded-2xl border border-line">
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          role="radio"
          aria-checked={option.value === value}
          aria-label={option.name}
          title={option.title}
          onClick={() => onChange(option.value)}
          className={`h-8 px-3 text-sm font-medium focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none focus-visible:ring-inset ${
            option.value === value ? "bg-raised text-fg underline decoration-2 underline-offset-4" : "text-muted hover:bg-raised"
          }`}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
}
