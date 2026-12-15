const status = document.getElementById("catalog-status");
const bindings = document.getElementById("binding-options");
const skills = document.getElementById("skill-catalog-data");
const target = bindings || skills || document.getElementById("resource-card-data");

async function loadCatalog() {
  status.textContent = "正在加载资源…";
  const url = new URL(location.href);
  url.searchParams.set("catalog", "1");
  try {
    const response = await fetch(url, { cache: "no-store" });
    if (response.redirected || response.status === 401) {
      location.assign("/auth/login");
      return;
    }
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    target.textContent = JSON.stringify(bindings ? data.items : data);
    if (bindings) await import("./run-chat/bindings.js");
    else if (skills) await import("./run-chat/skills.js");
    else await import("./run-chat/resources.js");
    const notices = [];
    if (data.unavailable_experts?.length)
      notices.push("专家工作区暂不可用 · " + data.unavailable_experts.join("、"));
    if (bindings && data.unavailable?.length)
      notices.push("连接器暂无可用工具 · " + data.unavailable.join("、"));
    if (notices.length) status.textContent = notices.join("。");
    else status.remove();
  } catch {
    status.textContent = "资源加载失败。";
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "btn small";
    retry.textContent = "重新加载";
    retry.addEventListener("click", loadCatalog);
    status.append(retry);
  }
}

if (status && target) loadCatalog();
