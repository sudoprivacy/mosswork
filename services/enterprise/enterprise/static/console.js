function feedback(message) {
  const box = document.getElementById("feedback");
  box.textContent = message;
  box.className = "toast";
  box.hidden = false;
}
document.addEventListener("click", event => {
  const button = event.target.closest("button");
  if (!button) return;
  if (button.dataset.open) document.getElementById(button.dataset.open).showModal();
  if (button.hasAttribute("data-close")) button.closest("dialog").close();
  if (button.classList.contains("mobile-menu")) {
    const expanded = document.querySelector(".rail").classList.toggle("open");
    button.setAttribute("aria-expanded", String(expanded));
  }
});
document.addEventListener("submit", async event => {
  const form = event.target;
  if (!new URL(form.action).pathname.startsWith("/api/")) return;
  event.preventDefault();
  if (form.dataset.sending) return;
  const data = new FormData(form, event.submitter);
  form.dataset.sending = "1";
  const button = event.submitter;
  if (button) button.disabled = true;
  try {
    const response = await fetch(form.action, {method:"POST", body:data});
    if (response.status === 401) { location.assign("/auth/login"); return; }
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "保存失败，请刷新后重试。");
    location.assign(result.location);
    return;
  } catch (error) {
    feedback(error.message || "连接失败，请检查网络。");
    const dialog = form.closest("dialog");
    (dialog || document.body).append(document.getElementById("feedback"));
    delete form.dataset.sending;
    if (button) {
      button.disabled = false;
    }
  }
});

const connectorTypes = document.getElementById("connector-types");
if (connectorTypes) {
  const types = new Map(JSON.parse(connectorTypes.textContent).map(type => [type.kind, type]));
  for (const form of document.querySelectorAll("[data-connector-setup]")) {
    const rotating = Boolean(form.elements.instance_id);
    function renderFields() {
      const entry = types.get(form.elements.kind.value);
      const container = form.querySelector("[data-credential-fields]");
      container.replaceChildren();
      const fields = entry?.credential_fields.filter(f => !rotating || f.secret) || [];
      form.querySelector("button").disabled = !fields.length;
      if (!entry) return;
      if (!rotating) {
        form.elements.display_name.placeholder = entry.name;
        form.querySelector("[data-guide]").href = entry.manual_url;
      }
      for (const field of fields) {
        const label = document.createElement("label");
        const input = document.createElement("input");
        const required = rotating ? fields.length === 1 : field.required;
        label.textContent = field.label + (required ? "" : "（可选）");
        input.name = "credential." + field.key;
        input.className = "field";
        input.type = field.secret ? "password" : field.field_type === "url" ? "url" : "text";
        input.autocomplete = field.secret ? "new-password" : "off";
        input.required = required;
        input.maxLength = 8192;
        input.placeholder = field.placeholder || (field.field_type === "tags" ? "多个值用逗号分隔" : "");
        label.append(input);
        container.append(label);
        if (field.help) {
          const hint = document.createElement("small");
          hint.textContent = field.help;
          container.append(hint);
        }
      }
    }
    const requested = new URLSearchParams(location.search).get("kind");
    if (!rotating && types.has(requested)) form.elements.kind.value = requested;
    form.elements.kind.addEventListener("change", renderFields);
    renderFields();
  }
}

for (const input of document.querySelectorAll("input[type=date]")) {
  const shell = input.parentElement;
  const face = shell && shell.querySelector(".date-face");
  if (!face || typeof input.showPicker !== "function") continue;
  const sync = () => { face.textContent = input.value; };
  input.addEventListener("input", sync);
  input.addEventListener("click", () => {
    input.focus();
    try { input.showPicker().catch(() => {}); } catch (_) {}
  });
  shell.classList.add("enhanced");
  sync();
}

// Keep range filters coherent: the start may never exceed the end, and the
// span may never exceed MAX_SPAN_DAYS (matching the server-side check).
const MAX_SPAN_DAYS = 90;
const shiftDate = (value, days) => {
  if (!value) return "";
  const d = new Date(`${value}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
};
for (const form of document.querySelectorAll("form")) {
  const from = form.elements.namedItem("from");
  const to = form.elements.namedItem("to");
  if (!(from instanceof HTMLInputElement && to instanceof HTMLInputElement)) continue;
  if (from.type !== "date" || to.type !== "date") continue;
  const sync = () => {
    to.min = from.value;
    from.max = to.value;
    to.max = shiftDate(from.value, MAX_SPAN_DAYS - 1);
    from.min = shiftDate(to.value, -(MAX_SPAN_DAYS - 1));
  };
  from.addEventListener("input", sync);
  to.addEventListener("input", sync);
  sync();
}
