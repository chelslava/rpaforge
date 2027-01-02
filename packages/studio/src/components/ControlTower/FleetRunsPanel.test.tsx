import { beforeEach, describe, expect, test, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';

import FleetRunsPanel from './FleetRunsPanel';
import RunsTab from './RunsTab';
import { useOrchestratorStore } from '../../stores/orchestratorStore';
import type { FleetRun } from '../../stores/orchestratorStore';

function fleetRun(hostId: string, hostName: string, itemId: string, status = 'success'): FleetRun {
  return {
    item_id: itemId,
    queue_name: 'jobs',
    run_id: `run-${itemId}`,
    diagram_path: 'invoice.process',
    status,
    exit_code: status === 'success' ? 0 : 1,
    started_at: '2026-12-30T08:00:00Z',
    finished_at: '2026-12-30T08:00:01Z',
    audit_path: null,
    error: null,
    hostId,
    hostName,
  };
}

describe('FleetRunsPanel cross-host comparison (issue #899)', () => {
  beforeEach(() => {
    useOrchestratorStore.setState({
      activeConnectionId: 'host-a',
      connections: [
        { id: 'host-a', name: 'alpha', baseUrl: 'http://a:8765', hasToken: true },
        { id: 'host-b', name: 'beta', baseUrl: 'http://b:8765', hasToken: true },
      ],
      fleetRuns: [
        fleetRun('host-a', 'alpha', 'a-1'),
        fleetRun('host-b', 'beta', 'b-1', 'failed'),
      ],
      fleetHostErrors: {},
      fleetLoading: false,
      health: { 'host-a': 'healthy', 'host-b': 'healthy' },
      runDetail: null,
      runDetailLoading: false,
      refreshAllHostsRuns: vi.fn(async () => undefined),
      fetchRunDetail: vi.fn(async () => undefined),
      fetchLogs: vi.fn(async () => ({ lines: [], status: 200 })),
    });
  });

  test('renders both hosts runs with badges and side-by-side queue columns', () => {
    render(<FleetRunsPanel />);
    const badges = screen.getByTestId('orchestrator-fleet-host-badges');
    expect(badges.textContent).toContain('alpha');
    expect(badges.textContent).toContain('beta');

    const table = screen.getByTestId('orchestrator-fleet-compare-table');
    expect(table.textContent).toContain('jobs');
    expect(table.textContent).toContain('alpha');
    expect(table.textContent).toContain('beta');
    expect(screen.getByTestId('orchestrator-fleet-cell-host-a-a-1').textContent).toContain('1000 ms');
    expect(screen.getByTestId('orchestrator-fleet-cell-host-b-b-1').textContent).toContain('failed');

    expect(screen.getByTestId('orchestrator-fleet-run-host-a-a-1').textContent).toContain('alpha');
    expect(screen.getByTestId('orchestrator-fleet-run-host-b-b-1').textContent).toContain('beta');
    expect(useOrchestratorStore.getState().refreshAllHostsRuns).toHaveBeenCalled();
  });

  test('host filter narrows runs to selected host', () => {
    render(<FleetRunsPanel />);
    fireEvent.change(screen.getByTestId('orchestrator-fleet-host-filter'), {
      target: { value: 'host-b' },
    });
    expect(screen.queryByTestId('orchestrator-fleet-run-host-a-a-1')).toBeNull();
    expect(screen.getByTestId('orchestrator-fleet-run-host-b-b-1')).toBeTruthy();
  });

  test('unreachable host renders unreachable chip while healthy host stays visible', () => {
    useOrchestratorStore.setState({
      health: { 'host-a': 'healthy', 'host-b': 'unreachable' },
      fleetHostErrors: { 'host-b': 'connection refused' },
    });
    render(<FleetRunsPanel />);
    expect(screen.getByTestId('orchestrator-fleet-host-health-host-b').textContent).toBe('Unreachable');
    expect(screen.getByText('connection refused')).toBeTruthy();
    expect(screen.getByTestId('orchestrator-fleet-host-health-host-a').textContent).toBe('Healthy');
    expect(screen.getByTestId('orchestrator-fleet-run-host-a-a-1')).toBeTruthy();
  });

  test('selecting a run loads step timings from that host and reuses LogTail for that host', async () => {
    const detailMock = vi.fn(async () => undefined);
    useOrchestratorStore.setState({
      fetchRunDetail: detailMock,
      runDetail: {
        ...fleetRun('host-b', 'beta', 'b-1', 'failed'),
        steps: [{ activity: 'Click', status: 'fail', duration_ms: 45 }],
      },
    });
    render(<FleetRunsPanel />);
    fireEvent.click(screen.getByTestId('orchestrator-fleet-run-host-b-b-1'));

    await waitFor(() => expect(detailMock).toHaveBeenCalledWith('b-1', 'host-b'));
    expect(screen.getByTestId('orchestrator-fleet-run-steps').textContent).toContain('Click');
    expect(screen.getByTestId('orchestrator-fleet-run-steps').textContent).toContain('45 ms');
    expect(screen.getByText('Run detail on beta')).toBeTruthy();
  });

  test('RunsTab toggle switches between single-host and cross-host view', () => {
    render(<RunsTab />);
    expect(screen.queryByTestId('orchestrator-fleet-panel')).toBeNull();
    fireEvent.click(screen.getByTestId('orchestrator-fleet-toggle'));
    expect(screen.getByTestId('orchestrator-fleet-panel')).toBeTruthy();
    fireEvent.click(screen.getByTestId('orchestrator-fleet-toggle'));
    expect(screen.queryByTestId('orchestrator-fleet-panel')).toBeNull();
  });
});
