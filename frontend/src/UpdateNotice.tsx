import { useState } from "react";
import { buttonClass } from "./Modal";

const SENTENCE = "ImmichMerge was updated. Reload this page to use the new version.";

// The version the page was built as, which vite.config.ts writes into it, and null for a build that was given none.
// A browser can bring back a page from before an upgrade, and that page still names its own version.
const builtVersion = (): string | null => document.querySelector<HTMLMetaElement>('meta[name="immichmerge-version"]')?.content ?? null;

export default function UpdateNotice({ version }: { version: string | undefined }) {
  const [built] = useState(builtVersion);
  const [latest, setLatest] = useState<string | null>(null);
  if (version && version !== latest) setLatest(version);
  const updated = built !== null && latest !== null && latest !== built;
  return (
    <>
      <p role="status" className="sr-only">
        {updated ? SENTENCE : ""}
      </p>
      {updated && (
        <div role="group" aria-label={SENTENCE} title={SENTENCE} data-testid="update-notice" className="ml-auto flex shrink-0 items-center gap-2 text-sm font-medium">
          <span aria-hidden="true" className="hidden rounded bg-warn-bg px-2 py-1 whitespace-nowrap text-warn-fg lg:inline">
            <span className="2xl:hidden">Updated</span>
            <span className="max-2xl:hidden">{SENTENCE}</span>
          </span>
          <button type="button" className={`${buttonClass} py-1 max-lg:bg-warn-bg max-lg:text-warn-fg`} onClick={() => window.location.reload()}>
            Reload
          </button>
        </div>
      )}
    </>
  );
}
