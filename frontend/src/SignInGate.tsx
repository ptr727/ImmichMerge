import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";
import { AccountContext, type Account } from "./account";
import { endSession, failureText, isAbort, isLostAnswer, messageOf, onSignedOut, readSession, signIn } from "./api";
import { field } from "./controls";
import { clearJsonCache } from "./hooks";
import { AppIcon } from "./icons";
import { buttonClass, primaryClass } from "./Modal";
import type { Session } from "./types";

function Panel({ children }: { children: ReactNode }) {
  return (
    <main className="flex h-full overflow-y-auto bg-surface p-6 text-fg">
      <div className="m-auto flex w-full max-w-sm flex-col gap-3 rounded border border-line bg-panel p-6">
        <h1 className="flex items-center gap-2 text-base font-bold">
          <AppIcon />
          ImmichMerge
        </h1>
        {children}
      </div>
    </main>
  );
}

// A write of the session, which after a lost answer counts as made where the session read shows it.
const changeSession = (sent: Promise<Session>, made: (session: Session) => boolean): Promise<Session> =>
  sent.catch(async (failure: unknown) => {
    const held = isLostAnswer(failure) ? await readSession().catch(() => null) : null;
    if (held !== null && made(held)) return held;
    throw failure;
  });

function SignInForm({ onSignedIn }: { onSignedIn: (session: Session) => void }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    changeSession(signIn(email.trim(), password), (next) => next.signed_in).then(onSignedIn, (failure: unknown) => {
      setBusy(false);
      setError(failureText(failure, "whether you were signed in"));
    });
  };
  return (
    <form className="flex flex-col gap-3" onSubmit={submit}>
      <p className="text-sm text-muted">Sign in with an Immich admin account.</p>
      <label className="flex flex-col gap-1 text-sm font-medium">
        Email
        <input type="text" inputMode="email" autoCapitalize="none" autoComplete="username" required autoFocus className={field} value={email} onChange={(event) => setEmail(event.target.value)} />
      </label>
      <label className="flex flex-col gap-1 text-sm font-medium">
        Password
        <input type="password" autoComplete="current-password" required className={field} value={password} onChange={(event) => setPassword(event.target.value)} />
      </label>
      {error !== null && (
        <p role="alert" className="rounded border border-bad-fg bg-bad-bg p-3 text-sm text-bad-fg">
          {error}
        </p>
      )}
      <button type="submit" className={primaryClass} disabled={busy}>
        Sign in
      </button>
    </form>
  );
}

// Mounts the tool once the server says it may be used, so a page that must sign in sends no other request first.
export default function SignInGate({ children }: { children: ReactNode }) {
  const [session, setSession] = useState<Session | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    readSession(controller.signal).then(setSession, (failure: unknown) => {
      if (!isAbort(failure)) setError(messageOf(failure));
    });
    return () => controller.abort();
  }, [attempt]);

  // Only the server's word brings back the form.
  // The re-read can itself answer 401, which `checking` keeps from starting another.
  const checking = useRef(false);
  useEffect(
    () =>
      onSignedOut(() => {
        if (checking.current) return;
        checking.current = true;
        readSession()
          .then(
            (next) => {
              if (next.required && !next.signed_in) setSession(next);
            },
            () => undefined,
          )
          .finally(() => {
            checking.current = false;
          });
      }),
    [],
  );

  const signOut = useCallback(async () => {
    setSession(await changeSession(endSession(), (next) => next.required && !next.signed_in));
  }, []);
  const name = session?.required && session.signed_in ? (session.name ?? "") : null;
  const account = useMemo<Account | null>(() => (name === null ? null : { name, signOut }), [name, signOut]);

  const onSignedIn = (next: Session) => {
    clearJsonCache();
    setSession(next);
  };

  if (session === null) {
    return (
      <Panel>
        {error === null ? (
          <p role="status" className="text-sm text-muted">
            Connecting to the server
          </p>
        ) : (
          <>
            <p role="alert" className="text-sm text-bad-fg">
              The server did not answer: {error}
            </p>
            <button
              type="button"
              className={buttonClass}
              onClick={() => {
                setError(null);
                setAttempt((previous) => previous + 1);
              }}
            >
              Try again
            </button>
          </>
        )}
      </Panel>
    );
  }
  if (session.required && !session.signed_in) {
    return (
      <Panel>
        <SignInForm onSignedIn={onSignedIn} />
      </Panel>
    );
  }
  return <AccountContext value={account}>{children}</AccountContext>;
}
