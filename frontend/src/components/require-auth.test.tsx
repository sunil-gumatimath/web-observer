// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const configState = vi.hoisted(() => ({
  devModeEnabled: false,
  devWorkspaceId: "",
  apiBaseUrl: "",
  serverApiBaseUrl: "http://127.0.0.1:8002",
  sessionCookieName: "wo_session",
  internalToken: "",
  cfBeaconToken: "",
}));

const sessionState = vi.hoisted(() => ({
  isLoaded: true,
  isSignedIn: false,
  githubOAuthEnabled: true,
  me: null,
  refresh: vi.fn(),
  signOut: vi.fn(),
}));

vi.mock("@/lib/config", () => ({
  config: configState,
}));

vi.mock("@/components/providers", () => ({
  useSession: () => sessionState,
}));

import { RequireAuth } from "./require-auth";

describe("RequireAuth", () => {
  beforeEach(() => {
    configState.devModeEnabled = false;
    sessionState.isLoaded = true;
    sessionState.isSignedIn = false;
    sessionState.githubOAuthEnabled = true;
  });

  afterEach(() => {
    cleanup();
  });

  it("renders Sign in required card when signed out in production", () => {
    render(
      <RequireAuth>
        <div>Secret dashboard</div>
      </RequireAuth>,
    );
    expect(screen.getByText("Sign in required")).toBeTruthy();
    expect(screen.queryByText("Secret dashboard")).toBeNull();
  });

  it("renders children when signed in with GitHub OAuth", () => {
    sessionState.isSignedIn = true;
    render(
      <RequireAuth>
        <div>Authenticated dashboard</div>
      </RequireAuth>,
    );
    expect(screen.getByText("Authenticated dashboard")).toBeTruthy();
  });

  it("renders children in dev mode when GitHub OAuth is not configured", () => {
    configState.devModeEnabled = true;
    sessionState.githubOAuthEnabled = false;
    render(
      <RequireAuth>
        <div>Dev dashboard</div>
      </RequireAuth>,
    );
    expect(screen.getByText("Dev dashboard")).toBeTruthy();
  });
});

describe("Workspace switcher storage order (#22)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("preserves selected workspace id after invalidateWorkspace()", async () => {
    const store = new Map<string, string>();
    vi.stubGlobal("localStorage", {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => store.set(k, v),
      removeItem: (k: string) => store.delete(k),
      clear: () => store.clear(),
    });
    const { invalidateWorkspace, setStoredWorkspaceId } = await import("@/lib/workspace");
    invalidateWorkspace();
    setStoredWorkspaceId("ws-2");
    expect(localStorage.getItem("web_observer_workspace_id")).toBe("ws-2");
  });
});
