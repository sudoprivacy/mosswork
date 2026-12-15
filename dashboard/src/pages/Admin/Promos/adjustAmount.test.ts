import { describe, expect, it } from "vitest";
import { adjustAmountError } from "./adjustAmount";

describe("credit adjustment input", () => {
  it.each([
    " -0.000001 ",
    "+.5",
    ".5e-6",
    "2.75E+3",
    "9223372036854.775807",
    "-9223372036854.775808",
  ])("accepts %s", (value) => expect(adjustAmountError(value)).toBeNull());
  it.each(["0", "-0.00000049", "0e100000", "1e-99999"])(
    "recognizes %s as zero micro-CNY",
    (value) => expect(adjustAmountError(value)).toBe("promos.adjustZero"),
  );
  it.each([
    "",
    ".",
    "+",
    "1,000.00",
    "1_000",
    "NaN",
    "Infinity",
    "0xFF",
    "０",
    "1e999999",
    "9223372036854.7758075",
    "-9223372036854.7758085",
  ])("rejects %s", (value) =>
    expect(adjustAmountError(value)).toBe(
      "apiErrors.CREDIT_ADJUST_AMOUNT_INVALID",
    ),
  );
});
