import { useCallback, useEffect, useRef, useState } from "react";
import AccountControls from "./AccountControls";
import DuplicatesPage, { useDuplicatesSession } from "./DuplicatesPage";
import GroupsPage, { useGroupsSession } from "./GroupsPage";
import GuideDialog from "./GuideDialog";
import { useLocationChange } from "./hooks";
import { AppIcon } from "./icons";
import { buttonClass } from "./Modal";
import { EditConfirm, type EditRequest } from "./OrientationDialog";
import OrientationPage, { useOrientationSession } from "./OrientationPage";
import PipelinePage from "./PipelinePage";
import SettingsPage from "./SettingsPage";
import StatusPage from "./StatusPage";
import StepBanner from "./StepBanner";
import UpdateNotice from "./UpdateNotice";
import type { AcceptedEntry } from "./SuspectCard";
import type { OrientationRun, StepId, Suspect } from "./types";
import { PageColumn } from "./ui";
import Workbench from "./Workbench";
import { useGuide } from "./useGuide";
import { useStatus } from "./useStatus";

type Page = "pipeline" | "workbench" | "groups" | "orientation" | "duplicates" | "status" | "settings";

export function pageFromHash(hash: string): Page {
  const path = hash.split("?")[0];
  if (path === "#/workbench") return "workbench";
  if (path === "#/groups") return "groups";
  if (path === "#/orientation") return "orientation";
  if (path === "#/duplicates") return "duplicates";
  if (path === "#/status") return "status";
  if (path === "#/settings") return "settings";
  return "pipeline";
}

// The pipeline step each page works on. A page absent here shows no banner.
const PAGE_STEPS: Partial<Record<Page, StepId>> = {
  workbench: "people",
  groups: "people",
  orientation: "orientation",
  duplicates: "duplicates",
};

const links: { page: Page; label: string; hash: string; title: string }[] = [
  { page: "pipeline", label: "Pipeline", hash: "#/", title: "See each step's readiness and outstanding work, in order" },
  { page: "workbench", label: "Workbench", hash: "#/workbench", title: "Find the people and loose faces that look like one person, and merge them" },
  { page: "groups", label: "Groups", hash: "#/groups", title: "Find unnamed people who look like one person, with no anchor, and merge, name, or hide each group" },
  { page: "orientation", label: "Orientation", hash: "#/orientation", title: "Find photos shown sideways or upside down, and turn them" },
  { page: "duplicates", label: "Duplicates", hash: "#/duplicates", title: "Say whether pairs of photos are copies of one another. It records your answers and changes nothing in Immich." },
  { page: "status", label: "Status", hash: "#/status", title: "See what the tool is connected to and whether merging is allowed" },
  { page: "settings", label: "Settings", hash: "#/settings", title: "Change the tool's settings and Immich's face recognition settings" },
];

export default function App() {
  const [page, setPage] = useState<Page>(() => pageFromHash(window.location.hash));
  // The apply or undo confirmation the tab asked for.
  const [edit, setEdit] = useState<EditRequest | null>(null);
  // Leaving the tab, by its links or the browser's history, drops a confirmation left open there.
  const onLocationChange = useCallback(() => {
    const next = pageFromHash(window.location.hash);
    setPage(next);
    if (next !== "orientation") setEdit(null);
  }, []);
  const status = useStatus();
  // The tab's filters, its picks, and the writes of its accepted turns outlive a visit to another page.
  const orientation = useOrientationSession();
  const groups = useGroupsSession();
  const duplicates = useDuplicatesSession();
  const { setRun } = orientation;
  const onApply = useCallback((accepted: AcceptedEntry[], compact = false) => setEdit({ kind: "apply", entries: accepted, compact }), []);
  const onUndo = useCallback((suspect: Suspect) => setEdit({ kind: "undo", suspects: [suspect] }), []);
  const closeEdit = useCallback(() => setEdit(null), []);
  const [lostStarts, setLostStarts] = useState(0);
  const onLost = useCallback(() => setLostStarts((previous) => previous + 1), []);
  const onAttach = useCallback(
    (run: OrientationRun) => {
      setRun(run);
      setEdit(null);
    },
    [setRun],
  );
  const theme = status.data?.settings.theme ?? "dark";

  const step = PAGE_STEPS[page];
  const guide = useGuide();

  useLocationChange(onLocationChange);

  // On a narrow screen the page links scroll by themselves, so the current one is brought into view.
  const nav = useRef<HTMLElement>(null);
  useEffect(() => {
    nav.current?.querySelector("[aria-current]")?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
  }, [page]);

  useEffect(() => {
    const paint = (dark: boolean) => document.documentElement.classList.toggle("dark", dark);
    if (theme !== "system") {
      paint(theme === "dark");
      return;
    }
    const preference = window.matchMedia("(prefers-color-scheme: dark)");
    const follow = () => paint(preference.matches);
    follow();
    preference.addEventListener("change", follow);
    return () => preference.removeEventListener("change", follow);
  }, [theme]);

  return (
    <div className="flex h-full flex-col bg-surface text-fg">
      <header className="flex shrink-0 flex-wrap items-center gap-x-3 sm:gap-x-6 border-b border-line bg-panel px-4 sm:h-11 sm:flex-nowrap">
        <h1 className="flex h-11 items-center gap-2 text-base font-bold max-sm:max-w-fit max-sm:min-w-0 max-sm:grow max-sm:basis-0 sm:h-auto sm:shrink-0">
          <AppIcon />
          <span className="truncate">ImmichMerge</span>
        </h1>
        <nav ref={nav} aria-label="Pages" className="order-last flex w-full min-w-0 gap-1 overflow-x-auto p-1 sm:order-none sm:w-auto">
          {links.map((link) => {
            const current = link.page === page;
            return (
              <a
                key={link.page}
                href={link.hash}
                title={link.title}
                aria-current={current ? "page" : undefined}
                className={`shrink-0 rounded px-3 py-1 text-sm font-medium focus:outline-none focus-visible:ring-2 focus-visible:ring-accent ${
                  current ? "bg-raised underline decoration-2 underline-offset-4" : "text-muted hover:bg-raised"
                }`}
              >
                {link.label}
              </a>
            );
          })}
        </nav>
        {/* It gives up the account name before the page links give way, and never shrinks under its buttons. */}
        <div className="ml-auto flex items-center gap-3 whitespace-nowrap max-sm:flex-1 max-sm:justify-end sm:shrink-[9999]">
          <UpdateNotice version={status.data?.tool?.version} />
          <button type="button" className={`${buttonClass} shrink-0 py-1`} aria-label="Getting started" title="Getting started" onClick={guide.show}>
            <span className="max-lg:hidden">Getting started</span>
            <span aria-hidden="true" className="lg:hidden">
              ?
            </span>
          </button>
          <AccountControls />
        </div>
      </header>
      <main className="flex min-h-0 flex-1 flex-col">
        {step !== undefined && <StepBanner step={step} />}
        <div className="min-h-0 flex-1">
          {page === "pipeline" ? (
            <PipelinePage />
          ) : page === "workbench" ? (
            <Workbench status={status.data} />
          ) : page === "groups" ? (
            <GroupsPage status={status.data} session={groups} />
          ) : page === "orientation" ? (
            <>
              <OrientationPage
                session={orientation}
                externalUrl={status.data?.immich.external_url ?? null}
                status={status.data ?? null}
                onApply={onApply}
                onUndo={onUndo}
                confirming={edit !== null}
                lostStarts={lostStarts}
              />
              {edit !== null && <EditConfirm request={edit} status={status.data ?? null} turns={orientation.turns} onStarted={onAttach} onLost={onLost} onCancel={closeEdit} />}
            </>
          ) : page === "duplicates" ? (
            <DuplicatesPage externalUrl={status.data?.immich.external_url ?? null} session={duplicates} />
          ) : (
            <PageColumn title={page === "settings" ? "Settings" : "Status"}>
              {page === "settings" ? <SettingsPage status={status} /> : <StatusPage {...status} />}
            </PageColumn>
          )}
        </div>
      </main>
      {guide.open && <GuideDialog status={status.error === null ? status.data : null} onClose={guide.close} />}
    </div>
  );
}
