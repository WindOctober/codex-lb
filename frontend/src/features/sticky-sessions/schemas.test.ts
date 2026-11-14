import { describe, expect, it } from "vitest";

import {
  StickySessionEntrySchema,
  StickySessionIdentifierSchema,
  StickySessionsDeleteRequestSchema,
  StickySessionsListParamsSchema,
  StickySessionsListResponseSchema,
  StickySessionsPurgeRequestSchema,
} from "@/features/sticky-sessions/schemas";

describe("StickySessionEntrySchema", () => {
  it("parses sticky session metadata", () => {
    const parsed = StickySessionEntrySchema.parse({
      tenantId: "tenant:alpha",
      key: "thread_123",
      displayName: "sticky-a@example.com",
      kind: "prompt_cache",
      createdAt: "2026-03-10T12:00:00Z",
      updatedAt: "2026-03-10T12:05:00Z",
      expiresAt: "2026-03-10T12:10:00Z",
      isStale: false,
    });

    expect(parsed.kind).toBe("prompt_cache");
    expect(parsed.tenantId).toBe("tenant:alpha");
    expect(parsed.displayName).toBe("sticky-a@example.com");
    expect(parsed.expiresAt).toBe("2026-03-10T12:10:00Z");
  });
});

describe("StickySessionsListResponseSchema", () => {
  it("defaults entries and stalePromptCacheCount", () => {
    const parsed = StickySessionsListResponseSchema.parse({});
    expect(parsed.entries).toEqual([]);
    expect(parsed.stalePromptCacheCount).toBe(0);
    expect(parsed.total).toBe(0);
    expect(parsed.hasMore).toBe(false);
  });
});

describe("StickySessionsListParamsSchema", () => {
  it("defaults pagination parameters", () => {
    const parsed = StickySessionsListParamsSchema.parse({});
    expect(parsed).toEqual({
      staleOnly: false,
      accountQuery: "",
      keyQuery: "",
      sortBy: "updated_at",
      sortDir: "desc",
      offset: 0,
      limit: 10,
    });
  });
});

describe("StickySessionIdentifierSchema", () => {
  it("parses composite sticky-session identities", () => {
    const parsed = StickySessionIdentifierSchema.parse({
      tenantId: "tenant:alpha",
      key: "thread_123",
      kind: "prompt_cache",
    });

    expect(parsed).toEqual({
      tenantId: "tenant:alpha",
      key: "thread_123",
      kind: "prompt_cache",
    });
  });

  it("keeps equal key and kind values distinct across tenants", () => {
    const parsed = StickySessionsDeleteRequestSchema.parse({
      sessions: [
        { tenantId: "tenant:alpha", key: "shared", kind: "codex_session" },
        { tenantId: "tenant:beta", key: "shared", kind: "codex_session" },
      ],
    });

    expect(parsed.sessions).toHaveLength(2);
  });
});

describe("StickySessionsPurgeRequestSchema", () => {
  it("defaults staleOnly to true", () => {
    const parsed = StickySessionsPurgeRequestSchema.parse({});
    expect(parsed.staleOnly).toBe(true);
  });
});
