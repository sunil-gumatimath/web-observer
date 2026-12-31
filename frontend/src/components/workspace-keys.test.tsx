// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { WorkspaceKeys } from "./workspace-keys";
import { clearQueryCache, writeCache } from "@/lib/query-cache";
import { cacheKeys } from "@/lib/route-prefetch";

const SERVER_BASE = "https://api.sandbase.ai/v1";

const mocks = vi.hoisted(() => ({
  getWorkspaceSettings: vi.fn(),
  getModelCatalog: vi.fn(),
  updateWorkspaceKeys: vi.fn(),
}));

vi.mock("@/lib/api", () => ({ api: mocks }));

function stubApis() {
  mocks.getWorkspaceSettings.mockResolvedValue({
    as_llm_api_key: false,
    llm_api_base: SERVER_BASE,
    llm_model: "deepseek/deepseek-v4.1-flash:free",
    as_resend_api_key: false,
    email_from: "alerts@example.com",
  });
  mocks.getModelCatalog.mockResolvedValue({
    providers: [
      {
        id: "sandbase",
        label: "SandBase AI (free models)",
        base: SERVER_BASE,
        free: true,
        models: [
          {
            value: "deepseek/deepseek-v4.1-flash:free",
            label: "DeepSeek V4.1 Flash (free)",
            note: "",
            recommended: true,
          },
        ],
      },
    ],
  });
  mocks.updateWorkspaceKeys.mockResolvedValue({});
}

describe("WorkspaceKeys", () => {
  afterEach(() => {
    cleanup();
    clearQueryCache();
    mocks.getWorkspaceSettings.mockReset();
    mocks.getModelCatalog.mockReset();
    mocks.updateWorkspaceKeys.mockReset();
  });

  it("never renders an entered key and sends an explicit base with it", async () => {
    stubApis();
    render(<WorkspaceKeys workspaceId="ws-1" />);
    const keyInput = await screen.findByPlaceholderText("sk-…") as HTMLInputElement;

    expect(keyInput.type).toBe("password");
    fireEvent.change(keyInput, { target: { value: "sk-private-value" } });
    fireEvent.click(screen.getByRole("button", { name: /Save keys/ }));

    await waitFor(() => expect(mocks.updateWorkspaceKeys).toHaveBeenCalled());
    const [workspaceId, body] = mocks.updateWorkspaceKeys.mock.calls[0];
    expect(workspaceId).toBe("ws-1");
    expect(body.llm_api_key).toBe("sk-private-value");
    expect(body.llm_api_base).toBe(SERVER_BASE);
    // The secret is cleared from the input after saving.
    expect((screen.getByPlaceholderText("sk-…") as HTMLInputElement).value).toBe("");
  });

  it("shows a save error when the API rejects the configuration", async () => {
    stubApis();
    mocks.updateWorkspaceKeys.mockRejectedValue(new Error("422 base required"));
    render(<WorkspaceKeys workspaceId="ws-1" />);
    await screen.findByPlaceholderText("sk-…");

    fireEvent.change(screen.getByPlaceholderText("sk-…"), {
      target: { value: "sk-private-value" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Save keys/ }));

    await waitFor(() => expect(screen.getByText(/422 base required/)).toBeTruthy());
  });

  it("blocks custom base or model overrides client-side when no LLM API key is set (#65)", async () => {
    stubApis();
    render(<WorkspaceKeys workspaceId="ws-1" />);
    await screen.findByPlaceholderText("sk-…");

    const selects = screen.getAllByRole("combobox");
    fireEvent.change(selects[0], { target: { value: "__custom__" } });
    const customBaseInput = screen.getByPlaceholderText("https://your-gateway.example.com/v1");
    fireEvent.change(customBaseInput, { target: { value: "https://api.openai.com/v1" } });

    fireEvent.click(screen.getByRole("button", { name: /Save keys/ }));

    await waitFor(() =>
      expect(
        screen.getByText(/Enter a workspace LLM API key to save a custom LLM base URL or model/i),
      ).toBeTruthy(),
    );
    expect(mocks.updateWorkspaceKeys).not.toHaveBeenCalled();
  });

  it("preserves user edits made while mount revalidation is pending", async () => {
    stubApis();
    const nowSpy = vi.spyOn(Date, "now");
    nowSpy.mockReturnValue(1_000);
    writeCache(cacheKeys.workspaceSettings("ws-1"), {
      as_llm_api_key: false,
      llm_api_base: SERVER_BASE,
      llm_model: "deepseek/deepseek-v4.1-flash:free",
      as_resend_api_key: false,
      email_from: "cached@example.com",
    });
    // Advance beyond maxAgeMs so mount triggers background revalidation.
    nowSpy.mockReturnValue(10_000);

    let resolveFresh!: (v: unknown) => void;
    mocks.getWorkspaceSettings.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveFresh = resolve;
        }),
    );

    try {
      render(<WorkspaceKeys workspaceId="ws-1" />);
      const senderInput = screen.getByPlaceholderText("alerts@yourdomain.com") as HTMLInputElement;
      expect(senderInput.value).toBe("cached@example.com");

      fireEvent.change(senderInput, { target: { value: "edited@example.com" } });

      await waitFor(() => expect(mocks.getWorkspaceSettings).toHaveBeenCalledTimes(1));
      resolveFresh({
        as_llm_api_key: false,
        llm_api_base: SERVER_BASE,
        llm_model: "deepseek/deepseek-v4.1-flash:free",
        as_resend_api_key: false,
        email_from: "server@example.com",
      });

      await waitFor(() => {
        expect((screen.getByPlaceholderText("alerts@yourdomain.com") as HTMLInputElement).value).toBe(
          "edited@example.com",
        );
      });
    } finally {
      nowSpy.mockRestore();
    }
  });

  it("associates every form label with its control via htmlFor/id (#135)", async () => {
    stubApis();
    render(<WorkspaceKeys workspaceId="ws-1" />);
    await screen.findByLabelText("LLM API key");

    expect(screen.getByLabelText("LLM API key")).toBeTruthy();
    expect(screen.getByLabelText("Resend API key (email)")).toBeTruthy();
    expect(screen.getByLabelText("LLM base URL")).toBeTruthy();
    expect(screen.getByLabelText("LLM model")).toBeTruthy();
    expect(screen.getByLabelText("Email from (sender)")).toBeTruthy();
  });

  it("does not fall back to default catalog models when OpenAI base is selected and requires a model", async () => {
    stubApis();
    render(<WorkspaceKeys workspaceId="ws-1" />);
    await screen.findByPlaceholderText("sk-…");

    fireEvent.change(screen.getByPlaceholderText("sk-…"), {
      target: { value: "sk-openai-123" },
    });
    fireEvent.change(screen.getByLabelText("LLM base URL"), {
      target: { value: "https://api.openai.com/v1" },
    });

    // Catalog models must not remain selectable under OpenAI.
    expect(screen.queryByRole("option", { name: /DeepSeek V4.1 Flash/ })).toBeNull();

    // Saving without a custom model for OpenAI is blocked client-side.
    fireEvent.click(screen.getByRole("button", { name: /Save keys/ }));
    await waitFor(() =>
      expect(screen.getByText(/Enter an LLM model ID supported by this custom or OpenAI/i)).toBeTruthy(),
    );
    expect(mocks.updateWorkspaceKeys).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText("Custom LLM model"), {
      target: { value: "gpt-4o-mini" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Save keys/ }));

    await waitFor(() => expect(mocks.updateWorkspaceKeys).toHaveBeenCalledTimes(1));
    expect(mocks.updateWorkspaceKeys).toHaveBeenCalledWith("ws-1", {
      llm_api_key: "sk-openai-123",
      llm_api_base: "https://api.openai.com/v1",
      llm_model: "gpt-4o-mini",
    });
  });

  it("preserves server default base when entering a key with base dropdown set to server default", async () => {
    stubApis();
    render(<WorkspaceKeys workspaceId="ws-1" />);
    await screen.findByPlaceholderText("sk-…");

    fireEvent.change(screen.getByPlaceholderText("sk-…"), {
      target: { value: "sk-private-value" },
    });
    fireEvent.change(screen.getByLabelText("LLM base URL"), {
      target: { value: "" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Save keys/ }));

    await waitFor(() => expect(mocks.updateWorkspaceKeys).toHaveBeenCalledTimes(1));
    expect(mocks.updateWorkspaceKeys).toHaveBeenCalledWith("ws-1", {
      llm_api_key: "sk-private-value",
      llm_api_base: SERVER_BASE,
    });
  });

  it("allows removing a stored LLM key even when model was modified", async () => {
    stubApis();
    mocks.getWorkspaceSettings.mockResolvedValue({
      as_llm_api_key: true,
      llm_api_base: "https://api.openai.com/v1",
      llm_model: "gpt-4o-mini",
      as_resend_api_key: false,
      email_from: "alerts@example.com",
    });
    render(<WorkspaceKeys workspaceId="ws-1" />);
    await screen.findByRole("button", { name: "Remove key" });

    fireEvent.change(screen.getByLabelText("Custom LLM model"), {
      target: { value: "gpt-4o" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Remove key" }));
    fireEvent.click(screen.getByRole("button", { name: /Save keys/ }));

    await waitFor(() => expect(mocks.updateWorkspaceKeys).toHaveBeenCalledTimes(1));
    expect(mocks.updateWorkspaceKeys).toHaveBeenCalledWith("ws-1", {
      llm_api_key: "",
    });
  });

  it("warns accurately when stored key cannot be decrypted or base changes without re-entering key", async () => {
    stubApis();
    mocks.getWorkspaceSettings.mockResolvedValue({
      as_llm_api_key: true,
      llm_key_invalid: true,
      llm_using_workspace_key: false,
      llm_api_base: "https://api.openai.com/v1",
      llm_model: "gpt-4o-mini",
      as_resend_api_key: false,
      email_from: "alerts@example.com",
    });
    render(<WorkspaceKeys workspaceId="ws-1" />);
    await screen.findByText(/could not be decrypted/i);

    fireEvent.change(screen.getByLabelText("LLM base URL"), {
      target: { value: SERVER_BASE },
    });
    expect(
      screen.getByText(/Re-enter your workspace API key when changing the base URL/i),
    ).toBeTruthy();
    expect(screen.queryByText(/will send your existing stored key/i)).toBeNull();
  });

  it("notifies parent via onSettingsChange after saving a repaired key", async () => {
    stubApis();
    const onSettingsChange = vi.fn();
    const fresh = {
      as_llm_api_key: true,
      llm_key_invalid: false,
      llm_using_workspace_key: true,
      llm_api_base: SERVER_BASE,
      llm_model: "deepseek/deepseek-v4.1-flash:free",
      as_resend_api_key: false,
      email_from: "alerts@example.com",
    };
    mocks.getWorkspaceSettings
      .mockResolvedValueOnce({
        ...fresh,
        llm_key_invalid: true,
        llm_using_workspace_key: false,
      })
      .mockResolvedValueOnce(fresh);
    render(<WorkspaceKeys workspaceId="ws-1" onSettingsChange={onSettingsChange} />);
    await screen.findByText(/could not be decrypted/i);

    fireEvent.change(screen.getByLabelText("LLM API key"), { target: { value: "sk-new-valid" } });
    fireEvent.click(screen.getByRole("button", { name: /Save keys/ }));

    await waitFor(() => expect(onSettingsChange).toHaveBeenCalledWith(fresh));
  });
});
