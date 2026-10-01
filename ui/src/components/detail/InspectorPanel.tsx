import { GraphTaskDetails } from './GraphTaskDetails';
import type { TaskSummary } from '../../types';

interface InspectorPanelProps {
  task: TaskSummary;
  runId: string;
  onClose: () => void;
}

export function InspectorPanel({ task, runId, onClose }: InspectorPanelProps) {
  return <aside className="p-4 overflow-y-auto"><button type="button" onClick={onClose}>Close inspector</button><h3>{task.title}</h3><GraphTaskDetails runId={runId} taskId={task.id} stepId={task.step_id} /></aside>;
}
