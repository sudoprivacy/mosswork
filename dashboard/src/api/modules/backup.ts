import { request, requestBlob, requestUpload } from "../request";

export interface BackupFileItem {
  name: string;
  size: number;
  modified_at: string;
  created_at: string;
  includes_config?: boolean;
  includes_workspaces?: boolean;
  includes_skill_packages?: boolean;
  includes_plugins?: boolean;
  includes_knowledge?: boolean;
  includes_chats?: boolean;
}

export interface BackupListResponse {
  dir: string;
  items: BackupFileItem[];
}

export interface AutoBackupSettings {
  auto_enabled: boolean;
  schedule: string;
  retention_count: number;
  include_config: boolean;
  include_workspaces: boolean;
  include_skill_packages: boolean;
  include_plugins: boolean;
  include_knowledge: boolean;
  include_chats: boolean;
  scheduled?: boolean;
  control_archives?: boolean;
}

export interface CreateBackupOptions {
  include_config: boolean;
  include_workspaces: boolean;
  include_skill_packages: boolean;
  include_plugins: boolean;
  include_knowledge: boolean;
  include_chats: boolean;
}

export type BackupOperationKind = "create" | "restore" | "auto" | "export";

export interface BackupStatusResponse {
  busy: boolean;
  operation: BackupOperationKind | null;
}

export const backupApi = {
  listBackups: () => request<BackupListResponse>("/admin/backup/list"),

  listControlArchives: () =>
    request<BackupListResponse>("/admin/backup/auto/files"),

  getStatus: () => request<BackupStatusResponse>("/admin/backup/status"),

  getAutoSettings: () => request<AutoBackupSettings>("/admin/backup/auto"),

  updateAutoSettings: (body: {
    auto_enabled: boolean;
    schedule: string;
    retention_count: number;
    include_config: boolean;
    include_workspaces: boolean;
    include_skill_packages: boolean;
    include_plugins: boolean;
    include_knowledge: boolean;
    include_chats: boolean;
  }) =>
    request<{ ok: boolean } & AutoBackupSettings>("/admin/backup/auto", {
      method: "PUT",
      body: JSON.stringify(body),
    }),

  runAutoBackup: () =>
    request<{ ok: boolean; item: BackupFileItem }>("/admin/backup/auto/run", {
      method: "POST",
    }),

  createBackup: (options: CreateBackupOptions) =>
    request<{ ok: boolean; item: BackupFileItem }>("/admin/backup/create", {
      method: "POST",
      body: JSON.stringify(options),
    }),

  downloadBackup: (filename: string, control = false): Promise<Blob> =>
    requestBlob(
      `/admin/backup/${control ? "auto/" : ""}files/${encodeURIComponent(
        filename,
      )}`,
    ),

  restoreBackup: (
    filename: string,
    restoreConfig = true,
  ): Promise<{
    ok: boolean;
    name: string;
    agents: number;
    workspace_files: number;
  }> => {
    const qs = restoreConfig ? "" : "?restore_config=false";
    return request(
      `/admin/backup/files/${encodeURIComponent(filename)}/restore${qs}`,
      {
        method: "POST",
      },
    );
  },

  deleteBackup: (filename: string, control = false) =>
    request<void>(
      `/admin/backup/${control ? "auto/" : ""}files/${encodeURIComponent(
        filename,
      )}`,
      {
        method: "DELETE",
      },
    ),

  /** Upload archive into backups dir (does not restore). */
  uploadBackup: (
    file: File,
    onProgress?: (percent: number) => void,
  ): Promise<{ ok: boolean; item: BackupFileItem }> => {
    const formData = new FormData();
    formData.append("file", file);
    return requestUpload("/admin/backup/import", formData, {}, onProgress);
  },

  /** Ephemeral download without saving to backups dir. */
  exportBackup: (): Promise<Blob> => requestBlob("/admin/backup/export"),
};
