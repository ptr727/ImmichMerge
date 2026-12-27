import { sortedChecks } from "./pipeline";
import type { CheckState, PipelineCheck, PipelineLink } from "./types";

const CHECK_BADGES: Record<CheckState, { word: string; color: string }> = {
  pass: { word: "Pass", color: "bg-ok-bg text-ok-fg" },
  fail: { word: "Fail", color: "bg-bad-bg text-bad-fg" },
  unknown: { word: "Unknown", color: "bg-raised" },
  later: { word: "Later", color: "bg-raised text-muted" },
};
const OPTIONAL_BADGE = { word: "Optional", color: "bg-raised text-muted" };

const linkClass = "text-accent underline focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none";

// A link out of the tool opens beside it, so the page stays where it was.
export function FixLink({ link }: { link: PipelineLink }) {
  const outside = !link.href.startsWith("#");
  return (
    <a href={link.href} className={linkClass} target={outside ? "_blank" : undefined} rel={outside ? "noreferrer" : undefined}>
      {link.label}
    </a>
  );
}

/** `here` is the address of the page showing the list, since a link to it would go nowhere. */
export default function SetupList({ checks, here }: { checks: readonly PipelineCheck[]; here?: string }) {
  return (
    <ul className="divide-y divide-line" aria-label="Setup items">
      {sortedChecks(checks).map((check) => {
        const badge = check.state === "fail" && check.required_by.length === 0 ? OPTIONAL_BADGE : CHECK_BADGES[check.state];
        return (
          <li key={check.key} data-check={check.key} data-state={check.state} className="flex items-start gap-2 py-1.5">
            <span className={`w-20 shrink-0 rounded px-2 py-0.5 text-center text-xs font-medium ${badge.color}`}>{badge.word}</span>
            <div className="min-w-0">
              <p className="font-medium">{check.title}</p>
              <p className="text-xs break-words text-muted">{check.detail}</p>
              {check.fix !== null && check.fix.href !== here && (
                <p className="text-xs">
                  <FixLink link={check.fix} />
                </p>
              )}
            </div>
          </li>
        );
      })}
    </ul>
  );
}
