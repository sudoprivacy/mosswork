import { createRoot } from "react-dom/client";
import { Send, UserRound } from "lucide-react";
import Markdown from "./components/Markdown";
import ExpertAgentAvatar from "./pages/Chat/components/ExpertAgentAvatar";
import styles from "./pages/Chat/index.module.less";
import "./styles/theme-vars.css";

for (const reply of document.querySelectorAll<HTMLElement>("[data-answer]")) {
  const content = reply.textContent ?? "";
  createRoot(reply).render(<Markdown content={content} />);
}
for (const avatar of document.querySelectorAll("[data-expert-avatar]")) {
  createRoot(avatar).render(
    <ExpertAgentAvatar iconName="briefcase" size={36} />,
  );
}
for (const avatar of document.querySelectorAll("[data-user-avatar]")) {
  createRoot(avatar).render(
    <span className={styles.msgUserAvatar}>
      <UserRound size={20} />
    </span>,
  );
}

const list = document.querySelector<HTMLElement>('[role="log"]')!;
const rows = list.firstElementChild!;
let follow = true;
list.addEventListener("scroll", () => {
  follow = list.scrollHeight - list.clientHeight - list.scrollTop < 8;
});
new ResizeObserver(() => {
  if (follow) list.scrollTop = list.scrollHeight;
}).observe(rows);
list.scrollTop = list.scrollHeight;

const form = document.querySelector<HTMLFormElement>("[data-run-composer]");
if (form) {
  const input = form.querySelector("textarea")!;
  const button = form.querySelector("button")!;
  createRoot(button).render(<Send size={18} />);
  const update = () => {
    button.disabled = !input.value.trim() || !!form.dataset.sending;
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 160)}px`;
  };
  update();
  input.addEventListener("input", update);
  input.addEventListener("keydown", (event) => {
    if (
      event.key !== "Enter" ||
      event.shiftKey ||
      event.isComposing ||
      event.keyCode === 229
    )
      return;
    event.preventDefault();
    if (!button.disabled) form.requestSubmit(button);
  });
  form.addEventListener("submit", () => {
    list.querySelector<HTMLElement>("[data-outgoing]")!.textContent =
      input.value;
    follow = true;
    requestAnimationFrame(() => {
      list.scrollTop = list.scrollHeight;
    });
  });
}
