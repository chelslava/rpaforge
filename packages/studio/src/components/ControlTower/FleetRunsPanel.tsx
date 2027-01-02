import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { FiRefreshCw } from 'react-icons/fi';
import { useOrchestratorStore, type FleetRun } from '../../stores/orchestratorStore';
import { healthBadgeClass } from './health';
import { toDisplayString } from '../../utils/toDisplayString';
import LogTail from './LogTail';

const STATUS_OPTIONS = ['', 'running', 'success', 'failed', 'cancelled'] as const;

function statusChipClass(status: string): string {
  switch (status) {
    case 'success':
      return 'bg-green-600/20 text-green-500';
    case 'failed':
      return 'bg-red-600/20 text-red-500';
    case 'running':
      return 'bg-blue-600/20 text-blue-400';
    case 'cancelled':
      return 'bg-gray-600/20 text-gray-400';
    default:
      return 'bg-gray-600/20 text-gray-400';
  }
}

function runDurationMs(run: {
  started_at: string | null;
  finished_at: string | null;
}): number | null {
  if (!run.started_at || !run.finished_at) return null;
  const start = Date.parse(run.started_at);
  const end = Date.parse(run.finished_at);
  if (Number.isNaN(start) || Number.isNaN(end) || end < start) return null;
  return Math.round(end - start);
}

function formatDuration(run: FleetRun): string {
  const ms = runDurationMs(run);
  return ms === null ? '—' : `${ms} ms`;
}

/**
 * Cross-host runs comparison view (issue #899): fans /runs out to every saved
 * serve connection through the main-process proxy and tags results with host
 * identity; tokens stay in main. Step timings and LogTail load per selected host.
 */
const FleetRunsPanel: React.FC = () => {
  const { t } = useTranslation('common');
  const connections = useOrchestratorStore((s) => s.connections);
  const fleetRuns = useOrchestratorStore((s) => s.fleetRuns);
  const fleetHostErrors = useOrchestratorStore((s) => s.fleetHostErrors);
  const fleetLoading = useOrchestratorStore((s) => s.fleetLoading);
  const health = useOrchestratorStore((s) => s.health);
  const refreshAllHostsRuns = useOrchestratorStore((s) => s.refreshAllHostsRuns);
  const fetchRunDetail = useOrchestratorStore((s) => s.fetchRunDetail);
  const runDetail = useOrchestratorStore((s) => s.runDetail);
  const runDetailLoading = useOrchestratorStore((s) => s.runDetailLoading);

  const [hostFilter, setHostFilter] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState<string | null>(null);
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [selectedRun, setSelectedRun] = useState<FleetRun | null>(null);

  useEffect(() => {
    void refreshAllHostsRuns();
  }, [refreshAllHostsRuns]);

  const visibleHosts = useMemo(
    () =>
      hostFilter
        ? connections.filter((conn) => conn.id === hostFilter)
        : connections,
    [connections, hostFilter],
  );

  const visibleRuns = useMemo(
    () =>
      fleetRuns.filter(
        (run) =>
          (!hostFilter || run.hostId === hostFilter) &&
          (!statusFilter || run.status === statusFilter),
      ),
    [fleetRuns, hostFilter, statusFilter],
  );

  const queueNames = useMemo(
    () =>
      Array.from(new Set(visibleRuns.map((run) => run.queue_name))).sort(),
    [visibleRuns],
  );

  const handleSelectRun = (run: FleetRun) => {
    setSelectedKey(`${run.hostId}:${run.item_id}`);
    setSelectedRun(run);
    void fetchRunDetail(run.item_id, run.hostId);
  };

  return (
    <div className="flex h-full flex-col gap-3 text-xs" data-testid="orchestrator-fleet-panel">
      <div className="flex flex-wrap items-center gap-2">
        <select
          aria-label={t('orchestrator.fleet.hostFilter')}
          data-testid="orchestrator-fleet-host-filter"
          value={hostFilter ?? ''}
          onChange={(event) => setHostFilter(event.target.value || null)}
          className="rounded border border-ui-border bg-ui-surface px-2 py-1 text-xs text-ui-text"
        >
          <option value="">{t('orchestrator.fleet.allHosts')}</option>
          {connections.map((conn) => (
            <option key={conn.id} value={conn.id}>
              {conn.name}
            </option>
          ))}
        </select>
        <select
          aria-label={t('orchestrator.runs.filter')}
          data-testid="orchestrator-fleet-status-filter"
          value={statusFilter ?? ''}
          onChange={(event) => {
            const next = event.target.value || null;
            setStatusFilter(next);
            void refreshAllHostsRuns({ status: next });
          }}
          className="rounded border border-ui-border bg-ui-surface px-2 py-1 text-xs text-ui-text"
        >
          {STATUS_OPTIONS.map((option) => (
            <option key={option} value={option}>
              {option ? option : t('orchestrator.runs.filterAll')}
            </option>
          ))}
        </select>
        <button
          type="button"
          onClick={() => void refreshAllHostsRuns({ status: statusFilter })}
          className="flex items-center gap-1 rounded px-2 py-1 text-xs text-ui-text-muted hover:bg-ui-surface-hover"
          aria-label={t('orchestrator.runs.refresh')}
        >
          <FiRefreshCw className={`h-3 w-3 ${fleetLoading ? 'animate-spin' : ''}`} />
          {t('orchestrator.runs.refresh')}
        </button>
      </div>

      <div className="flex flex-wrap gap-2" data-testid="orchestrator-fleet-host-badges">
        {visibleHosts.map((conn) => {
          const h = health[conn.id] ?? 'unknown';
          const err = fleetHostErrors[conn.id];
          return (
            <div
              key={conn.id}
              data-testid={`orchestrator-fleet-host-chip-${conn.id}`}
              className="flex items-center gap-1.5 rounded bg-ui-surface-muted px-2 py-1"
            >
              <span className="font-semibold text-ui-text">{conn.name}</span>
              <span
                data-testid={`orchestrator-fleet-host-health-${conn.id}`}
                className={`rounded px-1.5 py-0.5 ${healthBadgeClass(h)}`}
              >
                {t(`orchestrator.health.${h}`)}
              </span>
              {err && (
                <span className="text-red-500" title={err}>
                  {err}
                </span>
              )}
            </div>
          );
        })}
      </div>

      {queueNames.length > 0 ? (
        <div className="overflow-x-auto rounded bg-ui-surface-muted p-2">
          <table
            data-testid="orchestrator-fleet-compare-table"
            aria-label={t('orchestrator.fleet.compareTitle')}
            className="w-full text-left"
          >
            <caption className="sr-only">{t('orchestrator.fleet.compareTitle')}</caption>
            <thead>
              <tr className="text-ui-text-muted">
                <th scope="col" className="pr-3 py-1">
                  {t('orchestrator.fleet.queue')}
                </th>
                {visibleHosts.map((conn) => (
                  <th scope="col" key={conn.id} className="pr-3 py-1">
                    {conn.name}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {queueNames.map((queue) => (
                <tr key={queue} className="border-t border-ui-border align-top">
                  <th scope="row" className="pr-3 py-1 font-semibold text-ui-text">
                    {queue}
                  </th>
                  {visibleHosts.map((conn) => {
                    const cellRuns = visibleRuns.filter(
                      (run) => run.queue_name === queue && run.hostId === conn.id,
                    );
                    return (
                      <td key={conn.id} className="pr-3 py-1">
                        {cellRuns.length === 0 ? (
                          <span className="text-ui-text-muted">—</span>
                        ) : (
                          cellRuns.map((run) => (
                            <button
                              key={`${run.hostId}:${run.item_id}`}
                              type="button"
                              data-testid={`orchestrator-fleet-cell-${run.hostId}-${run.item_id}`}
                              onClick={() => handleSelectRun(run)}
                              className="mb-1 flex items-center gap-2 text-left last:mb-0"
                            >
                              <span
                                className={`rounded px-1.5 py-0.5 ${statusChipClass(run.status)}`}
                              >
                                {run.status}
                              </span>
                              <span className="font-mono text-ui-text">
                                {formatDuration(run)}
                              </span>
                            </button>
                          ))
                        )}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="p-2 text-ui-text-muted">{t('orchestrator.fleet.empty')}</div>
      )}

      <div className="rounded bg-ui-surface-muted p-2" data-testid="orchestrator-fleet-runs-list">
        <div className="mb-1 font-semibold text-ui-text">{t('orchestrator.fleet.runsTitle')}</div>
        {visibleRuns.length === 0 ? (
          <div className="text-ui-text-muted">{t('orchestrator.fleet.empty')}</div>
        ) : (
          visibleRuns.map((run) => (
            <div
              key={`${run.hostId}:${run.item_id}`}
              className="flex items-center gap-2 border-t border-ui-border py-1"
            >
              <button
                type="button"
                data-testid={`orchestrator-fleet-run-${run.hostId}-${run.item_id}`}
                onClick={() => handleSelectRun(run)}
                className={`flex flex-1 items-center gap-2 text-left ${
                  selectedKey === `${run.hostId}:${run.item_id}`
                    ? 'font-semibold text-accent-primary'
                    : 'text-ui-text'
                }`}
              >
                <span className="rounded bg-ui-surface px-1.5 py-0.5 text-ui-text-muted">
                  {run.hostName}
                </span>
                <span
                  className={`rounded px-1.5 py-0.5 ${statusChipClass(run.status)}`}
                >
                  {run.status}
                </span>
                <span className="font-mono">
                  {run.diagram_path ?? run.item_id}
                </span>
                <span className="font-mono text-ui-text-muted">
                  {formatDuration(run)}
                </span>
              </button>
            </div>
          ))
        )}
      </div>

      {selectedRun && (
        <div className="flex flex-col gap-2" data-testid="orchestrator-fleet-detail">
          <div className="font-semibold text-ui-text">
            {t('orchestrator.fleet.detailForHost', { host: selectedRun.hostName })}
          </div>
          <div className="rounded bg-ui-surface-muted p-2">
            {runDetailLoading && !runDetail ? (
              <div className="text-ui-text-muted">{t('orchestrator.runs.loadingDetail')}</div>
            ) : (
              <table className="w-full text-left">
                <thead>
                  <tr className="text-ui-text-muted">
                    <th className="pr-2">{t('orchestrator.runs.stepActivity')}</th>
                    <th className="pr-2">{t('orchestrator.runs.stepStatus')}</th>
                    <th>{t('orchestrator.runs.stepDuration')}</th>
                  </tr>
                </thead>
                <tbody data-testid="orchestrator-fleet-run-steps">
                  {(runDetail?.steps ?? []).map((step, index) => (
                    <tr key={index} className="border-t border-ui-border">
                      <td className="pr-2 py-1 font-mono">
                        {toDisplayString(step.activity ?? '')}
                      </td>
                      <td className="pr-2 py-1">{toDisplayString(step.status ?? '')}</td>
                      <td className="py-1">{toDisplayString(step.duration_ms ?? 0)} ms</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
          <LogTail key={`${selectedRun.hostId}:${selectedRun.item_id}`} itemId={selectedRun.item_id} connectionId={selectedRun.hostId} />
        </div>
      )}
    </div>
  );
};

export default FleetRunsPanel;
