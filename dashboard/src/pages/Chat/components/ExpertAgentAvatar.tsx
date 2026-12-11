import type { CSSProperties } from "react";
import {
  EXPERT_ICON_NAMES,
  ExpertIcon,
} from "../../Experts/components/iconForName";
import styles from "../index.module.less";

export interface ChatAgentOption {
  agent_id: string;
  name: string;
  icon_name?: string | null;
  icon_url?: string | null;
  color?: string | null;
  is_shared?: boolean;
  is_owner?: boolean;
  owner_username?: string | null;
  /** Remote cloud-collab shadow expert. */
  bridge?: boolean;
  bridge_connection_id?: string | null;
  bridge_connection_name?: string | null;
  bridge_connection_icon?: string | null;
  bridge_disconnected?: boolean;
  bridge_inbound?: boolean;
}

interface ExpertAgentAvatarProps {
  iconName?: string | null;
  iconUrl?: string | null;
  color?: string | null;
  /** Glyph size inside the avatar. */
  iconSize?: number;
  /** Avatar edge in px. */
  size?: number;
  className?: string;
  /** Neutral styling for read-only history tags. */
  muted?: boolean;
}

export default function ExpertAgentAvatar({
  iconName,
  iconUrl,
  color,
  iconSize,
  size = 32,
  className,
  muted = false,
}: ExpertAgentAvatarProps) {
  const neutral = muted || !iconName || !EXPERT_ICON_NAMES.includes(iconName);
  const accent = neutral
    ? "var(--fn-text-secondary)"
    : color || "var(--fn-text-brand)";
  const photo = Boolean(iconUrl?.trim());
  const inner = photo
    ? size
    : iconSize ?? Math.max(12, Math.round(size * 0.67));

  return (
    <span
      className={`${styles.expertAgentAvatar} ${className ?? ""}`}
      style={
        {
          width: size,
          height: size,
          color: accent,
          background: neutral
            ? "var(--fn-bg-secondary)"
            : color
            ? `${color}1a`
            : "var(--fn-color-brand-bg)",
          "--mosswork-avatar-background": muted
            ? "var(--fn-bg-secondary)"
            : undefined,
          "--mosswork-avatar-accent": muted
            ? "var(--fn-text-tertiary)"
            : undefined,
        } as CSSProperties
      }
      aria-hidden
    >
      <ExpertIcon iconUrl={iconUrl} iconName={iconName} size={inner} />
    </span>
  );
}
