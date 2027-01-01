import { isLostAnswer, messageOf, notKnown, readCurrentRun } from "./api";
import { activeRunName } from "./merge";
import type { ActiveRun, MergeMode } from "./types";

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

const RECENT = "Check the recent runs before you try again.";

export const inMode = (run: { mode: MergeMode | null }, dryRun: boolean): boolean => run.mode === (dryRun ? "dry_run" : "live");

// Whether the people and faces a run lists, over all its lists, are exactly those sent.
export function sameItems(lists: readonly (readonly { id: string; kind: string }[] | undefined)[], sent: readonly string[]): boolean {
  const listed = new Set(lists.flatMap((list) => list ?? []).filter(({ kind }) => kind === "person" || kind === "face").map(({ id }) => id));
  const wanted = new Set(sent);
  return listed.size === wanted.size && [...wanted].every((id) => listed.has(id));
}

// Where a start's answer is lost, the current run answers in its place if it is the one `asked` for.
export function followStart<T extends ActiveRun>(sent: Promise<T>, what: string, asked: (run: ActiveRun) => boolean, named: (run: ActiveRun) => string = isActive, check: string = RECENT): Promise<T> {
  return sent.catch(async (error: unknown) => {
    if (!isLostAnswer(error)) throw error;
    const lead = notKnown(`whether ${what} started`, error);
    let run: ActiveRun | null;
    try {
      run = await readCurrentRun();
    } catch (failure) {
      throw new UnknownStart(`${lead} The active run could not be read: ${messageOf(failure)}. ${check}`, null);
    }
    if (run !== null && asked(run)) return run as T;
    throw new UnknownStart([lead, ...(run === null ? [] : [named(run)]), check].join(" "), run);
  });
}
