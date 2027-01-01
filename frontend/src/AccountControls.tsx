import { useContext, useState } from "react";
import { AccountContext } from "./account";
import { failureText, messageOf } from "./api";
import { buttonClass } from "./Modal";

// A grid column that starts at nothing, so the text adds no width the buttons would have to give up.
const shrinkable = "grid min-w-0 grid-cols-[minmax(0,max-content)]";

export default function AccountControls() {
  const account = useContext(AccountContext);
  const [error, setError] = useState<string | null>(null);
  if (account === null) return null;
  const signOut = () => {
    setError(null);
    account.signOut().catch((failure: unknown) => setError(failureText(failure, "whether you were signed out", `Sign out failed: ${messageOf(failure)}`)));
  };
  return (
    <div className="flex items-center gap-3">
      {error !== null && (
        <span role="alert" title={error} className={shrinkable}>
          <span className="truncate text-sm text-bad-fg">{error}</span>
        </span>
      )}
      <span title={account.name} className={shrinkable}>
        <span className="truncate text-sm text-muted">{account.name}</span>
      </span>
      <button type="button" className={`${buttonClass} shrink-0 py-1`} onClick={signOut}>
        Sign out
      </button>
    </div>
  );
}
