import type {
  Analysis,
  Capability,
  Decision,
  Execution,
  PromotionResult,
  SandboxInit,
} from './types'

const CSRF_KEY = 'gatekeeper_csrf'
const SESSION_NAME_KEY = 'gatekeeper_name'

export interface UiContext {
  repository: string
  environment: string
  workflow_dispatch_enabled: boolean
}

export async function getUiContext(): Promise<UiContext> {
  return json<UiContext>('/ui-context')
}

function csrfToken(): string | null {
  if (typeof sessionStorage === 'undefined') return null
  return sessionStorage.getItem(CSRF_KEY)
}

function setCsrfToken(token: string | null) {
  if (typeof sessionStorage === 'undefined') return
  if (token) sessionStorage.setItem(CSRF_KEY, token)
  else sessionStorage.removeItem(CSRF_KEY)
}

async function json<T>(input: RequestInfo | URL, init: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = { Accept: 'application/json' }
  if (init.headers instanceof Headers) {
    init.headers.forEach((value, key) => { headers[key] = value })
  } else if (init.headers) {
    for (const [key, value] of Object.entries(init.headers)) {
      headers[key] = String(value)
    }
  }
  const token = csrfToken()
  if (token) headers['X-CSRF-Token'] = token

  const res = await fetch(String(input), {
    ...init,
    headers,
    credentials: 'include',
  })

  if (!res.ok) {
    let detail: unknown
    try {
      detail = await res.json()
    } catch {
      detail = res.statusText
    }
    throw new ApiError(res.status, detail)
  }

  if (res.status === 204 || res.headers.get('content-length') === '0') {
    return undefined as T
  }
  return res.json()
}

export class ApiError extends Error {
  public status: number
  public detail: unknown
  constructor(status: number, detail: unknown) {
    super(typeof detail === 'string' ? detail : `Request failed with status ${status}`)
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
  }
}

export interface LoginResult {
  name: string
  csrf_token: string
}

export async function login(name: string, password: string): Promise<LoginResult> {
  const result = await json<LoginResult>('/session', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, password }),
  })
  if (result.csrf_token) setCsrfToken(result.csrf_token)
  if (result.name) sessionStorage.setItem(SESSION_NAME_KEY, result.name)
  return result
}

export async function logout(): Promise<void> {
  await json('/session/logout', { method: 'POST' })
  setCsrfToken(null)
  sessionStorage.removeItem(SESSION_NAME_KEY)
}

export async function getSession(): Promise<{ name: string }> {
  return json<{ name: string }>('/session')
}

export interface AnalysisRequest {
  commit_sha: string
  environment: string
  action?: 'deploy' | 'rollback'
  explanation_mode?: 'deterministic' | 'local_llm'
}

export async function createAnalysis(payload: AnalysisRequest): Promise<Analysis> {
  return json<Analysis>('/analyses', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export async function getAnalysis(recommendationId: number): Promise<Analysis | null> {
  return json<Analysis | null>(`/recommendations/${recommendationId}`)
}

export interface DecisionBody {
  decision: 'approved' | 'rejected'
  action: 'deploy' | 'rollback'
  commit_sha: string
  environment: string
  snapshot_fingerprint: string
  acknowledged: true
}

export async function recordDecision(
  recommendationId: number,
  payload: DecisionBody,
): Promise<Decision> {
  return json<Decision>(`/recommendations/${recommendationId}/decision`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export async function getDecision(recommendationId: number): Promise<Decision | null> {
  return json<Decision | null>(`/recommendations/${recommendationId}/decision`)
}

export interface ExecutionRequest {
  approval_id: number
  mode: 'local' | 'github_workflow'
  workflow_ref_risk_acknowledged?: true
}

export async function execute(payload: ExecutionRequest): Promise<Execution> {
  return json<Execution>('/executions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export async function getExecution(executionId: number): Promise<Execution | null> {
  return json<Execution | null>(`/executions/${executionId}`)
}

export interface ResolveRequest {
  reason: string
  acknowledged: true
}

export async function resolveExecution(
  executionId: number,
  payload: ResolveRequest,
): Promise<{ id: number; state: string }> {
  return json<{ id: number; state: string }>(`/executions/${executionId}/resolve`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export async function getCapabilities(): Promise<{
  capabilities: Capability[]
  promotion_min_count: number | null
  promotion_min_period_seconds: number | null
}> {
  return json('/capabilities')
}

export interface PromotionRequest {
  reviewed_ids: number[]
  reason: string
  confirmations: {
    diagnoses: boolean
    risks: boolean
    approval: boolean
    bounds: boolean
    rollback: boolean
  }
}

export async function promoteCapability(
  action: 'deploy' | 'rollback',
  payload: PromotionRequest,
): Promise<PromotionResult> {
  return json<PromotionResult>(`/capabilities/${action}/promotion`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export interface SandboxInitRequest {
  recommendation_id: number
  commit_sha: string
  environment: string
  snapshot_fingerprint: string
  acknowledged: true
}

export async function initializeSandbox(
  payload: SandboxInitRequest,
): Promise<SandboxInit> {
  return json<SandboxInit>('/sandbox/initialize', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export interface AuditEvent {
  id: number
  timestamp: string
  actor: string
  action_id: string | null
  type: string
  evidence: string
  result: string
  snapshot: unknown
  recommendation: unknown
}

export async function listAudit(
  afterId: number,
  limit: number,
): Promise<{ events: AuditEvent[]; next_after_id: number | null }> {
  return json(`/audit?after_id=${afterId}&limit=${limit}`)
}
