export interface RunTraceExecution {
  usage: {
    complete: boolean;
    recorded_models: number;
    model: string | null;
    input_tokens: number;
    output_tokens: number;
    cache_read_tokens: number;
    cache_write_tokens: number;
    duration_ms: number;
    num_actions: number;
    cost_usd: number | null;
  } | null;
  execution_id: string;
  node_id: string;
  lease_id: string;
  lease_generation: number;
  started_at: string;
  started_position: number;
  latest_event_type: string;
  latest_position: number;
  observed_at: string;
  disposition: string | null;
  kind: string | null;
  role: string | null;
  step_id: string | null;
  task_id: string | null;
  task_region_id: string | null;
  node_title: string | null;
  step_title: string | null;
  task_title: string | null;
}

export interface RunTraceResponse {
  run_id: string;
  availability: 'available' | 'unavailable';
  unavailable_reason: string | null;
  graph_position: number;
  executions: RunTraceExecution[];
  has_more: boolean;
  next_before: number | null;
}
