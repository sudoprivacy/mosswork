import { Call, Events } from "/wails/runtime.js";

const strings = {
  zh: {
    title: "错误日志",
    hint: "以下是本机全部日志位置，无需管理员账号。点击打开文件夹后，用文本编辑器查看日志文件及轮转历史；排查错误时可按请求、会话、任务或执行 ID搜索。",
    desktop: "桌面客户端（Go）",
    desktopHint: "runtime.log 及其轮转历史：原生调用的错误链和堆栈。",
    runtime: "本地运行时（Python）",
    runtimeHint:
      "octop-*.log、mosswork.log 和 runtime-stderr.log 及其轮转历史：任务异常、模型错误和进程启动错误。每个账号分别保留。",
    local: "独立本地服务",
    localHint: "mosswork.log 及其轮转历史；仅使用独立本地服务时生成。",
    missing: "尚未生成日志目录",
    open: "打开文件夹",
    refresh: "刷新位置",
    failed: "无法读取或打开日志位置，请重试。",
  },
  en: {
    title: "Error logs",
    hint: "All log locations on this device are listed below. No administrator account is required. Open a folder and use a text editor to read logs and rotated history; search by request, thread, task, or execution ID to locate an error.",
    desktop: "Desktop client (Go)",
    desktopHint:
      "runtime.log and rotated history: native call error chains and stacks.",
    runtime: "Local runtime (Python)",
    runtimeHint:
      "octop-*.log, mosswork.log, runtime-stderr.log and rotated history: task, model and process startup errors. Each account keeps its own logs.",
    local: "Standalone local server",
    localHint:
      "mosswork.log and rotated history; created only when using the standalone local server.",
    missing: "Log folder has not been created yet",
    open: "Open folder",
    refresh: "Refresh locations",
    failed: "Could not read or open the log location. Please try again.",
  },
};

const element = (id) => document.getElementById(id);
let refreshID = 0;

async function refresh() {
  const id = ++refreshID;
  let copy = strings.en;
  element("status").textContent = "";
  element("refresh").disabled = true;
  element("locations").replaceChildren();
  try {
    const settings = await Call.ByName("main.App.GetSettings");
    if (id !== refreshID) return;
    copy = strings[settings.locale] || strings.en;
    document.documentElement.lang = settings.locale === "zh" ? "zh-CN" : "en";
    document.title = copy.title;
    for (const id of ["title", "hint", "refresh"]) {
      element(id).textContent = copy[id];
    }
    const locations = await Call.ByName("main.App.GetErrorLogLocations");
    if (id !== refreshID) return;
    for (const location of locations) {
      const row = document.createElement("article");
      const title = document.createElement("strong");
      title.textContent = copy[location.kind];
      const hint = document.createElement("p");
      hint.textContent = copy[location.kind + "Hint"];
      const path = document.createElement("code");
      path.textContent = location.path;
      const open = document.createElement("button");
      open.textContent = location.exists ? copy.open : copy.missing;
      open.disabled = !location.exists;
      open.onclick = async () => {
        element("status").textContent = "";
        try {
          await Call.ByName("main.App.OpenErrorLogFolder", location.id);
        } catch {
          element("status").textContent = copy.failed;
        }
      };
      row.append(title, hint, path, open);
      element("locations").append(row);
    }
  } catch {
    if (id === refreshID) element("status").textContent = copy.failed;
  } finally {
    if (id === refreshID) element("refresh").disabled = false;
  }
}

element("refresh").onclick = refresh;
const unsubscribe = Events.On("desktop:error-logs:refresh", refresh);
window.addEventListener("pagehide", unsubscribe, { once: true });
await refresh();
