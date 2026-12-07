async function enterConsole() {
  const token = localStorage.getItem("auth_token") || sessionStorage.getItem("auth_token");
  const login = new URL("/login", location.origin);
  login.searchParams.set("return_to", location.pathname + location.search);
  if (!token) {
    location.replace(login);
    return;
  }
  try {
    const response = await fetch("/api/enterprise-oauth/approve", {
      method: "POST",
      cache: "no-store",
      headers: {Authorization: "Bearer " + token, "Content-Type": "application/json"},
      body: JSON.stringify(Object.fromEntries(new URLSearchParams(location.search))),
    });
    if (response.status === 401) {
      location.replace(login);
      return;
    }
    if (!response.ok) throw new Error();
    location.replace((await response.json()).location);
  } catch {
    document.getElementById("message").textContent = "无法进入控制台，请返回企业管理站重新登录。";
  }
}
enterConsole();
