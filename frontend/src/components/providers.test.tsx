// @vitest-environment jsdom
import { cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { AppSessionHydrator } from "@/components/providers";
import { getCurrentUserId, setCurrentUserId } from "@/lib/auth-token";
import { clearQueryCache, readCache, writeCache } from "@/lib/query-cache";
import type { MeResponse } from "@/lib/api";

const me = (id: string): MeResponse => ({
  id,
  email: `${id}@example.com`,
  github_user_id: id,
  github_login: id,
  avatar_url: null,
  is_internal: false,
  workspaces: [],
});

const anonymousMe: MeResponse = {
  id: null,
  email: null,
  github_user_id: null,
  github_login: null,
  avatar_url: null,
  is_internal: false,
  workspaces: [],
};

describe("AppSessionHydrator", () => {
  beforeEach(() => {
    clearQueryCache();
    setCurrentUserId(null);
  });

  afterEach(cleanup);

  it("keeps a cached /me that belongs to the same account", () => {
    writeCache("me", me("user-1"));
    render(<AppSessionHydrator initialMe={me("user-1")}>{null}</AppSessionHydrator>);
    expect(readCache<MeResponse>("me")?.data.id).toBe("user-1");
  });

  it("overwrites a cached /me from a different account", () => {
    writeCache("me", me("old-user"));
    setCurrentUserId("old-user");
    render(<AppSessionHydrator initialMe={me("new-user")}>{null}</AppSessionHydrator>);
    expect(readCache<MeResponse>("me")?.data.id).toBe("new-user");
    expect(getCurrentUserId()).toBe("new-user");
  });

  it("overwrites a cached /me that has no user id", () => {
    writeCache("me", anonymousMe);
    render(<AppSessionHydrator initialMe={me("new-user")}>{null}</AppSessionHydrator>);
    expect(readCache<MeResponse>("me")?.data.id).toBe("new-user");
    expect(getCurrentUserId()).toBe("new-user");
  });
});
