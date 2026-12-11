import { describe, expect, it } from "vitest";
import { bundledExpertAvatarArtwork } from "./bundledExpertAvatars";

describe("bundledExpertAvatarArtwork", () => {
  it("recognizes known local portraits with query strings", () => {
    expect(
      bundledExpertAvatarArtwork(" /experts/avatars/team-host.svg?v=2#icon "),
    ).toBe("orchestrator");
  });

  it.each([
    "/api/agents/agent-1/avatar?v=2",
    "https://cdn.example.com/experts/avatars/team-host.svg",
    "/experts/avatars/custom.svg",
    "/experts/avatars/custom/team-host.svg",
    null,
    undefined,
  ])("preserves custom or absent portrait %s", (url) => {
    expect(bundledExpertAvatarArtwork(url)).toBeUndefined();
  });
});
