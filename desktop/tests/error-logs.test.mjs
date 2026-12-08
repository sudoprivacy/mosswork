import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { test } from "node:test";

const require = createRequire(
  new URL("../../dashboard/package.json", import.meta.url),
);
const { JSDOM } = require("jsdom");
const html = await readFile(
  new URL("../src/assets/error-logs.html", import.meta.url),
  "utf8",
);
const script = (
  await readFile(
    new URL("../src/assets/error-logs.js", import.meta.url),
    "utf8",
  )
).replace(
  'import { Call, Events } from "/wails/runtime.js";',
  "const { Call, Events } = window.native;",
);

for (const locale of ["zh", "en"]) {
  test(`log window lists every source and opens folders without account login (${locale})`, async () => {
    const dom = new JSDOM(html, { runScripts: "outside-only" });
    const { window } = dom;
    const document = window.document;
    const opened = [];
    let fail = false;
    let notify;
    window.native = {
      Call: {
        ByName: async (name, ...args) => {
          if (name === "main.App.GetSettings") return { locale };
          if (name === "main.App.GetErrorLogLocations") {
            if (fail) throw new Error("listing failed");
            return [
              {
                id: "desktop",
                kind: "desktop",
                path: "logs/<img src=x>",
                exists: true,
              },
              { id: "local", kind: "local", path: "local/logs", exists: false },
              {
                id: "runtime:a",
                kind: "runtime",
                path: "account-a/logs",
                exists: true,
              },
              {
                id: "runtime:b",
                kind: "runtime",
                path: "account-b/logs",
                exists: true,
              },
            ];
          }
          assert.equal(name, "main.App.OpenErrorLogFolder");
          opened.push(args[0]);
        },
      },
      Events: {
        On(name, callback) {
          assert.equal(name, "desktop:error-logs:refresh");
          notify = callback;
          return () => {};
        },
      },
    };
    try {
      await window.eval(`(async () => { ${script} })()`);
      assert.equal(
        document.getElementById("title").textContent,
        locale === "zh" ? "错误日志" : "Error logs",
      );
      const rows = document.querySelectorAll("#locations article");
      assert.equal(rows.length, 4);
      assert.equal(rows[0].querySelector("img"), null);
      assert.equal(rows[1].querySelector("button").disabled, true);
      rows[2].querySelector("button").click();
      await new Promise(setImmediate);
      assert.deepEqual(opened, ["runtime:a"]);

      fail = true;
      document.getElementById("refresh").click();
      await new Promise(setImmediate);
      assert.ok(document.getElementById("status").textContent);
      fail = false;
      await Promise.all([notify(), notify()]);
      assert.equal(document.querySelectorAll("#locations article").length, 4);
      assert.equal(document.getElementById("status").textContent, "");
      assert.equal(document.getElementById("refresh").disabled, false);
    } finally {
      window.dispatchEvent(new window.Event("pagehide"));
      window.close();
    }
  });
}
