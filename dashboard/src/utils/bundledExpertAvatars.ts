import type { GeometricAvatarName } from "../components/GeometricAvatarIcon";

/** Exact local bundled paths; uploaded and remote portraits keep their own artwork. */
const bundledExpertAvatars: Record<string, GeometricAvatarName> = {
  "/experts/avatars/ai-coding-coach.svg": "coding",
  "/experts/avatars/ai-safety-guardian.svg": "shield",
  "/experts/avatars/clinical-learning-subscription.svg": "medical",
  "/experts/avatars/cvm-ai-doctor.svg": "cloud",
  "/experts/avatars/cvm-cluster-doctor.svg": "cloud",
  "/experts/avatars/default.svg": "expert",
  "/experts/avatars/general-assistant.svg": "expert",
  "/experts/avatars/karpathy-knowledge-base.svg": "knowledge",
  "/experts/avatars/meituan-living-assistant.svg": "compass",
  "/experts/avatars/multi-agent-orchestrator.svg": "orchestrator",
  "/experts/avatars/news-trend.svg": "news",
  "/experts/avatars/ops-engineer.svg": "terminal",
  "/experts/avatars/parenting-companion.svg": "family",
  "/experts/avatars/scene-academic.svg": "research",
  "/experts/avatars/scene-content-creation.svg": "pen",
  "/experts/avatars/scene-data.svg": "chart",
  "/experts/avatars/scene-default.svg": "expert",
  "/experts/avatars/scene-design.svg": "design",
  "/experts/avatars/scene-ecommerce.svg": "business",
  "/experts/avatars/scene-education.svg": "teach",
  "/experts/avatars/scene-finance.svg": "chart",
  "/experts/avatars/scene-healthcare.svg": "medical",
  "/experts/avatars/scene-hr.svg": "member",
  "/experts/avatars/scene-legal.svg": "scale",
  "/experts/avatars/scene-lifestyle.svg": "user",
  "/experts/avatars/scene-marketing.svg": "headset",
  "/experts/avatars/scene-media.svg": "headset",
  "/experts/avatars/scene-mysticism.svg": "expert",
  "/experts/avatars/scene-office.svg": "business",
  "/experts/avatars/scene-tech.svg": "terminal",
  "/experts/avatars/stock-assistant.svg": "chart",
  "/experts/avatars/superpowers-methodology.svg": "methodology",
  "/experts/avatars/team-host.svg": "orchestrator",
  "/experts/avatars/tencentcloud-api.svg": "cloud",
  "/experts/avatars/wechat-ops.svg": "headset",
};

export function bundledExpertAvatarArtwork(
  url?: string | null,
): GeometricAvatarName | undefined {
  const path = url?.trim().split(/[?#]/, 1)[0];
  return path ? bundledExpertAvatars[path] : undefined;
}
