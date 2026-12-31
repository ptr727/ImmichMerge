// @vitest-environment node
import { afterEach, describe, expect, it, vi } from "vitest";
import { build, type Rolldown } from "vite";

afterEach(() => vi.unstubAllEnvs());

async function builtPage(version: string | undefined): Promise<string> {
  vi.stubEnv("IMMICHMERGE_VERSION", version);
  const { output } = (await build({ logLevel: "silent", build: { write: false } })) as Rolldown.RolldownOutput;
  const page = output.find((file) => file.fileName === "index.html");
  return page?.type === "asset" ? String(page.source) : "";
}

describe("the version in the built page", () => {
  it("is the one the build was given", async () => {
    expect(await builtPage("1.2.3-g0123456")).toContain('<meta name="immichmerge-version" content="1.2.3-g0123456">');
  });

  it.each([undefined, ""])("is absent from a build that was given %j", async (version) => {
    const page = await builtPage(version);
    expect(page).toContain('<div id="root">');
    expect(page).not.toContain("immichmerge-version");
  });
});
