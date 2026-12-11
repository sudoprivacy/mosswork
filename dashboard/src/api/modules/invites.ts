import { request } from "../request";

export type InviteStatus = "pending" | "used" | "expired" | "revoked";

export interface InviteRow {
  id: number;
  code: string;
  note: string | null;
  created_by: number;
  created_at: number;
  expires_at: number;
  used_at: number | null;
  used_by_user_id: number | null;
  revoked_at: number | null;
  status: InviteStatus;
  invite_path: string;
  invite_url: string;
  public_origin_configured?: boolean;
  role_name?: string | null;
  /** Role-template public id applied at redeem time. */
  role?: string | null;
}

export interface InviteCreateBody {
  note?: string | null;
  expires_in_days?: number;
  role?: string | null;
}

export interface InviteRedeemBody {
  code: string;
  username: string;
  password: string;
  display_name?: string | null;
  email?: string | null;
}

export interface InviteRedeemResponse {
  access_token: string;
  token_type: string;
  expires_in: number;
  user: {
    id: number;
    username: string;
    role: string;
    display_name: string | null;
    locale: string;
    permissions?: string[];
  };
}

/** A provisioned employee origin also works when admins use an internal address. */
export function inviteShareUrl(
  row: Pick<InviteRow, "code" | "invite_url" | "public_origin_configured">,
): string {
  if (row.public_origin_configured) return row.invite_url;
  const origin = typeof window !== "undefined" ? window.location.origin : "";
  return `${origin}/invite?code=${encodeURIComponent(row.code)}`;
}

export const invitesApi = {
  list: () => request<InviteRow[]>("/users/invites"),

  create: (body: InviteCreateBody = {}) =>
    request<InviteRow>("/users/invites", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  revoke: (id: number) =>
    request<InviteRow>(`/users/invites/${id}/revoke`, { method: "POST" }),

  validate: (code: string) =>
    request<{ ok: boolean; expires_at: number }>("/auth/invite/validate", {
      method: "POST",
      body: JSON.stringify({ code }),
    }),

  redeem: (body: InviteRedeemBody) =>
    request<InviteRedeemResponse>("/auth/invite/redeem", {
      method: "POST",
      body: JSON.stringify(body),
    }),
};
