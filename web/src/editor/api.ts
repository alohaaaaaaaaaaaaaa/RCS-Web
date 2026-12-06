// 编辑器：BFF 客户端（统一走 shared/http + shared/auth，ADR-014）
import { request, requestBlob } from '../shared/http'
import {
  bootstrap as sharedBootstrap,
  getToken,
  login as sharedLogin,
  setToken,
} from '../shared/auth'

export interface BasemapAsset {
  asset_id: string
  sha256: string
  mime: string
  width: number
  height: number
  size_bytes: number
}

export interface Site {
  id: string
  code: string
  name: string
}

export { getToken, setToken }

export const bff = {
  // 保持既有返回形状（{access_token}），内部已存储 refresh
  login: async (username: string, password: string) => {
    const access_token = await sharedLogin(username, password)
    return { access_token }
  },

  bootstrap: (body: {
    site_code?: string
    admin_username: string
    admin_password: string
    token?: string
  }) =>
    sharedBootstrap(
      body.admin_username,
      body.admin_password,
      body.site_code ?? 'site-001',
      'Demo Site',
      body.token ?? '',
    ),

  sites: () => request<Site[]>('/sites'),

  getPreferences: () => request<{ editor_mode: 'simple' | 'advanced' }>('/auth/me/preferences'),

  setEditorMode: (editor_mode: 'simple' | 'advanced') =>
    request<{ editor_mode: 'simple' | 'advanced' }>('/auth/me/preferences', {
      method: 'PUT',
      body: JSON.stringify({ editor_mode }),
    }),

  createMap: (site_id: string, code: string, name: string) =>
    request<{ id: string }>('/maps', {
      method: 'POST',
      body: JSON.stringify({ site_id, code, name }),
    }),

  getDraft: (mapId: string) =>
    request<{
      id: string
      revision: number
      state: string
      payload: Record<string, unknown>
      editor_meta: Record<string, unknown>
      lock_version: number
    }>(`/maps/${mapId}/draft`),

  maps: (siteId: string) =>
    request<
      { id: string; code: string; name: string; status: string; is_template?: boolean }[]
    >(`/maps?site_id=${encodeURIComponent(siteId)}`),

  deleteMap: (mapId: string) =>
    request<{ ok: boolean; deleted: boolean }>(`/maps/${encodeURIComponent(mapId)}`, {
      method: 'DELETE',
    }),

  saveDraft: (
    mapId: string,
    payload: unknown,
    editor_meta: Record<string, unknown> = {},
    expectedLockVersion?: number,
  ) =>
    request<{ id: string; revision: number; state: string; lock_version: number }>(
      `/maps/${mapId}/draft`,
      {
        method: 'PUT',
        body: JSON.stringify({
          payload,
          editor_meta,
          ...(expectedLockVersion !== undefined ? { expected_lock_version: expectedLockVersion } : {}),
        }),
      },
    ),

  uploadBasemap: (mapId: string, file: File) => {
    const fd = new FormData()
    fd.append('file', file)
    return request<BasemapAsset>(`/maps/${mapId}/basemap`, { method: 'POST', body: fd })
  },

  basemapBlob: (assetId: string) =>
    requestBlob(`/assets/${assetId}/content`),

  precheckDraft: (mapId: string) =>
    request<{
      issues: { severity: 'error' | 'warning'; code: string; detail: string }[]
      errors: number
      warnings: number
    }>(`/maps/${mapId}/draft/precheck`, { method: 'POST' }),

  routeCheck: (mapId: string) =>
    request<{
      issues: { severity: 'error' | 'warning'; code: string; detail: string }[]
      errors: number
      warnings: number
    }>(`/maps/${mapId}/route-check`, { method: 'POST' }),

  submit: (mapId: string) =>
    request<{ id: string; revision: number; sha256: string }>(`/maps/${mapId}/draft/submit`, {
      method: 'POST',
    }),

  versions: (mapId: string) =>
    request<{ id: string; revision: number; sha256: string; created_at: string; active: boolean }[]>(
      `/maps/${mapId}/versions`,
    ),

  publish: (versionId: string) =>
    request<{ id?: string; approval_id?: string; state: string }>(
      `/versions/${versionId}/publish`,
      {
        method: 'POST',
        body: JSON.stringify({ strategy: 'static_window' }),
      },
    ),

  publishState: (jobId: string) =>
    request<{ id: string; state: string; error?: string }>(`/publishes/${jobId}`),

  kernelModel: () => request<unknown>('/kernel/v1/plantModel'),
}
