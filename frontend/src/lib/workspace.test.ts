import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const {
  getCurrentUserIdMock,
  setCurrentUserIdMock,
  removeItemMock,
  getItemMock,
  setItemMock,
  meMock,
  createWorkspaceMock,
} = vi.hoisted(() => ({
  getCurrentUserIdMock: vi.fn<() => string | null>(() => null),
  setCurrentUserIdMock: vi.fn(),
  removeItemMock: vi.fn(),
  getItemMock: vi.fn<() => string | null>(() => null),
  setItemMock: vi.fn(),
  meMock: vi.fn(),
  createWorkspaceMock: vi.fn(),
}));

vi.mock("@/lib/auth-token", () => ({
  getCurrentUserId: getCurrentUserIdMock,
  setCurrentUserId: setCurrentUserIdMock,
}));

vi.mock("@/lib/api", () => ({
  isGithubOAuthEnabled: vi.fn(async () => true),
  api: {
    me: meMock,
    createWorkspace: createWorkspaceMock,
    getUsage: vi.fn(),
    seed: vi.fn(),
  },
}));

vi.mock("@/lib/config", () => ({
  config: { devModeEnabled: false, devWorkspaceId: "" },
}));

describe("workspace cache invalidation", () => {
  let ensureWorkspace: typeof import("@/lib/workspace").ensureWorkspace;
  let invalidateWorkspace: typeof import("@/lib/workspace").invalidateWorkspace;
  let switchWorkspace: typeof import("@/lib/workspace").switchWorkspace;
  let readCache: typeof import("@/lib/query-cache").readCache;
  let storageListeners: Array<(e: { key: string | null; newValue: string | null }) => void>;

  beforeEach(async () => {
    storageListeners = [];
    const storage = {
      getItem: getItemMock,
      setItem: setItemMock,
      removeItem: removeItemMock,
    };
    vi.stubGlobal("localStorage", storage);
    vi.stubGlobal("window", {
      localStorage: storage,
      addEventListener: vi.fn(
        (type: string, cb: (e: { key: string | null; newValue: string | null }) => void) => {
          if (type === "storage") storageListeners.push(cb);
        },
      ),
    });
    getCurrentUserIdMock.mockReturnValue(null);
    setCurrentUserIdMock.mockClear();
    getItemMock.mockReset();
    getItemMock.mockReturnValue(null);
    removeItemMock.mockClear();
    setItemMock.mockClear();
    meMock.mockReset();
    createWorkspaceMock.mockReset();

    vi.resetModules();
    const workspaceMod = await import("@/lib/workspace");
    const queryCacheMod = await import("@/lib/query-cache");
    ensureWorkspace = workspaceMod.ensureWorkspace;
    invalidateWorkspace = workspaceMod.invalidateWorkspace;
    switchWorkspace = workspaceMod.switchWorkspace;
    readCache = queryCacheMod.readCache;
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("clears the tracked user id and the stored workspace id", () => {
    invalidateWorkspace();

    expect(setCurrentUserIdMock).toHaveBeenCalledWith(null);
    expect(removeItemMock).toHaveBeenCalledWith("web_observer_workspace_id");
  });

  it("re-resolves the workspace for the new user after invalidation", async () => {
    getCurrentUserIdMock.mockReturnValue("user-a");
    meMock.mockResolvedValueOnce({
      github_user_id: "user-a",
      workspaces: [{ id: "ws-a", name: "A", created_at: "" }],
    });
    await expect(ensureWorkspace()).resolves.toBe("ws-a");

    // Sign-out invalidates the cache and clears the tracked identity.
    getCurrentUserIdMock.mockReturnValue(null);
    invalidateWorkspace();

    getCurrentUserIdMock.mockReturnValue("user-b");
    meMock.mockResolvedValueOnce({
      github_user_id: "user-b",
      workspaces: [{ id: "ws-b", name: "B", created_at: "" }],
    });
    await expect(ensureWorkspace()).resolves.toBe("ws-b");
    expect(meMock).toHaveBeenCalledTimes(2);
  });

  it("ignores stale publication and rejection after invalidateWorkspace()", async () => {
    let rejectOldMe!: (err: Error) => void;
    meMock.mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          rejectOldMe = reject;
        }),
    );

    const oldPromise = ensureWorkspace();
    invalidateWorkspace();

    getCurrentUserIdMock.mockReturnValue("user-b");
    let resolveNewMe!: (v: unknown) => void;
    meMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveNewMe = resolve;
        }),
    );

    const newPromise = ensureWorkspace();
    rejectOldMe(new Error("aborted"));
    await expect(oldPromise).rejects.toThrow("aborted");

    const concurrentPromise = ensureWorkspace();
    expect(meMock).toHaveBeenCalledTimes(2);

    resolveNewMe({
      github_user_id: "user-b",
      workspaces: [{ id: "ws-b", name: "B", created_at: "" }],
    });
    await expect(Promise.all([newPromise, concurrentPromise])).resolves.toEqual(["ws-b", "ws-b"]);
    expect(readCache<string>("activeWorkspaceId")?.data).toBe("ws-b");
  });

  it("preserves the identity marker across switchWorkspace so user switches are still detected (#71)", async () => {
    getCurrentUserIdMock.mockReturnValue("user-a");
    meMock.mockResolvedValueOnce({
      github_user_id: "user-a",
      workspaces: [
        { id: "ws-a1", name: "A1", created_at: "" },
        { id: "ws-a2", name: "A2", created_at: "" },
      ],
    });
    await expect(ensureWorkspace()).resolves.toBe("ws-a1");

    setCurrentUserIdMock.mockClear();
    switchWorkspace("ws-a2");
    expect(setCurrentUserIdMock).toHaveBeenLastCalledWith("user-a");
    expect(readCache<string>("activeWorkspaceUid")?.data).toBe("user-a");

    await expect(ensureWorkspace()).resolves.toBe("ws-a2");
    expect(meMock).toHaveBeenCalledTimes(1);

    getCurrentUserIdMock.mockReturnValue("user-b");
    meMock.mockResolvedValueOnce({
      github_user_id: "user-b",
      workspaces: [{ id: "ws-b1", name: "B1", created_at: "" }],
    });
    await expect(ensureWorkspace()).resolves.toBe("ws-b1");
    expect(meMock).toHaveBeenCalledTimes(2);
  });

  it("never returns an old workspace ID on a stale generation even when non-empty (#135)", async () => {
    let resolveOldMe!: (v: unknown) => void;
    meMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveOldMe = resolve;
        }),
    );

    const oldPromise = ensureWorkspace();
    invalidateWorkspace();

    resolveOldMe({
      github_user_id: "user-a",
      workspaces: [{ id: "ws-old", name: "Old", created_at: "" }],
    });
    await expect(oldPromise).rejects.toThrow(/stale|unavailable/i);
  });

  it("adopts a newer in-flight resolution when an older /me resolves stale", async () => {
    let resolveOldMe!: (v: unknown) => void;
    meMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveOldMe = resolve;
        }),
    );

    const oldPromise = ensureWorkspace();
    invalidateWorkspace();

    getCurrentUserIdMock.mockReturnValue("user-b");
    meMock.mockResolvedValueOnce({
      github_user_id: "user-b",
      workspaces: [{ id: "ws-new", name: "New", created_at: "" }],
    });
    const newPromise = ensureWorkspace();

    resolveOldMe({
      github_user_id: "user-a",
      workspaces: [{ id: "ws-old", name: "Old", created_at: "" }],
    });
    await expect(oldPromise).resolves.toBe("ws-new");
    await expect(newPromise).resolves.toBe("ws-new");
  });

  it("resets cached workspace promise on cross-tab storage change and re-validates instead of trusting e.newValue", async () => {
    expect(storageListeners).toHaveLength(1);

    getCurrentUserIdMock.mockReturnValue("user-a");
    meMock.mockResolvedValueOnce({
      github_user_id: "user-a",
      workspaces: [{ id: "ws-a", name: "A", created_at: "" }],
    });
    await expect(ensureWorkspace()).resolves.toBe("ws-a");

    // Simulate another tab writing an unvalidated workspace ID to localStorage.
    getItemMock.mockReturnValue("ws-unvalidated");
    storageListeners[0]!({
      key: "web_observer_workspace_id",
      newValue: "ws-unvalidated",
    });

    expect(readCache<string>("activeWorkspaceId")).toBeUndefined();
    meMock.mockResolvedValueOnce({
      github_user_id: "user-a",
      workspaces: [{ id: "ws-a", name: "A", created_at: "" }],
    });
    await expect(ensureWorkspace()).resolves.toBe("ws-a");
    expect(meMock).toHaveBeenCalledTimes(2);
  });
});
