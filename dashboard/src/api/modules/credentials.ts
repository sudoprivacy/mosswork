import { request } from "../request";

/** Mirrors backend ``octop/infra/credentials/fields.py`` (dual validation). */

export type OwnerType = "user" | "department" | "company";
export type CredentialKind =
  | "http_basic"
  | "api_key_header"
  | "bearer_token"
  | "oauth2"
  | "client_credentials";

export interface LocalizedText {
  zh?: string;
  en?: string;
}

export type AuthRole =
  | "username"
  | "password"
  | "api_key"
  | "token"
  | "client_id"
  | "client_secret";

export const AUTH_ROLES: AuthRole[] = [
  "username",
  "password",
  "api_key",
  "token",
  "client_id",
  "client_secret",
];

/** Roles each kind needs to build its auth header at call time. */
export const REQUIRED_AUTH_ROLES_BY_KIND: Record<CredentialKind, AuthRole[]> = {
  http_basic: ["username", "password"],
  api_key_header: ["api_key"],
  bearer_token: ["token"],
  oauth2: ["client_id", "client_secret"],
  client_credentials: ["client_id", "client_secret"],
};

export interface TemplateField {
  key: string;
  label: LocalizedText;
  input_type: "text" | "password" | "url";
  default_value?: string;
  required: boolean;
  secret: boolean;
  help?: LocalizedText;
  /** Auth material this field carries; presets carry one, fully editable. */
  auth_role?: AuthRole | null;
}

export interface TargetPolicy {
  base_url?: string;
  allowed_path_prefixes?: string[];
  allowed_methods?: string[];
  network_scope?: string;
  allow_cross_origin_redirect?: boolean;
  header_name?: string | null;
  authorization_url?: string | null;
  token_url?: string | null;
}

export interface CredentialDetail extends CredentialRow {
  fields: { key: string; label: string; configured: boolean | null }[];
  bindings: CredentialBinding[];
}

export interface CredentialTemplate {
  delivery?: string;
  revision?: number;
  dependencies?: Record<string, number>;
  template_id: string;
  version: number;
  owner_type: OwnerType;
  name: string;
  description: string;
  kind: CredentialKind;
  fields: TemplateField[];
  target_policy: TargetPolicy;
  consumer_types: string[];
  test_operation: { method: string; path: string } | null;
  rotation_policy: {
    remind_after_days?: number | null;
    expires_after_days?: number | null;
  };
  status: "active" | "deprecated" | "disabled";
  created_at: number;
  updated_at: number;
}

export function defaultTestMethod(methods: string[]): string | undefined {
  return methods.includes("GET") ? "GET" : methods[0];
}

export interface CredentialRow {
  base_url?: string;
  credential_id: string;
  template_id: string;
  owner_user_id: number;
  display_name: string;
  scope_type: OwnerType;
  status: "active" | "revoked" | "expired" | "deleted";
  current_version: number;
  expires_at: number | null;
  created_at: number;
  updated_at: number;
  rotated_at: number | null;
  rotation_due?: boolean;
  testable?: boolean;
  binding_count: number;
  kind?: CredentialKind;
  template_name?: string;
  template_status?: CredentialTemplate["status"];
  department_ids?: string[];
  /** oauth2 only: whether the current version carries an access token. */
  oauth2_authorized?: boolean | null;
}

export interface CredentialBinding {
  binding_id: string;
  credential_id: number;
  consumer_type: "agent_skill" | "cron_job" | "connector_instance";
  consumer_id: string;
  agent_id: string | null;
  binding_alias: string;
  requirement_id: string | null;
  status: "active" | "needs_review" | "revoked";
  created_at: number;
  updated_at: number;
}

export const FIELD_KEY_RE = /^[a-z][a-z0-9_]{1,31}$/;
export const HEADER_NAME_RE = /^[A-Za-z0-9-]+$/;
export const RESERVED_FIELD_KEYS = [
  "authorization",
  "vault_ref",
  "instance_id",
  "secret_blob",
  "credential_id",
];

function field(
  key: string,
  zh: string,
  en: string,
  extra?: Partial<TemplateField>,
): TemplateField {
  return {
    key,
    label: { zh, en },
    input_type: "text",
    required: true,
    secret: false,
    ...extra,
  };
}

/** Default field sets pre-filled when the admin switches the auth kind. */
export const DEFAULT_FIELDS_BY_KIND: Record<CredentialKind, TemplateField[]> = {
  http_basic: [
    field("base_url", "服务地址", "Service URL", {input_type:"url"}),
    field("username", "用户名", "Username", { auth_role: "username" }),
    field("password", "密码", "Password", {
      input_type: "password",
      secret: true,
      auth_role: "password",
    }),
  ],
  api_key_header: [
    field("base_url", "服务地址", "Service URL", {input_type:"url"}),
    field("api_key", "API 密钥", "API key", {
      input_type: "password",
      secret: true,
      auth_role: "api_key",
    }),
  ],
  bearer_token: [
    field("base_url", "服务地址", "Service URL", {input_type:"url"}),
    field("token", "访问令牌", "Access token", {
      input_type: "password",
      secret: true,
      auth_role: "token",
    }),
  ],
  oauth2: [
    field("base_url", "服务地址", "Service URL", {input_type:"url"}),
    field("client_id", "客户端 ID", "Client ID", { auth_role: "client_id" }),
    field("client_secret", "客户端密钥", "Client secret", {
      input_type: "password",
      secret: true,
      auth_role: "client_secret",
    }),
  ],
  client_credentials: [
    field("base_url", "服务地址", "Service URL", {input_type:"url"}),
    field("client_id", "客户端 ID", "Client ID", { auth_role: "client_id" }),
    field("client_secret", "客户端密钥", "Client secret", {
      input_type: "password",
      secret: true,
      auth_role: "client_secret",
    }),
  ],
};

export const KIND_OPTIONS: { value: CredentialKind; label: string }[] = [
  { value: "http_basic", label: "Basic 认证" },
  { value: "api_key_header", label: "API Key（Header）" },
  { value: "bearer_token", label: "Bearer Token" },
  { value: "oauth2", label: "OAuth2" },
  { value: "client_credentials", label: "Client Credentials" },
];

export const OWNER_TYPE_OPTIONS: { value: OwnerType; label: string }[] = [
  { value: "user", label: "用户" },
  { value: "department", label: "部门" },
  { value: "company", label: "公司" },
];

/** Roles of *kind* no field carries — non-fatal, shown as a save warning. */
export function missingAuthRoles(
  kind: CredentialKind,
  fields: TemplateField[],
): AuthRole[] {
  const carried = new Set(
    fields.filter((f) => f.auth_role).map((f) => f.auth_role),
  );
  return REQUIRED_AUTH_ROLES_BY_KIND[kind].filter(
    (r) =>
      !carried.has(r) &&
      !fields.some((f) => f.input_type !== "url" && !f.auth_role && f.key === r),
  );
}

/**
 * Front-of-house URL check (server keeps its own authoritative rule).
 * With ``allowLoopback`` the server's loopback_test whitelist applies:
 * http://127.0.0.1, http://localhost and http://[::1] are also accepted.
 */
export function validateHttpsUrl(
  url: string,
  allowLoopback = false,
): string | null {
  if (!url) return null;
  const loopbackOk =
    allowLoopback &&
    (url.startsWith("http://127.0.0.1") ||
      url.startsWith("http://localhost") ||
      url.startsWith("http://[::1]"));
  if (!url.startsWith("https://") && !loopbackOk)
    return allowLoopback
      ? "地址必须以 https:// 开头（本机回环测试可选 http://127.0.0.1）"
      : "地址必须以 https:// 开头";
  try {
    const parsed = new URL(url);
    if (!parsed.hostname) return "地址缺少有效的主机名";
    if (!loopbackOk && !parsed.hostname.includes("."))
      return "地址缺少有效的主机名";
    return null;
  } catch {
    return "地址格式不正确";
  }
}

/** Client half of the dual template validation (server re-checks). */
export function validateTemplateFields(
  _kind: CredentialKind,
  fields: TemplateField[],
): string | null {
  if (fields.filter((item)=>item.input_type!=="url").length > 12) return "每个模板最多 12 个字段";
  const seen = new Set<string>();
  const rolesSeen = new Set<string>();
  const hasAddress = fields.some((f) => f.input_type === "url");
  for (const f of fields) {
    if (!FIELD_KEY_RE.test(f.key)) return `字段标识 ${f.key} 不合法`;
    if (
      RESERVED_FIELD_KEYS.includes(f.key) ||
      (hasAddress && f.input_type !== "url" && f.key === "base_url")
    )
      return `字段标识 ${f.key} 为保留字`;
    if (seen.has(f.key)) return `字段标识 ${f.key} 重复`;
    seen.add(f.key);
    if (f.secret && f.input_type !== "password")
      return `敏感字段 ${f.key} 必须使用密码输入`;
    if (f.auth_role) {
      if (!AUTH_ROLES.includes(f.auth_role))
        return `认证用途 ${f.auth_role} 不合法`;
      if (rolesSeen.has(f.auth_role))
        return `认证用途 ${f.auth_role} 只能由一个字段承担`;
      rolesSeen.add(f.auth_role);
    }
  }
  return null;
}

export const credentialApi = {
  dialog: (id: string) =>
    request<{
      status: string;
      skill: string;
      template: Pick<CredentialTemplate, "name" | "owner_type" | "fields"> & {
        kind: CredentialKind | "private_fields";
        target_policy: { base_url: string };
      };
      options: Record<
        string,
        Pick<CredentialRow, "credential_id" | "display_name" | "base_url" | "current_version">[]
      >;
    }>(`/credential-requests/${encodeURIComponent(id)}`),
  submitDialog: (
    id: string,
    body: {
      save: boolean;
      credential_id?: string;
      credential_version?: number;
      field_values?: Record<string, string>;
    },
  ) =>
    request<{ status: string }>(
      `/credential-requests/${encodeURIComponent(id)}/submit`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  cancelDialog: (id: string) =>
    request(`/credential-requests/${encodeURIComponent(id)}/cancel`, {
      method: "POST",
    }),
  listTemplates: () => request<CredentialTemplate[]>("/credential-templates"),

  listCredentials: () => request<CredentialRow[]>("/credentials"),

  getCredential: (credentialId: string) =>
    request<CredentialDetail>(`/credentials/${credentialId}`),

  createCredential: (body: {
    template_id: string;
    display_name: string;
    field_values: Record<string, string>;
  }) =>
    request<CredentialRow>("/credentials", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  rotateCredential: (
    credentialId: string,
    fieldValues: Record<string, string>,
  ) =>
    request<CredentialRow>(`/credentials/${credentialId}/rotate`, {
      method: "POST",
      body: JSON.stringify({ field_values: fieldValues }),
    }),

  testCredential: (
    credentialId: string,
    fieldValues?: Record<string, string>,
  ) =>
    request<{ status: number; result: string }>(
      `/credentials/${credentialId}/test`,
      {
        method: "POST",
        body: JSON.stringify({ field_values: fieldValues ?? {} }),
      },
    ),

  oauth2Authorize: (credentialId: string) =>
    request<{ authorize_url: string }>(
      `/credentials/${credentialId}/oauth2/authorize`,
      {
        method: "POST",
      },
    ),

  revokeCredential: (credentialId: string) =>
    request<CredentialRow>(`/credentials/${credentialId}/revoke`, {
      method: "POST",
    }),

  deleteCredential: (credentialId: string, force = false) =>
    request<{ ok: boolean }>(`/credentials/${credentialId}?force=${force}`, {
      method: "DELETE",
    }),

  listBindings: (agentId?: string) =>
    request<CredentialBinding[]>(
      agentId
        ? `/credential-bindings?agent_id=${encodeURIComponent(agentId)}`
        : "/credential-bindings",
    ),

  bindingOptions: (templateId: string) =>
    request<{
      template_id: string;
      options: {
        mine: CredentialRow[];
        department: CredentialRow[];
        company: CredentialRow[];
      };
    }>(
      `/credential-bindings/options?template_id=${encodeURIComponent(
        templateId,
      )}`,
    ),

  createBinding: (body: {
    credential_id: string;
    consumer_type: "agent_skill" | "cron_job";
    consumer_id: string;
    agent_id?: string | null;
    binding_alias: string;
    requirement_id?: string | null;
  }) =>
    request<CredentialBinding>("/credential-bindings", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  deleteBinding: (bindingId: string) =>
    request<{ ok: boolean }>(`/credential-bindings/${bindingId}`, {
      method: "DELETE",
    }),
};

export const credentialAdminApi = {
  listTemplates: () =>
    request<CredentialTemplate[]>("/admin/credential-templates"),

  createTemplate: (body: Record<string, unknown>) =>
    request<CredentialTemplate>("/admin/credential-templates", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  patchTemplate: (templateId: string, body: Record<string, unknown>) =>
    request<CredentialTemplate>(
      `/admin/credential-templates/${encodeURIComponent(templateId)}`,
      {
        method: "PATCH",
        body: JSON.stringify(body),
      },
    ),

  getTemplate: (id: string) =>
    request<CredentialTemplate>(
      `/admin/credential-templates/${encodeURIComponent(id)}`,
    ),

  getCredential: (id: string) =>
    request<CredentialDetail>(`/admin/credentials/${encodeURIComponent(id)}`),

  deleteTemplate: (tpl: CredentialTemplate) =>
    request<{ ok: boolean }>(
      `/admin/credential-templates/${encodeURIComponent(
        tpl.template_id,
      )}?revision=${tpl.revision}`,
      { method: "DELETE" },
    ),

  disableTemplate: (templateId: string, revision?: number) =>
    request<CredentialTemplate>(
      `/admin/credential-templates/${encodeURIComponent(templateId)}/disable${
        revision ? `?revision=${revision}` : ""
      }`,
      { method: "POST" },
    ),

  listCredentials: (scopeType?: "department" | "company") =>
    request<CredentialRow[]>(
      scopeType
        ? `/admin/credentials?scope_type=${scopeType}`
        : "/admin/credentials",
    ),

  createCredential: (body: {
    template_id: string;
    display_name: string;
    field_values: Record<string, string>;
    department_ids?: string[];
  }) =>
    request<CredentialRow>("/admin/credentials", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  revokeCredential: (credentialId: string) =>
    request<CredentialRow>(`/admin/credentials/${credentialId}/revoke`, {
      method: "POST",
    }),

  rotateCredential: (
    credentialId: string,
    fieldValues: Record<string, string>,
  ) =>
    request<CredentialRow>(`/admin/credentials/${credentialId}/rotate`, {
      method: "POST",
      body: JSON.stringify({ field_values: fieldValues }),
    }),

  testCredential: (
    credentialId: string,
    fieldValues?: Record<string, string>,
  ) =>
    request<{ status: number; result: string }>(
      `/admin/credentials/${credentialId}/test`,
      {
        method: "POST",
        body: JSON.stringify({ field_values: fieldValues ?? {} }),
      },
    ),

  oauth2Authorize: (credentialId: string) =>
    request<{ authorize_url: string }>(
      `/admin/credentials/${credentialId}/oauth2/authorize`,
      { method: "POST" },
    ),

  deleteCredential: (credentialId: string, force = false) =>
    request<{ ok: boolean }>(
      `/admin/credentials/${credentialId}?force=${force}`,
      {
        method: "DELETE",
      },
    ),

  audit: (limit = 100) =>
    request<
      {
        ts: number;
        actor: string | null;
        action: string;
        target: string | null;
      }[]
    >(`/admin/credential-audit?limit=${limit}`),
};
