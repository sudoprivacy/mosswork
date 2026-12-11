/** Render configured expert icons with mosswork's geometric avatar family. */

import type { ReactNode } from "react";
import { useEffect, useState } from "react";
import {
  Sparkles,
  BookOpen,
  User,
  Rocket,
  Fingerprint,
  FileText,
  Wrench,
  Heart,
  Layers,
  Zap,
  Bell,
} from "lucide-react";
import { useAuthImageSrc } from "../../../hooks/useAuthImageSrc";
import { needsAuthBlobFetch } from "../../../utils/toolMediaBlocks";
import { bundledExpertAvatarArtwork } from "../../../utils/bundledExpertAvatars";
import GeometricAvatarIcon, {
  type GeometricAvatarName,
} from "../../../components/GeometricAvatarIcon";

const iconMap: Record<string, GeometricAvatarName> = {
  sparkles: "expert",
  globe: "compass",
  "book-open": "teach",
  user: "user",
  users: "member",
  rocket: "expert",
  fingerprint: "user",
  "file-text": "teach",
  video: "laptop",
  palette: "design",
  "trending-up": "chart",
  "pen-tool": "pen",
  "candlestick-chart": "chart",
  home: "family",
  baby: "family",
  "message-square": "headset",
  cpu: "coding",
  server: "cloud",
  wrench: "wrench",
  heart: "medical",
  mail: "headset",
  zap: "expert",
  terminal: "terminal",
  "list-todo": "business",
  presentation: "learner",
  activity: "medical",
  "hard-drive": "terminal",
  "bar-chart-3": "chart",
  network: "orchestrator",
  "shield-check": "shield",
  "refresh-cw": "wrench",
  utensils: "business",
  bell: "headset",
  coffee: "business",
  "shopping-bag": "business",
  cloudy: "cloud",
  cloud: "cloud",
  "cloud-cog": "cloud",
  laptop: "laptop",
  monitor: "laptop",
  wifi: "expert",
  "radio-tower": "expert",
  satellite: "expert",
  "map-pin": "compass",
};

export const EXPERT_ICON_NAMES = Object.keys(iconMap);

export function iconForName(
  name: string | null | undefined,
  size = 22,
): ReactNode {
  return (
    <GeometricAvatarIcon name={iconMap[name ?? ""] ?? "expert"} size={size} />
  );
}

/** Prefer a remote ``icon_url`` (SkillHub / market) or uploaded avatar over the geometric icon. */
export function ExpertIcon({
  iconUrl,
  iconName,
  size = 22,
  className,
}: {
  iconUrl?: string | null;
  iconName?: string | null;
  size?: number;
  className?: string;
}): ReactNode {
  const url = resolveExpertAvatarUrl(iconUrl);
  const artwork = bundledExpertAvatarArtwork(url);
  if (artwork) {
    return (
      <span
        className={className}
        data-expert-avatar="bundled"
        style={{
          width: size,
          height: size,
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          flexShrink: 0,
          borderRadius: "inherit",
          background:
            "var(--mosswork-avatar-background, var(--fn-color-brand-light))",
        }}
      >
        <GeometricAvatarIcon name={artwork} size={Math.round(size * 0.67)} />
      </span>
    );
  }
  if (url) {
    return (
      <ExpertIconImage
        url={url}
        iconName={iconName}
        size={size}
        className={className}
      />
    );
  }
  return iconForName(iconName, size);
}

/**
 * Encode the agent-id segment in ``/api/agents/{id}/…`` URLs.
 * Bridge shadow ids contain ``:`` and must match chat WS / threads encoding.
 */
export function normalizeAgentScopedApiUrl(url: string): string {
  const trimmed = url.trim();
  if (!trimmed) return trimmed;
  try {
    const abs = trimmed.startsWith("http")
      ? new URL(trimmed)
      : new URL(trimmed, "http://mosswork.local");
    const match = abs.pathname.match(/^(\/api\/agents\/)([^/]+)(\/.*)?$/);
    if (!match) return trimmed;
    let agentId = match[2];
    try {
      agentId = decodeURIComponent(agentId);
    } catch {
      /* keep raw */
    }
    const path = `${match[1]}${encodeURIComponent(agentId)}${match[3] || ""}`;
    if (trimmed.startsWith("http")) {
      abs.pathname = path;
      return abs.toString();
    }
    return `${path}${abs.search}${abs.hash}`;
  } catch {
    return trimmed;
  }
}

/** Trust the API ``icon_url``; do not invent scene portraits on the client. */
export function resolveExpertAvatarUrl(iconUrl?: string | null): string | null {
  const url = iconUrl?.trim() || "";
  if (!url) return null;
  if (url.startsWith("/api/agents/")) {
    return normalizeAgentScopedApiUrl(url);
  }
  return url;
}

function ExpertIconImage({
  url,
  iconName,
  size,
  className,
}: {
  url: string;
  iconName?: string | null;
  size: number;
  className?: string;
}) {
  const { src, loadState } = useAuthImageSrc(url);
  const [imgFailed, setImgFailed] = useState(false);
  useEffect(() => {
    setImgFailed(false);
  }, [url]);
  if (!src || loadState !== "ready" || imgFailed) {
    return iconForName(iconName, size);
  }
  const cover =
    needsAuthBlobFetch(url) ||
    url.startsWith("blob:") ||
    url.includes("/experts/avatars/");
  return (
    <img
      src={src}
      alt=""
      className={className}
      onError={() => setImgFailed(true)}
      style={{
        width: size,
        height: size,
        objectFit: cover ? "cover" : "contain",
        display: "block",
        borderRadius: "inherit",
      }}
    />
  );
}

/**
 * Per-file icon + colour metadata, keyed by canonical filenames (SOUL.md,
 * IDENTITY.md, …). Mirrors finnie's ``CARD_META`` so the file list shows
 * the same colour-coded badges users already recognise from the
 * Personalization page.
 *
 * Unknown filenames render a neutral ``FileText`` badge.
 */
export interface FileMeta {
  icon: ReactNode;
  color: string;
  label: string;
}

type Translator = (key: string) => string;

const FILE_META_MAP: Record<
  string,
  { icon: ReactNode; color: string; labelKey: string }
> = {
  "SOUL.md": {
    icon: <Sparkles size={20} />,
    color: "#7c3aed",
    labelKey: "experts.fileLabel.soul",
  },
  "IDENTITY.md": {
    icon: <Fingerprint size={20} />,
    color: "#db2777",
    labelKey: "experts.fileLabel.identity",
  },
  "USER.md": {
    icon: <User size={20} />,
    color: "#2563eb",
    labelKey: "experts.fileLabel.user",
  },
  "AGENTS.md": {
    icon: <BookOpen size={20} />,
    color: "#059669",
    labelKey: "experts.fileLabel.agents",
  },
  "TOOLS.md": {
    icon: <Wrench size={20} />,
    color: "#f59e0b",
    labelKey: "experts.fileLabel.tools",
  },
  "BOOTSTRAP.md": {
    icon: <Rocket size={20} />,
    color: "#d97706",
    labelKey: "experts.fileLabel.bootstrap",
  },
  "HEARTBEAT.md": {
    icon: <Heart size={20} />,
    color: "#ef4444",
    labelKey: "experts.fileLabel.heartbeat",
  },
  "SKILL.md": {
    icon: <Zap size={20} />,
    color: "#8b5cf6",
    labelKey: "experts.fileLabel.skill",
  },
  "MEMORY.md": {
    icon: <Layers size={20} />,
    color: "#0891b2",
    labelKey: "experts.fileLabel.memory",
  },
  "PROACTIVE.md": {
    icon: <Bell size={20} />,
    color: "#f97316",
    labelKey: "experts.fileLabel.proactive",
  },
};

export function metaForFile(
  path: string,
  t: Translator,
  fallbackColor?: string | null,
): FileMeta {
  const hit = FILE_META_MAP[path];
  if (hit) return { icon: hit.icon, color: hit.color, label: t(hit.labelKey) };
  return {
    icon: <FileText size={20} />,
    color: fallbackColor || "#6366f1",
    label: path.replace(/\.md$/i, ""),
  };
}
