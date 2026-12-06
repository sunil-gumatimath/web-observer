// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { HttpRequestFields } from "@/components/monitor-form-fields";
import { parseHeadersInput } from "@/lib/monitor-form";

describe("Tier 2.2 JSON API request helpers and UI", () => {
  afterEach(() => {
    cleanup();
  });

  it("parseHeadersInput parses Name: Value lines and rejects malformed or forbidden headers", () => {
    expect(parseHeadersInput("")).toEqual({ headers: null, error: null });
    expect(
      parseHeadersInput("Authorization: Bearer abc:123\nX-Env: prod\n"),
    ).toEqual({
      headers: { Authorization: "Bearer abc:123", "X-Env": "prod" },
      error: null,
    });
    expect(parseHeadersInput("NoColonLine").error).toMatch(/Header: Value/i);
    expect(parseHeadersInput("Host: evil.example").error).toMatch(/Host/i);
  });

  it("HttpRequestFields toggles GET/POST, shows body editor on POST, and preserves stored header indicator", () => {
    const onHttpMethodChange = vi.fn();
    const onClearStoredHeadersChange = vi.fn();

    const { rerender } = render(
      <HttpRequestFields
        httpMethod="GET"
        onHttpMethodChange={onHttpMethodChange}
        headersRaw=""
        onHeadersRawChange={vi.fn()}
        configuredHeaderNames={["Authorization", "X-Env"]}
        clearStoredHeaders={false}
        onClearStoredHeadersChange={onClearStoredHeadersChange}
        requestBody=""
        onRequestBodyChange={vi.fn()}
      />,
    );

    expect(screen.getByText(/Stored headers: Authorization, X-Env/i)).toBeTruthy();
    expect(screen.queryByLabelText(/Request body/i)).toBeNull();

    fireEvent.change(screen.getByLabelText(/HTTP method/i), { target: { value: "POST" } });
    expect(onHttpMethodChange).toHaveBeenCalledWith("POST");

    rerender(
      <HttpRequestFields
        httpMethod="POST"
        onHttpMethodChange={onHttpMethodChange}
        headersRaw=""
        onHeadersRawChange={vi.fn()}
        configuredHeaderNames={["Authorization"]}
        clearStoredHeaders={false}
        onClearStoredHeadersChange={onClearStoredHeadersChange}
        requestBody='{"query":"{ status }"}'
        onRequestBodyChange={vi.fn()}
      />,
    );
    expect((screen.getByLabelText(/Request body/i) as HTMLTextAreaElement).value).toBe(
      '{"query":"{ status }"}',
    );
  });
});
