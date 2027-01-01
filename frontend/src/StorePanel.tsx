import { useEffect, useState, type ReactNode } from "react";
import Busy from "./Busy";
import { afterLead } from "./api";
import type { StoreStatus } from "./types";

const number = new Intl.NumberFormat("en-US");

function Panel({ title, children, busy }: { title: string; children: ReactNode; busy?: boolean }) {
  return (
    <div className="flex h-full items-center justify-center p-6">
      <section
        aria-busy={busy}
        className="w-full max-w-xl rounded-lg border border-line bg-panel p-6"
        role="status"
        aria-live="polite"
        data-testid="store-panel"
      >
        <h2 className="mb-2 text-lg font-semibold">{title}</h2>
        <div className="space-y-3 text-sm text-muted">{children}</div>
      </section>
    </div>
  );
}

function Elapsed() {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => setSeconds((previous) => previous + 1), 1000);
    return () => clearInterval(timer);
  }, []);
  return <span className="tabular-nums">{seconds} s</span>;
}

interface Props {
  store: StoreStatus | null;
  fetchError: string | null;
  fetchLost?: boolean;
  cancelError?: string | null;
  refreshing?: boolean;
  cancelling?: boolean;
  onRetry: () => void;
  onCancelRefresh?: () => void;
  onCancelLoad?: () => void;
}

const nothing = () => undefined;

export default function StorePanel({
  store,
  fetchError,
  fetchLost = false,
  cancelError = null,
  refreshing = false,
  cancelling = false,
  onRetry,
  onCancelRefresh = nothing,
  onCancelLoad = nothing,
}: Props) {
  const retry = (
    <button
      type="button"
      onClick={onRetry}
      title={store === null ? "Ask the server for the face store's state again" : "Start the load again, which reads every face from the source"}
      className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-on-accent hover:opacity-90 focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-panel focus-visible:outline-none"
    >
      Retry
    </button>
  );

  if (store === null) {
    if (fetchError !== null) {
      return (
        <Panel title="The workbench cannot reach its server">
          <p role="alert" className="text-bad-fg">
            {fetchError}
          </p>
          {retry}
        </Panel>
      );
    }
    return (
      <Panel title="Connecting" busy>
        <p>Asking the server for the face store's state.</p>
      </Panel>
    );
  }

  if (refreshing) {
    return (
      <Panel title="Restarting the load" busy>
        <Busy label="Asking the server to start loading" onCancel={onCancelRefresh} cancelTitle="Stop waiting for the server to start the load" />
      </Panel>
    );
  }

  if (store.state === "unconfigured") {
    return (
      <Panel title="The face store is not configured">
        <p>The workbench reads every face and person from a face source, and none is set up.</p>
        <p>{store.error ?? "No reason was reported."}</p>
        <p>
          The Database card on the{" "}
          <a href="#/status" title="Open the Status page" className="text-accent underline">
            Status page
          </a>{" "}
          shows what is configured.
        </p>
      </Panel>
    );
  }

  if (store.state === "cancelled") {
    return (
      <Panel title="Loading was cancelled">
        <p>No faces were loaded, so the workbench has nothing to show. Loading starts over from the source and reads every face again.</p>
        {fetchError !== null && (
          <p role="alert" className="text-bad-fg" data-testid="refresh-error">
            {afterLead("The load could not start", fetchError, fetchLost)}
          </p>
        )}
        <button
          type="button"
          onClick={onRetry}
          title="Start the load, which reads every face from the source"
          className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-on-accent hover:opacity-90 focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-panel focus-visible:outline-none"
        >
          Load
        </button>
      </Panel>
    );
  }

  if (store.state === "error") {
    return (
      <Panel title="Loading the face store failed">
        <p role="alert" className="text-bad-fg">
          {store.error ?? "No reason was reported."}
        </p>
        <p>Retrying starts the load again and re-reads every face from the source.</p>
        {fetchError !== null && (
          <p role="alert" className="text-bad-fg" data-testid="refresh-error">
            {afterLead("The retry failed", fetchError, fetchLost)}
          </p>
        )}
        {retry}
      </Panel>
    );
  }

  const expectedFaces = store.expected_faces;
  return (
    <Panel title="Indexing faces" busy>
      <p>
        Reading {expectedFaces === null ? "every face" : `about ${number.format(expectedFaces)} faces`} into memory. The server reports no progress until
        the index is complete.
      </p>
      <Busy label="Indexing faces" onCancel={onCancelLoad} cancelTitle="Cancel the load. No faces are loaded, and the load can be started again." cancelling={cancelling} />
      {cancelError !== null && (
        <p role="alert" className="text-bad-fg" data-testid="cancel-error">
          {cancelError}
        </p>
      )}
      <p>
        Elapsed <Elapsed />
      </p>
    </Panel>
  );
}
