// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";

const sessionState = vi.hoisted(() => ({
  isLoaded: true,
  isSignedIn: false,
  githubOAuthEnabled: true,
  me: null,
  refresh: vi.fn(),
  signOut: vi.fn(),
}));

const configState = vi.hoisted(() => ({
  devModeEnabled: false,
  devWorkspaceId: "",
  apiBaseUrl: "",
  serverApiBaseUrl: "http://127.0.0.1:8002",
  sessionCookieName: "wo_session",
  internalToken: "",
  cfBeaconToken: "cf-token",
}));

const apiMocks = vi.hoisted(() => ({
  me: vi.fn(),
  previewInvite: vi.fn(),
  redeemInvite: vi.fn(),
  getPublicShare: vi.fn(),
}));

vi.mock("next/link", () => ({
  default: ({
    href,
    children,
    ...rest
  }: {
    href: string;
    children: ReactNode;
    [key: string]: unknown;
  }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

vi.mock("next/navigation", () => ({
  useParams: () => ({ token: "test-token" }),
  useRouter: () => ({ push: vi.fn() }),
}));

vi.mock("next/script", () => ({
  default: ({ id, src }: { id?: string; src?: string }) => (
    <span data-testid={id} data-src={src} />
  ),
}));

vi.mock("@/components/providers", () => ({
  useSession: () => sessionState,
}));

vi.mock("@/lib/config", () => ({
  config: configState,
}));

vi.mock("@/lib/api", () => {
  class ApiError extends Error {
    status: number;
    body: unknown;
    constructor(status: number, message: string, body: unknown) {
      super(message);
      this.status = status;
      this.body = body;
    }
  }
  return {
    ApiError,
    api: apiMocks,
    brandAssetUrl: () => null,
  };
});

import { ApiError } from "@/lib/api";
import { CfWebAnalyticsBeacon } from "@/components/cf-web-analytics-beacon";
import HomePage from "./page";
import NotFound from "./not-found";
import PublicSharePage from "./share/[token]/page";
import InvitePage from "./invite/[token]/page";

describe("Public pages & shell regressions (#114, #116, #126)", () => {
  beforeEach(() => {
    sessionState.isLoaded = true;
    sessionState.isSignedIn = false;
    sessionState.githubOAuthEnabled = true;
    configState.devModeEnabled = false;
    vi.clearAllMocks();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("forces dark theme wrapper and 10-mode copy on landing page", () => {
    const { container } = render(<HomePage />);
    const wrapper = container.firstElementChild as HTMLElement;
    expect(wrapper.className).toContain("dark");
    expect(wrapper.getAttribute("data-theme")).toBe("dark");
    expect(screen.getByText(/Ten modes/i)).toBeTruthy();
    expect(screen.getByText(/HTML \/ meta/i)).toBeTruthy();
    expect(screen.getByRole("main")).toBeTruthy();
  });

  it("renders a main landmark on NotFound", () => {
    render(<NotFound />);
    expect(screen.getByRole("main")).toBeTruthy();
  });

  it("renders friendly error state and main landmark on invalid share token", async () => {
    apiMocks.getPublicShare.mockRejectedValueOnce(
      new ApiError(404, "Not Found", { detail: "Not Found" }),
    );
    render(<PublicSharePage />);
    await waitFor(() => {
      expect(screen.getByText("Link unavailable")).toBeTruthy();
    });
    expect(screen.getByRole("main")).toBeTruthy();
    expect(screen.queryByText("Not Found")).toBeNull();
    expect(
      screen.getByText("This share link is invalid, expired, or has been revoked."),
    ).toBeTruthy();
  });

  it("does not call api.me() when signed out on invite page and shows friendly error", async () => {
    apiMocks.previewInvite.mockRejectedValueOnce(
      new ApiError(404, "Not Found", { detail: "Not Found" }),
    );
    render(<InvitePage />);
    await waitFor(() => {
      expect(screen.getByText("Invite unavailable")).toBeTruthy();
    });
    expect(apiMocks.me).not.toHaveBeenCalled();
    expect(screen.getByRole("main")).toBeTruthy();
    expect(screen.queryByText("Not Found")).toBeNull();
    expect(
      screen.getByText("This invite link is invalid, expired, or has already been used."),
    ).toBeTruthy();
  });

  it("skips CF Web Analytics beacon on localhost/127.0.0.1 and renders on prod hosts", () => {
    vi.stubGlobal("location", { hostname: "127.0.0.1" });
    const { rerender } = render(<CfWebAnalyticsBeacon token="tok" />);
    expect(screen.queryByTestId("cf-web-analytics-beacon")).toBeNull();

    vi.stubGlobal("location", { hostname: "localhost" });
    rerender(<CfWebAnalyticsBeacon token="tok2" />);
    expect(screen.queryByTestId("cf-web-analytics-beacon")).toBeNull();

    vi.stubGlobal("location", { hostname: "app.webobserver.dev" });
    rerender(<CfWebAnalyticsBeacon token="tok3" />);
    expect(screen.getByTestId("cf-web-analytics-beacon").getAttribute("data-src")).toBe(
      "https://static.cloudflareinsights.com/beacon.min.js",
    );
  });

  it("does not render non-http(s) monitor.url as an anchor on share page (#135)", async () => {
    apiMocks.getPublicShare.mockResolvedValueOnce({
      monitor: {
        monitor_id: "m-1",
        name: "Unsafe Link",
        url: "javascript:alert(1)",
        mode: "page_content",
        brand: null,
        watch_note: null,
      },
      total: 0,
      alerts: [],
    });
    render(<PublicSharePage />);
    await waitFor(() => {
      expect(screen.getByText("javascript:alert(1)")).toBeTruthy();
    });
    const el = screen.getByText("javascript:alert(1)");
    expect(el.tagName).toBe("SPAN");
  });
});
