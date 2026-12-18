export function formatMicroCny(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  const micro = Math.trunc(value);
  const fractionDigits = micro % 10_000 === 0 ? 2 : 6;
  return `¥${(micro / 1_000_000).toLocaleString("en-US", {
    minimumFractionDigits: fractionDigits,
    maximumFractionDigits: fractionDigits,
  })}`;
}
