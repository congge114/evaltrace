import { useCallback, useEffect, useState } from 'react';
import { Moon, RefreshCw, Sun } from 'lucide-react';
import { api, fmtTime } from './api';
import { RunObservatoryView } from './components/RunObservatoryView';
import { SuitesView } from './components/SuitesView';
import { CommandPalette, pages, type Page } from './components/CommandPalette';
import { PlaygroundView } from './components/PlaygroundView';
import { TraceExplorerView } from './components/TraceExplorerView';
import { TraceDialog } from './components/TraceDialog';
import type { RunRecord, SuiteRecord } from './types';

export default function App() {
  const [activePage, setActivePage] = useState<Page>('suites');
  const [theme, setTheme] = useState<'light' | 'dark'>(() => {
    const saved = localStorage.getItem('evaltrace.theme');
    if (saved === 'dark' || saved === 'light') return saved;
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  });
  const [ingesting, setIngesting] = useState(false);
  const [demo, setDemo] = useState<{ count: number; version: number } | null>(null);
  const [suiteVersion, setSuiteVersion] = useState(0);
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem('evaltrace.theme', theme);
  }, [theme]);
  const toggleTheme = () => setTheme(t => t === 'dark' ? 'light' : 'dark');
  const [suites, setSuites] = useState<SuiteRecord[]>([]);
  const [selectedSuiteId, setSelectedSuiteId] = useState<string | null>(null);
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [activeTraceId, setActiveTraceId] = useState<string | null>(null);
  const [refreshVersion, setRefreshVersion] = useState(0);
  const [globalError, setGlobalError] = useState<string | null>(null);

  const loadSuites = useCallback(async (preferId?: string) => {
    const list = await api.listSuites();
    setSuites(list);
    setSelectedSuiteId((prev) => {
      if (preferId && list.some((s) => s.id === preferId)) return preferId;
      if (prev && list.some((s) => s.id === prev)) return prev;
      return list[0]?.id ?? null;
    });
  }, []);

  const loadRuns = useCallback(async (preferRunId?: string) => {
    const list = await api.listRuns();
    setRuns(list);
    setSelectedRunId((prev) => {
      if (preferRunId && list.some((r) => r.id === preferRunId)) return preferRunId;
      if (prev && list.some((r) => r.id === prev)) return prev;
      return list[0]?.id ?? null;
    });
  }, []);

  useEffect(() => {
    Promise.all([loadSuites(), loadRuns()]).catch((err) => {
      setGlobalError(err instanceof Error ? err.message : '无法连接后端服务（默认端口 8000）');
    });
  }, [loadSuites, loadRuns]);

  const activeRun = runs.find((r) => r.id === selectedRunId) ?? null;

  const liveRunId = activeRun?.status === 'pending' || activeRun?.status === 'running' ? activeRun.id : null;

  const updateLiveRun = useCallback((next: RunRecord) => {
    setRuns((prev) => prev.map((r) => {
      if (r.id !== next.id || (r.status !== 'pending' && r.status !== 'running')) return r;
      if (next.status === 'pending' && r.status === 'running') return r;
      if (next.status === 'running' && next.completed_tasks < r.completed_tasks) return r;
      return next;
    }));
  }, []);

  useEffect(() => {
    if (!liveRunId) return;
    const id = liveRunId;
    let disposed = false;
    let source: EventSource | undefined;
    let timer: number | undefined;
    let retries = 0;

    function retry() {
      source?.close();
      if (disposed) return;
      if (retries >= 5) {
        setGlobalError('进度连接已断开，请刷新运行列表以重新连接。');
        return;
      }
      timer = window.setTimeout(syncAndConnect, 1000 * 2 ** retries++);
    }

    async function syncAndConnect() {
      try {
        const latest = await api.getRun(id);
        if (disposed) return;
        updateLiveRun(latest);
        if (latest.status !== 'pending' && latest.status !== 'running') return;
      } catch {
        if (disposed) return;
        retry();
        return;
      }
      connect();
    }

    function connect() {
      const es = new EventSource(`/api/runs/${id}/events`);
      source = es;
      es.onmessage = (evt) => {
        if (disposed || es !== source) return;
        try {
          const msg = JSON.parse(evt.data);
          if (msg.type === 'progress' && Number.isFinite(msg.completed_tasks)) {
            retries = 0;
            setRuns((prev) => prev.map((r) =>
              r.id === id && (r.status === 'pending' || r.status === 'running')
                ? { ...r, status: 'running', completed_tasks: Math.max(r.completed_tasks, msg.completed_tasks) }
                : r,
            ));
          } else if (['completed', 'failed', 'cancelled'].includes(msg.type)) {
            es.close();
            source = undefined;
            void syncAndConnect();
          }
        } catch {
          // Ignore keepalive or malformed frames.
        }
      };
      es.onerror = () => {
        if (es !== source) return;
        es.close();
        source = undefined;
        retry();
      };
    }

    connect();
    return () => {
      disposed = true;
      window.clearTimeout(timer);
      source?.close();
    };
  }, [liveRunId, updateLiveRun, refreshVersion]);

  function navigate(page: Page, id?: string) {
    setActiveTraceId(null);
    if (page === 'suites' && id) {
      setSelectedSuiteId(id);
      setSuiteVersion(v => v + 1);
    }
    if (page === 'observatory' && id) setSelectedRunId(id);
    if (page !== 'traces') setDemo(null);
    setActivePage(page);
  }

  async function ingest() {
    if (ingesting) return;
    setIngesting(true);
    setGlobalError(null);
    try {
      const { ingested } = await api.demoIngestTraces();
      setDemo(prev => ({ count: ingested, version: (prev?.version ?? 0) + 1 }));
      navigate('traces');
    } catch (err) {
      setGlobalError(String(err));
    } finally {
      setIngesting(false);
    }
  }

  const onPromoted = (suite: SuiteRecord) => loadSuites(suite.id);

  const handleRunStarted = (run: RunRecord) => {
    setRuns((prev) => [run, ...prev]);
    setSelectedRunId(run.id);
    setActivePage('observatory');
  };

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-title">
            <span className="brand-mark">ET</span>
            <span>EvalTrace</span>
          </div>
          <span className="brand-tag mono">v1.0</span>
        </div>

        <div className="sidebar-actions">
          <button className="btn" onClick={toggleTheme}>
            {theme === 'dark' ? <Sun size={14} /> : <Moon size={14} />}
            {theme === 'dark' ? '浅色' : '深色'}
          </button>
          <CommandPalette suites={suites} runs={runs} onNavigate={navigate} toggleTheme={toggleTheme}
            onIngest={ingest} ingesting={ingesting} />
        </div>
        <nav className="nav-group" aria-label="主导航">
          {pages.map(({ id, label, icon: Icon }) => (
            <button key={id} type="button" className="nav-btn"
              aria-current={activePage === id ? 'page' : undefined} onClick={() => navigate(id)}>
              <Icon size={16} /> {label}
            </button>
          ))}
        </nav>

        <div className="sidebar-section-header">
          <span>历史压测记录 ({runs.length})</span>
          <button
            type="button"
            className="btn btn-sm"
            style={{ padding: '2px 6px' }}
            onClick={() => {
              setGlobalError(null);
              setRefreshVersion((v) => v + 1);
              loadRuns().catch((err) => setGlobalError(String(err)));
            }}
            aria-label="刷新运行列表"
          >
            <RefreshCw size={12} />
          </button>
        </div>

        <div className="run-history-list">
          {runs.length === 0 ? (
            <div style={{ padding: '8px 6px', fontSize: 12, color: 'var(--ink-faint)' }}>
              暂无记录。可在右侧直接运行内置示例测试集。
            </div>
          ) : (
            runs.map((r) => {
              const regressedCount = (r.diff?.comparisons ?? []).reduce(
                (acc, c) => acc + c.counts.regressed,
                0,
              );
              return (
                <button
                  key={r.id}
                  type="button"
                  className={`run-rail-item ${activePage === 'observatory' && r.id === selectedRunId ? 'active' : ''}`}
                  onClick={() => {
                    setSelectedRunId(r.id);
                    setActivePage('observatory');
                  }}
                >
                  <div className="run-rail-top">
                    <span style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                      <span className={`status-dot ${r.status}`} />
                      <span className="run-rail-name">{r.label || r.suite_name}</span>
                    </span>
                    {r.status === 'cancelled' && <span className="badge badge-neutral">已中止</span>}
                    {regressedCount > 0 && (
                      <span className="badge badge-danger num" style={{ fontSize: 10.5, padding: '0 5px' }}>
                        -{regressedCount}
                      </span>
                    )}
                  </div>
                  <div className="run-rail-meta num">
                    <span>{fmtTime(r.created_at)}</span>
                    <span className="mono">
                      {r.completed_tasks}/{r.total_tasks}
                    </span>
                  </div>
                </button>
              );
            })
          )}
        </div>
      </aside>

      <main className="workspace">
        {globalError && (
          <div className="alert alert-error" role="alert">
            {globalError}
          </div>
        )}

        {activePage === 'suites' ? (
          <SuitesView key={suiteVersion}
            suites={suites}
            selectedSuiteId={selectedSuiteId}
            onSelectSuite={setSelectedSuiteId}
            onSuitesChanged={loadSuites}
            onRunStarted={handleRunStarted}
          />
        ) : activePage === 'arena' ? (
          <PlaygroundView suites={suites} selectedSuiteId={selectedSuiteId}
            onOpenTrace={setActiveTraceId} onPromoted={onPromoted} />
        ) : activePage === 'traces' ? (
          <TraceExplorerView key={demo?.version} ingested={demo?.count ?? null}
            onOpenTrace={setActiveTraceId} onIngest={ingest} ingesting={ingesting} />
        ) : (
          <RunObservatoryView
            key={selectedRunId}
            run={activeRun}
            allRuns={runs}
            onOpenTrace={setActiveTraceId}
            onRunStarted={handleRunStarted}
            onRunUpdated={updateLiveRun}
            onRunDeleted={() => loadRuns()}
            onSelectRun={(id) => setSelectedRunId(id)}
          />
        )}
      </main>

      <TraceDialog suites={suites} onPromoted={onPromoted} traceId={activeTraceId} onClose={() => setActiveTraceId(null)} />
    </div>
  );
}
