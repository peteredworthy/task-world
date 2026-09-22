import { describe, expect, it } from 'vitest';
import type { ActionLogEntry, RunTraceAttempt, TurnMetrics } from '../../../types';
import {
  formatToolLabel,
  metricTotal,
  prepareTrace,
  totalBreakdown,
} from '../traceAccounting';

function metrics(overrides: Partial<TurnMetrics> = {}): TurnMetrics {
  return {
    gen_ai_usage_input_tokens: 100,
    gen_ai_usage_output_tokens: 40,
    gen_ai_usage_cache_read_input_tokens: 20,
    gen_ai_usage_cache_creation_input_tokens: 5,
    cost_usd: 0,
    ...overrides,
  };
}

function entry(overrides: Partial<ActionLogEntry> = {}): ActionLogEntry {
  return {
    sequence_num: 1,
    kind: 'assistant_text',
    timestamp: null,
    text: null,
    tool_use: null,
    tool_result: null,
    metrics: null,
    raw_type: null,
    ...overrides,
  };
}

function attempt(entries: ActionLogEntry[]): RunTraceAttempt {
  return {
    step_id: 'step-1',
    step_config_id: 'step-config-1',
    step_title: 'Step 1',
    step_index: 0,
    task_id: 'task-1',
    task_config_id: 'task-config-1',
    task_title: 'Task 1',
    task_status: 'completed',
    task_index: 0,
    attempt_id: 'attempt-1',
    attempt_num: 1,
    started_at: '2026-01-01T00:00:00Z',
    completed_at: null,
    outcome: 'success',
    metrics: {},
    token_usage_by_model: [],
    agent_runner_type: null,
    agent_model: null,
    agent_settings: {},
    builder_prompt: null,
    verifier_prompt: null,
    verifier_comment: null,
    error: null,
    phases: [],
    action_log: {
      entries,
      session_id: null,
      agent_model: null,
      tools_available: [],
      total_turns: 0,
      total_cost_usd: 0,
      total_duration_ms: 0,
      gen_ai_usage_input_tokens: 0,
      gen_ai_usage_output_tokens: 0,
      gen_ai_usage_cache_read_input_tokens: 0,
      gen_ai_usage_cache_creation_input_tokens: 0,
    },
  };
}

describe('trace accounting', () => {
  it('keeps metric totals and tool labels stable', () => {
    const metric = metrics();
    const toolUse = {
      tool_use_id: 'use-1',
      tool_name: 'read_file',
      arguments: { path: 'README.md' },
      summary: 'Read README',
    };
    const result = entry({
      sequence_num: 3,
      kind: 'tool_result',
      tool_result: {
        tool_use_id: 'use-1',
        output: 'abcd',
        exit_code: 0,
        success: true,
        output_length: 4,
      },
    });
    const trace = prepareTrace(
      [
        attempt([
          entry({ sequence_num: 1, metrics: metric }),
          entry({ sequence_num: 2, kind: 'tool_use', tool_use: toolUse }),
          result,
        ]),
      ],
      'request',
    );

    expect(metricTotal(metric)).toBe(165);
    expect(formatToolLabel(toolUse)).toBe('Read README');
    expect(trace.totalTokens).toBe(165);
    expect(trace.totalToolCalls).toBe(1);
    expect(trace.rows[0].blocks[0]).toMatchObject({
      label: 'Read README',
      result,
      tokens: { input: 100, output: 40, cacheRead: 20, cacheWrite: 5 },
      totalTokens: 165,
      estimated: false,
    });
  });

  it('shares request metrics across tool calls without double-counting', () => {
    const sharedMetric = metrics({
      gen_ai_usage_input_tokens: 100,
      gen_ai_usage_output_tokens: 40,
      gen_ai_usage_cache_read_input_tokens: 0,
      gen_ai_usage_cache_creation_input_tokens: 0,
    });
    const trace = prepareTrace(
      [
        attempt([
          entry({ sequence_num: 1, metrics: sharedMetric }),
          entry({
            sequence_num: 2,
            kind: 'tool_use',
            tool_use: {
              tool_use_id: 'use-1',
              tool_name: 'first',
              arguments: {},
              summary: null,
            },
          }),
          entry({
            sequence_num: 3,
            kind: 'tool_use',
            tool_use: {
              tool_use_id: 'use-2',
              tool_name: 'second',
              arguments: {},
              summary: null,
            },
          }),
        ]),
      ],
      'request',
    );

    expect(trace.totalTokens).toBe(140);
    expect(trace.rows[0].blocks.map((block) => block.tokens)).toEqual([
      { input: 50, output: 20, cacheRead: 0, cacheWrite: 0 },
      { input: 50, output: 20, cacheRead: 0, cacheWrite: 0 },
    ]);
  });

  it('preserves context, delta, missing-metric, and estimate behavior', () => {
    const toolUse = {
      tool_use_id: 'use-1',
      tool_name: 'echo',
      arguments: { value: 'hello' },
      summary: null,
    };
    const result = entry({
      sequence_num: 2,
      kind: 'tool_result',
      tool_result: {
        tool_use_id: 'use-1',
        output: '12345678',
        exit_code: 0,
        success: true,
        output_length: 8,
      },
    });
    const entries = [
      entry({
        sequence_num: 1,
        metrics: metrics({ gen_ai_usage_input_tokens: 50, gen_ai_usage_cache_read_input_tokens: 0 }),
      }),
      entry({ sequence_num: 2, kind: 'tool_use', tool_use: toolUse }),
      result,
    ];

    const contextBlock = prepareTrace([attempt(entries)], 'context').rows[0].blocks[0];
    expect(contextBlock.tokens.cacheRead).toBe(50);
    expect(contextBlock.estimated).toBe(true);

    const deltaBlock = prepareTrace([attempt(entries)], 'delta').rows[0].blocks[0];
    expect(deltaBlock.tokens).toEqual({ input: 2, output: 6, cacheRead: 0, cacheWrite: 0 });
    expect(deltaBlock.estimated).toBe(true);

    const missingMetric = prepareTrace(
      [attempt([entry({ sequence_num: 1, kind: 'tool_use', tool_use: toolUse }), result])],
      'request',
    ).rows[0].blocks[0];
    expect(missingMetric.tokens.input).toBe(2);
    expect(missingMetric.tokens.output).toBe(6);
    expect(missingMetric.estimated).toBe(true);
    expect(totalBreakdown(missingMetric.tokens)).toBe(missingMetric.totalTokens);
  });
});
