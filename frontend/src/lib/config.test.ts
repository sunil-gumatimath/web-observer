import { afterEach, describe, expect, it, vi } from "vitest";

describe("production internal-token configuration", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.resetModules();
  });

  it("never exposes the internal API token in a production build", async () => {
    vi.stubEnv("NODE_ENV", "production");
    vi.stubEnv("NEXT_PUBLIC_INTERNAL_API_TOKEN", "owner-equivalent-secret");
    vi.resetModules();

    const { config } = await import("./config");

    expect(config.internalToken).toBe("");
  });
});
