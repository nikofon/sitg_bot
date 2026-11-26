import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiClient, ApiError } from "./client";

const session = {
  csrf_token: "csrf-test-token",
  expires_at: "2099-01-01T00:00:00Z",
  locale: "en",
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("ApiClient", () => {
  beforeEach(() => vi.restoreAllMocks());

  it("rejects keyboard-WebApp empty initData before attempting a session or training route", async () => {
    // Telegram documents WebAppInitData as empty for reply-keyboard launches.
    // A stable /training?_launch=1 URL is routing metadata, not authentication.
    const fetcher = vi.fn<typeof fetch>();
    const client = new ApiClient("", fetcher);
    await expect(client.request("/api/miniapp/routes/resolve?path=/training"))
      .rejects.toMatchObject({ code: "authentication_required", status: 401 });
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("authenticates and protects mutations", async () => {
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(jsonResponse(session))
      .mockResolvedValueOnce(jsonResponse({ ok: true }));
    const client = new ApiClient("signed-init-data", fetcher);

    await client.request("/api/miniapp/action", { method: "POST", body: { value: 1 } });

    const authentication = fetcher.mock.calls[0];
    expect(authentication?.[0]).toBe("/api/miniapp/session");
    const mutation = fetcher.mock.calls[1]?.[1];
    expect(new Headers(mutation?.headers).get("X-CSRF-Token")).toBe("csrf-test-token");
    expect(new Headers(mutation?.headers).get("X-Idempotency-Key")?.length).toBeGreaterThanOrEqual(8);
    expect(mutation?.credentials).toBe("include");
  });

  it("refreshes and retries once after an expired cookie", async () => {
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(jsonResponse(session))
      .mockResolvedValueOnce(jsonResponse({ error: { code: "authentication_required" } }, 401))
      .mockResolvedValueOnce(jsonResponse({ ...session, csrf_token: "rotated-token" }))
      .mockResolvedValueOnce(jsonResponse({ items: [] }));
    const client = new ApiClient("signed-init-data", fetcher);

    await expect(client.request("/api/miniapp/items")).resolves.toEqual({ items: [] });
    expect(fetcher.mock.calls.map((call) => call[0])).toEqual([
      "/api/miniapp/session",
      "/api/miniapp/items",
      "/api/miniapp/session/refresh",
      "/api/miniapp/items",
    ]);
  });

  it("maps server failures to stable errors without exposing server text", async () => {
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(jsonResponse(session))
      .mockResolvedValueOnce(
        jsonResponse({ error: { code: "forbidden", message: "sensitive details" } }, 403),
      );
    const client = new ApiClient("signed-init-data", fetcher);

    const failure = await client.request("/api/miniapp/private").catch((error: unknown) => error);
    expect(failure).toBeInstanceOf(ApiError);
    expect(failure).toMatchObject({ code: "forbidden", message: "forbidden" });
  });

  it("downloads authenticated binary data, refreshing an expired session without parsing it as JSON", async () => {
    const fetcher = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(jsonResponse(session))
      .mockResolvedValueOnce(jsonResponse({ error: { code: "authentication_required" } }, 401))
      .mockResolvedValueOnce(jsonResponse({ ...session, csrf_token: "rotated-token" }))
      .mockResolvedValueOnce(new Response("PK-deck", { headers: { "Content-Type": "application/octet-stream" } }));
    const client = new ApiClient("signed", fetcher);
    const controller = new AbortController();
    const blob = await client.download("/api/miniapp/knowledge/anki_export", { signal: controller.signal });
    expect(await blob.text()).toBe("PK-deck");
    for (const call of [fetcher.mock.calls[1], fetcher.mock.calls[3]]) {
      expect(call?.[1]).toMatchObject({ method: "GET", credentials: "include", redirect: "error", signal: controller.signal });
    }
  });

  it.each([
    [400, { error: { code: "validation_failed", message_key: "error.anki_invalid_package", message: "private archive" } }, "validation_failed"],
    [200, { html: "not a deck" }, "invalid_response"],
  ])("does not download JSON/error pages (%s)", async (status, body, code) => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(jsonResponse(session))
      .mockResolvedValueOnce(jsonResponse(body, status));
    await expect(new ApiClient("signed", fetcher).download("/api/miniapp/knowledge/anki_export"))
      .rejects.toMatchObject({ code });
  });

  it("preserves localized failure keys and details for lobby actions", async () => {
    const fetcher = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(jsonResponse(session))
      .mockResolvedValueOnce(jsonResponse({ error: {
        code: "validation_failed", message_key: "lobby.readiness.insufficient_fresh_content",
        details: { available: 1, required: 3 },
      } }, 400));
    const client = new ApiClient("signed-init-data", fetcher);

    await expect(client.request("/api/miniapp/lobbies/ref/start", { method: "POST" }))
      .rejects.toMatchObject({
        code: "validation_failed", messageKey: "lobby.readiness.insufficient_fresh_content",
        details: { available: 1, required: 3 },
      });
  });
});
