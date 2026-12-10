import { describe, expect, it, vi } from "vitest";

// These tests exercise markdown helpers, not browser-only file rendering.
vi.mock("../Workspace/components/FileViewer", () => ({ default: () => null }));
import { buildSkillMarkdown } from "./components/SkillDrawer";
import {
  isSkillManifestPath,
  parseSkillPreviewFromMarkdown,
  skillDirectoryPath,
  skillManifestPath,
} from "./skillMarkdown";

describe("parseSkillPreviewFromMarkdown", () => {
  it("reads name, description, and mosswork emoji from SKILL.md", () => {
    const md = buildSkillMarkdown({
      name: "My Skill",
      description: "Does work",
      emoji: "🛠️",
      metadata: [],
      body: "Body",
    });
    expect(parseSkillPreviewFromMarkdown(md, "my-skill")).toEqual({
      emoji: "🛠️",
      name: "My Skill",
      description: "Does work",
    });
  });
});

describe("isSkillManifestPath", () => {
  it("matches SKILL.md paths", () => {
    const root = "/skills/foo";
    expect(isSkillManifestPath("/skills/foo/SKILL.md", root)).toBe(true);
    expect(isSkillManifestPath("/skills/foo/assets/foo/SKILL.md", root)).toBe(
      false,
    );
    expect(isSkillManifestPath("notes.txt", root)).toBe(false);
  });
});

describe("skillDirectoryPath", () => {
  it("maps workspace and builtin roots", () => {
    expect(skillDirectoryPath({ kind: "workspace", slug: "demo" })).toBe(
      "/skills/demo",
    );
    expect(skillDirectoryPath({ kind: "builtin", slug: "demo" })).toBe(
      "/_builtin_skills/demo",
    );
  });

  it("builds manifest path", () => {
    expect(skillManifestPath({ kind: "workspace", slug: "demo" })).toBe(
      "/skills/demo/SKILL.md",
    );
  });
});
