export interface ClarificationQuestion {
  id: string;
  question: string;
  context: string;
  options: string[];
  question_type: 'single_select' | 'multi_select' | 'free_text' | 'number';
  allow_other: boolean;
  required: boolean;
  min?: number | null;
  max?: number | null;
  placeholder?: string | null;
}

export interface ClarificationAnswer {
  question_id: string;
  selected_option: string | null;
  free_text: string | null;
  selected_options?: string[];
  skipped?: boolean;
  skip_reason?: string | null;
}

export interface ClarificationRequest {
  step_id?: string | null;
  node_id?: string | null;
  execution_id?: string | null;
  id: string;
  run_id: string;
  task_id: string;
  attempt_num: number;
  questions: ClarificationQuestion[];
  created_at: string;
  responded_at: string | null;
}

export interface RespondToClarificationRequest {
  answers: ClarificationAnswer[];
  skipped?: boolean;
  skip_reason?: string | null;
}

export interface ClarificationResponse {
  request_id?: string;
  answers: ClarificationAnswer[];
  responded_at?: string;
  skipped?: boolean;
  skip_reason?: string | null;
}

export interface ClarificationHistoryItem {
  request: ClarificationRequest;
  response: ClarificationResponse | null;
}

export interface ClarificationHistoryResponse {
  items: ClarificationHistoryItem[];
}

export interface PendingAction {
  task_id: string;
  step_id: string;
  action_type: 'clarification' | 'approval' | 'task_unit_exhausted';
  clarification_request: ClarificationRequest | null;
  summary_artifact: string | null;
  approval_prompt: string | null;
  is_gate_approval: boolean;
  details?: Record<string, unknown> | null;
}

/** Details of a task unit that spent its revisions and waits for the operator. */
export interface TaskUnitExhaustedDetails {
  unit_id: string;
  title?: string | null;
  revision: number;
  revision_budget: number;
  current_candidate_id: string;
  findings: string[];
  actions: Array<'extend' | 'accept' | 'cancel'>;
}

export interface ResolveTaskUnitRequest {
  action: 'extend' | 'accept';
  budget_extension?: number;
  guidance?: string;
  reason?: string;
}

export interface ResolveTaskUnitResponse {
  run_id: string;
  unit_id: string;
  action: 'extend' | 'accept';
  graph_position: number;
  resumed: boolean;
}

export interface ApproveTaskRequest {
  comment?: string;
}

export interface RejectTaskRequest {
  reason?: string;
}

export interface ForceAcceptTaskRequest {
  comment?: string;
}
