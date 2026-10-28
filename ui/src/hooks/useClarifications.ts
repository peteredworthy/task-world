import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api } from '../api/client';
import type { ClarificationHistoryItem, ClarificationHistoryResponse, RespondToClarificationRequest } from '../types';

export function usePendingClarification(runId: string, taskId: string | undefined, stepId?: string) {
  return useQuery({
    queryKey: ['pending-clarification', runId, stepId, taskId],
    queryFn: () => api.getPendingClarification(runId, taskId!, stepId),
    enabled: !!taskId,
    refetchInterval: 10000,
  });
}

export function useRespondToClarification(runId: string, taskId: string, stepId?: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ requestId, data }: { requestId: string; data: RespondToClarificationRequest }) =>
      api.respondToClarification(runId, taskId, requestId, data, stepId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['pending-clarification', runId, stepId, taskId] });
      qc.invalidateQueries({ queryKey: ['task', runId, stepId, taskId] });
      qc.invalidateQueries({ queryKey: ['run', runId] });
      qc.invalidateQueries({ queryKey: ['pending-actions', runId] });
      qc.invalidateQueries({ queryKey: ['runs'] });
    },
  });
}

export function useClarificationHistory(
  runId: string | undefined,
  taskId: string | undefined,
  stepId?: string,
) {
  return useQuery<ClarificationHistoryItem[]>({
    queryKey: ['clarification-history', runId, stepId, taskId],
    queryFn: async () => {
      const suffix = stepId ? `?step_id=${encodeURIComponent(stepId)}` : '';
      const response = await fetch(`/api/runs/${encodeURIComponent(runId!)}/tasks/${encodeURIComponent(taskId!)}/clarifications${suffix}`);
      if (!response.ok) {
        throw new Error(`Failed to fetch clarification history: ${response.status}`);
      }
      const data = (await response.json()) as ClarificationHistoryResponse;
      return data.items;
    },
    enabled: !!runId && !!taskId,
    staleTime: 30_000,
  });
}
