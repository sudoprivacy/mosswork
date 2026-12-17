import { cpSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";

export function brandPublicDir(root: string, brand: string): string {
  const original = path.join(root, "public");
  if (brand === "mosswork") return original;
  if (brand !== "shubao") throw new Error(`Unknown build brand: ${brand}`);
  const staging = mkdtempSync(path.join(tmpdir(), "mosswork-brand-"));
  process.once("exit", () => rmSync(staging, { recursive: true, force: true }));
  cpSync(original, staging, { recursive: true });
  cpSync(path.join(root, "../brands", brand, "public"), staging, {
    recursive: true,
  });
  return staging;
}
