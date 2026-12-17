import { readFile, stat } from "node:fs/promises";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
const require = createRequire(
  new URL("../../dashboard/package.json", import.meta.url),
);
const { build } = require("esbuild");
const assetDir =
  process.argv[2] ?? fileURLToPath(new URL("../src/assets/", import.meta.url));
await build({
  entryPoints: [fileURLToPath(new URL("./main.tsx", import.meta.url))],
  bundle: true,
  format: "esm",
  minify: true,
  jsx: "automatic",
  nodePaths: [
    fileURLToPath(new URL("../../dashboard/node_modules", import.meta.url)),
  ],
  external: ["/wails/runtime.js"],
  outfile: path.join(assetDir, "login.bundle.js"),
  define: {
    "process.env.NODE_ENV": '"production"',
    "process.env.MOSSWORK_BUILD_BRAND": JSON.stringify(
      process.env.MOSSWORK_BUILD_BRAND ?? "mosswork",
    ),
  },
  target: ["safari16", "chrome110"],
});

const html = await readFile(path.join(assetDir, "login.html"), "utf8");
for (const [, name] of html.matchAll(
  /(?:src|href)="\/(login\.bundle\.(?:js|css))"/g,
)) {
  if ((await stat(path.join(assetDir, name))).size === 0)
    throw new Error(`Empty login asset: ${name}`);
}
