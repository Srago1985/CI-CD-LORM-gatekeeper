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
  mode: string
  llm_status: string
  llm_explanation: string | null
}

export interface Analysis {
  snapshot_id: number
  recommendation_id: number
  snapshot: Snapshot
  recommendation: Recommendation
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
