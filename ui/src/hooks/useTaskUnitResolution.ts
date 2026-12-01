import { useMutation, useQueryClient } from '@tanstack/react-query';
import { api } from '../api/client';
import type { ResolveTaskUnitRequest } from '../types';

/** Extend or accept a task unit that spent its revisions. */
export function useResolveTaskUnit(runId: string, unitId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (data: ResolveTaskUnitRequest) => api.resolveTaskUnit(runId, unitId, data),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['run', runId] });
      qc.invalidateQueries({ queryKey: ['pending-actions', runId] });
    },
  });
}
