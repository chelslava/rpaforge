/**
 * Control Tower store (issue #858) — written against the actual serve API v2
 * contracts (issue #857), per ADR-007: no invented remote types.
 *
 * Every remote call goes through the main-process proxy
 * (`window.rpaforge.orchestrator.proxy`) so bearer tokens never enter the
 * renderer and CSP/CORS stay untouched. Serve endpoints: /healthz, /metrics,
 * /runs, /runs/{id}, /runs/{id}/logs, /runs/{id}/cancel, /schedules
 * (GET/PUT/DELETE), /trigger, /queues/{name}/items (+requeue).
 */

import { create } from 'zustand';
import type {
  OrchestratorConnectionMeta,
  OrchestratorLogStreamChunk,
  OrchestratorProxyResponse,
} from '../types/ipc-contracts';

export type ConnectionHealth =
  | 'unknown'
  | 'healthy'
  | 'unreachable'
  | 'auth-error'
  | 'unsupported';

export interface ServeRun {
  item_id: string;
  queue_name: string;
  run_id: string | null;
  diagram_path: string | null;
  status: string;
  exit_code: number | null;
  started_at: string | null;
  finished_at: string | null;
  audit_path: string | null;
  error: string | null;
  steps?: Array<Record<string, unknown>>;
}

export interface FleetRun extends ServeRun {
  hostId: string;
  hostName: string;
}

export interface ServeSchedule {
  name: string;
  cron: string;
  diagram_path: string;
  variables?: Record<string, unknown>;
  reference?: string | null;
  priority: string;
  missed_run_policy: string;
  last_enqueued?: string | null;
}

export interface ServePolicySummary {
  name: string;
  version?: number;
  updated_at?: string | null;
}

export interface ServeMetrics {
  queue: string;
  queue_backend?: string;
  /** Uptime of the serve host in seconds (from /healthz, issue #880). */
  uptime_sec?: number;
  stats: Record<string, number>;
}

export interface ServeQueueItem {
  id: string;
  queue_name: string;
  payload: Record<string, unknown>;
  reference: string | null;
  priority: string;
  status: string;
  retry_count: number;
  max_retries: number;
  lock_expires_at: string | null;
  defer_until: string | null;
  error_message: string | null;
  created_at: string;
  updated_at: string;
  dl_requeue_count?: number;
  dead_lettered_at?: string | null;
  dl_notified?: boolean;
}

export interface DeadLetterPolicyConfig {
  auto_requeue: number;
  backoff_seconds: number;
  ttl_seconds: number | null;
  notify: boolean;
  webhook_url: string | null;
}

export interface LogTailResult {
  lines: string[];
  status: number;
}

/** Proxy error with the HTTP status surfaced for precise UI messaging. */
export class OrchestratorRequestError extends Error {
  constructor(
    message: string,
    public readonly status: number | null,
  ) {
    super(message);
    this.name = 'OrchestratorRequestError';
  }
}

type ProxyFn = (request: {
  connectionId: string;
  method: 'GET' | 'POST' | 'PUT' | 'DELETE';
  path: string;
  body?: unknown;
}) => Promise<OrchestratorProxyResponse>;

function getProxy(): ProxyFn | null {
  const api = (window as unknown as { rpaforge?: { orchestrator?: { proxy: ProxyFn } } })
    .rpaforge;
  return api?.orchestrator?.proxy ?? null;
}

async function proxyJson<T>(
  connectionId: string,
  method: 'GET' | 'POST' | 'PUT' | 'DELETE',
  path: string,
  body?: unknown,
): Promise<T> {
  let response: OrchestratorProxyResponse;
  try {
    // Bridge-missing check lives inside the try so every caller's catch
    // handles it — never an unhandled rejection from a `void`-ed action.
    const proxy = getProxy();
    if (!proxy) {
      throw new Error('Orchestrator bridge is unavailable');
    }
    response = await proxy({ connectionId, method, path, body });
  } catch (error) {
    // Proxy-level failure: missing bridge, unknown connection, timeout.
    throw new OrchestratorRequestError(
      error instanceof Error ? error.message : 'Proxy request failed',
      null,
    );
  }
  if (response.status >= 400) {
    const payload = response.body as { error?: string } | null;
    throw new OrchestratorRequestError(
      payload?.error ?? `Serve returned ${response.status}`,
      response.status,
    );
  }
  return response.body as T;
}

interface OrchestratorState {
  connections: OrchestratorConnectionMeta[];
  activeConnectionId: string | null;
  health: Record<string, ConnectionHealth>;
  healthMessage: Record<string, string>;
  /** Resolved serve/orchestrator token identity per connection (issue #926). */
  connectionIdentity: Record<string, string>;
  runs: ServeRun[];
  runsFilter: string | null;
  runsLoading: boolean;
  runsError: string | null;
  fleetRuns: FleetRun[];
  fleetHostErrors: Record<string, string>;
  fleetLoading: boolean;
  runDetail: ServeRun | null;
  runDetailLoading: boolean;
  schedules: ServeSchedule[];
  schedulesLoading: boolean;
  schedulesSupported: boolean;
  schedulesError: string | null;
  metrics: ServeMetrics | null;
  metricsError: string | null;
  queueItems: ServeQueueItem[];
  queueItemsLoading: boolean;
  queueItemsError: string | null;
  queuePolicy: DeadLetterPolicyConfig | null;
  queuePolicyConfigured: boolean;
  queuePolicyLoading: boolean;
  queuePolicyError: string | null;
  itemDiagnoses: Record<string, QueuedItemDiagnosis | null>;
  policies: ServePolicySummary[];
  policiesLoading: boolean;
  policiesSupported: boolean;
  policiesError: string | null;

  loadConnections: () => Promise<void>;
  addConnection: (input: { name: string; baseUrl: string; token?: string }) => Promise<void>;
  updateConnection: (input: {
    id: string;
    name: string;
    baseUrl: string;
    token?: string;
  }) => Promise<void>;
  deleteConnection: (id: string) => Promise<void>;
  setActiveConnection: (id: string | null) => void;
  checkHealth: (connectionId: string) => Promise<ConnectionHealth>;
  refreshRuns: (options?: { limit?: number; status?: string | null }) => Promise<void>;
  refreshAllHostsRuns: (options?: {
    limit?: number;
    status?: string | null;
  }) => Promise<void>;
  setRunsFilter: (status: string | null) => void;
  fetchRunDetail: (itemId: string, connectionId?: string) => Promise<void>;
  fetchLogs: (
    itemId: string,
    tail?: number,
    connectionId?: string,
  ) => Promise<LogTailResult>;
  cancelRun: (itemId: string) => Promise<'cancelled' | 'cancel_requested'>;
  triggerRun: (diagramPath: string, policyName?: string) => Promise<{ item_id: string; queue: string }>;
  refreshPolicies: () => Promise<void>;
  refreshSchedules: () => Promise<void>;
  upsertSchedule: (name: string, body: Partial<ServeSchedule> & { cron: string; diagram_path: string }) => Promise<void>;
  deleteSchedule: (name: string) => Promise<void>;
  refreshMetrics: () => Promise<void>;
  fetchQueueItems: (options?: { status?: string | null; limit?: number }) => Promise<void>;
  subscribeRunLogs: (
    itemId: string,
    onChunk: (chunk: OrchestratorLogStreamChunk) => void,
    connectionId?: string,
  ) => () => void;
  requeueItem: (itemId: string) => Promise<void>;
  requeueAllDeadLetter: () => Promise<void>;
  fetchQueuePolicy: () => Promise<void>;
  saveQueuePolicy: (policy: DeadLetterPolicyConfig) => Promise<void>;
  deleteQueuePolicy: () => Promise<void>;
  /** Read-only diagnosis artifact for a dead-letter item (issue #906); null = none stored. */
  fetchItemDiagnosis: (itemId: string) => Promise<QueuedItemDiagnosis | null>;
}

export interface QueuedItemDiagnosis {
  item_id: string;
  queue: string;
  diagnosis: {
    root_cause?: string;
    confidence?: string;
    explanation?: string;
    proposals?: Array<{ type?: string }>;
  };
}

export const useOrchestratorStore = create<OrchestratorState>((set, get) => ({
  connections: [],
  activeConnectionId: null,
  health: {},
  healthMessage: {},
  connectionIdentity: {},
  runs: [],
  runsFilter: null,
  runsLoading: false,
  runsError: null,
  fleetRuns: [],
  fleetHostErrors: {},
  fleetLoading: false,
  runDetail: null,
  runDetailLoading: false,
  schedules: [],
  schedulesLoading: false,
  schedulesSupported: true,
  schedulesError: null,
  metrics: null,
  metricsError: null,
  queueItems: [],
  queueItemsLoading: false,
  queueItemsError: null,
  queuePolicy: null,
  queuePolicyConfigured: false,
  queuePolicyLoading: false,
  queuePolicyError: null,
  itemDiagnoses: {},
  policies: [],
  policiesLoading: false,
  policiesSupported: true,
  policiesError: null,

  loadConnections: async () => {
    const api = (window as unknown as {
      rpaforge?: { orchestrator?: { listConnections: () => Promise<{ connections: OrchestratorConnectionMeta[] }> } };
    }).rpaforge;
    if (!api?.orchestrator) return;
    const { connections } = await api.orchestrator.listConnections();
    set((state) => ({
      connections,
      activeConnectionId:
        state.activeConnectionId && connections.some((c) => c.id === state.activeConnectionId)
          ? state.activeConnectionId
          : (connections[0]?.id ?? null),
    }));
  },

  addConnection: async (input) => {
    const api = (window as unknown as {
      rpaforge?: {
        orchestrator?: {
          saveConnection: (
            request: { id?: string; name: string; baseUrl: string; token?: string },
          ) => Promise<{ connection: OrchestratorConnectionMeta }>;
        };
      };
    }).rpaforge;
    if (!api?.orchestrator) {
      throw new OrchestratorRequestError('Orchestrator bridge is unavailable', null);
    }
    const { connection } = await api.orchestrator.saveConnection(input);
    set((state) => ({
      connections: [...state.connections.filter((c) => c.id !== connection.id), connection],
      activeConnectionId: state.activeConnectionId ?? connection.id,
    }));
    void get().checkHealth(connection.id);
  },

  updateConnection: async (input) => {
    const api = (window as unknown as {
      rpaforge?: { orchestrator?: { saveConnection: (request: { id?: string; name: string; baseUrl: string; token?: string }) => Promise<{ connection: OrchestratorConnectionMeta }> } };
    }).rpaforge;
    if (!api?.orchestrator) {
      throw new OrchestratorRequestError('Orchestrator bridge is unavailable', null);
    }
    const { connection } = await api.orchestrator.saveConnection(input);
    set((state) => ({
      connections: state.connections.map((c) => (c.id === connection.id ? connection : c)),
    }));
    void get().checkHealth(connection.id);
  },

  deleteConnection: async (id) => {
    const api = (window as unknown as {
      rpaforge?: { orchestrator?: { deleteConnection: (request: { id: string }) => Promise<{ success: boolean }> } };
    }).rpaforge;
    if (!api?.orchestrator) return;
    await api.orchestrator.deleteConnection({ id });
    set((state) => {
      const connections = state.connections.filter((c) => c.id !== id);
      const health = { ...state.health };
      delete health[id];
      const healthMessage = { ...state.healthMessage };
      delete healthMessage[id];
      const connectionIdentity = { ...state.connectionIdentity };
      delete connectionIdentity[id];
      return {
        connections,
        health,
        healthMessage,
        connectionIdentity,
        activeConnectionId:
          state.activeConnectionId === id ? (connections[0]?.id ?? null) : state.activeConnectionId,
      };
    });
  },

  setActiveConnection: (id) => {
    set({
      activeConnectionId: id,
      runs: [],
      runDetail: null,
      schedules: [],
      metrics: null,
      policies: [],
      policiesSupported: true,
      policiesError: null,
    });
  },

  checkHealth: async (connectionId) => {
    try {
      const payload = await proxyJson<{
        status: string;
        queue_backend?: string;
        identity?: string;
      }>(connectionId,
        'GET',
        '/healthz',
      );
      const health: ConnectionHealth =
        payload.status === 'ok' ? 'healthy' : 'unreachable';
      set((state) => {
        const connectionIdentity = { ...state.connectionIdentity };
        if (payload.identity) {
          connectionIdentity[connectionId] = payload.identity;
        } else {
          delete connectionIdentity[connectionId];
        }
        return {
          health: { ...state.health, [connectionId]: health },
          healthMessage: { ...state.healthMessage, [connectionId]: '' },
          connectionIdentity,
        };
      });
      return health;
    } catch (error) {
      const status = error instanceof OrchestratorRequestError ? error.status : null;
      const health: ConnectionHealth = status === 401 || status === 403 ? 'auth-error' : 'unreachable';
      const message = error instanceof Error ? error.message : 'Health check failed';
      set((state) => {
        const connectionIdentity = { ...state.connectionIdentity };
        delete connectionIdentity[connectionId];
        return {
          health: { ...state.health, [connectionId]: health },
          healthMessage: { ...state.healthMessage, [connectionId]: message },
          connectionIdentity,
        };
      });
      return health;
    }
  },

  refreshRuns: async (options) => {
    const connectionId = get().activeConnectionId;
    if (!connectionId) return;
    const status = options?.status !== undefined ? options.status : get().runsFilter;
    const limit = options?.limit ?? 25;
    set({ runsLoading: true, runsError: null });
    try {
      const params = new URLSearchParams({ limit: String(limit) });
      if (status) {
        params.set('status', status);
      }
      const payload = await proxyJson<{ runs: ServeRun[] }>(connectionId,
        'GET',
        `/runs?${params.toString()}`,
      );
      set({ runs: payload.runs, runsLoading: false });
    } catch (error) {
      set({
        runsLoading: false,
        runsError: error instanceof Error ? error.message : 'Failed to load runs',
      });
    }
  },

  refreshAllHostsRuns: async (options) => {
    const { connections } = get();
    if (!connections.length) {
      set({ fleetRuns: [], fleetHostErrors: {}, fleetLoading: false });
      return;
    }
    set({ fleetLoading: true });
    const limit = options?.limit ?? 25;
    const params = new URLSearchParams({ limit: String(limit) });
    if (options?.status) {
      params.set('status', options.status);
    }

    const outcomes = await Promise.all(
      connections.map(async (conn) => {
        try {
          const payload = await proxyJson<{ runs: ServeRun[] }>(
            conn.id,
            'GET',
            `/runs?${params.toString()}`,
          );
          return {
            connId: conn.id,
            runs: (payload.runs ?? []).map((run) => ({
              ...run,
              hostId: conn.id,
              hostName: conn.name || conn.baseUrl,
            })),
            error: null as string | null,
            health: 'healthy' as ConnectionHealth,
          };
        } catch (error) {
          const status =
            error instanceof OrchestratorRequestError ? error.status : null;
          const health: ConnectionHealth =
            status === 401 || status === 403 ? 'auth-error' : 'unreachable';
          return {
            connId: conn.id,
            runs: [] as FleetRun[],
            error:
              error instanceof Error ? error.message : 'Failed to load host runs',
            health,
          };
        }
      }),
    );

    set((state) => {
      const health = { ...state.health };
      const healthMessage = { ...state.healthMessage };
      const fleetHostErrors: Record<string, string> = {};
      for (const outcome of outcomes) {
        health[outcome.connId] = outcome.health;
        if (outcome.error !== null) {
          fleetHostErrors[outcome.connId] = outcome.error;
          healthMessage[outcome.connId] = outcome.error;
        } else {
          delete healthMessage[outcome.connId];
        }
      }
      return {
        fleetRuns: outcomes.flatMap((o) => o.runs),
        fleetHostErrors,
        fleetLoading: false,
        health,
        healthMessage,
      };
    });
  },

  setRunsFilter: (status) => {
    set({ runsFilter: status });
    void get().refreshRuns({ status });
  },

  fetchRunDetail: async (itemId, targetConnectionId) => {
    const connectionId = targetConnectionId ?? get().activeConnectionId;
    if (!connectionId) return;
    set({ runDetailLoading: true });
    try {
      const detail = await proxyJson<ServeRun>(
        connectionId,
        'GET',
        `/runs/${itemId}`,
      );
      set({ runDetail: detail, runDetailLoading: false });
    } catch (error) {
      set({
        runDetailLoading: false,
        runsError: error instanceof Error ? error.message : 'Failed to load run detail',
      });
    }
  },

  fetchLogs: async (itemId, tail = 200, targetConnectionId) => {
    const connectionId = targetConnectionId ?? get().activeConnectionId;
    if (!connectionId) {
      return { lines: [], status: 0 };
    }
    try {
      const payload = await proxyJson<{ lines: string[] }>(connectionId,
        'GET',
        `/runs/${itemId}/logs?tail=${tail}`,
      );
      return { lines: payload.lines, status: 200 };
    } catch (error) {
      const status = error instanceof OrchestratorRequestError ? error.status : null;
      if (status === 404) {
        return { lines: [], status: 404 };
      }
      throw error;
    }
  },

  cancelRun: async (itemId) => {
    const connectionId = get().activeConnectionId;
    if (!connectionId) {
      throw new OrchestratorRequestError('No active daemon connection', null);
    }
    try {
      const payload = await proxyJson<{ status: string }>(connectionId,
        'POST',
        `/runs/${itemId}/cancel`,
        {},
      );
      return payload.status === 'cancel_requested' ? 'cancel_requested' : 'cancelled';
    } catch (error) {
      if (error instanceof OrchestratorRequestError && error.status === 409) {
        throw new OrchestratorRequestError('Run already finished', 409);
      }
      throw error;
    }
  },

  triggerRun: async (diagramPath, policyName) => {
    const trimmed = diagramPath.trim();
    if (!trimmed) {
      throw new OrchestratorRequestError('Diagram path is required', null);
    }
    const connectionId = get().activeConnectionId;
    if (!connectionId) {
      throw new OrchestratorRequestError('No active daemon connection', null);
    }
    const policy = policyName?.trim();
    const payload = await proxyJson<{ status: string; item_id: string; queue: string }>(
      connectionId,
      'POST',
      '/trigger',
      { diagram_path: trimmed, ...(policy ? { policy } : {}) },
    );
    return { item_id: payload.item_id, queue: payload.queue };
  },

  refreshPolicies: async () => {
    const connectionId = get().activeConnectionId;
    if (!connectionId) return;
    set({ policiesLoading: true, policiesError: null });
    try {
      const payload = await proxyJson<{ policies: ServePolicySummary[] }>(
        connectionId,
        'GET',
        '/policies',
      );
      set({
        policies: payload.policies,
        policiesLoading: false,
        policiesSupported: true,
        policiesError: null,
      });
    } catch (error) {
      const status = error instanceof OrchestratorRequestError ? error.status : null;
      set({
        policies: [],
        policiesLoading: false,
        policiesSupported: status !== 501 && status !== 404,
        policiesError:
          status === 501 || status === 404
            ? null
            : error instanceof Error
              ? error.message
              : 'Failed to load policies',
      });
    }
  },

  refreshSchedules: async () => {
    const connectionId = get().activeConnectionId;
    if (!connectionId) return;
    set({ schedulesLoading: true, schedulesError: null });
    try {
      const payload = await proxyJson<{ schedules: ServeSchedule[] }>(connectionId,
        'GET',
        '/schedules',
      );
      set({ schedules: payload.schedules, schedulesLoading: false, schedulesSupported: true });
    } catch (error) {
      const status = error instanceof OrchestratorRequestError ? error.status : null;
      set({
        schedulesLoading: false,
        schedulesSupported: status !== 501,
        schedulesError:
          error instanceof Error ? error.message : 'Failed to load schedules',
      });
    }
  },

  upsertSchedule: async (name, body) => {
    const connectionId = get().activeConnectionId;
    if (!connectionId) {
      throw new OrchestratorRequestError('No active daemon connection', null);
    }
    await proxyJson(connectionId, 'PUT', `/schedules/${encodeURIComponent(name)}`, body);
    await get().refreshSchedules();
  },

  deleteSchedule: async (name) => {
    const connectionId = get().activeConnectionId;
    if (!connectionId) {
      throw new OrchestratorRequestError('No active daemon connection', null);
    }
    await proxyJson(connectionId, 'DELETE', `/schedules/${encodeURIComponent(name)}`);
    await get().refreshSchedules();
  },

  refreshMetrics: async () => {
    const connectionId = get().activeConnectionId;
    if (!connectionId) return;
    try {
      const [metrics, healthz] = await Promise.all([
        proxyJson<ServeMetrics>(connectionId, 'GET', '/metrics'),
        proxyJson<{ queue_backend?: string; uptime_sec?: number }>(
          connectionId,
          'GET',
          '/healthz',
        ),
      ]);
      set({
        metrics: {
          ...metrics,
          queue_backend: healthz.queue_backend,
          uptime_sec: healthz.uptime_sec,
        },
        metricsError: null,
      });
    } catch (error) {
      set({
        metricsError: error instanceof Error ? error.message : 'Failed to load metrics',
      });
    }
  },

  fetchQueueItems: async (options) => {
    const connectionId = get().activeConnectionId;
    if (!connectionId) return;
    let queueName = get().metrics?.queue;
    if (!queueName) {
      await get().refreshMetrics();
      queueName = get().metrics?.queue;
    }
    if (!queueName) {
      set({ queueItemsLoading: false, queueItemsError: 'No queue known for this connection' });
      return;
    }
    set({ queueItemsLoading: true, queueItemsError: null });
    try {
      const params = new URLSearchParams({ limit: String(options?.limit ?? 25) });
      const status = options?.status !== undefined ? options.status : 'DeadLetter';
      if (status) {
        params.set('status', status);
      }
      const payload = await proxyJson<{ queue: string; items: ServeQueueItem[] }>(
        connectionId,
        'GET',
        `/queues/${encodeURIComponent(queueName)}/items?${params.toString()}`,
      );
      set({ queueItems: payload.items, queueItemsLoading: false });
    } catch (error) {
      set({
        queueItemsLoading: false,
        queueItemsError:
          error instanceof Error ? error.message : 'Failed to load queue items',
      });
    }
  },

  requeueItem: async (itemId) => {
    const connectionId = get().activeConnectionId;
    const queueName = get().metrics?.queue;
    if (!connectionId || !queueName) {
      throw new OrchestratorRequestError('No active daemon connection', null);
    }
    await proxyJson(
      connectionId,
      'POST',
      `/queues/${encodeURIComponent(queueName)}/items/${encodeURIComponent(itemId)}/requeue`,
      {},
    );
    await get().fetchQueueItems({ status: 'DeadLetter' });
  },

  // Batch diagnoses are propose-only artifacts (issue #906); this surface
  // is strictly read-only per the Control Tower contract (ADR-007).
  fetchItemDiagnosis: async (itemId) => {
    const cached = get().itemDiagnoses[itemId];
    if (cached !== undefined) return cached;
    const connectionId = get().activeConnectionId;
    const queueName = get().metrics?.queue;
    if (!connectionId || !queueName) {
      throw new OrchestratorRequestError('No active daemon connection', null);
    }
    let result: QueuedItemDiagnosis | null = null;
    try {
      result = await proxyJson<QueuedItemDiagnosis>(
        connectionId,
        'GET',
        `/queues/${encodeURIComponent(queueName)}/items/${encodeURIComponent(itemId)}/diagnosis`,
      );
    } catch (error) {
      if (error instanceof OrchestratorRequestError && error.status === 404) {
        result = null;
      } else {
        throw error;
      }
    }
    set((state) => ({ itemDiagnoses: { ...state.itemDiagnoses, [itemId]: result } }));
    return result;
  },

  subscribeRunLogs: (itemId, onChunk, targetConnectionId) => {
    const api = (
      window as unknown as {
        rpaforge?: {
          orchestrator?: {
            onLogStreamChunk?: (
              listener: (chunk: OrchestratorLogStreamChunk) => void,
            ) => () => void;
            startLogStream?: (request: {
              connectionId: string;
              itemId: string;
              tail: number;
            }) => Promise<unknown>;
            stopLogStream?: (itemId: string) => Promise<unknown>;
          };
        };
      }
    ).rpaforge?.orchestrator;
    if (!api?.onLogStreamChunk || !api.startLogStream || !api.stopLogStream) {
      // Bridge without streaming support — caller falls back to polling.
      onChunk({ itemId, error: 'log streaming is unavailable' });
      return () => undefined;
    }
    const connectionId = targetConnectionId ?? get().activeConnectionId;
    if (!connectionId) {
      onChunk({ itemId, error: 'no active daemon connection' });
      return () => undefined;
    }
    const off = api.onLogStreamChunk((chunk) => {
      if (chunk.itemId === itemId) onChunk(chunk);
    });
    void api.startLogStream({ connectionId, itemId, tail: 200 }).catch(() => {
      onChunk({ itemId, error: 'log stream could not start' });
    });
    return () => {
      off();
      void api.stopLogStream?.(itemId).catch(() => undefined);
    };
  },

  requeueAllDeadLetter: async () => {
    const connectionId = get().activeConnectionId;
    const queueName = get().metrics?.queue;
    if (!connectionId || !queueName) {
      throw new OrchestratorRequestError('No active daemon connection', null);
    }
    await proxyJson(
      connectionId,
      'POST',
      `/queues/${encodeURIComponent(queueName)}/requeue`,
      {},
    );
    await get().fetchQueueItems({ status: 'DeadLetter' });
  },

  fetchQueuePolicy: async () => {
    const connectionId = get().activeConnectionId;
    if (!connectionId) return;
    let queueName = get().metrics?.queue;
    if (!queueName) {
      await get().refreshMetrics();
      queueName = get().metrics?.queue;
    }
    if (!queueName) {
      set({ queuePolicyError: 'No queue known for this connection' });
      return;
    }
    set({ queuePolicyLoading: true, queuePolicyError: null });
    try {
      const payload = await proxyJson<{
        policy: DeadLetterPolicyConfig;
        configured: boolean;
      }>(connectionId, 'GET', `/queues/${encodeURIComponent(queueName)}/policy`);
      set({
        queuePolicy: payload.policy,
        queuePolicyConfigured: payload.configured,
        queuePolicyLoading: false,
      });
    } catch (error) {
      set({
        queuePolicyLoading: false,
        queuePolicyError:
          error instanceof Error ? error.message : 'Failed to load dead-letter policy',
      });
    }
  },

  saveQueuePolicy: async (policy) => {
    const connectionId = get().activeConnectionId;
    const queueName = get().metrics?.queue;
    if (!connectionId || !queueName) {
      throw new OrchestratorRequestError('No active daemon connection', null);
    }
    try {
      const payload = await proxyJson<{ policy: DeadLetterPolicyConfig }>(
        connectionId,
        'PUT',
        `/queues/${encodeURIComponent(queueName)}/policy`,
        policy,
      );
      set({
        queuePolicy: payload.policy,
        queuePolicyConfigured: true,
        queuePolicyError: null,
      });
    } catch (error) {
      set({
        queuePolicyError:
          error instanceof Error ? error.message : 'Failed to save dead-letter policy',
      });
      throw error;
    }
  },

  deleteQueuePolicy: async () => {
    const connectionId = get().activeConnectionId;
    const queueName = get().metrics?.queue;
    if (!connectionId || !queueName) {
      throw new OrchestratorRequestError('No active daemon connection', null);
    }
    await proxyJson(
      connectionId,
      'DELETE',
      `/queues/${encodeURIComponent(queueName)}/policy`,
    );
    set({ queuePolicyConfigured: false, queuePolicyError: null });
    await get().fetchQueuePolicy();
  },
}));
