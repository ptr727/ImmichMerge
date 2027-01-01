import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { getJson } from "./api";
import App from "./App";
import SignInGate from "./SignInGate";
import { FROM_APP, PROXY_REPLIES, quietPipeline } from "./testStubs";
import type { Session } from "./types";

const signedOut: Session = { required: true, signed_in: false, name: null };
const signedIn: Session = { required: true, signed_in: true, name: "Constructed Admin" };
const open: Session = { required: false, signed_in: false, name: null };
const password = "constructed-password";

const reply = (status: number, body: unknown) =>
  Promise.resolve({ headers: FROM_APP, ok: status < 400, status, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });

interface SessionServer {
  session: Session;
  // Every other route answers 401 while this is set, as it does for a sign-in that ended.
  expired: boolean;
  down: boolean;
  // The session read answers 401 while this is set, as a reverse proxy whose own login ended does.
  proxied: boolean;
  requests: string[];
  posts: unknown[];
}

function serve(session: Session): SessionServer {
  const server: SessionServer = { session, expired: false, down: false, proxied: false, requests: [], posts: [] };
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      const path = url.split("?")[0];
      const post = init?.method === "POST";
      server.requests.push(`${post ? "POST" : "GET"} ${path}`);
      if (path === "/api/session" && !post && server.proxied) return Promise.resolve(new Response("<html>Sign in</html>", { status: 401 }));
      if (path === "/api/session" && !post) return server.down ? reply(502, { detail: "Bad gateway" }) : reply(200, server.session);
      if (path === "/api/session") {
        const body = JSON.parse(String(init?.body)) as { password: string };
        server.posts.push(body);
        if (body.password !== password) return reply(401, { detail: "Immich refused the sign-in (HTTP 401): Incorrect email or password" });
        server.session = signedIn;
        server.expired = false;
        return reply(200, signedIn);
      }
      if (path === "/api/session/end") {
        server.session = signedOut;
        return reply(200, signedOut);
      }
      if (server.expired) return reply(401, { detail: "Sign in first" });
      if (path === "/api/pipeline") return reply(200, quietPipeline);
      return reply(404, { detail: "Not stubbed" });
    }),
  );
  return server;
}

const show = (tool: ReactNode = <App />) => render(<SignInGate>{tool}</SignInGate>);

async function submit(word: string, email = "admin@example.invalid") {
  fireEvent.change(await screen.findByLabelText("Email"), { target: { value: email } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: word } });
  fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
}

const pages = () => screen.queryByRole("navigation", { name: "Pages" });

afterEach(() => {
  cleanup();
  window.location.hash = "";
  vi.unstubAllGlobals();
});

describe("sign-in", () => {
  it("shows the tool with no account controls where no sign-in is required", async () => {
    serve(open);
    show();
    await waitFor(() => expect(pages()).toBeTruthy());
    expect(screen.queryByRole("button", { name: "Sign out" })).toBeNull();
    expect(screen.queryByLabelText("Password")).toBeNull();
  });

  it("sends no other request until the user has signed in", async () => {
    const server = serve(signedOut);
    show();
    const field = await screen.findByLabelText("Email");
    expect(field.getAttribute("autocomplete")).toBe("username");
    expect(field.getAttribute("type")).toBe("text");
    expect(screen.getByLabelText("Password").getAttribute("autocomplete")).toBe("current-password");
    expect(pages()).toBeNull();
    expect(server.requests).toEqual(["GET /api/session"]);
  });

  it("says why a sign-in was refused and keeps the form", async () => {
    serve(signedOut);
    show();
    await submit("wrong");
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Incorrect email or password"));
    expect((screen.getByLabelText("Email") as HTMLInputElement).value).toBe("admin@example.invalid");
    expect((screen.getByRole("button", { name: "Sign in" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("sends the email without the spaces a paste or a phone keyboard adds", async () => {
    const server = serve(signedOut);
    show();
    await submit(password, " admin@example.invalid ");
    await waitFor(() => expect(pages()).toBeTruthy());
    expect(server.posts).toEqual([{ email: "admin@example.invalid", password }]);
  });

  it("shows the page the hash names once the user has signed in", async () => {
    window.location.hash = "#/settings";
    const server = serve(signedOut);
    show();
    await submit(password);
    await waitFor(() => expect(screen.getByRole("heading", { name: "Settings" })).toBeTruthy());
    expect(server.posts).toEqual([{ email: "admin@example.invalid", password }]);
    expect(screen.getByText("Constructed Admin")).toBeTruthy();
  });

  it("returns to the form when a request answers 401", async () => {
    const server = serve(signedIn);
    show();
    await waitFor(() => expect(pages()).toBeTruthy());
    server.expired = true;
    server.session = signedOut;
    await act(() => getJson("/api/status").catch(() => undefined));
    expect(await screen.findByLabelText("Password")).toBeTruthy();
    expect(pages()).toBeNull();
  });

  it("asks a tab to sign in once the server starts to require it", async () => {
    const server = serve(open);
    show();
    await waitFor(() => expect(pages()).toBeTruthy());
    server.expired = true;
    server.session = signedOut;
    await act(() => getJson("/api/status").catch(() => undefined));
    expect(await screen.findByLabelText("Password")).toBeTruthy();
  });

  it.each([
    { name: "answers the session read", proxied: false },
    { name: "refuses the session read too", proxied: true },
  ])("keeps the tool up when a proxy answers 401 and $name", async ({ proxied }) => {
    const server = serve(open);
    show(<p>A tool that sends no request</p>);
    await screen.findByText("A tool that sends no request");
    server.expired = true;
    server.proxied = proxied;
    server.requests.length = 0;
    await act(() => getJson("/api/status").catch(() => undefined));
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(server.requests).toEqual(["GET /api/status", "GET /api/session"]);
    expect(screen.getByText("A tool that sends no request")).toBeTruthy();
    expect(screen.queryByLabelText("Password")).toBeNull();
  });

  it("says that a sign-in is not known where a proxy answers the session read too, and keeps the form", async () => {
    serve(signedOut);
    show();
    await screen.findByLabelText("Email");
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("{}", { status: 200 }))));
    await submit(password);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("Not known whether you were signed in: something between this page and the tool answered HTTP 200."));
    expect(pages()).toBeNull();
  });

  it("does not take a proxy's 401 for a sign-in that ended", async () => {
    const server = serve(signedIn);
    show();
    await waitFor(() => expect(pages()).toBeTruthy());
    const asked = server.requests.length;
    const served = globalThis.fetch;
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("<html>Sign in</html>", { status: 401 }))));
    await act(() => getJson("/api/status").catch(() => undefined));
    vi.stubGlobal("fetch", served);
    expect(server.requests.length).toBe(asked);
    expect(pages()).toBeTruthy();
  });

  it("signs out to the form", async () => {
    const server = serve(signedIn);
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    await waitFor(() => expect(screen.getByLabelText("Password")).toBeTruthy());
    expect(server.requests).toContain("POST /api/session/end");
    expect(pages()).toBeNull();
  });

  // A proxy answers the write in place of the app, which took it or never got it.
  const answeredByProxy = (path: string, reply: () => Response, took: boolean) => {
    const app = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url !== path || init?.method !== "POST") return app(url, init);
      return took ? app(url, init).then(reply) : Promise.resolve(reply());
    });
  };

  it.each(PROXY_REPLIES)("shows the form where a sign-out that lost its answer to %s ended the session", async (_name, reply) => {
    serve(signedIn);
    show();
    await screen.findByRole("button", { name: "Sign out" });
    answeredByProxy("/api/session/end", reply, true);
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    await waitFor(() => expect(screen.getByLabelText("Password")).toBeTruthy());
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it.each(PROXY_REPLIES)("says after %s that a sign-out is not known where the session still stands", async (_name, reply, reason) => {
    serve(signedIn);
    show();
    await screen.findByRole("button", { name: "Sign out" });
    answeredByProxy("/api/session/end", reply, false);
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe(`Not known whether you were signed out: ${reason}.`));
    expect(pages()).toBeTruthy();
  });

  it("says that a sign-out the app refused failed", async () => {
    serve(signedIn);
    show();
    await screen.findByRole("button", { name: "Sign out" });
    const app = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (url === "/api/session/end" ? reply(500, { detail: "The session could not be ended" }) : app(url, init)));
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("Sign out failed: The session could not be ended"));
  });

  it.each(PROXY_REPLIES)("lets the user in where a sign-in that lost its answer to %s was made", async (_name, reply) => {
    serve(signedOut);
    show();
    await screen.findByLabelText("Email");
    answeredByProxy("/api/session", reply, true);
    await submit(password);
    await waitFor(() => expect(pages()).toBeTruthy());
  });

  it.each(PROXY_REPLIES)("says after %s that a sign-in is not known where the session still shows signed out", async (_name, reply, reason) => {
    serve(signedOut);
    show();
    await screen.findByLabelText("Email");
    answeredByProxy("/api/session", reply, false);
    await submit(password);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe(`Not known whether you were signed in: ${reason}.`));
    expect(pages()).toBeNull();
  });

  it("offers a retry where the session cannot be read", async () => {
    const server = serve(signedOut);
    server.down = true;
    show();
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Bad gateway"));
    server.down = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.getByLabelText("Password")).toBeTruthy());
  });
});
