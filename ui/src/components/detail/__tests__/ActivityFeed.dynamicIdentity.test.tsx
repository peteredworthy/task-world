import { afterEach, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ActivityFeed } from '../ActivityFeed';
import type { ActivityEvent, RunResponse } from '../../../types';
import fixture from './dynamic-activity-fixture.json';

// Real API run/activity/topology captured by independent v10 browser validation.
const run = fixture.run as unknown as RunResponse;
const events = fixture.events as unknown as ActivityEvent[];
const owners = Object.fromEntries(fixture.nodes.map(node => [node.node_id, node.task_region_id]));
const nodes = Object.fromEntries(fixture.nodes.filter(node => node.kind === 'worker').map(node => [node.task_region_id, node.node_id]));
const states = Object.fromEntries(run.steps.flatMap(step => step.tasks.map(task => [task.task_region_id, task.graph_state])));
afterEach(cleanup);

it('binds generated node-owned activity and inspector buttons to logical task owners', async () => {
  const opened: string[] = [];
  render(<QueryClientProvider client={new QueryClient()}><ActivityFeed
    events={events} run={run} graphTaskStates={states} graphTaskNodeIds={nodes}
    graphNodeTaskOwners={owners} onOpenGraphNode={nodeId => opened.push(nodeId)}
  /></QueryClientProvider>);
  expect(screen.queryAllByText('Task ownership unavailable for this historical activity.')).toHaveLength(0);
  const graphButtons = screen.getAllByRole('button', { name: 'graph: in_progress' });
  expect(graphButtons).toHaveLength(2);
  await userEvent.click(graphButtons[0]);
  await userEvent.click(graphButtons[1]);
  expect(opened).toEqual(['worker-generated-a', 'worker-generated-b']);
});


it('keeps generated activity cards attached to their owner across same-name reorder', () => {
  const client = new QueryClient();
  function content(value: RunResponse) {
    return <QueryClientProvider client={client}><ActivityFeed events={events} run={value}
      graphTaskStates={states} graphTaskNodeIds={nodes} graphNodeTaskOwners={owners}
    /></QueryClientProvider>;
  }
  const view = render(content(run));
  const buttons = screen.getAllByRole('button', { name: 'graph: in_progress' });
  const reordered = { ...run, steps: run.steps.map(step => ({ ...step, tasks: [...step.tasks].reverse() })) };
  view.rerender(content(reordered));
  const updated = screen.getAllByRole('button', { name: 'graph: in_progress' });
  expect(updated[0]).toBe(buttons[1]);
  expect(updated[1]).toBe(buttons[0]);
});
