// The Orientation tab's messages that stay until what they say is dealt with, or until the user closes them.
import { type MouseEvent as ReactMouseEvent } from "react";
import { buttonClass } from "./Modal";

export interface PageMessage {
  key: string;
  // Whether an answer was not saved, rather than something the page did by itself.
  failed: boolean;
  text: string;
  // The answer is on its way again.
  retrying?: boolean;
  name: string;
  close: () => void;
}

export default function PageMessages({ messages }: { messages: readonly PageMessage[] }) {
  if (messages.length === 0) return null;
  const press = (close: () => void) => (event: ReactMouseEvent) => {
    event.stopPropagation();
    close();
  };
  return (
    <ul className="max-h-28 space-y-1 overflow-y-auto text-sm" aria-label="Messages">
      {messages.map((message) => (
        <li
          key={message.key}
          data-testid={message.failed ? "answer-failure" : "turn-dropped"}
          className={`flex items-center gap-2 rounded px-2 py-1 ${message.failed ? "bg-bad-bg text-bad-fg" : "bg-warn-bg text-warn-fg"}`}
        >
          <span className="min-w-0 flex-1">
            <span role={message.failed ? "alert" : "status"}>{message.text}</span>
            {/* Outside the alert, so the failure is not read out again. */}
            {message.retrying === true && <span data-testid="retrying"> Trying again...</span>}
          </span>
          <button type="button" className={buttonClass} aria-label={`Close the message about ${message.name}`} title="Close this message" onClick={press(message.close)}>
            Close
          </button>
        </li>
      ))}
    </ul>
  );
}
