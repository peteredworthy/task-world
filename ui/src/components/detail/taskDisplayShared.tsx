import type { AttemptSchema } from '../../types';

/** Format an agent runner type for display. */
export function formatAgentRunnerType(agentRunnerType: string | null): string {
  if (!agentRunnerType) return 'Unknown';
  return agentRunnerType
    .split('_')
    .map(word => word.charAt(0).toUpperCase() + word.slice(1))
    .join(' ');
}

export function isScriptAttempt(att: AttemptSchema): boolean {
  return att.agent_settings?.execution_kind === 'script' || att.agent_runner_type === 'script';
}

export function getAgentRunnerDisplayName(att: AttemptSchema): string {
  if (att.agent_runner_type === 'cli_subprocess') {
    const command = att.agent_settings?.command;
    if (typeof command === 'string' && command.trim().length > 0) {
      return command.trim();
    }
  }
  return formatAgentRunnerType(att.agent_runner_type);
}

/** Extract just the filename from a path. */
export function filenameFromPath(path: string): string {
  const parts = path.split('/');
  return parts[parts.length - 1] || path;
}
