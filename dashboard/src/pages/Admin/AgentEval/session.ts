import {
  workbenchEvalApi as api,
  type Step,
} from "../../../api/modules/workbenchEval";
import type { ChatMessage, ToolCallData } from "../../Chat/hooks/sseHelpers";
import {
  answerText,
  question,
  stepText,
  tools,
  values,
  labels,
} from "./chinese";
import { plotPreview } from "./plot";

function toolOutput(tool: ToolCallData, step: Step) {
  const raw = tool.output ?? "";
  if (step.tool === "analytics.create_plot" && raw.startsWith("plots/"))
    return "已登记图表，见答复中的模拟数据预览。";
  if (step.deleted !== undefined || step.matches || step.addresses)
    return stepText(step);
  if (raw.startsWith("[") || raw.startsWith("{")) {
    try {
      const rows: unknown = JSON.parse(raw);
      if (Array.isArray(rows) && !rows.length) return "没有找到符合条件的记录";
      const records = Array.isArray(rows) ? rows : [rows];
      return records
        .map((row) =>
          typeof row === "object" && row !== null
            ? Object.entries(row)
                .map(([key, value]) => {
                  const str = String(value);
                  const label =
                    labels[key] ??
                    values[key] ??
                    key.replace(/^(\d{4})-(\d{2})-(\d{2})$/, "$1年$2月$3日");
                  const translated =
                    values[str.toLowerCase().replaceAll(" ", "_")] ?? str;
                  return label + " · " + translated;
                })
                .join("  ")
            : String(row),
        )
        .join("\n");
    } catch {
      /* The tool can return plain text. */
    }
  }
  if (/successfully/i.test(raw)) return "操作成功";
  if (/not found|no .* found/i.test(raw)) return "未找到相关记录";
  if (/^[-\d\s.,:{}"]+$/.test(raw)) return raw;
  if (/[\u3400-\u9fff]/.test(raw)) return raw;
  return "暂无中文工具返回说明";
}

export async function localizeSession(id: string, messages: ChatMessage[]) {
  const data = await api.session(id).catch(() => undefined);
  if (!data) return messages;
  const steps = [...data.steps];
  const firstUser = messages.find((message) => message.role === "user");
  const lastAnswer = [...messages]
    .reverse()
    .find((message) => message.role === "assistant" && !message.toolData);
  const plots: Step[] = [];
  const images: NonNullable<ChatMessage["attachments"]> = [];
  const result: ChatMessage[] = [];
  for (const message of messages) {
    const tool = message.toolData;
    if (tool) {
      let args: Record<string, string> = {};
      try {
        args = JSON.parse(tool.arguments || "{}") ?? {};
      } catch {
        // A failed tool call can have malformed arguments.
      }
      const index = steps.findIndex(
        (step) =>
          step.tool.replace(".", "_") === tool.name &&
          Object.entries(step.args).every(
            ([key, value]) => args[key] === value,
          ),
      );
      const step = index < 0 ? undefined : steps.splice(index, 1)[0];
      const displayName = tools[step?.tool.split(".")[1] ?? ""] ?? "评测工具";
      if (
        step?.tool === "analytics.create_plot" &&
        tool.output?.startsWith("plots/")
      ) {
        plots.push(step);
      }
      result.push({
        ...message,
        content: "",
        contentBlocks: undefined,
        toolData: {
          callId: tool.callId,
          name: tool.name,
          displayName,
          arguments: step ? stepText(step).split("\n")[0] : "",
          output: step ? toolOutput(tool, step) : "暂无中文工具返回说明",
          errorCode: tool.errorCode,
        },
      });
    } else if (message === firstUser) {
      result.push({
        ...message,
        content: question(data),
        contentBlocks: undefined,
      });
    } else if (message === lastAnswer) {
      for (const step of plots) {
        const url = await plotPreview(data.revision, step).catch(
          () => undefined,
        );
        if (url)
          images.push({
            url,
            kind: "image",
            filename: values[step.args.value_to_plot] + "预览.png",
            mediaType: "image/png",
          });
      }
      const content = answerText({
        response: message.content,
        response_zh: data.response_zh,
      });
      result.push({
        ...message,
        content:
          content ||
          (images.length ? plots.map(stepText).join("\n") : "暂无中文译文"),
        contentBlocks: undefined,
        attachments: images.length ? images : message.attachments,
      });
    } else result.push(message);
  }
  return result;
}
