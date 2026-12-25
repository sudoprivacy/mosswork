import {
  workbenchEvalApi as api,
  type DailyVisit,
  type Step,
} from "../../../api/modules/workbenchEval";
import { stepText, values } from "./chinese";

export function plotPoints(days: DailyVisit[], args: Step["args"]) {
  const points = days
    .filter((day) => day.date >= args.time_min && day.date <= args.time_max)
    .map((day) => ({
      label: day.date.slice(5),
      value: Number(day[args.value_to_plot]),
    }));
  if (!points.length || points.some((p) => !Number.isFinite(p.value)))
    return [];
  if (args.plot_type !== "histogram") return points;
  const counts = new Map<number, number>();
  for (const point of points) {
    const value = Math.floor(point.value);
    counts.set(value, (counts.get(value) ?? 0) + 1);
  }
  return [...counts]
    .sort(([a], [b]) => a - b)
    .map(([value, count]) => ({ label: String(value), value: count }));
}

export async function plotPreview(revision: string, step: Step) {
  const { plot_type, value_to_plot } = step.args;
  if (
    !["bar", "line", "scatter", "histogram"].includes(plot_type) ||
    !values[value_to_plot]
  )
    return;
  const points = plotPoints(await api.analytics(revision), step.args);
  if (!points.length) return;
  const canvas = document.createElement("canvas");
  canvas.width = 1000;
  canvas.height = 500;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, 1000, 500);
  ctx.fillStyle = "#16283e";
  ctx.font = "bold 24px sans-serif";
  ctx.fillText(stepText(step), 36, 42, 930);
  ctx.font = "18px sans-serif";
  ctx.fillStyle = "#52667b";
  const histogram = plot_type === "histogram";
  const metric = values[value_to_plot];
  ctx.fillText(
    "WorkBench 模拟数据预览 · " +
      (histogram ? metric + "的分布（天数）" : "每日" + metric),
    36,
    76,
  );
  const top = Math.max(1, ...points.map((p) => p.value));
  const max = Math.ceil(top / 5) * 5;
  const width = 900 / points.length;
  const y = (value: number) => 420 - (value / max) * 310;
  ctx.textAlign = "right";
  for (let i = 0; i <= 5; i++) {
    const value = (i * max) / 5;
    ctx.fillStyle = "#e0e7ef";
    ctx.fillRect(70, y(value), 900, 1);
    ctx.fillStyle = "#52667b";
    ctx.fillText(String(value), 58, y(value) + 6);
  }
  ctx.textAlign = "center";
  ctx.strokeStyle = "#1561c2";
  ctx.lineWidth = 3;
  ctx.beginPath();
  points.forEach(({ label, value }, index) => {
    const x = 70 + (index + 0.5) * width;
    const height = y(value);
    ctx.fillStyle = "#1561c2";
    if (plot_type === "bar" || histogram) {
      const size = Math.min(58, width * (histogram ? 0.98 : 0.72));
      ctx.fillRect(x - size / 2, height, size, 420 - height);
    } else if (plot_type === "line") {
      ctx.lineTo(x, height);
    } else {
      ctx.fillRect(x - 3, height - 3, 6, 6);
    }
    if (points.length <= 15)
      ctx.fillText(String(Number(value.toFixed(1))), x, height - 8);
    if (index % Math.ceil(points.length / 10) === 0) {
      ctx.fillStyle = "#52667b";
      ctx.fillText(label, x, 452);
    }
  });
  if (plot_type === "line") ctx.stroke();
  ctx.fillStyle = "#52667b";
  ctx.fillText(
    histogram ? "每日" + metric + "（按整数分组）" : "日期（月-日）",
    520,
    484,
  );
  return canvas.toDataURL("image/png");
}
