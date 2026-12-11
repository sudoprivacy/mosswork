// Runs inside the disposable connector container. Keep package installation and
// the MCP program in separate environments. Never forward third-party stderr.
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

async function start(spec, first, input) {
  const requestId = JSON.parse(first.subarray(0, first.indexOf(10))).id;
  function fail(reason) {
    process.stdout.write(JSON.stringify({jsonrpc: "2.0", id: requestId,
      error: {code: -32603, message: reason}}) + "\n", () => process.exit(1));
  }
  if (fs.existsSync("/run/egress")) {
    const net = require("node:net");
    const socket = "/run/egress/proxy.sock";
    if (!fs.existsSync(socket)) return fail("MCP runner: egress proxy is offline");
    const proxy = net.createServer(client => {
      const target = net.connect(socket);
      target.on("error", () => client.destroy());
      client.on("error", () => target.destroy());
      client.on("close", () => target.destroy());
      client.pipe(target).pipe(client);
    });
    await new Promise(resolve => proxy.listen(0, "127.0.0.1", resolve));
    const address = "http://127.0.0.1:" + proxy.address().port;
    Object.assign(process.env, {HTTPS_PROXY: address, HTTP_PROXY: address, NODE_USE_ENV_PROXY: "1"});
  }
  let {command, args = [], env = {}} = spec;
  if (command === "npx") {
    if (args[0] === "-y" || args[0] === "--yes") args = args.slice(1);
    const pkg = args[0];
    if (!pkg || !/^(@[\w.-]+\/)?[a-z0-9][\w.-]*(?:@[\w.^~+-]+)?$/.test(pkg))
      return fail("MCP runner: use npx [--yes] package[@version] [arguments]");
    const child = spawn("npm", ["install", "--ignore-scripts", "--no-audit", "--no-fund", "--no-save", pkg],
      {stdio: "ignore"});
    const status = await new Promise(resolve => {
      child.once("error", () => resolve(1));
      child.once("close", resolve);
    });
    if (status !== 0) return fail("MCP runner: npm package installation failed");
    const name = pkg.replace(/@[^@/]+$/, "");
    const directory = path.resolve("node_modules", name);
    const manifest = JSON.parse(fs.readFileSync(path.join(directory, "package.json")));
    const bins = manifest.bin;
    const bin = typeof bins === "string" ? bins : bins?.[name.split("/").pop()] ??
      (bins && new Set(Object.values(bins)).size === 1 ? Object.values(bins)[0] : null);
    if (!bin) return fail("MCP runner: package has no unambiguous executable");
    command = path.resolve(directory, bin);
    args = args.slice(1);
    if (/\.[cm]?js$/i.test(command)) {
      args = [command, ...args];
      command = process.execPath;
    }
  }
  const child = spawn(command, args, {env: {...process.env, ...env}, stdio: ["pipe", "pipe", "ignore"]});
  let received = false;
  child.stdout.on("data", () => { received = true; });
  child.stdout.pipe(process.stdout);
  child.on("error", () => fail("MCP runner: executable unavailable"));
  child.once("exit", () => {
    if (!received) fail("MCP runner: command exited before MCP initialization");
    else process.exit(0);
  });
  child.stdin.on("error", () => {});
  child.stdin.write(first);
  input.pipe(child.stdin);
}

let prefix = Buffer.alloc(0);
function receive(data) {
  prefix = Buffer.concat([prefix, data]);
  if (prefix.length > 2 * 1024 * 1024) process.exit(1);
  const end = prefix.indexOf(10);
  if (end < 0 || prefix.indexOf(10, end + 1) < 0) return;
  process.stdin.pause();
  process.stdin.off("data", receive);
  start(JSON.parse(prefix.subarray(0, end)), prefix.subarray(end + 1), process.stdin)
    .catch(() => process.exit(1));
}
process.stdin.on("data", receive);
