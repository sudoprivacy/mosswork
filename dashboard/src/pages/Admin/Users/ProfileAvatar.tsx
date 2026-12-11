import {
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type CSSProperties,
} from "react";
import { Button } from "antd";
import { ImagePlus } from "lucide-react";
import GeometricAvatarIcon, {
  type GeometricAvatarName,
} from "../../../components/GeometricAvatarIcon";
import { useTranslation } from "react-i18next";
import { message } from "@/utils/antdMessage";
import { request, requestUpload } from "../../../api/request";
import { useAuthImageSrc } from "../../../hooks/useAuthImageSrc";
import { validateAvatarFile } from "../../Experts/components/ExpertAvatarPicker";
import styles from "./index.module.less";

const AVATAR_ACCEPT = "image/png,image/jpeg,image/webp,image/gif";

export type AvatarKind = "user" | "role";

interface AvatarPreset {
  id: string;
  labelKey: string;
  artwork: GeometricAvatarName;
}

const USER_PRESETS: AvatarPreset[] = [
  {
    id: "user",
    artwork: "user",
    labelKey: "adminUsers.avatarIconUser",
  },
  {
    id: "business",
    artwork: "business",
    labelKey: "adminUsers.avatarIconBusiness",
  },
  {
    id: "research",
    artwork: "research",
    labelKey: "adminUsers.avatarIconResearch",
  },
  {
    id: "medical",
    artwork: "medical",
    labelKey: "adminUsers.avatarIconMedical",
  },
  {
    id: "laptop",
    artwork: "laptop",
    labelKey: "adminUsers.avatarIconLaptop",
  },
  {
    id: "teach",
    artwork: "teach",
    labelKey: "adminUsers.avatarIconTeach",
  },
  {
    id: "design",
    artwork: "design",
    labelKey: "adminUsers.avatarIconDesign",
  },
  {
    id: "learner",
    artwork: "learner",
    labelKey: "adminUsers.avatarIconLearner",
  },
];

const ROLE_PRESETS: AvatarPreset[] = [
  {
    id: "member",
    artwork: "member",
    labelKey: "adminUsers.avatarIconMember",
  },
  {
    id: "award",
    artwork: "award",
    labelKey: "adminUsers.avatarIconAward",
  },
  {
    id: "terminal",
    artwork: "terminal",
    labelKey: "adminUsers.avatarIconTerminal",
  },
  {
    id: "pen",
    artwork: "pen",
    labelKey: "adminUsers.avatarIconPen",
  },
  {
    id: "chart",
    artwork: "chart",
    labelKey: "adminUsers.avatarIconChart",
  },
  {
    id: "headset",
    artwork: "headset",
    labelKey: "adminUsers.avatarIconHeadset",
  },
  {
    id: "wrench",
    artwork: "wrench",
    labelKey: "adminUsers.avatarIconWrench",
  },
  {
    id: "scale",
    artwork: "scale",
    labelKey: "adminUsers.avatarIconScale",
  },
];

function presetsFor(kind: AvatarKind): AvatarPreset[] {
  return kind === "role" ? ROLE_PRESETS : USER_PRESETS;
}

export function resolveAvatarPreset(
  kind: AvatarKind,
  icon?: string | null,
): AvatarPreset {
  const presets = presetsFor(kind);
  return (icon && presets.find((item) => item.id === icon)) || presets[0];
}

export function uploadUserAvatar(userId: number, file: File) {
  const body = new FormData();
  body.append("file", file);
  return requestUpload<{ avatar_url: string | null }>(
    `/users/${userId}/avatar`,
    body,
  );
}

export function deleteUserAvatar(userId: number) {
  return request<void>(`/users/${userId}/avatar`, { method: "DELETE" });
}

export function ProfileAvatar({
  url,
  icon,
  defaultIcon,
  kind = "user",
  className,
}: {
  url?: string | null;
  icon?: string | null;
  defaultIcon?: string | null;
  kind?: AvatarKind;
  className?: string;
}) {
  const trimmed = url?.trim() || "";
  const { src, loadState } = useAuthImageSrc(trimmed);
  const photo = Boolean(trimmed) && loadState === "ready" && Boolean(src);
  const preset = resolveAvatarPreset(kind, icon ?? defaultIcon);
  const style: CSSProperties | undefined =
    !photo && kind === "user"
      ? { background: "var(--fn-bg-secondary)" }
      : undefined;
  return (
    <span className={className} style={style}>
      {photo ? (
        <img src={src} alt="" />
      ) : (
        <GeometricAvatarIcon name={preset.artwork} />
      )}
    </span>
  );
}

export function RoleSelectLabel({
  url,
  icon,
  label,
}: {
  url?: string | null;
  icon?: string | null;
  label: string;
}) {
  return (
    <span className={styles.roleSelectOption}>
      <ProfileAvatar
        url={url}
        icon={icon}
        kind="role"
        className={styles.roleSelectIcon}
      />
      <span className={styles.roleSelectName}>{label}</span>
    </span>
  );
}

export function ProfileAvatarPicker({
  avatarUrl,
  icon,
  kind = "user",
  disabled = false,
  onPick,
  onSelectIcon,
  onRemove,
}: {
  avatarUrl?: string | null;
  icon?: string | null;
  kind?: AvatarKind;
  disabled?: boolean;
  onPick: (file: File) => void | Promise<void>;
  onSelectIcon?: (icon: string | null) => void | Promise<void>;
  onRemove?: () => void | Promise<void>;
}) {
  const { t } = useTranslation();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [localPreview, setLocalPreview] = useState<string | null>(null);
  const localPreviewRef = useRef<string | null>(null);
  const displayUrl = localPreview ?? avatarUrl;
  const hasPhoto = Boolean(displayUrl?.trim());
  const presets = presetsFor(kind);

  useEffect(() => {
    return () => {
      if (localPreviewRef.current) URL.revokeObjectURL(localPreviewRef.current);
    };
  }, []);

  const replaceLocalPreview = (next: string | null) => {
    if (localPreviewRef.current) URL.revokeObjectURL(localPreviewRef.current);
    localPreviewRef.current = next;
    setLocalPreview(next);
  };

  const handleFileChange = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.currentTarget.files?.[0];
    if (!file) return;
    const err = validateAvatarFile(file, t);
    if (err) {
      message.error(err);
      return;
    }
    replaceLocalPreview(URL.createObjectURL(file));
    try {
      await onPick(file);
    } catch {
      replaceLocalPreview(null);
    }
  };

  return (
    <div className={styles.profileAvatarPicker}>
      <input
        ref={fileInputRef}
        type="file"
        accept={AVATAR_ACCEPT}
        disabled={disabled}
        hidden
        style={{ display: "none" }}
        onChange={(event) => void handleFileChange(event)}
      />
      <div className={styles.profileAvatarPickerHead}>
        <ProfileAvatar
          url={displayUrl}
          icon={icon}
          kind={kind}
          className={styles.profileAvatarPickerPreview}
        />
        <div className={styles.profileAvatarPickerActions}>
          <Button
            size="small"
            icon={<ImagePlus size={14} />}
            disabled={disabled}
            onClick={() => {
              const input = fileInputRef.current;
              if (!input) return;
              input.value = "";
              input.click();
            }}
          >
            {hasPhoto ? t("experts.avatarChange") : t("experts.avatarUpload")}
          </Button>
          {hasPhoto && onRemove ? (
            <Button
              size="small"
              disabled={disabled}
              onClick={() => {
                replaceLocalPreview(null);
                void Promise.resolve(onRemove()).catch(() => undefined);
              }}
            >
              {t("experts.avatarRemove")}
            </Button>
          ) : null}
          <span className={styles.profileAvatarPickerHint}>
            {t("experts.avatarHint")}
          </span>
        </div>
      </div>
      <div className={styles.avatarPresetLabel}>
        {t("adminUsers.avatarSamples")}
      </div>
      <div className={styles.avatarPresetGrid}>
        {presets.map((preset, index) => {
          const selected =
            !hasPhoto && resolveAvatarPreset(kind, icon).id === preset.id;
          const label =
            index === 0 ? t("adminUsers.avatarDefault") : t(preset.labelKey);
          const plain = kind === "role";
          return (
            <button
              key={preset.id}
              type="button"
              className={[
                styles.avatarPreset,
                plain ? styles.avatarPresetPlain : "",
                selected ? styles.avatarPresetActive : "",
              ]
                .filter(Boolean)
                .join(" ")}
              disabled={disabled}
              aria-pressed={selected}
              aria-label={label}
              title={label}
              onClick={() => {
                replaceLocalPreview(null);
                void Promise.resolve(
                  onSelectIcon?.(index === 0 ? null : preset.id),
                ).catch(() => undefined);
              }}
            >
              <GeometricAvatarIcon name={preset.artwork} size={22} />
            </button>
          );
        })}
      </div>
    </div>
  );
}
