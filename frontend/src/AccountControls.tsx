import { useContext, useState } from "react";
import { AccountContext } from "./account";
import { messageOf } from "./api";
import { buttonClass } from "./Modal";

export default function AccountControls() {
  const account = useContext(AccountContext);
  const [error, setError] = useState<string | null>(null);
  if (account === null) return null;
  const signOut = () => {
    setError(null);
    account.signOut().catch((failure: unknown) => setError(messageOf(failure)));
  };
  return (
    <div className="ml-auto flex min-w-0 items-center gap-3 max-sm:flex-1 max-sm:justify-end">
      {error !== null && (
        <span role="alert" className="truncate text-sm text-bad-fg">
          Sign out failed: {error}
        </span>
      )}
      <span className="truncate text-sm text-muted">{account.name}</span>
      <button type="button" className={`${buttonClass} shrink-0 py-1`} onClick={signOut}>
        Sign out
      </button>
    </div>
  );
}
