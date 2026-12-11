import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { createElement } from "react";
import {
  EXPERT_ICON_NAMES,
  ExpertIcon,
  iconForName,
  normalizeAgentScopedApiUrl,
  resolveExpertAvatarUrl,
} from "./iconForName";

describe("normalizeAgentScopedApiUrl", () => {
  it("encodes bridge shadow agent ids the same way as chat WS paths", () => {
    const id = "bridge:01CID:01REMOTE";
    expect(normalizeAgentScopedApiUrl(`/api/agents/${id}/avatar`)).toBe(
      `/api/agents/${encodeURIComponent(id)}/avatar`,
    );
  });

  it("does not double-encode an already percent-encoded agent id", () => {
    const id = "bridge:01CID:01REMOTE";
    const encoded = `/api/agents/${encodeURIComponent(id)}/avatar`;
    expect(normalizeAgentScopedApiUrl(encoded)).toBe(encoded);
  });

  it("preserves query strings on avatar URLs", () => {
    const id = "bridge:01CID:01REMOTE";
    expect(normalizeAgentScopedApiUrl(`/api/agents/${id}/avatar?v=3`)).toBe(
      `/api/agents/${encodeURIComponent(id)}/avatar?v=3`,
    );
  });

  it("leaves non-agent paths unchanged", () => {
    expect(normalizeAgentScopedApiUrl("/experts/avatars/scene-tech.svg")).toBe(
      "/experts/avatars/scene-tech.svg",
    );
  });
});

describe("resolveExpertAvatarUrl", () => {
  it("normalizes bridge avatar API paths", () => {
    const id = "bridge:01CID:01REMOTE";
    expect(resolveExpertAvatarUrl(`/api/agents/${id}/avatar`)).toBe(
      `/api/agents/${encodeURIComponent(id)}/avatar`,
    );
  });

  it("returns null for empty input", () => {
    expect(resolveExpertAvatarUrl(null)).toBeNull();
    expect(resolveExpertAvatarUrl("  ")).toBeNull();
  });
});

describe("expert icon artwork", () => {
  it.each(EXPERT_ICON_NAMES)(
    "uses geometric artwork for configured icon %s",
    (name) => {
      const markup = renderToStaticMarkup(iconForName(name));
      expect(markup).toContain("data-avatar-artwork=");
      expect(markup).not.toContain("lucide");
    },
  );

  it("uses geometric expert artwork for missing or unknown names", () => {
    for (const name of [null, undefined, "unknown"]) {
      expect(renderToStaticMarkup(iconForName(name))).toContain(
        'data-avatar-artwork="expert"',
      );
    }
  });
});

describe("bundled expert portraits", () => {
  it.each([
    ["general-assistant", "expert"],
    ["multi-agent-orchestrator", "orchestrator"],
    ["team-host", "orchestrator"],
    ["ai-safety-guardian", "shield"],
    ["tencentcloud-api", "cloud"],
    ["news-trend", "news"],
    ["parenting-companion", "family"],
    ["karpathy-knowledge-base", "knowledge"],
    ["ai-coding-coach", "coding"],
  ])("renders %s with theme-aware %s artwork", (id, artwork) => {
    const markup = renderToStaticMarkup(
      createElement(ExpertIcon, {
        iconUrl: `/experts/avatars/${id}.svg?v=2`,
        size: 44,
      }),
    );
    expect(markup).toContain(`data-avatar-artwork="${artwork}"`);
    expect(markup).toContain("var(--fn-text-secondary");
    expect(markup).toContain("var(--fn-color-brand-light)");
    expect(markup).not.toContain("<img");
  });
});
