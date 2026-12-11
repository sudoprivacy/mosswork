import type { ReactNode } from "react";

export type GeometricAvatarName =
  | "expert"
  | "user"
  | "business"
  | "research"
  | "medical"
  | "laptop"
  | "teach"
  | "design"
  | "learner"
  | "member"
  | "award"
  | "terminal"
  | "pen"
  | "chart"
  | "headset"
  | "wrench"
  | "scale"
  | "orchestrator"
  | "shield"
  | "cloud"
  | "news"
  | "family"
  | "compass"
  | "knowledge"
  | "coding"
  | "methodology";

const artwork: Record<
  GeometricAvatarName,
  { body: ReactNode; accent: ReactNode }
> = {
  orchestrator: {
    body: (
      <>
        <path d="M6 6h12M6 6v12h12V6" fill="none" strokeWidth="2" />
        <rect x="2" y="2" width="8" height="8" rx="2" />
        <rect x="14" y="14" width="8" height="8" rx="2" />
      </>
    ),
    accent: (
      <>
        <rect x="14" y="2" width="8" height="8" rx="2" />
        <rect x="2" y="14" width="8" height="8" rx="2" />
      </>
    ),
  },
  shield: {
    body: <path d="m12 2 9 4v7c0 5-9 9-9 9s-9-4-9-9V6z" />,
    accent: <path d="m7 12 3 3 7-7" fill="none" strokeWidth="2.5" />,
  },
  cloud: {
    body: <path d="M6 18a5 5 0 0 1-1-10 7 7 0 0 1 13-1 5.5 5.5 0 0 1 0 11z" />,
    accent: (
      <>
        <rect x="7" y="12" width="10" height="3" rx="1" />
        <rect x="7" y="17" width="10" height="3" rx="1" />
      </>
    ),
  },
  news: {
    body: (
      <>
        <rect x="3" y="3" width="15" height="18" rx="2" />
        <path d="M18 8h3v11a2 2 0 0 1-2 2H6" fill="none" strokeWidth="2" />
      </>
    ),
    accent: (
      <>
        <rect x="6" y="6" width="9" height="5" rx="1" />
        <path d="M6 14h9M6 17h6" fill="none" strokeWidth="2" />
      </>
    ),
  },
  family: {
    body: (
      <>
        <circle cx="8" cy="7" r="4" />
        <path d="M1 21v-3a7 6 0 0 1 14 0v3z" />
      </>
    ),
    accent: (
      <>
        <circle cx="18" cy="11" r="3" />
        <path d="M13 21v-2a5 5 0 0 1 10 0v2z" />
      </>
    ),
  },
  compass: {
    body: <circle cx="12" cy="12" r="10" />,
    accent: (
      <>
        <path d="m17 7-3 7-7 3 3-7z" />
        <circle
          cx="12"
          cy="12"
          r="1.5"
          fill="var(--fn-bg-elevated, #fff)"
          stroke="none"
        />
      </>
    ),
  },
  knowledge: {
    body: (
      <>
        <rect x="3" y="3" width="7" height="18" rx="1" />
        <rect x="12" y="3" width="7" height="18" rx="1" />
      </>
    ),
    accent: (
      <>
        <path d="m17 4 4-1 3 17-4 1z" />
        <path d="M5 7h3M5 17h3M14 7h3M14 17h3" fill="none" strokeWidth="2" />
      </>
    ),
  },
  coding: {
    body: <rect x="2" y="3" width="20" height="18" rx="2" />,
    accent: (
      <>
        <path
          d="m8 9-3 3 3 3m8-6 3 3-3 3m-3-8-2 10"
          fill="none"
          strokeWidth="2"
        />
        <rect x="3" y="4" width="18" height="2" rx="1" />
      </>
    ),
  },
  methodology: {
    body: (
      <>
        <rect x="3" y="3" width="6" height="6" rx="1" />
        <rect x="3" y="15" width="6" height="6" rx="1" />
        <path d="M6 9v6M9 18h6" fill="none" strokeWidth="2" />
      </>
    ),
    accent: (
      <>
        <rect x="15" y="15" width="6" height="6" rx="1" />
        <path d="M13 4h8M13 8h5" fill="none" strokeWidth="2" />
      </>
    ),
  },
  expert: {
    body: (
      <>
        <rect x="3" y="9" width="8" height="12" rx="1.5" />
        <rect x="14" y="15" width="7" height="6" rx="1.5" />
      </>
    ),
    accent: (
      <>
        <rect x="3" y="3" width="18" height="3" rx="1.5" />
        <rect x="14" y="9" width="7" height="3" rx="1.5" />
      </>
    ),
  },
  user: {
    body: (
      <>
        <circle cx="12" cy="8" r="4" />
        <path d="M4 21v-2a8 6 0 0 1 16 0v2z" />
      </>
    ),
    accent: <rect x="18" y="3" width="4" height="4" rx="1" />,
  },
  business: {
    body: (
      <>
        <rect x="3" y="8" width="18" height="13" rx="2" />
        <path d="M8 8V5h8v3" fill="none" strokeWidth="2" />
      </>
    ),
    accent: (
      <>
        <rect x="3" y="11" width="18" height="3" />
        <rect x="10.5" y="10" width="3" height="5" rx=".5" />
      </>
    ),
  },
  research: {
    body: (
      <path d="M8 3h8v3h-2v4l6 9a1.5 1.5 0 0 1-1.3 2H5.3A1.5 1.5 0 0 1 4 19l6-9V6H8z" />
    ),
    accent: <path d="M8 15h8l3 5H5z" />,
  },
  medical: {
    body: <rect x="9" y="3" width="6" height="18" rx="1" />,
    accent: <rect x="3" y="9" width="18" height="6" rx="1" />,
  },
  laptop: {
    body: (
      <>
        <rect x="3" y="4" width="18" height="13" rx="2" />
        <path d="M3 18h18l2 3H1z" />
      </>
    ),
    accent: <rect x="6" y="7" width="12" height="7" rx="1" />,
  },
  teach: {
    body: <path d="M3 4h4a7 7 0 0 1 5 2v15a7 7 0 0 0-5-2H3z" />,
    accent: <path d="M21 4h-4a7 7 0 0 0-5 2v15a7 7 0 0 1 5-2h4z" />,
  },
  design: {
    body: (
      <>
        <rect x="3" y="3" width="15" height="8" rx="2" />
        <path d="M18 7h3v7h-9v7" fill="none" strokeWidth="2.5" />
        <rect x="10" y="17" width="4" height="5" rx="1" />
      </>
    ),
    accent: <rect x="3" y="3" width="6" height="8" rx="2" />,
  },
  learner: {
    body: (
      <>
        <path d="m2 8 10-5 10 5-10 5z" />
        <path d="M6 12v5c4 3 8 3 12 0v-5l-6 3z" />
      </>
    ),
    accent: <path d="M21 9v9" fill="none" strokeWidth="2.5" />,
  },
  member: {
    body: (
      <>
        <rect
          x="3"
          y="3"
          width="18"
          height="18"
          rx="2"
          fill="none"
          strokeWidth="2"
        />
        <circle cx="9" cy="9" r="3" />
        <path d="M5 18v-1a4 4 0 0 1 8 0v1z" />
      </>
    ),
    accent: (
      <>
        <rect x="15" y="7" width="3" height="3" rx=".5" />
        <rect x="15" y="13" width="3" height="5" rx=".5" />
      </>
    ),
  },
  award: {
    body: (
      <>
        <circle cx="12" cy="8" r="5" />
        <path d="m7 13-2 9 7-3 7 3-2-9-5 3z" />
      </>
    ),
    accent: <circle cx="12" cy="8" r="2.5" />,
  },
  terminal: {
    body: <rect x="2" y="4" width="20" height="16" rx="2" />,
    accent: (
      <>
        <path d="m6 9 3 3-3 3M12 16h5" fill="none" strokeWidth="2" />
      </>
    ),
  },
  pen: {
    body: <path d="m5 15 10-10 4 4L9 19l-5 1z" />,
    accent: <path d="m15 5 2-2 4 4-2 2z" />,
  },
  chart: {
    body: (
      <>
        <rect x="3" y="13" width="4" height="8" rx="1" />
        <rect x="9" y="9" width="4" height="12" rx="1" />
      </>
    ),
    accent: <rect x="15" y="3" width="6" height="18" rx="1" />,
  },
  headset: {
    body: (
      <>
        <path d="M5 14v-3a7 7 0 0 1 14 0v3" fill="none" strokeWidth="2.5" />
        <rect x="3" y="12" width="4" height="8" rx="1.5" />
      </>
    ),
    accent: (
      <>
        <rect x="17" y="12" width="4" height="8" rx="1.5" />
        <path d="M19 19v2h-7" fill="none" strokeWidth="2" />
      </>
    ),
  },
  wrench: {
    body: (
      <path d="M20 3a6 6 0 0 0-7 8L3 18a2.8 2.8 0 0 0 4 4l8-10a6 6 0 0 0 7-7l-4 4-3-3z" />
    ),
    accent: <circle cx="5.5" cy="19.5" r="1.5" />,
  },
  scale: {
    body: (
      <>
        <rect x="11" y="3" width="2" height="17" rx="1" />
        <rect x="6" y="20" width="12" height="2" rx="1" />
        <path d="M4 6h16" fill="none" strokeWidth="2" />
      </>
    ),
    accent: (
      <>
        <path d="m5 7-3 7h6zm14 0-3 7h6z" fill="none" strokeWidth="1.5" />
        <path d="M2 15h6a3 3 0 0 1-6 0m14 0h6a3 3 0 0 1-6 0" />
      </>
    ),
  },
};

/** Local vector artwork shared by default experts and configurable account avatars. */
export default function GeometricAvatarIcon({
  name = "expert",
  size = 24,
  className,
}: {
  name?: GeometricAvatarName;
  size?: number;
  className?: string;
}) {
  const { body, accent } = artwork[name];
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      className={className}
      aria-hidden
      focusable="false"
      data-avatar-artwork={name}
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <g
        fill="var(--fn-text-secondary, #475569)"
        stroke="var(--fn-text-secondary, #475569)"
        strokeWidth="0"
      >
        {body}
      </g>
      <g
        fill="var(--mosswork-avatar-accent, var(--fn-color-brand, #f97316))"
        stroke="var(--mosswork-avatar-accent, var(--fn-color-brand, #f97316))"
        strokeWidth="0"
      >
        {accent}
      </g>
    </svg>
  );
}
