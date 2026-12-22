import type {
  AgentArtifact,
  AgentCapability,
  AgentState,
  AgentTask,
  Analysis,
  Capability,
  Decision,
  DemoOutcome,
  DemoState,
  DemoTamper,
  UnresolvedExecution,
  Execution,
  PromotionResult,
  SandboxInit,
} from './types'

// The CSRF token lives only in memory: every tab gets it from GET /session.
let csrf: string | null = null

export interface UiContext {
  repository: string
  environment: string
  workflow_dispatch_enabled: boolean
  demo: boolean
}

export async function getUiContext(): Promise<UiContext> {
  return json<UiContext>('/ui-context')
}

function csrfToken(): string | null {
  return csrf
}

function setCsrfToken(token: string | null) {
  csrf = token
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
  setCsrfToken(result.csrf_token)
  return result
}

export async function logout(): Promise<void> {
  await json('/session/logout', { method: 'POST' })
  setCsrfToken(null)
}

export async function getSession(): Promise<{ name: string }> {
  const result = await json<LoginResult>('/session')
  setCsrfToken(result.csrf_token)
  return { name: result.name }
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

export async function confirmExecution(executionId: number): Promise<Execution> {
  return json<Execution>(`/executions/${executionId}/confirm`, { method: 'POST' })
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

export interface CapabilitiesResponse {
  capabilities: Capability[]
  promotion_min_count: number | null
  promotion_min_period_seconds: number | null
  agent_capabilities?: AgentCapability[]
  unresolved_executions?: UnresolvedExecution[]
  promotion_dossiers?: Record<'deploy' | 'rollback', AgentArtifact[]>
}

export async function getCapabilities(): Promise<CapabilitiesResponse> {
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
  subject_type: 'recommendation' | 'approval' | 'execution' | 'agent_task' | 'agent_artifact' | 'unknown' | null
  subject_id: number | null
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

const JSON_HEADERS = { 'Content-Type': 'application/json' }

export async function getAgentState(): Promise<AgentState> {
  return json<AgentState>('/agent')
}

export async function setAgentPaused(paused: boolean): Promise<{ paused: boolean; cancelled_tasks: number }> {
  return json(paused ? '/agent/pause' : '/agent/resume', {
    method: 'POST', headers: JSON_HEADERS, body: JSON.stringify({ acknowledged: true }),
  })
}

export async function listAgentTasks(): Promise<{ tasks: AgentTask[] }> {
  return json('/agent/tasks?limit=50')
}

export async function getAgentTask(taskId: number): Promise<AgentTask> {
  return json<AgentTask>(`/agent/tasks/${taskId}`)
}

export async function requestAgentTask(
  payload: { goal: 'promotion_dossier'; capability: 'deploy' | 'rollback' } | { goal: 'diagnose'; recommendation_id: number },
): Promise<{ id: number; state: string }> {
  return json('/agent/tasks', { method: 'POST', headers: JSON_HEADERS, body: JSON.stringify(payload) })
}

export async function sendArtifactFeedback(
  artifactId: number, feedback: 'confirmed' | 'wrong',
): Promise<{ id: number; human_feedback: string }> {
  return json(`/agent/artifacts/${artifactId}/feedback`, {
    method: 'POST', headers: JSON_HEADERS, body: JSON.stringify({ feedback, acknowledged: true }),
  })
}

export async function promoteAgentCapability(name: string, reason: string): Promise<{ name: string; current_level: number }> {
  return json(`/agent/capabilities/${name}/promotion`, {
    method: 'POST', headers: JSON_HEADERS, body: JSON.stringify({ reason, acknowledged: true }),
  })
}

// Feature 005: demo control panel ("outside world"), present only in demo mode.
export async function getDemoState(): Promise<DemoState> {
  return json<DemoState>('/demo/state')
}

function postDemo(path: string, body: unknown): Promise<DemoState> {
  return json<DemoState>(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
}

export function rerunDemoCi(name: string, result: 'success' | 'failure' | 'in_progress'): Promise<DemoState> {
  return postDemo(`/demo/commits/${encodeURIComponent(name)}/rerun`, { result })
}

export function setDemoGithub(available: boolean): Promise<DemoState> {
  return postDemo('/demo/github', { available })
}

export function setDemoWorkflow(
  autoCompleteSeconds: number, defaultOutcome: DemoOutcome, nextTamper: DemoTamper = 'none',
): Promise<DemoState> {
  return postDemo('/demo/workflow', {
    auto_complete_seconds: autoCompleteSeconds, default_outcome: defaultOutcome, next_tamper: nextTamper,
  })
}

export function completeDemoRun(runId: number, outcome: DemoOutcome): Promise<DemoState> {
  return postDemo(`/demo/runs/${runId}/complete`, { outcome })
}
