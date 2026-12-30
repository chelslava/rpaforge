import { beforeEach, describe, expect, test, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';

import QueuesTab from './QueuesTab';
import { useOrchestratorStore } from '../../stores/orchestratorStore';

const DEFAULT_POLICY = {
  auto_requeue: 0,
  backoff_seconds: 60,
  ttl_seconds: null,
  notify: false,
  webhook_url: null,
};

describe('QueuesTab dead-letter policy UI (issue #897)', () => {
  beforeEach(() => {
    useOrchestratorStore.setState({
      activeConnectionId: 'conn-1',
      metrics: { queue: 'jobs', queue_backend: 'sqlite', stats: { DeadLetter: 1, Expired: 3 } },
      metricsError: null,
      queueItems: [
        {
          id: 'dl-1',
          queue_name: 'jobs',
          payload: { diagram_path: 'invoice.process' },
          reference: null,
          priority: 'Normal',
          status: 'DeadLetter',
          retry_count: 3,
          max_retries: 3,
          lock_expires_at: null,
          defer_until: null,
          error_message: 'boom',
          created_at: '2026-12-30T00:00:00Z',
          updated_at: '2026-12-30T00:00:00Z',
          dl_requeue_count: 2,
          dl_notified: true,
        },
      ],
      queueItemsLoading: false,
      queueItemsError: null,
      queuePolicy: { ...DEFAULT_POLICY, auto_requeue: 2, notify: true },
      queuePolicyConfigured: true,
      queuePolicyLoading: false,
      queuePolicyError: null,
      refreshMetrics: vi.fn(async () => undefined),
      fetchQueueItems: vi.fn(async () => undefined),
      fetchQueuePolicy: vi.fn(async () => undefined),
      requeueItem: vi.fn(async () => undefined),
      requeueAllDeadLetter: vi.fn(async () => undefined),
    });
  });

  test('renders policy form, Expired counter and notification badges', () => {
    render(<QueuesTab />);
    expect((screen.getByTestId('orchestrator-policy-auto-requeue') as HTMLInputElement).value).toBe('2');
    expect((screen.getByTestId('orchestrator-policy-notify') as HTMLInputElement).checked).toBe(true);
    expect(screen.getByTestId('orchestrator-policy-status').textContent).toBe('Custom policy active');
    expect(screen.getByTestId('orchestrator-queue-stats').textContent).toContain('Expired');
    expect(screen.getByText('Requeued: 2')).toBeTruthy();
    expect(screen.getByText('Notified')).toBeTruthy();
  });

  test('saves edited policy with null ttl and webhook when cleared', async () => {
    const saveMock = vi.fn(async () => undefined);
    useOrchestratorStore.setState({ saveQueuePolicy: saveMock });
    render(<QueuesTab />);

    fireEvent.change(screen.getByTestId('orchestrator-policy-auto-requeue'), {
      target: { value: '4' },
    });
    fireEvent.change(screen.getByTestId('orchestrator-policy-ttl'), {
      target: { value: '' },
    });
    fireEvent.click(screen.getByTestId('orchestrator-policy-webhook'));
    fireEvent.click(screen.getByTestId('orchestrator-policy-save'));

    await waitFor(() =>
      expect(saveMock).toHaveBeenCalledWith({
        auto_requeue: 4,
        backoff_seconds: 60,
        ttl_seconds: null,
        notify: true,
        webhook_url: null,
      }),
    );
    await waitFor(() => expect(screen.getByTestId('orchestrator-policy-saved')).toBeTruthy());
  });

  test('rejects non-positive TTL locally without calling save', async () => {
    const saveMock = vi.fn(async () => undefined);
    useOrchestratorStore.setState({ saveQueuePolicy: saveMock });
    render(<QueuesTab />);
    fireEvent.change(screen.getByTestId('orchestrator-policy-ttl'), {
      target: { value: '-5' },
    });
    fireEvent.click(screen.getByTestId('orchestrator-policy-save'));
    await waitFor(() =>
      expect(screen.getByText('TTL must be a positive number of seconds')).toBeTruthy(),
    );
    expect(saveMock).not.toHaveBeenCalled();
  });

  test('clear button calls deleteQueuePolicy', async () => {
    const clearMock = vi.fn(async () => undefined);
    useOrchestratorStore.setState({ deleteQueuePolicy: clearMock });
    render(<QueuesTab />);
    fireEvent.click(screen.getByTestId('orchestrator-policy-clear'));
    await waitFor(() => expect(clearMock).toHaveBeenCalled());
  });
});
