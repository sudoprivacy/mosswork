import { describe, expect, it } from "vitest";
import { inviteShareUrl } from "./invites";

describe("inviteShareUrl", () => {
  const code = "A+B";
  const invite_url = "https://employees.example:8443/invite?code=A%2BB";

  it("copies the configured employee URL even from another origin", () => {
    expect(
      inviteShareUrl({ code, invite_url, public_origin_configured: true }),
    ).toBe(invite_url);
  });

  it.each([false, undefined])(
    "uses the browser origin without a configured employee URL (%s)",
    (configured) => {
      expect(
        inviteShareUrl({
          code,
          invite_url,
          public_origin_configured: configured,
        }),
      ).toBe(window.location.origin + "/invite?code=A%2BB");
    },
  );
});
