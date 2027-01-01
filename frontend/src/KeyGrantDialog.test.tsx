import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import KeyGrant, { missingGroups } from "./KeyGrantDialog";
import SignInGate from "./SignInGate";
import { FROM_APP, PROXY_REPLIES, proxied } from "./testStubs";
import type { PipelineCheck, Status } from "./types";

const check = (key: string, state: PipelineCheck["state"], use: string, missing: string[]): PipelineCheck => ({
  key,
  title: `Title of ${key}`,
  state,
  detail: "",
  needed_by: ["people"],
  required_by: [],
  fix: null,
  missing,
  use,
});

const checks = [
  check("permissions_loose_faces", "fail", "Without it loose faces are view-only.", ["face.update"]),
  check("permissions_undo", "fail", "An undo is refused without all of them.", ["person.create", "face.update"]),
  check("permissions_merge", "pass", "Without it every merge is a dry run.", []),
];

const status = (permissions: string[] | null) =>
  ({ key: { present: true, permissions, error: null }, immich: { external_url: "https://photos.example.invalid" } }) as unknown as Status;

const answer = (code: number, body: unknown) =>
  Promise.resolve({ headers: FROM_APP, ok: code < 300, status: code, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });

const pipeline = { data: { checks, queues: null, queues_error: null, queues_url: null, steps: [] }, error: null, refetch: () => {} };

function serve(grant: () => ReturnType<typeof answer>) {
  const posts: unknown[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      if (url !== "/api/key/permissions") return answer(200, { checks, queues: null, queues_error: null, queues_url: null, steps: [] });
      posts.push(JSON.parse(String(init?.body)));
      return grant();
    }),
  );
  return posts;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const open = async () => fireEvent.click(await screen.findByRole("button", { name: "Grant missing permissions" }));
const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const grantButton = () => screen.getByRole("button", { name: "Grant" }) as HTMLButtonElement;
const password = () => screen.getByLabelText("Immich password") as HTMLInputElement;

describe("missingGroups", () => {
  it("lists each missing permission once, with what its group is for", () => {
    expect(missingGroups(checks)).toEqual([
      { title: "Title of permissions_loose_faces", use: "Without it loose faces are view-only.", names: ["face.update"] },
      { title: "Title of permissions_undo", use: "An undo is refused without all of them.", names: ["person.create"] },
    ]);
  });
});

describe("KeyGrant", () => {
  it("has no button where the permissions are unknown", () => {
    render(<KeyGrant pipeline={pipeline} status={status(null)} onGranted={() => {}} />);
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("sends the ticked permissions, clears the password, reads the status again and shows the result", async () => {
    const posts = serve(() => answer(200, { permissions: ["face.update"] }));
    const onGranted = vi.fn();
    render(<KeyGrant pipeline={pipeline} status={status(["user.read"])} onGranted={onGranted} />);
    await open();
    expect(screen.getByRole("link", { name: "Edit the API key in Immich by hand" }).getAttribute("href")).toBe(
      "https://photos.example.invalid/user-settings?isOpen=api-keys",
    );
    expect(password().autocomplete).toBe("current-password");
    expect(grantButton().disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox", { name: "person.create" }));
    type("Immich email", " owner@example.invalid ");
    type("Immich password", "constructed-password");
    fireEvent.click(grantButton());
    expect((await screen.findByTestId("grant-result")).textContent).toBe("The API key now holds face.update.");
    expect(posts).toEqual([{ email: "owner@example.invalid", password: "constructed-password", permissions: ["face.update"] }]);
    expect(onGranted).toHaveBeenCalledOnce();
    expect(screen.queryByLabelText("Immich password")).toBeNull();
    expect(grantButton().disabled).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it.each(PROXY_REPLIES)("says after %s that the grant is not known to be saved, and reads the status again", async (_name, reply, reason) => {
    serve(() => answer(200, {}));
    proxied((url) => url === "/api/key/permissions", reply);
    const onGranted = vi.fn();
    render(<KeyGrant pipeline={pipeline} status={status(["user.read"])} onGranted={onGranted} />);
    await open();
    type("Immich email", "owner@example.invalid");
    type("Immich password", "constructed-password");
    fireEvent.click(grantButton());
    expect((await screen.findByRole("alert")).textContent).toContain(`Not known to be saved: ${reason}.`);
    expect(onGranted).toHaveBeenCalledOnce();
  });

  it.each(PROXY_REPLIES)("says after %s that the permissions are held where the status shows them", async (_name, reply) => {
    serve(() => answer(200, {}));
    const app = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url === "/api/status") return Promise.resolve(answer(200, status(["user.read", "face.update", "person.create"])));
      return url === "/api/key/permissions" ? Promise.resolve(reply()) : app(url, init);
    });
    render(<KeyGrant pipeline={pipeline} status={status(["user.read"])} onGranted={() => {}} />);
    await open();
    type("Immich email", "owner@example.invalid");
    type("Immich password", "constructed-password");
    fireEvent.click(grantButton());
    expect((await screen.findByTestId("grant-result")).textContent).toBe("The API key now holds face.update, person.create.");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows a refusal, clears the password, and reads the status again", async () => {
    serve(() => answer(401, { detail: "Immich refused the sign-in (HTTP 401): Password login has been disabled" }));
    const onGranted = vi.fn();
    render(<KeyGrant pipeline={pipeline} status={status(["user.read"])} onGranted={onGranted} />);
    await open();
    type("Immich email", "owner@example.invalid");
    type("Immich password", "constructed-password");
    fireEvent.click(grantButton());
    expect((await screen.findByRole("alert")).textContent).toContain("Password login has been disabled");
    expect(password().value).toBe("");
    expect(onGranted).toHaveBeenCalledOnce();
    expect(screen.getByRole("link", { name: "Edit the API key in Immich by hand" })).toBeTruthy();
  });

  it("shows a refused Immich password in the dialog and keeps the tool's own sign-in", async () => {
    const sessionReads = vi.fn();
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        if (url === "/api/session") {
          sessionReads();
          return answer(200, { required: true, signed_in: true, name: "Constructed Admin" });
        }
        if (url === "/api/key/permissions") return answer(401, { detail: "Immich refused the sign-in (HTTP 401): Incorrect email or password" });
        return answer(200, { checks, queues: null, queues_error: null, queues_url: null, steps: [] });
      }),
    );
    render(
      <SignInGate>
        <KeyGrant pipeline={pipeline} status={status(["user.read"])} onGranted={() => {}} />
      </SignInGate>,
    );
    await open();
    type("Immich email", "owner@example.invalid");
    type("Immich password", "wrong-password");
    fireEvent.click(grantButton());
    await waitFor(() => expect(sessionReads).toHaveBeenCalledTimes(2));
    expect((await screen.findByRole("alert")).textContent).toContain("Incorrect email or password");
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Sign in" })).toBeNull();
  });

  it("scrolls to a refusal once, and not again on a later render", async () => {
    serve(() => answer(401, { detail: "Immich refused the sign-in (HTTP 401): Incorrect email or password" }));
    const scrolls = vi.fn();
    HTMLElement.prototype.scrollIntoView = scrolls;
    try {
      render(<KeyGrant pipeline={pipeline} status={status(["user.read"])} onGranted={() => {}} />);
      await open();
      type("Immich email", "owner@example.invalid");
      type("Immich password", "wrong-password");
      fireEvent.click(grantButton());
      await screen.findByRole("alert");
      fireEvent.click(screen.getByRole("checkbox", { name: "person.create" }));
      type("Immich password", "another-password");
      expect(scrolls).toHaveBeenCalledTimes(1);
    } finally {
      delete (HTMLElement.prototype as Partial<HTMLElement>).scrollIntoView;
    }
  });

  it("forgets the password on Cancel", async () => {
    serve(() => answer(200, {}));
    render(<KeyGrant pipeline={pipeline} status={status(["user.read"])} onGranted={() => {}} />);
    await open();
    type("Immich password", "constructed-password");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await open();
    expect(password().value).toBe("");
  });
});
