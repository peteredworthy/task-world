import type {
  ActionLogEntry,
  RunTraceAttempt,
  ToolUseDetail,
  TurnMetrics,
} from '../../types';

export type AccountingMode = 'context' | 'request' | 'delta';

export interface TokenBreakdown {
  input: number;
  output: number;
  cacheRead: number;
  cacheWrite: number;
}

export interface TraceBlock {
  rowKey: string;
  sequenceNum: number;
  label: string;
  toolName: string;
  leftPct: number;
  widthPct: number;
  tokens: TokenBreakdown;
  totalTokens: number;
  entry: ActionLogEntry;
  result: ActionLogEntry | null;
  estimated: boolean;
}

export interface TraceRow {
  key: string;
  attempt: RunTraceAttempt;
  blocks: TraceBlock[];
  totalTokens: number;
}

export interface PreparedTrace {
  rows: TraceRow[];
  totalTokens: number;
  totalToolCalls: number;
}

export function metricTotal(metrics: TurnMetrics | null | undefined): number {
  if (!metrics) return 0;
  return (
    metrics.gen_ai_usage_input_tokens +
    metrics.gen_ai_usage_output_tokens +
    metrics.gen_ai_usage_cache_read_input_tokens +
    metrics.gen_ai_usage_cache_creation_input_tokens
  );
}

function hasMetric(metrics: TurnMetrics | null | undefined): metrics is TurnMetrics {
  return metricTotal(metrics) > 0;
}

function divideMetric(metrics: TurnMetrics | null | undefined, divisor: number): TokenBreakdown {
  if (!metrics || divisor <= 0) {
    return { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 };
  }
  return {
    input: Math.round(metrics.gen_ai_usage_input_tokens / divisor),
    output: Math.round(metrics.gen_ai_usage_output_tokens / divisor),
    cacheRead: Math.round(metrics.gen_ai_usage_cache_read_input_tokens / divisor),
    cacheWrite: Math.round(metrics.gen_ai_usage_cache_creation_input_tokens / divisor),
  };
}

export function totalBreakdown(tokens: TokenBreakdown): number {
  return tokens.input + tokens.output + tokens.cacheRead + tokens.cacheWrite;
}

function estimateTokensFromText(text: string): number {
  if (!text) return 0;
  return Math.max(1, Math.ceil(text.length / 4));
}

function estimateToolOutputTokens(result: ActionLogEntry | null): number {
  const detail = result?.tool_result;
  if (!detail) return 0;
  return Math.max(1, Math.ceil((detail.output_length || detail.output.length) / 4));
}

function estimateToolUseTokens(toolUse: ToolUseDetail | null | undefined): number {
  if (!toolUse) return 1;
  return estimateTokensFromText(
    [toolUse.tool_name, toolUse.summary, JSON.stringify(toolUse.arguments)].join(' '),
  );
}

export function formatToolLabel(toolUse: ToolUseDetail | null | undefined): string {
  if (!toolUse) return 'request';
  return toolUse.summary || toolUse.tool_name || 'tool call';
}

export function getAttemptDuration(attempt: RunTraceAttempt): number {
  const value = attempt.metrics.duration_ms;
  return typeof value === 'number' ? value : 0;
}

export function buildResultMap(entries: ActionLogEntry[]): Map<string, ActionLogEntry> {
  const resultMap = new Map<string, ActionLogEntry>();
  for (const entry of entries) {
    if (entry.kind === 'tool_result' && entry.tool_result?.tool_use_id) {
      resultMap.set(entry.tool_result.tool_use_id, entry);
    }
  }
  return resultMap;
}

function nearestMetricEntry(
  toolEntry: ActionLogEntry,
  metricEntries: ActionLogEntry[],
): ActionLogEntry | null {
  let candidate: ActionLogEntry | null = null;
  for (const entry of metricEntries) {
    if (entry.sequence_num <= toolEntry.sequence_num) {
      candidate = entry;
      continue;
    }
    return candidate ?? entry;
  }
  return candidate;
}

function accountingTokens(
  mode: AccountingMode,
  metric: TurnMetrics | null | undefined,
  divisor: number,
  contextBefore: number,
  toolUse: ToolUseDetail | null | undefined,
  result: ActionLogEntry | null,
): { tokens: TokenBreakdown; contextAfter: number; estimated: boolean } {
  const shared = divideMetric(metric, divisor);
  const toolUseTokens = estimateToolUseTokens(toolUse);
  const resultTokens = estimateToolOutputTokens(result);

  if (mode === 'request') {
    const fallback = totalBreakdown(shared) > 0
      ? shared
      : { input: resultTokens, output: toolUseTokens, cacheRead: 0, cacheWrite: 0 };
    return {
      tokens: fallback,
      contextAfter: contextBefore + resultTokens + toolUseTokens + shared.cacheWrite,
      estimated: totalBreakdown(shared) === 0,
    };
  }

  if (mode === 'delta') {
    return {
      tokens: { input: resultTokens, output: toolUseTokens, cacheRead: 0, cacheWrite: 0 },
      contextAfter: contextBefore + resultTokens + toolUseTokens,
      estimated: true,
    };
  }

  return {
    tokens: {
      input: shared.input,
      output: shared.output || toolUseTokens,
      cacheRead: Math.max(contextBefore, shared.cacheRead),
      cacheWrite: shared.cacheWrite,
    },
    contextAfter:
      contextBefore +
      resultTokens +
      Math.max(shared.output, toolUseTokens) +
      shared.cacheWrite,
    estimated: shared.cacheRead === 0 || shared.output === 0,
  };
}

export function prepareTrace(attempts: RunTraceAttempt[], mode: AccountingMode): PreparedTrace {
  const sortedAttempts = [...attempts].sort((a, b) => {
    const aStarted = a.started_at ? Date.parse(a.started_at) : Number.MAX_SAFE_INTEGER;
    const bStarted = b.started_at ? Date.parse(b.started_at) : Number.MAX_SAFE_INTEGER;
    if (aStarted !== bStarted) return aStarted - bStarted;
    if (a.step_index !== b.step_index) return a.step_index - b.step_index;
    if (a.task_index !== b.task_index) return a.task_index - b.task_index;
    return a.attempt_num - b.attempt_num;
  });

  const pendingRows: Array<Omit<TraceRow, 'blocks'> & { pendingBlocks: Omit<TraceBlock, 'leftPct' | 'widthPct'>[] }> = [];
  let cursor = 0;
  let totalToolCalls = 0;

  for (const attempt of sortedAttempts) {
    const entries = attempt.action_log?.entries ?? [];
    const resultMap = buildResultMap(entries);
    const toolEntries = entries.filter((entry) => entry.kind === 'tool_use');
    const metricEntries = entries.filter((entry) => hasMetric(entry.metrics));
    const metricByToolSeq = new Map<number, ActionLogEntry | null>();
    const countsByMetricSeq = new Map<number, number>();

    for (const toolEntry of toolEntries) {
      const metricEntry = nearestMetricEntry(toolEntry, metricEntries);
      metricByToolSeq.set(toolEntry.sequence_num, metricEntry);
      if (metricEntry) {
        countsByMetricSeq.set(
          metricEntry.sequence_num,
          (countsByMetricSeq.get(metricEntry.sequence_num) ?? 0) + 1,
        );
      }
    }

    const metricSeqsUsedByTools = new Set(
      [...metricByToolSeq.values()]
        .filter((entry): entry is ActionLogEntry => entry !== null)
        .map((entry) => entry.sequence_num),
    );
    const messageMetricEntries = metricEntries.filter(
      (entry) => entry.kind !== 'tool_result' && !metricSeqsUsedByTools.has(entry.sequence_num),
    );
    const fallbackEntries = [...toolEntries, ...messageMetricEntries].sort(
      (a, b) => a.sequence_num - b.sequence_num,
    );
    const initialContext = metricEntries[0]?.metrics?.gen_ai_usage_input_tokens ?? 0;
    let context = mode === 'context' ? initialContext : 0;
    const pendingBlocks: Omit<TraceBlock, 'leftPct' | 'widthPct'>[] = [];
    let rowTokens = 0;

    for (const entry of fallbackEntries) {
      const toolUse = entry.tool_use;
      const result =
        toolUse?.tool_use_id ? resultMap.get(toolUse.tool_use_id) ?? null : null;
      const metricEntry =
        entry.kind === 'tool_use' ? metricByToolSeq.get(entry.sequence_num) : entry;
      const divisor =
        metricEntry && entry.kind === 'tool_use'
          ? Math.max(1, countsByMetricSeq.get(metricEntry.sequence_num) ?? 1)
          : 1;
      const accounting = accountingTokens(
        mode,
        metricEntry?.metrics,
        divisor,
        context,
        toolUse,
        result,
      );
      context = accounting.contextAfter;
      const totalTokens = Math.max(1, totalBreakdown(accounting.tokens));
      rowTokens += totalTokens;
      totalToolCalls += entry.kind === 'tool_use' ? 1 : 0;
      pendingBlocks.push({
        rowKey: `${attempt.task_id}:${attempt.attempt_num}`,
        sequenceNum: entry.sequence_num,
        label: formatToolLabel(toolUse),
        toolName: toolUse?.tool_name || entry.kind,
        tokens: accounting.tokens,
        totalTokens,
        entry,
        result,
        estimated: accounting.estimated || !toolUse,
      });
    }

    pendingRows.push({
      key: `${attempt.task_id}:${attempt.attempt_num}`,
      attempt,
      totalTokens: rowTokens,
      pendingBlocks,
    });
  }

  const totalTokens = Math.max(1, pendingRows.reduce((sum, row) => sum + row.totalTokens, 0));
  const rows: TraceRow[] = pendingRows.map((row) => {
    const blocks = row.pendingBlocks.map((block) => {
      const leftPct = (cursor / totalTokens) * 100;
      cursor += block.totalTokens;
      return {
        ...block,
        leftPct,
        widthPct: Math.max(0.35, (block.totalTokens / totalTokens) * 100),
      };
    });
    return { key: row.key, attempt: row.attempt, totalTokens: row.totalTokens, blocks };
  });

  return { rows, totalTokens, totalToolCalls };
}
