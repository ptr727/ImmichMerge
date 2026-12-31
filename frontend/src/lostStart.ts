import { isLostAnswer, messageOf, notKnown, readCurrentRun } from "./api";
import { activeRunName } from "./merge";
import type { ActiveRun } from "./types";

// A start whose answer was lost, and that the current run does not show to have begun.
export class UnknownStart extends Error {
  constructor(
    message: string,
    readonly active: ActiveRun | null,
  ) {
    super(message);
  }
}

const isActive = (run: ActiveRun): string => `${activeRunName(run)} is active.`;

const CHECK = "Check the recent runs before you try again.";

// Where a start's answer is lost, the current run answers in its place if it is the one `asked` for.
export function followStart<T extends ActiveRun>(sent: Promise<T>, what: string, asked: (run: ActiveRun) => boolean, named: (run: ActiveRun) => string = isActive): Promise<T> {
  return sent.catch(async (error: unknown) => {
    if (!isLostAnswer(error)) throw error;
    const lead = notKnown(`whether ${what} started`, error);
    let run: ActiveRun | null;
    try {
      run = await readCurrentRun();
    } catch (failure) {
      throw new UnknownStart(`${lead} The active run could not be read: ${messageOf(failure)}. ${CHECK}`, null);
    }
    if (run !== null && asked(run)) return run as T;
    throw new UnknownStart([lead, ...(run === null ? [] : [named(run)]), CHECK].join(" "), run);
  });
}
