import { useState, useEffect, useCallback, useRef, useMemo } from 'react';
import { toast } from 'sonner';

import { PythonBridge } from '../utils/python-bridge';
import { useExecutionStore } from '../stores/executionStore';
import { useProcessMetadataStore } from '../stores/processMetadataStore';
import { useDebuggerStore } from '../stores/debuggerStore';
import { useConsoleStore } from '../stores/consoleStore';
import { useExecutionHistoryStore } from '../stores/executionHistoryStore';
import type { BridgeState, BridgeStateEvent, BridgeStatus } from '../types/events';
import type { Capabilities } from '../types/engine';
import i18n from '../i18n';

export interface DiagramValidationResult {
  valid: boolean;
  errors: Array<{ nodeId?: string; message: string }>;
  warnings: Array<{ nodeId?: string; message: string }>;
}

export interface UseEngineResult {
  isConnected: boolean;
  bridgeState: BridgeState;
  bridgeStatus: BridgeStatus | null;
  capabilities: Capabilities | null;
  isRunning: boolean;
  isPaused: boolean;
  error: string | null;
  lastResult: unknown;

  connect: () => Promise<void>;
  disconnect: () => void;
  runProcess: (source: string, name?: string, sourcemap?: Record<number, string>) => Promise<unknown>;
  runDiagram: (diagram: Record<string, unknown>, options?: { policy?: Record<string, unknown> }) => Promise<unknown>;
  stopProcess: () => Promise<void>;
  pauseProcess: () => Promise<void>;
  resumeProcess: () => Promise<void>;
  getActivities: () => Promise<unknown>;
  checkStatefulLibraries: (diagram: unknown) => Promise<{ libraries: string[] }>;
  generateCode: (diagram: Record<string, unknown>) => Promise<{ code: string; sourcemap?: Record<number, string>; files?: Record<string, string> }>;
  packageActivity: (params: {
    diagram: Record<string, unknown>;
    libraryName: string;
    activityName: string;
    description?: string;
    version?: string;
    author?: string;
    inputs?: Array<{ name: string; type: string; default?: unknown }>;
    outputs?: string[];
    outDir?: string;
  }) => Promise<{ path: string }>;
  setBreakpoint: (file: string, line: number, condition?: string) => Promise<void>;
  removeBreakpoint: (id: string) => Promise<void>;
  getBreakpoints: () => Promise<unknown>;
  getVariables: () => Promise<unknown>;
  evaluateExpression: (
    expression: string,
  ) => Promise<{ ok: boolean; value?: unknown; type?: string; error?: string }>;
  getCallStack: () => Promise<unknown>;
  stepOver: () => Promise<void>;
  stepInto: () => Promise<void>;
  stepOut: () => Promise<void>;
  listCheckpoints: () => Promise<Array<Record<string, unknown>>>;
  rewindToCheckpoint: (
    checkpointId: string,
    variables?: Record<string, unknown>
  ) => Promise<Record<string, unknown>>;
  applyHotReload: (diagram: Record<string, unknown>) => Promise<Record<string, unknown>>;
  syncBreakpoints: (validNodeIds?: Set<string>, runMode?: boolean) => Promise<void>;
}

export const useEngine = (): UseEngineResult => {
  const [isConnected, setIsConnected] = useState(false);
  const [bridgeState, setBridgeState] = useState<BridgeState>('stopped');
  const [bridgeStatus, setBridgeStatus] = useState<BridgeStatus | null>(null);
  const [capabilities, setCapabilities] = useState<Capabilities | null>(null);
  const [isRunning, setIsRunning] = useState(false);
  const [isPaused, setIsPaused] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [lastResult, setLastResult] = useState<unknown>(null);

  const bridgeRef = useRef<PythonBridge | null>(null);
  const currentExecutionIdRef = useRef<string | null>(null);
  const variablePollIntervalRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const setProcessConnected = useProcessMetadataStore((state) => state.setConnected);
  const setExecutionState = useExecutionStore((state) => state.setExecutionState);
  const setCurrentExecutingNode = useExecutionStore((state) => state.setCurrentExecutingNode);
  const executionSpeed = useExecutionStore((state) => state.executionSpeed);
  const addConsoleLog = useConsoleStore((state) => state.addLog);
  const setVariables = useDebuggerStore((state) => state.setVariables);
  const getVariablesState = useDebuggerStore((state) => state.variables);
  const setCallStack = useDebuggerStore((state) => state.setCallStack);
  const setCurrentPosition = useDebuggerStore((state) => state.setCurrentPosition);
  const { 
    startExecution, 
    endExecution, 
  } = useExecutionHistoryStore();

  const refreshCapabilities = useCallback(async (): Promise<void> => {
    const bridge = bridgeRef.current;
    if (!bridge) {
      return;
    }

    try {
      const result = await bridge.sendRequest<Capabilities>('getCapabilities', {});
      if (result) {
        setCapabilities(result);
      }
    } catch (err) {
      addConsoleLog({
        level: 'warn',
        message:
          err instanceof Error
            ? `Failed to load engine capabilities: ${err.message}`
            : 'Failed to load engine capabilities',
      });
    }
  }, [addConsoleLog]);

  useEffect(() => {
    // Initialize a new PythonBridge instance per hook instance to avoid race conditions
    if (!bridgeRef.current) {
      bridgeRef.current = new PythonBridge();
    }

    if (bridgeRef.current.isReady()) {
      setIsConnected(true);
      setProcessConnected(true);
    }

    const unsubscribers: (() => void)[] = [];

    unsubscribers.push(
      bridgeRef.current.onEvent('connected', () => {
        setIsConnected(true);
        setError(null);
        setProcessConnected(true);
      })
    );

    unsubscribers.push(
      bridgeRef.current.onEvent('disconnected', () => {
        setIsConnected(false);
        setProcessConnected(false);
      })
    );

    unsubscribers.push(
      bridgeRef.current.onEvent('bridgeState', (event) => {
        const stateEvent = event as BridgeStateEvent;
        setBridgeState(stateEvent.state);
        setBridgeStatus(stateEvent);
        setIsConnected(stateEvent.isOperational);
        setProcessConnected(stateEvent.isOperational);

        if (stateEvent.state === 'ready') {
          setError(null);
          addConsoleLog({
            level: 'info',
            message: 'Connected to Python engine',
          });
          if (stateEvent.previousState === 'reconnecting') {
            toast.success(i18n.t('engineStatus.bridgeRecovered'), {
              description: i18n.t('engineStatus.bridgeRecoveredDesc'),
            });
          }
          void refreshCapabilities();
        } else if (stateEvent.state === 'stopped') {
          if (stateEvent.error) {
            setError(stateEvent.error);
            toast.error(i18n.t('engineStatus.bridgeStopped'), { description: stateEvent.error });
          }
        } else if (stateEvent.state === 'reconnecting') {
          const isHeartbeatRestart = stateEvent.reason === 'heartbeat';
          addConsoleLog({
            level: 'warn',
            message: isHeartbeatRestart
              ? `Bridge restarting due to heartbeat failure... (attempt ${stateEvent.reconnectAttempt})`
              : `Reconnecting to Python engine (attempt ${stateEvent.reconnectAttempt})...`,
          });
          if (isHeartbeatRestart) {
            toast.warning(i18n.t('engineStatus.bridgeRestarting'), {
              description: `Heartbeat failure detected, attempting to reconnect (attempt ${stateEvent.reconnectAttempt})`,
            });
          }
        } else if (stateEvent.state === 'degraded') {
          addConsoleLog({
            level: 'warn',
            message: `Bridge connection degraded (${stateEvent.consecutiveHeartbeatFailures} heartbeat failures)`,
          });
        }
      })
    );

    unsubscribers.push(
      bridgeRef.current.onEvent('error', (event) => {
        const errEvent = event as { message?: string; error?: string; activityName?: string; library?: string; selector?: string };
        const message = errEvent.message || errEvent.error || 'Unknown error';
        setError(message);
        addConsoleLog({
          level: 'error',
          message: `Engine error: ${message}`,
          runId: useConsoleStore.getState().currentRunId ?? undefined,
          details: {
            activityName: errEvent.activityName,
            library: errEvent.library,
            selector: errEvent.selector,
          },
        });
      })
    );

    unsubscribers.push(
      bridgeRef.current.onEvent('processStarted', (event) => {
        setIsRunning(true);
        setIsPaused(false);
        setExecutionState('running');

        const startEvent = event as { processName?: string; runId?: string };
        const processName = startEvent.processName || useProcessMetadataStore.getState().metadata?.name || 'Unknown Process';
        currentExecutionIdRef.current = startExecution(processName);
        useConsoleStore.getState().setCurrentRunId(startEvent.runId ?? null);

        addConsoleLog({
          level: 'info',
          message: 'Process execution started',
          runId: startEvent.runId,
        });
      })
    );

    unsubscribers.push(
      bridgeRef.current.onEvent('processFinished', (event) => {
        setIsRunning(false);
        setIsPaused(false);
        setExecutionState('idle');
        setCurrentExecutingNode(null);
        useDebuggerStore.getState().setPaused(false);
        
        if (currentExecutionIdRef.current) {
          const finishEvent = event as { status?: string; success?: boolean; error?: string; message?: string; llmUsage?: import('../stores/executionHistoryStore').LlmRunUsage };
          const isFailed = finishEvent.status === 'fail' || finishEvent.success === false;
          const errorMessage = finishEvent.message || finishEvent.error;
          endExecution(
            currentExecutionIdRef.current,
            isFailed ? 'failed' : 'completed',
            errorMessage,
            finishEvent.llmUsage
          );
          currentExecutionIdRef.current = null;
          if (isFailed && errorMessage) {
            addConsoleLog({
              level: 'error',
              message: errorMessage,
              runId: useConsoleStore.getState().currentRunId ?? undefined,
            });
          }
        }

        addConsoleLog({
          level: 'info',
          message: 'Process execution finished',
          runId: useConsoleStore.getState().currentRunId ?? undefined,
        });
      })
    );

    unsubscribers.push(
      bridgeRef.current.onEvent('processPaused', async (event) => {
        if (!useDebuggerStore.getState().isDebugging) {
          if (bridgeRef.current) {
            try { await bridgeRef.current.sendRequest('resumeProcess', {}); } catch { /* empty */ }
          }
          return;
        }
        setIsPaused(true);
        setExecutionState('paused');
        useDebuggerStore.getState().setPaused(true);
        useDebuggerStore.getState().bumpEvaluationTick();
        
        const pauseEvent = event as { file?: string; line?: number; nodeId?: string };
        if (pauseEvent.file !== undefined && pauseEvent.line !== undefined) {
          setCurrentPosition(pauseEvent.file, pauseEvent.line);
        }
        
        if (pauseEvent.nodeId) {
          setCurrentExecutingNode(pauseEvent.nodeId);
        }
        
        addConsoleLog({
          level: 'info',
          message: 'Process paused at breakpoint',
        });
        
        toast.info(i18n.t('engineStatus.processPaused'), {
          description: i18n.t('engineStatus.processPausedDesc'),
        });
        
        if (bridgeRef.current) {
          try {
            const varsResult = await bridgeRef.current.sendRequest<{ variables: Array<{ name: string; value: unknown; type: string }> }>('getVariables', {});
            if (varsResult?.variables) {
              setVariables(varsResult.variables.map(v => ({
                name: v.name,
                value: v.value,
                type: v.type || 'unknown',
                children: [],
              })));
            }
            
            const stackResult = await bridgeRef.current.sendRequest<{ callStack: Array<{ activity: string; library: string; line: number; nodeId: string }> }>('getCallStack', {});
            if (stackResult?.callStack) {
              setCallStack(stackResult.callStack);
            }
          } catch (err) {
            addConsoleLog({
              level: 'warn',
              message: err instanceof Error
                ? `Failed to fetch debugger state: ${err.message}`
                : 'Failed to fetch debugger state',
            });
          }
        }
      })
    );

    unsubscribers.push(
      bridgeRef.current.onEvent('processResumed', () => {
        setIsPaused(false);
        setExecutionState('running');
        setCurrentExecutingNode(null);
        useDebuggerStore.getState().setPaused(false);
        if (useDebuggerStore.getState().isDebugging) {
          addConsoleLog({
            level: 'info',
            message: 'Process resumed',
          });
        }
      })
    );

    unsubscribers.push(
      bridgeRef.current.onEvent('processStopped', () => {
        setIsRunning(false);
        setIsPaused(false);
        setExecutionState('idle');
        setCurrentExecutingNode(null);
        useDebuggerStore.getState().setPaused(false);
        
        if (currentExecutionIdRef.current) {
          endExecution(currentExecutionIdRef.current, 'stopped');
          currentExecutionIdRef.current = null;
        }
        
        addConsoleLog({
          level: 'info',
          message: 'Process stopped',
        });
        toast.info(i18n.t('engineStatus.processStopped'), {
          description: i18n.t('engineStatus.processStoppedDesc'),
        });
      })
    );

    unsubscribers.push(
      bridgeRef.current.onEvent('log', (event) => {
        const logEvent = event as { level?: string; message?: string; source?: string; runId?: string };
        addConsoleLog({
          level: (logEvent.level as 'info' | 'warn' | 'error' | 'debug') || 'info',
          message: logEvent.message ?? '',
          source: logEvent.source,
          runId: logEvent.runId,
        });
      })
    );

    unsubscribers.push(
      bridgeRef.current.onEvent('variable', (event) => {
        const varEvent = event as unknown as { name: string; value: unknown };
        addConsoleLog({
          level: 'debug',
          message: `Variable: ${varEvent.name} = ${JSON.stringify(varEvent.value)}`,
          runId: useConsoleStore.getState().currentRunId ?? undefined,
        });
      })
    );

    // Auto-subscribe so this instance receives IPC events without waiting for connect()
    void bridgeRef.current.start().catch(() => {});

    return () => {
      unsubscribers.forEach((unsub) => unsub());
    };
  // All captured values are stable (Zustand actions + useState setters), so [] is correct.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (isRunning && !isPaused && bridgeRef.current) {
      const pollInterval = Math.max(500, 2000 / executionSpeed);
      let consecutiveErrors = 0;

      variablePollIntervalRef.current = setInterval(async () => {
        if (!bridgeRef.current || isPaused) return;

        try {
          const varsResult = await bridgeRef.current.sendRequest<{
            variables: Array<{ name: string; value: unknown; type: string }>
          }>('getVariables', {});

          if (varsResult?.variables) {
            // Merge new variables with existing state, preserving expansion state (children)
            const prevMap = new Map(getVariablesState.map((v) => [v.name, v]));
            const newVariables: typeof getVariablesState = varsResult.variables.map((v) => {
              const existing = prevMap.get(v.name);
              return {
                name: v.name,
                value: v.value,
                type: v.type || 'unknown',
                // eslint-disable-next-line @typescript-eslint/no-explicit-any
                children: (existing?.children as any[] | undefined) ?? [],
              };
            });

            // Skip update if serialized snapshot is identical (shallow compare)
            const oldSnapshot = getVariablesState.map((v) => `${v.name}:${JSON.stringify(v.value)}:${v.type}`).sort().join('|');
            const newSnapshot = newVariables.map((v) => `${v.name}:${JSON.stringify(v.value)}:${v.type}`).sort().join('|');

            if (oldSnapshot !== newSnapshot) {
              setVariables(newVariables);
            }

            // Reset error counter on success
            consecutiveErrors = 0;
          }
        } catch (err) {
          consecutiveErrors++;
          // Log persistent polling errors after 3 consecutive failures
          if (consecutiveErrors >= 3) {
            console.warn(`Variable polling failed ${consecutiveErrors} times: ${err instanceof Error ? err.message : String(err)}`);
          }
        }
      }, pollInterval);

      return () => {
        if (variablePollIntervalRef.current) {
          clearInterval(variablePollIntervalRef.current);
          variablePollIntervalRef.current = null;
        }
      };
    }

    return () => {
      if (variablePollIntervalRef.current) {
        clearInterval(variablePollIntervalRef.current);
        variablePollIntervalRef.current = null;
      }
    };
  }, [isRunning, isPaused, executionSpeed, setVariables, getVariablesState]);

  const connect = useCallback(async (): Promise<void> => {
    if (bridgeRef.current) {
      try {
        if (bridgeRef.current.isReady()) {
          setIsConnected(true);
          setError(null);
          setProcessConnected(true);
          return;
        }

        await bridgeRef.current.start();
        setIsConnected(true);
        setError(null);
        setProcessConnected(true);
        await refreshCapabilities();
      } catch (err) {
        const message = err instanceof Error ? err.message : 'Failed to connect';
        setError(message);
        throw new Error(message, { cause: err });
      }
    }
  }, [refreshCapabilities, setProcessConnected]);

  const ensureConnected = useCallback(async (): Promise<PythonBridge> => {
    if (!bridgeRef.current) {
      throw new Error('Python bridge is not initialized');
    }

    const ready = await bridgeRef.current.checkReady();
    if (!ready) {
      await bridgeRef.current.start();
    }

    if (!bridgeRef.current) {
      throw new Error('Python bridge is not initialized');
    }

    if (!bridgeRef.current.isReady()) {
      throw new Error('Not connected');
    }

    setIsConnected(true);
    setProcessConnected(true);

    return bridgeRef.current;
  }, [setProcessConnected]);

  const disconnect = useCallback((): void => {
    if (bridgeRef.current) {
      bridgeRef.current.stop();
      setIsConnected(false);
      setProcessConnected(false);
    }
  }, [setProcessConnected]);

  const runProcess = useCallback(
    async (source: string, name?: string, sourcemap?: Record<number, string>): Promise<unknown> => {
      if (!bridgeRef.current) {
        throw new Error('Not connected to Python engine');
      }

      try {
        const result = await bridgeRef.current.sendRequest('runProcess', {
          source,
          name: name || 'Untitled Process',
          sourcemap,
        });
        setLastResult(result);
        return result;
      } catch (err) {
        const message = err instanceof Error ? err.message : 'Failed to run process';
        setError(message);
        throw err;
      }
    },
    []
  );

  const runDiagram = useCallback(
    async (
      diagram: Record<string, unknown>,
      options?: { policy?: Record<string, unknown> }
    ): Promise<unknown> => {
      if (!bridgeRef.current) {
        throw new Error('Not connected to Python engine');
      }

      try {
        const result = await bridgeRef.current.sendRequest('runDiagram', {
          diagram,
          ...(options?.policy ? { policy: options.policy } : {}),
        });
        setLastResult(result);
        return result;
      } catch (err) {
        const message = err instanceof Error ? err.message : 'Failed to run diagram';
        setError(message);
        throw err;
      }
    },
    []
  );

  const syncBreakpoints = useCallback(async (validNodeIds?: Set<string>, runMode = false): Promise<void> => {
    if (!bridgeRef.current) {
      throw new Error('Not connected to Python engine');
    }

    const { cleanupStaleBreakpoints } = useDebuggerStore.getState();

    if (validNodeIds && !runMode) {
      cleanupStaleBreakpoints(validNodeIds);
    }
    
    const existingBps = await bridgeRef.current.sendRequest<{ breakpoints: Array<{ id: string }> }>('getBreakpoints', {});
    
    if (existingBps?.breakpoints) {
      for (const bp of existingBps.breakpoints) {
        try {
          await bridgeRef.current.sendRequest('removeBreakpoint', { breakpointId: bp.id });
        } catch { /* empty */ }
      }
    }

    if (!runMode) {
      const { breakpoints: currentBreakpoints } = useDebuggerStore.getState();
      for (const bp of currentBreakpoints.values()) {
        if (bp.enabled) {
          try {
            await bridgeRef.current.sendRequest('setBreakpoint', {
              nodeId: bp.nodeId || bp.id,
              line: bp.line,
              condition: bp.condition,
              hitCondition: bp.hitCondition,
            });
          } catch (err) {
            addConsoleLog({
              level: 'warn',
              message: err instanceof Error
                ? `Failed to sync breakpoint ${bp.id}: ${err.message}`
                : `Failed to sync breakpoint ${bp.id}`,
            });
          }
        }
      }
    }
  }, [addConsoleLog]);

  const stopProcess = useCallback(async (): Promise<void> => {
    if (!bridgeRef.current) {
      throw new Error('Not connected to Python engine');
    }

    try {
      await bridgeRef.current.sendRequest('stopProcess', {});
      setIsRunning(false);
      setIsPaused(false);
      setExecutionState('stopped');
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to stop process';
      setError(message);
      throw err;
    }
  }, [setExecutionState]);

  const pauseProcess = useCallback(async (): Promise<void> => {
    if (!bridgeRef.current) {
      throw new Error('Not connected to Python engine');
    }

    try {
      await bridgeRef.current.sendRequest('pauseProcess', {});
      setIsPaused(true);
      setExecutionState('paused');
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to pause process';
      setError(message);
      throw err;
    }
  }, [setExecutionState]);

  const resumeProcess = useCallback(async (): Promise<void> => {
    const bridge = bridgeRef.current;
    if (!bridge) {
      throw new Error('Not connected to Python engine');
    }

    try {
      await bridge.sendRequest('resumeProcess', {});
      setIsPaused(false);
      setExecutionState('running');
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to resume process';
      setError(message);
      throw err;
    }
  }, [setExecutionState]);

  const getActivities = useCallback(async (): Promise<unknown> => {
    try {
      const bridge = await ensureConnected();
      return await bridge.sendRequest('getActivities', {});
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to get activities';
      setError(message);
      throw err;
    }
  }, [ensureConnected]);

  const checkStatefulLibraries = useCallback(
    async (diagram: unknown): Promise<{ libraries: string[] }> => {
      if (!bridgeRef.current) {
        throw new Error('Not connected to Python engine');
      }

      try {
        return await bridgeRef.current.sendRequest('checkStatefulLibraries', { diagram });
      } catch (err) {
        const message = err instanceof Error ? err.message : 'Failed to check stateful libraries';
        setError(message);
        throw err;
      }
    },
    []
  );

  const setBreakpoint = useCallback(
    async (file: string, line: number, condition?: string): Promise<void> => {
      if (!bridgeRef.current) {
        throw new Error('Not connected to Python engine');
      }

      try {
        await bridgeRef.current.sendRequest('setBreakpoint', {
          file,
          line,
          condition,
        });
      } catch (err) {
        const message = err instanceof Error ? err.message : 'Failed to set breakpoint';
        setError(message);
        throw err;
      }
    },
    []
  );

  const removeBreakpoint = useCallback(
    async (id: string): Promise<void> => {
      if (!bridgeRef.current) {
        throw new Error('Not connected to Python engine');
      }

      try {
        await bridgeRef.current.sendRequest('removeBreakpoint', { breakpointId: id });
      } catch (err) {
        const message = err instanceof Error ? err.message : 'Failed to remove breakpoint';
        setError(message);
        throw err;
      }
    },
    []
  );

  const getVariables = useCallback(async (): Promise<unknown> => {
    if (!bridgeRef.current) {
      throw new Error('Not connected to Python engine');
    }

    try {
      return await bridgeRef.current.sendRequest('getVariables', {});
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to get variables';
      setError(message);
      throw err;
    }
  }, []);

  const getCallStack = useCallback(async (): Promise<unknown> => {
    if (!bridgeRef.current) {
      throw new Error('Not connected to Python engine');
    }

    try {
      return await bridgeRef.current.sendRequest('getCallStack', {});
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to get call stack';
      setError(message);
      throw err;
    }
  }, []);

  const evaluateExpression = useCallback(
    async (
      expression: string,
    ): Promise<{ ok: boolean; value?: unknown; type?: string; error?: string }> => {
      if (!bridgeRef.current) {
        throw new Error('Not connected to Python engine');
      }
      return bridgeRef.current.sendRequest('evaluateExpression', { expression });
    },
    [],
  );

  const getBreakpoints = useCallback(async (): Promise<unknown> => {
    if (!bridgeRef.current) {
      throw new Error('Not connected to Python engine');
    }

    try {
      return await bridgeRef.current.sendRequest('getBreakpoints', {});
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to get breakpoints';
      setError(message);
      throw err;
    }
  }, []);

  const stepOver = useCallback(async (): Promise<void> => {
    if (!bridgeRef.current) {
      throw new Error('Not connected to Python engine');
    }

    try {
      await bridgeRef.current.sendRequest('stepOver', {});
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to step over';
      setError(message);
      throw err;
    }
  }, []);

  const stepInto = useCallback(async (): Promise<void> => {
    if (!bridgeRef.current) {
      throw new Error('Not connected to Python engine');
    }

    try {
      await bridgeRef.current.sendRequest('stepInto', {});
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to step into';
      setError(message);
      throw err;
    }
  }, []);

  const stepOut = useCallback(async (): Promise<void> => {
    const bridge = bridgeRef.current;
    if (!bridge) {
      throw new Error('Not connected to Python engine');
    }

    try {
      await bridge.sendRequest('stepOut', {});
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to step out';
      setError(message);
      throw err;
    }
  }, []);

  const listCheckpoints = useCallback(async (): Promise<Array<Record<string, unknown>>> => {
    const bridge = bridgeRef.current;
    if (!bridge) {
      throw new Error('Not connected to Python engine');
    }

    try {
      const result = (await bridge.sendRequest('listCheckpoints', {})) as {
        ok: boolean;
        checkpoints?: Array<Record<string, unknown>>;
        error?: string;
      };
      if (!result.ok) {
        throw new Error(result.error || 'Failed to list checkpoints');
      }
      return result.checkpoints || [];
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Failed to list checkpoints';
      setError(message);
      throw err;
    }
  }, []);

  const rewindToCheckpoint = useCallback(
    async (
      checkpointId: string,
      variables?: Record<string, unknown>
    ): Promise<Record<string, unknown>> => {
      const bridge = bridgeRef.current;
      if (!bridge) {
        throw new Error('Not connected to Python engine');
      }

      try {
        const result = (await bridge.sendRequest('rewindToCheckpoint', {
          checkpoint_id: checkpointId,
          ...(variables ? { variables } : {}),
        })) as { ok: boolean; plan?: Record<string, unknown>; error?: string };
        if (!result.ok) {
          throw new Error(result.error || 'Rewind refused');
        }
        return result.plan || {};
      } catch (err) {
        const message = err instanceof Error ? err.message : 'Rewind failed';
        setError(message);
        throw err;
      }
    },
    []
  );

  const applyHotReload = useCallback(
    async (diagram: Record<string, unknown>): Promise<Record<string, unknown>> => {
      const bridge = bridgeRef.current;
      if (!bridge) {
        throw new Error('Not connected to Python engine');
      }

      try {
        const result = (await bridge.sendRequest('applyHotReload', {
          diagram,
        })) as {
          ok: boolean;
          summary?: Record<string, unknown>;
          error?: string;
          reasons?: string[];
        };
        if (!result.ok) {
          const detail = result.reasons?.length
            ? `${result.error}: ${result.reasons.join('; ')}`
            : result.error || 'Hot reload rejected';
          throw new Error(detail);
        }
        return result.summary || {};
      } catch (err) {
        const message = err instanceof Error ? err.message : 'Hot reload failed';
        setError(message);
        throw err;
      }
    },
    []
  );

  const packageActivity = useCallback(
    async (params: {
      diagram: Record<string, unknown>;
      libraryName: string;
      activityName: string;
      description?: string;
      version?: string;
      author?: string;
      inputs?: Array<{ name: string; type: string; default?: unknown }>;
      outputs?: string[];
      outDir?: string;
    }): Promise<{ path: string }> => {
      const bridge = await ensureConnected();
      return bridge.sendRequest<{ path: string }>('packageActivity', params);
    },
    [ensureConnected]
  );

  const generateCode = useCallback(
    async (diagram: Record<string, unknown>): Promise<{ code: string; sourcemap?: Record<number, string>; files?: Record<string, string> }> => {
      try {
        const bridge = await ensureConnected();
        const result = await bridge.sendRequest<{ code: string; language: string; sourcemap?: Record<number, string>; files?: Record<string, string> }>(
          'generateCode',
          { diagram }
        );
        return { code: result.code ?? '', sourcemap: result.sourcemap, files: result.files };
      } catch (err) {
        const message = err instanceof Error ? err.message : 'Failed to generate code';
        setError(message);
        throw err;
      }
    },
    [ensureConnected]
  );

  return useMemo(
    () => ({
      isConnected,
      bridgeState,
      bridgeStatus,
      capabilities,
      isRunning,
      isPaused,
      error,
      lastResult,
      connect,
      disconnect,
      runProcess,
      runDiagram,
      stopProcess,
      pauseProcess,
      resumeProcess,
      getActivities,
      checkStatefulLibraries,
      generateCode,
    packageActivity,
      setBreakpoint,
      removeBreakpoint,
      getBreakpoints,
      getVariables,
      getCallStack,
      evaluateExpression,
      stepOver,
      stepInto,
      stepOut,
      listCheckpoints,
      rewindToCheckpoint,
      applyHotReload,
      syncBreakpoints,
    }),
    [
      isConnected,
      bridgeState,
      bridgeStatus,
      capabilities,
      isRunning,
      isPaused,
      error,
      lastResult,
      connect,
      disconnect,
      runProcess,
      runDiagram,
      stopProcess,
      pauseProcess,
      resumeProcess,
      getActivities,
      checkStatefulLibraries,
      generateCode,
      setBreakpoint,
      removeBreakpoint,
      getBreakpoints,
      getVariables,
      getCallStack,
      evaluateExpression,
      stepOver,
      stepInto,
      stepOut,
      listCheckpoints,
      rewindToCheckpoint,
      applyHotReload,
      packageActivity,
      syncBreakpoints,
    ]
  );
};

export default useEngine;
