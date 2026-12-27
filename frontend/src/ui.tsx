import type { ReactNode } from "react";
import { WarnIcon } from "./icons";
import { formatCount, type ListedWarning } from "./merge";

export function Card({ title, children, level = 2 }: { title: string; children: ReactNode; level?: 2 | 3 }) {
  const Heading = level === 2 ? "h2" : "h3";
  return (
    <section className="rounded-lg border border-line bg-panel p-4">
      <Heading className="mb-3 text-lg font-semibold">{title}</Heading>
      <div className="space-y-2 text-sm">{children}</div>
    </section>
  );
}

export function PageColumn({ title, testId, children }: { title: string; testId?: string; children: ReactNode }) {
  return (
    <div className="h-full overflow-y-auto p-6 [scrollbar-gutter:stable]" data-testid={testId}>
      <div className="mx-auto max-w-4xl break-words">
        <h2 className="mb-4 text-2xl font-bold">{title}</h2>
        {children}
      </div>
    </div>
  );
}

export function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-x-4 sm:flex-row sm:items-baseline">
      <span className="shrink-0 text-muted sm:w-48">{label}</span>
      <span className="min-w-0 wrap-anywhere">{children}</span>
    </div>
  );
}

export function Badge({ ok, children }: { ok: boolean; children: ReactNode }) {
  const color = ok ? "bg-ok-bg text-ok-fg" : "bg-warn-bg text-warn-fg";
  return <span className={`rounded px-2 py-0.5 text-xs font-medium ${color}`}>{children}</span>;
}

export function Chips({ items, tone }: { items: string[]; tone?: "warn" }) {
  const color = tone === "warn" ? "bg-warn-bg text-warn-fg" : "bg-raised";
  return (
    <ul className="flex flex-wrap gap-1">
      {items.map((item) => (
        <li key={item} className={`rounded px-2 py-0.5 text-xs ${color}`}>
          {item}
        </li>
      ))}
    </ul>
  );
}

export function SteadyLabel({ label, reserve }: { label: string; reserve: readonly string[] }) {
  return (
    <span className="inline-grid justify-items-center">
      <span className="col-start-1 row-start-1">{label}</span>
      {reserve.map((text) => (
        <span key={text} aria-hidden="true" className="invisible col-start-1 row-start-1">
          {text}
        </span>
      ))}
    </span>
  );
}

export function Note({ children }: { children: ReactNode }) {
  return <p className="text-sm text-muted">{children}</p>;
}

export function WarningList({ warnings, testId }: { warnings: readonly ListedWarning[]; testId: string }) {
  if (warnings.length === 0) return null;
  return (
    <ul className="space-y-2" aria-label="Warnings" data-testid={testId}>
      {warnings.map((item) => (
        <li key={item.key} data-warning={item.key} className="rounded bg-warn-bg px-3 py-2 text-warn-fg">
          <p className="flex items-start gap-2">
            <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{item.text}</span>
          </p>
          {item.items.length > 0 && (
            <p className="mt-1 pl-6 text-xs">
              {item.items.join(", ")}
              {item.more > 0 && `, and ${formatCount(item.more)} more`}
            </p>
          )}
        </li>
      ))}
    </ul>
  );
}
