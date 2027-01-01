export const SMALL = process.env.E2E_SMALL_URL ?? "http://127.0.0.1:8080";
export const LARGE = process.env.E2E_LARGE_URL ?? "";
export const OUT = process.env.E2E_OUT ?? "test-results";
// The large corpus gives grids of thousands of cards and several bands, the small one only a handful.
export const BASE = LARGE !== "" ? LARGE : SMALL;
// The two live stubs of the merge specs, which each start real runs against a library of their own.
export const MERGE = process.env.E2E_MERGE_URL ?? "";
export const MERGE_FAIL = process.env.E2E_MERGE_FAIL_URL ?? "";
// The real tool on the screenshot library of scripts/tier2.py --screenshots.
export const README = process.env.E2E_README_URL ?? "";
