interface RunFiltersProps {
  statusFilter: string;
  onStatusChange: (status: string) => void;
  projectFilter: string;
  onProjectChange: (project: string) => void;
  recencyFilter: string;
  onRecencyChange: (recency: string) => void;
  needsInput: boolean;
  onNeedsInputChange: (value: boolean) => void;
}

const STATUS_OPTIONS: Array<{ value: string; label: string }> = [
  { value: '', label: 'All statuses' },
  { value: 'draft', label: 'Draft' },
  { value: 'active', label: 'Active' },
  { value: 'stopping', label: 'Stopping' },
  { value: 'paused', label: 'Paused' },
  { value: 'finalizing', label: 'Finalizing' },
  { value: 'finalization_failed', label: 'Finalization Failed' },
  { value: 'blocked', label: 'Blocked' },
  { value: 'completed', label: 'Completed' },
  { value: 'failed', label: 'Failed' },
  { value: 'cancelled', label: 'Cancelled' },
];

const RECENCY_OPTIONS: Array<{ value: string; label: string }> = [
  { value: '', label: 'Updated: all time' },
  { value: '1h', label: 'Updated: last hour' },
  { value: '4h', label: 'Updated: last 4 hours' },
  { value: '24h', label: 'Updated: last 24 hours' },
  { value: '1w', label: 'Updated: last week' },
];

const selectClasses =
  'min-w-0 rounded-md border border-border bg-bg-card px-3 py-1.5 text-sm text-text-primary shadow-sm ' +
  'focus:border-accent-purple focus:outline-none hover:border-border-hover transition-colors';

export function RunFilters({
  statusFilter,
  onStatusChange,
  projectFilter,
  onProjectChange,
  recencyFilter,
  onRecencyChange,
  needsInput,
  onNeedsInputChange,
}: RunFiltersProps) {
  return (
    <div className="flex flex-wrap items-center gap-3">
      <select
        value={statusFilter}
        onChange={e => onStatusChange(e.target.value)}
        className={selectClasses}
        aria-label="Filter by status"
      >
        {STATUS_OPTIONS.map(opt => (
          <option key={opt.value} value={opt.value}>{opt.label}</option>
        ))}
      </select>
      <select
        value={recencyFilter}
        onChange={e => onRecencyChange(e.target.value)}
        className={selectClasses}
        aria-label="Filter by recency"
      >
        {RECENCY_OPTIONS.map(opt => (
          <option key={opt.value} value={opt.value}>{opt.label}</option>
        ))}
      </select>
      <input
        type="text"
        placeholder="Filter by project..."
        value={projectFilter}
        onChange={e => onProjectChange(e.target.value)}
        aria-label="Filter by project"
        className={
          'rounded-md border border-border bg-bg-card px-3 py-1.5 text-sm text-text-primary shadow-sm ' +
          'placeholder:text-text-muted focus:border-accent-purple focus:outline-none ' +
          'hover:border-border-hover transition-colors w-full sm:w-48'
        }
      />
      <label className="flex items-center gap-2 text-sm text-text-primary">
        <input type="checkbox" checked={needsInput} onChange={e => onNeedsInputChange(e.target.checked)} />
        Needs Input
      </label>
    </div>
  );
}
