import { describe, expect, it } from "vitest";
import { formatMicroCny } from "./formatMicroCny";

describe("formatMicroCny", () => {
  it("keeps whole-cent values at two decimals", () => {
    expect(formatMicroCny(1000000)).toBe("¥1.00");
    expect(formatMicroCny(-10000)).toBe("¥-0.01");
  });

  it("keeps sub-cent consumption visible", () => {
    expect(formatMicroCny(1)).toBe("¥0.000001");
    expect(formatMicroCny(-1)).toBe("¥-0.000001");
    expect(formatMicroCny(1290001)).toBe("¥1.290001");
  });
});
