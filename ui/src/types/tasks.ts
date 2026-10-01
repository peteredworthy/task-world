import type { ChecklistStatus, Priority, TaskStatus } from './enums';
import type { ModelTokenUsage } from './runs';

export interface ChecklistItemSchema {
  req_id: string;
  desc: string;
  priority: Priority;
  status: ChecklistStatus;
  note: string | null;
  grade: string | null;
  grade_reason: string | null;
}

export interface GradeSnapshotItem {
  req_id: string;
  grade: string | null;
  grade_reason: string | null;
  note: string | null;
}

// --- Attempt and Task types ---

export interface AttemptSchema {
  id: string;
  attempt_num: number;
  started_at: string | null;
  completed_at: string | null;
  builder_prompt: string | null;
  verifier_prompt: string | null;
  verifier_comment: string | null;
  outcome: string | null;
  metrics: Record<string, unknown>;
  grade_snapshot: GradeSnapshotItem[];
  auto_verify_results: Record<string, unknown>[] | null;
  token_usage_by_model: ModelTokenUsage[];
  agent_runner_type: string | null;
  agent_model: string | null;
  agent_settings: Record<string, unknown>;
  error: string | null;
  has_output: boolean;
  has_action_log: boolean;
  start_commit: string | null;
  end_commit: string | null;
}

export interface FanOutChildSummary {
  id: string | null;
  title: string;
  status: TaskStatus;
  current_attempt: number;
  fan_out_input: string | null;
  fan_out_output: string | null;
  is_synthetic: boolean;
}

export interface TaskDetailResponse {
  graph_detail?: { requirementsAvailable?: boolean; taskRegionId: string; nodes: import("./runs").NodeDetailResponse[]; partial: boolean };
  id: string;
  config_id: string;
  title: string;
  status: TaskStatus;
  checklist: ChecklistItemSchema[];
  attempts: AttemptSchema[];
  current_attempt: number;
  max_attempts: number | null;

  // Fan-out fields
  parent_task_id: string | null;
  fan_out_index: number | null;
  fan_out_input: string | null;
  fan_out_output: string | null;
  fan_out_children: FanOutChildSummary[];
}

export interface TransitionResponse {
  success: boolean;
  new_status: string;
  error: string | null;
}

export interface UpdateChecklistRequest {
  status: string;
  note?: string;
}

export interface SetGradeRequest {
  grade: string;
  grade_reason?: string;
}
