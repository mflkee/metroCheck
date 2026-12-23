// ── Types ──

export type HealthStatus =
  | "ok"
  | "expired"
  | "error"
  | "unreachable"
  | "not_configured"
  | "idle"
  | "waiting"
  | string

export interface SystemHealth {
  status: HealthStatus
  age_seconds?: number
  balance?: string | number
}

export interface HealthResponse {
  status?: string
  systems?: Record<string, SystemHealth>
  warnings?: string[]
}

export interface PhaseStats {
  public_api?: { saved?: number }
  protocol_scan?: { found?: number }
  protocol_ocr?: { extracted?: number }
  full_check?: { errors?: number }
}

export interface Job {
  id: number
  year: number
  month: number
  job_type: "manual" | "auto" | string
  status: string
  progress?: string
  progress_percent?: number
  processed_devices?: number
  total_devices?: number
  waiting_for_token?: boolean
  phase_stats?: PhaseStats
  started_at?: string | null
  completed_at?: string | null
}

export interface JobsStatus {
  running?: Job | null
  pending?: Job[]
  recent?: Job[]
}

export interface Scheduler {
  mode?: string
  auto_day?: number
  auto_time?: string
  month_offset?: number
  report_email?: string
  example?: string
}

export interface SchedulerStatus {
  scheduler?: Scheduler
}

export interface Email {
  id: number
  email: string
  auto_send?: boolean
}

export interface EmailsResponse {
  emails?: Email[]
}

// ── Auth token ──

const TOKEN_KEY = "token"

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY)
}

export function setToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token)
}

export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY)
}

export function isLoggedIn(): boolean {
  const token = getToken()
  if (!token) return false
  try {
    const payload = JSON.parse(atob(token.split(".")[1]))
    return payload.exp * 1000 > Date.now()
  } catch {
    return false
  }
}

// ── Fetch core ──

const BASE = "/api"

export class ApiError extends Error {
  status: number
  constructor(message: string, status: number) {
    super(message)
    this.name = "ApiError"
    this.status = status
  }
}

let unauthorizedHandler: (() => void) | null = null

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler
}

function authHeaders(json = true): Record<string, string> {
  const headers: Record<string, string> = {}
  if (json) headers["Content-Type"] = "application/json"
  const token = getToken()
  if (token) headers["Authorization"] = "Bearer " + token
  return headers
}

async function api<T>(path: string, method = "GET", body?: unknown): Promise<T> {
  const res = await fetch(BASE + path, {
    method,
    headers: authHeaders(),
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (res.status === 401) {
    unauthorizedHandler?.()
    throw new ApiError("Unauthorized", 401)
  }
  if (!res.ok) {
    const text = await res.text().catch(() => "")
    throw new ApiError(text || res.statusText || `HTTP ${res.status}`, res.status)
  }
  if (res.status === 204) return undefined as T
  return (await res.json()) as T
}

// ── Endpoints ──

export type AuthUser = {
  username: string
  role: string
  email: string
  name: string
  auth_method?: string
}

export async function login(
  email: string,
  password: string,
): Promise<{ accessToken: string; user: AuthUser }> {
  const data = await api<{ access_token: string; user: AuthUser }>("/v1/auth/login", "POST", {
    email,
    password,
  })
  return { accessToken: data.access_token, user: data.user }
}

export function getMe(): Promise<AuthUser> {
  return api<AuthUser>("/v1/auth/me")
}

export function getHealth(): Promise<HealthResponse> {
  return api<HealthResponse>("/health")
}

export function getJobsStatus(): Promise<JobsStatus> {
  return api<JobsStatus>("/v1/jobs/status")
}

export function enqueueJob(year: number, month: number, useLk: boolean): Promise<unknown> {
  return api("/v1/jobs/enqueue", "POST", { year, month, use_lk: useLk })
}

export function cancelJob(id: number): Promise<unknown> {
  return api(`/v1/jobs/cancel/${id}`, "POST")
}

export function deleteJob(id: number): Promise<unknown> {
  return api(`/v1/jobs/${id}`, "DELETE")
}

function filenameFromDisposition(res: Response, fallback: string): string {
  const header = res.headers.get("Content-Disposition") ?? ""
  const encoded = header.match(/filename\*=UTF-8''([^;]+)/i)
  if (encoded?.[1]) {
    try {
      return decodeURIComponent(encoded[1])
    } catch {
      // некорректная кодировка — берём обычное имя ниже
    }
  }
  const plain = header.match(/filename="?([^";]+)"?/i)
  return plain?.[1] ?? fallback
}

export async function generateReport(id: number): Promise<{ blob: Blob; filename: string }> {
  const res = await fetch(`${BASE}/v1/jobs/${id}/generate-report`, {
    method: "POST",
    headers: authHeaders(false),
  })
  if (res.status === 401) {
    unauthorizedHandler?.()
    throw new ApiError("Unauthorized", 401)
  }
  if (!res.ok) throw new ApiError("Не удалось сгенерировать отчёт", res.status)
  return {
    blob: await res.blob(),
    filename: filenameFromDisposition(res, `Проверка протоколов ${id}.xlsx`),
  }
}

export function getSchedulerStatus(): Promise<SchedulerStatus> {
  return api<SchedulerStatus>("/v1/arshin/scheduler/status")
}

export function setSchedulerMode(mode: string): Promise<unknown> {
  return api("/v1/arshin/scheduler/mode", "POST", { mode })
}

export interface SchedulerSettings {
  mode: string
  auto_day: number
  auto_time: string
  month_offset: number
}

export function setSchedulerSettings(settings: SchedulerSettings): Promise<unknown> {
  return api("/v1/arshin/scheduler/settings", "POST", settings)
}

export function getEmails(): Promise<EmailsResponse> {
  return api<EmailsResponse>("/v1/arshin/scheduler/emails")
}

export function addEmail(email: string): Promise<unknown> {
  return api("/v1/arshin/scheduler/emails", "POST", { email })
}

export function removeEmail(id: number): Promise<unknown> {
  return api(`/v1/arshin/scheduler/emails/${id}`, "DELETE")
}

/** Включить/выключить автоотправку отчёта конкретному адресату. */
export function setEmailAutoSend(id: number, autoSend: boolean): Promise<unknown> {
  return api(`/v1/arshin/scheduler/emails/${id}`, "PATCH", { auto_send: autoSend })
}

export interface SendReportResult {
  status: string
  job_id: number
  year: number
  month: number
  filename?: string
  sent: string[]
}

/** Сгенерировать отчёт по задаче и отправить его на выбранные адреса. */
export function sendReport(jobId: number, emails: string[]): Promise<SendReportResult> {
  return api<SendReportResult>(`/v1/jobs/${jobId}/send-report`, "POST", { emails })
}

// ── Download helper ──

export function downloadBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob)
  const link = document.createElement("a")
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  URL.revokeObjectURL(url)
  document.body.removeChild(link)
}

// ── Проверка перед АРШИНом (precheck) ──

export interface PrecheckFileInfo {
  name: string
  sheet: string
  rows: number
  errors: number
  warnings: number
}

export interface PrecheckIssue {
  row: number
  file: string
  column: string
  level: string
  rule: string
  message: string
  hint: string
  ot: string
  mi_number: string
}

export interface PrecheckReferenceInfo {
  requested: number
  loaded: number
  missing: number
  refreshed: number
  not_found_ots: string[]
  error_ots: string[]
  skipped_missing: string[]
}

export interface PrecheckCalendarInfo {
  checked: boolean
  nonworking_dates: number
  failed_years: number[]
}

export interface PrecheckObjectInfo {
  name: string
  rows: number
  errors: number
  warnings: number
}

export interface PrecheckRunResult {
  run_id: number
  files: PrecheckFileInfo[]
  skipped: string[]
  totals: { rows: number; errors: number; warnings: number }
  reference?: PrecheckReferenceInfo
  calendar?: PrecheckCalendarInfo
  issues?: PrecheckIssue[]
  objects?: PrecheckObjectInfo[]
  report_url: string
}

export interface PrecheckRunItem {
  id: number
  created_at: string
  user: string | null
  rows: number
  errors: number
  warnings: number
  files: PrecheckFileInfo[]
  has_details: boolean
  report_available: boolean
}

export interface PrecheckRunDetail extends PrecheckRunItem {
  skipped: string[]
  issues: PrecheckIssue[]
  reference?: PrecheckReferenceInfo | null
  calendar?: PrecheckCalendarInfo | null
  objects: PrecheckObjectInfo[]
}

export interface PrecheckRunUser {
  user: string | null
  count: number
  last_at: string
}

export interface PrecheckRunPage {
  items: PrecheckRunItem[]
  total: number
  limit: number
  offset: number
}

export interface PrecheckRunMonth {
  month: string
  count: number
}

export interface PrecheckTypeMpi {
  months: number | null
  parameter: string | null
  valid_from: string | null
  valid_to: string | null
}

export interface PrecheckTypeMeth {
  title: string | null
  dec_num: string | null
  valid_from: string | null
  valid_to: string | null
}

export interface PrecheckTypeCard {
  ot: string
  status: "ok" | "not_found" | "error" | string
  title: string | null
  notation: string | null
  valid_to: string | null
  spec_url: string | null
  mpi: PrecheckTypeMpi[]
  meth: PrecheckTypeMeth[]
  mods: string[]
}

export interface PrecheckReference {
  types: number
  mpi: number
  meth: number
  mods: number
}

/** Проверить пачку: всегда полный набор правил, справочник из АРШИН догружается сам. */
export async function runPrecheck(files: File[]): Promise<PrecheckRunResult> {
  const form = new FormData()
  for (const file of files) form.append("files", file, file.name)
  const res = await fetch(BASE + "/v1/precheck/run", {
    method: "POST",
    headers: authHeaders(false),
    body: form,
  })
  if (res.status === 401) {
    unauthorizedHandler?.()
    throw new ApiError("Unauthorized", 401)
  }
  if (!res.ok) {
    const text = await res.text().catch(() => "")
    throw new ApiError(text || `HTTP ${res.status}`, res.status)
  }
  return (await res.json()) as PrecheckRunResult
}

export function getPrecheckRuns(
  options: { limit?: number; offset?: number; user?: string | null; month?: string | null } = {},
): Promise<PrecheckRunPage> {
  const params = new URLSearchParams({
    limit: String(options.limit ?? 10),
    offset: String(options.offset ?? 0),
  })
  if (options.user) params.set("user", options.user)
  if (options.month) params.set("month", options.month)
  return api<PrecheckRunPage>(`/v1/precheck/runs?${params.toString()}`)
}

export function getPrecheckRunUsers(): Promise<PrecheckRunUser[]> {
  return api<PrecheckRunUser[]>("/v1/precheck/runs/users")
}

export function getPrecheckRunMonths(user?: string | null): Promise<PrecheckRunMonth[]> {
  const params = new URLSearchParams()
  if (user) params.set("user", user)
  const query = params.toString()
  return api<PrecheckRunMonth[]>(`/v1/precheck/runs/months${query ? `?${query}` : ""}`)
}

export function getPrecheckRun(runId: number): Promise<PrecheckRunDetail> {
  return api<PrecheckRunDetail>(`/v1/precheck/runs/${runId}`)
}

export function getPrecheckReference(): Promise<PrecheckReference> {
  return api<PrecheckReference>("/v1/precheck/reference")
}

/** Показать карточки типов СИ из АРШИН (МПИ, методики, модификации). */
export function lookupPrecheckTypes(ots: string): Promise<PrecheckTypeCard[]> {
  const form = new FormData()
  form.append("ots", ots)
  return fetch(BASE + "/v1/precheck/reference/lookup", {
    method: "POST",
    headers: authHeaders(false),
    body: form,
  }).then(async (res) => {
    if (res.status === 401) {
      unauthorizedHandler?.()
      throw new ApiError("Unauthorized", 401)
    }
    if (!res.ok) {
      const text = await res.text().catch(() => "")
      throw new ApiError(text || `HTTP ${res.status}`, res.status)
    }
    return (await res.json()) as PrecheckTypeCard[]
  })
}

export interface PrecheckSyncStats {
  status?: string
  requested?: number
  saved?: number
  not_found?: number
  errors?: number
  not_found_ots?: string[]
  error_ots?: string[]
  requests?: number
}

export function syncPrecheckReference(ots: string): Promise<PrecheckSyncStats> {
  const form = new FormData()
  form.append("ots", ots)
  return fetch(BASE + "/v1/precheck/reference/sync", {
    method: "POST",
    headers: authHeaders(false),
    body: form,
  }).then(async (res) => {
    if (!res.ok) throw new ApiError((await res.text()) || `HTTP ${res.status}`, res.status)
    return (await res.json()) as PrecheckSyncStats
  })
}

/** Пересобрать модификации из описаний типов (PDF). */
export function syncPrecheckMods(ots: string): Promise<Record<string, number>> {
  const form = new FormData()
  form.append("ots", ots)
  return fetch(BASE + "/v1/precheck/reference/mods", {
    method: "POST",
    headers: authHeaders(false),
    body: form,
  }).then(async (res) => {
    if (!res.ok) throw new ApiError((await res.text()) || `HTTP ${res.status}`, res.status)
    return (await res.json()) as Record<string, number>
  })
}

/** Скачать отчёт проверки. */
export async function downloadPrecheckReport(runId: number, filename?: string): Promise<void> {
  const res = await fetch(BASE + `/v1/precheck/runs/${runId}/report`, {
    headers: authHeaders(false),
  })
  if (!res.ok) throw new ApiError(`HTTP ${res.status}`, res.status)
  const blob = await res.blob()
  downloadBlob(
    blob,
    filename ?? filenameFromDisposition(res, `Перед АРШИНом ${runId}.xlsx`),
  )
}
