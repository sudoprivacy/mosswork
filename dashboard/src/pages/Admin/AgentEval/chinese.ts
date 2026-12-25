import questions from "./questions.zh.json";
import type { Task, Attempt, Step } from "../../../api/modules/workbenchEval";

export function question(task: Pick<Task, "task_hash">) {
  return (
    (questions as Record<string, string>)[task.task_hash] ?? "暂无中文题目"
  );
}

export const tools: Record<string, string> = {
  create_plot: "生成图表",
  total_visits_count: "统计总访问量",
  engaged_users_count: "统计互动用户数",
  traffic_source_count: "统计来源流量",
  get_average_session_duration: "计算平均会话时长",
  get_visitor_information_by_id: "查看访客信息",
  search_events: "搜索日程",
  get_event_information_by_id: "查看日程",
  create_event: "创建日程",
  delete_event: "删除日程",
  update_event: "修改日程",
  search_emails: "搜索邮件",
  get_email_information_by_id: "查看邮件",
  send_email: "发送邮件",
  delete_email: "删除邮件",
  reply_email: "回复邮件",
  forward_email: "转发邮件",
  find_email_address: "查找邮箱",
  search_customers: "搜索客户",
  add_customer: "新增客户",
  update_customer: "更新客户",
  delete_customer: "删除客户",
  search_tasks: "搜索任务",
  get_task_information_by_id: "查看任务",
  create_task: "创建任务",
  update_task: "更新任务",
  delete_task: "删除任务",
};
export const labels: Record<string, string> = {
  date_of_visit: "访问日期",
  page_views: "浏览页数",
  user_engaged: "是否互动",
  session_duration_seconds: "会话时长（秒）",
  sent_datetime: "发送时间",
  "sender/recipient": "发件人或收件人",
  "inbox/outbox": "邮箱",
  event_duration: "日程时长",
  title: "标题",
  description: "描述",
  time_min: "起始时间",
  time_max: "截止时间",
  date_min: "起始日期",
  date_max: "截止日期",
  value_to_plot: "指标",
  plot_type: "图表",
  traffic_source: "流量来源",
  visitor_id: "访客编号",
  event_id: "日程编号",
  event_name: "日程名称",
  event_start: "开始时间",
  duration: "时长",
  participant_email: "参与者邮箱",
  email_id: "邮件编号",
  recipient: "收件人",
  subject: "主题",
  body: "正文",
  name: "姓名",
  customer_id: "客户编号",
  customer_name: "客户姓名",
  customer_email: "客户邮箱",
  customer_phone: "电话",
  product_interest: "意向产品",
  status: "状态",
  assigned_to_email: "负责人邮箱",
  last_contact_date: "上次联系日期",
  last_contact_date_min: "最早联系日期",
  last_contact_date_max: "最晚联系日期",
  follow_up_by: "跟进期限",
  follow_up_by_min: "最早跟进期限",
  follow_up_by_max: "最晚跟进期限",
  notes: "备注",
  task_id: "任务编号",
  task_name: "任务名称",
  list_name: "列表",
  due_date: "截止日期",
  board: "看板",
  query: "关键词",
  field: "字段",
  new_value: "新值",
};
export const values: Record<string, string> = {
  inbox: "收件箱",
  outbox: "发件箱",
  true: "是",
  false: "否",
  total_visits: "总访问量",
  engaged_users: "互动用户数",
  user_engaged: "互动用户数",
  session_duration_seconds: "会话时长（秒）",
  visits_direct: "直接访问量",
  visits_referral: "推荐链接访问量",
  visits_search_engine: "搜索引擎访问量",
  visits_social_media: "社交媒体访问量",
  average_session_duration: "平均会话时长",
  bar: "柱状图",
  line: "折线图",
  histogram: "直方图",
  scatter: "散点图",
  backlog: "待办",
  in_progress: "进行中",
  in_review: "待审核",
  completed: "已完成",
  lead: "线索",
  qualified: "已确认意向",
  proposal: "提案",
  won: "已成交",
  lost: "已流失",
  front_end: "前端",
  back_end: "后端",
  design: "设计",
  direct: "直接访问",
  social_media: "社交媒体",
  search_engine: "搜索引擎",
  referral: "推荐链接",
  software: "软件",
  hardware: "硬件",
  training: "培训",
  services: "服务",
  consulting: "咨询",
};
function date(value: string) {
  return value.replace(
    /^(\d{4})-(\d\d)-(\d\d)/,
    (_, y, m, d) => y + "年" + Number(m) + "月" + Number(d) + "日",
  );
}
export function actionText(action: string) {
  const name = action.match(/^\w+\.(\w+)\.func\(/)?.[1];
  if (!name) return "暂无中文操作说明";
  const args: Record<string, string> = {};
  for (const [, key, value] of action.matchAll(/(\w+)="((?:[^"\\]|\\.)*)"/g)) {
    args[key] = value.replace(/\\n/g, "\n").replace(/\\(["\\])/g, "$1");
  }
  return describe(name, args);
}

function describe(name: string, args: Record<string, string>) {
  if (!tools[name]) return "暂无中文操作说明";
  if (
    name === "create_plot" &&
    args.time_min &&
    args.time_max &&
    values[args.value_to_plot] &&
    values[args.plot_type]
  ) {
    return (
      "为" +
      date(args.time_min) +
      "至" +
      date(args.time_max) +
      "的" +
      values[args.value_to_plot] +
      "生成" +
      values[args.plot_type]
    );
  }
  const fields = Object.entries(args).map(([key, value]) => {
    const code = value.toLowerCase().replaceAll(" ", "_");
    const label = labels[key] ?? "参数";
    const translated = values[code] ?? labels[code];
    if (translated) return label + " " + translated;
    if (
      [
        "name",
        "query",
        "customer_name",
        "recipient",
        "assigned_to_email",
        "participant_email",
        "customer_email",
      ].includes(key)
    ) {
      return label + " " + value;
    }
    const formatted = date(value);
    return (
      label + " " + (/[a-z]/i.test(formatted) ? "暂无中文说明" : formatted)
    );
  });
  return [tools[name], ...fields].join(" · ");
}

export function stepText(step: Step) {
  if (step.rejected) return tools[step.tool.split(".")[1]] ?? step.tool;
  const label = describe(step.tool.split(".")[1], step.args);
  if (step.deleted !== undefined)
    return label + (step.deleted ? " · 已从模拟数据中删除" : " · 未删除");
  if (step.addresses)
    return label + " · " + (step.addresses.join("、") || "未找到邮箱");
  if (step.matches) {
    const lines = step.matches.map((m) =>
      [m.inbox ? "收件箱" : "发件箱", m.id, date(m.time), m.address].join(
        " · ",
      ),
    );
    return [label, "返回 " + lines.length + " 封邮件", ...lines].join("\n");
  }
  return label;
}

export function answerText(
  attempt: Pick<Attempt, "response" | "response_zh" | "actions">,
) {
  const reply = attempt.response?.trim();
  if (!reply) return "";

  const text = attempt.response_zh || reply;
  if (/[\u3400-\u9fff]/.test(text)) {
    return text
      .replace(/!?\[[^\]]*\]\(plots\/[^)]+\)/g, "")
      .replace(
        /\b(In Progress|In Review|Backlog|Completed)\b/g,
        (value) => values[value.toLowerCase().replaceAll(" ", "_")],
      )
      .replace(/!?\[([^\]]+)\]\([^)]+\)/g, "$1")
      .split("\n")
      .filter(
        (line) => !/[a-z]{2,}/i.test(line) || /[\u3400-\u9fff]/.test(line),
      )
      .join("\n")
      .trim();
  }
  const plots = attempt.actions?.filter((action) =>
    action.startsWith("analytics.create_plot.func("),
  );
  if (plots?.length && /chart|plot/i.test(reply))
    return plots.map(actionText).join("\n");
  return "";
}
