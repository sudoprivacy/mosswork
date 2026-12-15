export function adjustAmountError(value: unknown) {
  const parts = /^([+-]?)([0-9]*)(?:\.([0-9]*))?(?:e([+-]?[0-9]+))?$/i.exec(
    String(value ?? "").trim(),
  );
  if (!parts || !(parts[2] || parts[3]))
    return "apiErrors.CREDIT_ADJUST_AMOUNT_INVALID";
  const fraction = parts[3] ?? "";
  const digits = (parts[2] + fraction).replace(/^0+/, "");
  const places = digits.length - fraction.length + Number(parts[4] ?? 0) + 6;
  if (!digits || places < 0) return "promos.adjustZero";
  if (places > 19) return "apiErrors.CREDIT_ADJUST_AMOUNT_INVALID";
  // Round the absolute amount to micro-CNY before comparing the int64 limits.
  const whole = digits.slice(0, places).padEnd(places, "0");
  const micros =
    BigInt(whole || "0") + (digits.charAt(places) >= "5" ? 1n : 0n);
  const limit = parts[1] === "-" ? 9223372036854775808n : 9223372036854775807n;
  if (micros > limit) return "apiErrors.CREDIT_ADJUST_AMOUNT_INVALID";
  return micros === 0n ? "promos.adjustZero" : null;
}
