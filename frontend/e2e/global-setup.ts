import { LARGE, MERGE, MERGE_FAIL, README, SMALL } from "./env";

// Bounded: the loop ends in a report after the deadline instead of waiting forever.
async function waitReady(base: string, seconds: number): Promise<void> {
  const deadline = Date.now() + seconds * 1000;
  let last = "no answer";
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`${base}/api/store`);
      const body = (await response.json()) as { state: string; error: string | null };
      if (body.state === "ready") return;
      last = `${body.state} ${body.error ?? ""}`;
    } catch (error) {
      last = String(error);
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error(`${base} was not ready after ${seconds} s: ${last}`);
}

export default async function globalSetup(): Promise<void> {
  // The screenshot run has no stub.
  if (README !== "") return waitReady(README, 240);
  await waitReady(SMALL, 120);
  if (LARGE !== "") await waitReady(LARGE, 240);
  if (MERGE !== "") await waitReady(MERGE, 120);
  if (MERGE_FAIL !== "") await waitReady(MERGE_FAIL, 120);
}
