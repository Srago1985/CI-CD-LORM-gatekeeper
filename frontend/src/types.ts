export interface Observation {
  name: string
  kind: string
  source_id: number
  status: string
  conclusion: string | null
  run_id: number | null
  attempt: number | null
  suite_id: number | null
  check_id: number | null
  timestamp: string | null
  reason: string | null
}

export interface Snapshot {
  repository: string
  commit_sha: string
  environment: string
  required_checks: Record<string, unknown>[]
  observations: Observation[]
  observed_at: string
  fingerprint: string
}

export interface Recommendation {
  action: string
  facts: string[]
  uncertainty: string
  expected_result: string
  risks: string
  rollback: string
  alternative: string
  subject_action: 'deploy' | 'rollback'
  confidence?: 'high' | 'medium' | 'low'
  confidence_reason?: string
  alternatives_considered?: { option: string; rejected_because: string }[]
  mode: string
  llm_status: string
  llm_explanation: string | null
}

export interface AgentArtifact {
  id: number
  task_id: number
  kind: 'diagnosis' | 'incident_draft' | 'promotion_dossier' | 'rollback_proposal'
  recommendation_id: number | null
  execution_id: number | null
  capability: string | null
  content: Record<string, any>
  evidence_verified: boolean
  human_feedback: 'confirmed' | 'wrong' | null
  feedback_by: string | null
  feedback_at: string | null
  timestamp: string
}

export interface Analysis {
  snapshot_id: number
  recommendation_id: number
  snapshot: Snapshot
  recommendation: Recommendation
  origin?: 'operator' | 'agent'
  agent_task_id?: number | null
  agent_artifacts?: AgentArtifact[]
}

export interface AgentCapability {
  name: 'observe' | 'diagnose' | 'propose'
  current_level: number
  registered_level: number
  consecutive_evidence_failures: number
  model: string | null
  version: number
  downgraded_at: string | null
}

export interface AgentTask {
  id: number
  trigger: string
  subject_type: string
  subject_ref: string
  goal: string
  state: string
  model: string
  steps_used: number
  max_steps: number
  created_at: string
  started_at: string | null
  finished_at: string | null
  summary: string | null
  failure_reason: string | null
  tool_calls?: {
    id: number
    step: number
    tool: string
    args_json: string
    policy_decision: string
    result_summary: string
    result_hash: string | null
    timestamp: string
  }[]
  artifacts?: { id: number; kind: string; evidence_verified: number }[]
}

export interface AgentState {
  enabled: boolean
  configured: boolean
  paused: boolean
  model: string | null
  poll_seconds: number
  capabilities: AgentCapability[]
  running_task: AgentTask | null
}

export interface UnresolvedExecution {
  id: number
  state: string
  action: string
  commit_sha: string
  environment: string
  recommendation_id: number
  agent_artifacts: AgentArtifact[]
}

export interface Decision {
  id: number
  recommendation_id?: number
  action: string
  commit_sha?: string
  environment?: string
  snapshot_fingerprint?: string
  operator?: string
  operator_name?: string
  decision: 'approved' | 'rejected'
  consumed: boolean
  capability_version?: number
  execution_id?: number | null
}

export interface Capability {
  action: string
  current_level: number
  version: number
  downgraded_at: string | null
}

export interface Execution {
  id: number
  approval_id: number
  state: string
  github_run_id: number | null
  actual_sha: string | null
  outcome: string | null
  sandbox_revision: number | null
  execution_mode: string | null
  dispatched_at: number | null
  deadline_at: number | null
  launched_by: string | null
  resume_state: string | null
  gate_approved_at?: number | null
  timestamp: string
  recommendation_id: number
  action: string
  commit_sha: string
  environment: string
  operator_name: string
}

export interface PromotionResult {
  action: string
  current_level: number
  version: number
}

export interface SandboxInit {
  environment: string
  deployed_sha: string
  revision: number
}

// Feature 005: simulated outside world in demo mode.
export type DemoOutcome = 'success' | 'failure' | 'bad_artifact'
// Feature 006: outcomes set by the gatekeeper at the environment gate, and run tampering.
export type DemoRunOutcome = DemoOutcome | 'rejected' | 'cancelled'
export type DemoTamper = 'none' | 'workflow_sha' | 'ref'

export interface DemoCommit {
  name: string
  sha: string
  label: string
  status: 'completed' | 'in_progress'
  conclusion: 'success' | 'failure' | null
  attempt: number
}

export interface DemoRun {
  run_id: number
  operation_id: number
  commit_sha: string
  status: 'queued' | 'waiting' | 'in_progress' | 'completed'
  outcome: DemoRunOutcome | null
  age_seconds: number
  approved: boolean
  tamper: DemoTamper
}

export interface DemoState {
  github_available: boolean
  auto_complete_seconds: number
  default_outcome: DemoOutcome
  next_tamper: DemoTamper
  commits: DemoCommit[]
  runs: DemoRun[]
  log: { at: string; text: string }[]
}
