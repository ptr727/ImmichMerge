import { useEffect, useRef, useState, type FormEvent } from "react";
import { failureText, getJson, grantKeyPermissions, immichLink, isLostAnswer } from "./api";
import { field } from "./controls";
import { grants } from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import type { PipelineCheck, Pipeline, Status } from "./types";
import type { PolledState } from "./usePolled";
import { SteadyLabel } from "./ui";

export interface GrantGroup {
  title: string;
  use: string;
  names: string[];
}

export function missingGroups(checks: readonly PipelineCheck[]): GrantGroup[] {
  const seen = new Set<string>();
  const groups: GrantGroup[] = [];
  for (const check of checks) {
    const names = check.missing.filter((name) => !seen.has(name));
    names.forEach((name) => seen.add(name));
    if (names.length > 0) groups.push({ title: check.title, use: check.use, names });
  }
  return groups;
}

interface DialogProps {
  groups: readonly GrantGroup[];
  editUrl: string | null;
  onEnd: () => void;
  onClose: () => void;
}

function GrantDialog({ groups, editUrl, onEnd, onClose }: DialogProps) {
  const [chosen, setChosen] = useState<ReadonlySet<string>>(() => new Set(groups.flatMap((group) => group.names)));
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [granted, setGranted] = useState<string[] | null>(null);
  const alert = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    if (error !== null) alert.current?.scrollIntoView?.({ block: "nearest" });
  }, [error]);
  const incomplete =
    chosen.size === 0 ? "Tick at least one permission" : email.trim() === "" || password === "" ? "Enter the email and password first" : null;

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (busy || incomplete !== null) return;
    const names = groups.flatMap((group) => group.names).filter((name) => chosen.has(name));
    setBusy(true);
    setError(null);
    setPassword("");
    grantKeyPermissions(email.trim(), password, names)
      .then(
        () => setGranted(names),
        async (failure: unknown) => {
          // After a lost answer only a read says what the key holds.
          const held =
            isLostAnswer(failure) &&
            (await getJson<Status>("/api/status")
              .then((status) => names.every((name) => grants(status.key.permissions, name)))
              .catch(() => false));
          if (held) setGranted(names);
          else setError(failureText(failure, "to be saved"));
        },
      )
      .finally(() => {
        setBusy(false);
        onEnd();
      });
  };
  const toggle = (name: string, on: boolean) => {
    const next = new Set(chosen);
    if (on) next.add(name);
    else next.delete(name);
    setChosen(next);
  };
  const byHand = editUrl !== null && (
    <a href={editUrl} target="_blank" rel="noreferrer" className="text-accent underline">
      Edit the API key in Immich by hand
    </a>
  );

  return (
    <Modal
      title="Grant missing permissions"
      onEscape={busy ? undefined : onClose}
      footer={
        <>
          <button type="button" onClick={onClose} disabled={busy} title={busy ? "The request is being sent, so this dialog cannot be closed" : "Close this dialog (Esc)"} className={buttonClass}>
            <SteadyLabel label={granted === null ? "Cancel" : "Close"} reserve={["Cancel", "Close"]} />
          </button>
          <button
            type="submit"
            form="key-grant"
            disabled={busy || granted !== null || incomplete !== null}
            title={busy ? "The request is being sent" : granted !== null ? "The permissions are granted" : (incomplete ?? "Change the API key in Immich now")}
            className={primaryClass}
          >
            <SteadyLabel label={busy ? "Granting..." : "Grant"} reserve={["Granting...", "Grant"]} />
          </button>
        </>
      }
    >
      {granted !== null ? (
        <p role="status" data-testid="grant-result" className="rounded bg-ok-bg px-3 py-2 text-ok-fg">
          The API key now holds {granted.join(", ")}.
        </p>
      ) : (
        <form id="key-grant" className="space-y-3" onSubmit={submit}>
          <p>
            This changes the API key in Immich at once, even while dry run is on. It adds the ticked permissions and removes none. Sign in with
            the Immich account that owns the key. The password is used once and not stored. {byHand}
          </p>
          {groups.map((group) => (
            <fieldset key={group.title} disabled={busy} className="space-y-1">
              <legend className="font-semibold">{group.title}</legend>
              <p className="text-muted">{group.use}</p>
              {group.names.map((name) => (
                <label key={name} className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    checked={chosen.has(name)}
                    onChange={(event) => toggle(name, event.target.checked)}
                    title={`Add ${name} to the API key`}
                    className="h-4 w-4 accent-accent"
                  />
                  {name}
                </label>
              ))}
            </fieldset>
          ))}
          <label className="flex max-w-sm flex-col gap-1 font-medium">
            Immich email
            <input
              type="text"
              inputMode="email"
              autoCapitalize="none"
              autoComplete="username"
              required
              disabled={busy}
              className={field}
              value={email}
              onChange={(event) => setEmail(event.target.value)}
            />
          </label>
          <label className="flex max-w-sm flex-col gap-1 font-medium">
            Immich password
            <input
              type="password"
              autoComplete="current-password"
              disabled={busy}
              className={field}
              value={password}
              onChange={(event) => setPassword(event.target.value)}
            />
          </label>
          {error !== null && (
            <p
              role="alert"
              data-testid="grant-error"
              ref={alert}
              className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg"
            >
              {error}
            </p>
          )}
        </form>
      )}
    </Modal>
  );
}

// The button that opens the dialog, shown where the key's permissions are known and one the tool uses is missing.
export default function KeyGrant({ status, pipeline, onGranted }: { status: Status; pipeline: PolledState<Pipeline>; onGranted: () => void }) {
  const { data, refetch } = pipeline;
  // Held from the press, so a later read cannot change the list under the user's ticks.
  const [open, setOpen] = useState<GrantGroup[] | null>(null);
  const groups = status.key.permissions === null || data === null ? [] : missingGroups(data.checks);
  return (
    <>
      {groups.length > 0 && (
        <button type="button" onClick={() => setOpen(groups)} title="Add the permissions the tool is missing to its API key" className={buttonClass}>
          Grant missing permissions
        </button>
      )}
      {open !== null && (
        <GrantDialog
          groups={open}
          editUrl={immichLink(status.immich.external_url, "/user-settings?isOpen=api-keys")}
          onEnd={() => {
            onGranted();
            refetch();
          }}
          onClose={() => setOpen(null)}
        />
      )}
    </>
  );
}
