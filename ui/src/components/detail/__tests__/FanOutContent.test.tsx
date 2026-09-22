import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import {
  FanOutChildHeader,
  FanOutChildMetadata,
  FanOutProgressSummary,
} from '../FanOutContent';
import type { FanOutChildSummary } from '../../../types';

afterEach(cleanup);

const child: FanOutChildSummary = {
  id: 'child-1',
  title: 'Generated child',
  status: 'failed',
  current_attempt: 2,
  fan_out_input: '/workspace/input/source.md',
  fan_out_output: '/workspace/output/result.md',
  is_synthetic: false,
};

describe('FanOutContent', () => {
  it('summarizes completed and failed children', () => {
    render(
      <FanOutProgressSummary
        childTasks={[child, { ...child, id: 'child-2', status: 'completed' }]}
      />,
    );

    expect(screen.getByText('1/2 complete')).toBeInTheDocument();
    expect(screen.getByText('(1 failed)')).toBeInTheDocument();
  });

  it('renders the selected filename, attempt count, status indicator, and toggle state', () => {
    const onToggle = vi.fn();
    render(
      <FanOutChildHeader
        child={child}
        detailInput="/workspace/other/detail.md"
        density="card"
        isExpanded={false}
        onToggle={onToggle}
        statusIndicator={<span>Status indicator</span>}
      />,
    );

    const button = screen.getByRole('button');
    expect(screen.getByText('detail.md')).toBeInTheDocument();
    expect(screen.getByText('Status indicator')).toBeInTheDocument();
    expect(screen.getByText('x2')).toBeInTheDocument();
    expect(button).toHaveAttribute('aria-expanded', 'false');

    fireEvent.click(button);
    expect(onToggle).toHaveBeenCalledOnce();
  });

  it('renders input, output, and synthetic-history content', () => {
    render(
      <FanOutChildMetadata
        child={{ ...child, id: null, is_synthetic: true }}
      />,
    );

    expect(screen.getByText('Input')).toBeInTheDocument();
    expect(screen.getByText('/workspace/input/source.md')).toBeInTheDocument();
    expect(screen.getByText('Output')).toBeInTheDocument();
    expect(screen.getByText('/workspace/output/result.md')).toBeInTheDocument();
    expect(screen.getByText('History')).toBeInTheDocument();
    expect(screen.getByText(/Historical fan-out child reconstructed/)).toBeInTheDocument();
  });
});
