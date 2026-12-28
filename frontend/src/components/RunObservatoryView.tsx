import { useEffect, useMemo, useRef, useState } from 'react';
import { Activity, ArrowRightLeft, Clock, GitCompare, History, RefreshCw, Trash2 } from 'lucide-react';
import { api, fmtMs, fmtPct, fmtTime, fmtUsd } from '../api';
import { BenchmarkCharts, HistoryTrendChart } from './ChartsPanel';
import type {
  CrossRunDiffPayload, DiffCaseItem, DiffLine, EvaluatorOutcome, RunAnalytics,
  RunRecord, RunResultRecord, TargetSummaryMetrics,
} from '../types';

interface RunObservatoryViewProps {
  run: RunRecord | null;
  allRuns: RunRecord[];
  onOpenTrace: (traceId: string) => void;
  onRunDeleted: () => Promise<void>;
  onRunStarted: (run: RunRecord) => void;
  onRunUpdated: (run: RunRecord) => void;
  onSelectRun: (runId: string) => void;
}

type DiffFilter = 'all' | 'regressed' | 'improved' | 'changed' | 'unchanged';

const STATUS_LABELS = {
  pending: '排队中', running: '压测进行中', cancelled: '已中止', failed: '失败', completed: '已完成',
};

function isUncertain(ev: EvaluatorOutcome) {
  return ev.indeterminate || ev.status === 'error' || (ev.type === 'llm_judge' && ev.score == null);
}

function hasFailure(row: RunResultRecord) {
  return row.status !== 'ok' || (!row.eval_passed && (
    !row.evaluators.some(isUncertain) ||
    row.evaluators.some((ev) => ev.required && !ev.passed && !isUncertain(ev))
  ));
}

function renderDelta(
  diff: number | null,
  unit: string,
  lowerIsBetter: boolean,
  formatFn?: (v: number) => string,
) {
  if (diff === null || Math.abs(diff) < 0.0001) return null;
  const isGood = lowerIsBetter ? diff < 0 : diff > 0;
  const sign = diff > 0 ? '+' : '';
  const txt = formatFn ? formatFn(diff) : `${sign}${diff.toFixed(1)}${unit}`;
  return <span className={`num ${isGood ? 'delta-pos' : 'delta-neg'}`}>{txt}</span>;
}

const VERDICT_META: Record<DiffCaseItem['verdict'], { label: string; badge: string }> = {
  regressed: { label: '退化 Regressed', badge: 'badge-danger' },
  improved: { label: '提升 Improved', badge: 'badge-success' },
  changed: { label: '输出变动', badge: 'badge-tool' },
  unchanged: { label: '一致', badge: 'badge-neutral' },
};

export function RunObservatoryView({
  run,
  allRuns,
  onOpenTrace,
  onRunDeleted,
  onRunStarted,
  onRunUpdated,
  onSelectRun,
}: RunObservatoryViewProps) {
  const [subTab, setSubTab] = useState<'report' | 'results' | 'history'>('report');
  const [results, setResults] = useState<RunResultRecord[]>([]);
  const [diffFilter, setDiffFilter] = useState<DiffFilter>('all');
  const [compIndex, setCompIndex] = useState(0);
  const [compareIds, setCompareIds] = useState<string[]>([]);
  const [deleting, setDeleting] = useState(false);
  const [action, setAction] = useState<'cancel' | 'rerun' | null>(null);
  const [actionError, setActionError] = useState('');
  const [repeat, setRepeat] = useState(1);
  const [refreshing, setRefreshing] = useState(false);
  const [resultsError, setResultsError] = useState('');
  const lastFetch = useRef<{ id: string; status: RunRecord['status'] } | null>(null);
  const requestId = useRef(0);

  async function refreshResults(current: RunRecord) {
    const token = ++requestId.current;
    lastFetch.current = { id: current.id, status: current.status };
    setRefreshing(true);
    setResultsError('');
    try {
      const rows = await api.getRunResults(current.id);
      if (token === requestId.current) setResults(rows);
    } catch (err) {
      if (token === requestId.current) setResultsError(String(err));
    } finally {
      if (token === requestId.current) setRefreshing(false);
    }
  }

  useEffect(() => {
    if (!run) return;
    const previous = lastFetch.current;
    if (previous?.id === run.id) {
      if (previous.status === run.status || run.status === 'pending' || run.status === 'running') return;
    }
    void refreshResults(run);
  }, [run?.id, run?.status]);

  useEffect(() => {
    // Default select up to 3 completed runs for historical comparison
    const completed = allRuns.filter((r) => r.status === 'completed').slice(0, 3).map((r) => r.id);
    setCompareIds((prev) => (prev.length > 0 ? prev.filter((id) => allRuns.some((r) => r.id === id)) : completed));
  }, [allRuns]);

  const targetSummaries = useMemo<TargetSummaryMetrics[]>(() => {
    if (!run?.summary) return [];
    const order = run.targets.map((t) => t.id);
    return order
      .map((id) => run.summary?.[id])
      .filter((x): x is TargetSummaryMetrics => Boolean(x));
  }, [run]);

  const baselineSummary = useMemo(
    () => targetSummaries.find((s) => s.role === 'baseline') ?? targetSummaries[0] ?? null,
    [targetSummaries],
  );

  const comparisons = run?.diff?.comparisons ?? [];
  const activeComparison = comparisons[compIndex] ?? null;

  const filteredDiffItems = useMemo(() => {
    if (!activeComparison) return [];
    if (diffFilter === 'all') return activeComparison.items;
    return activeComparison.items.filter((item) => item.verdict === diffFilter);
  }, [activeComparison, diffFilter]);

  const handleDelete = async () => {
    if (!run) return;
    setDeleting(true);
    try {
      await api.deleteRun(run.id);
      await onRunDeleted();
    } catch (err) {
      setActionError(String(err));
    } finally {
      setDeleting(false);
    }
  };

  const handleAction = async (kind: 'cancel' | 'rerun') => {
    if (!run) return;
    setAction(kind);
    setActionError('');
    try {
      if (kind === 'cancel') {
        await api.cancelRun(run.id);
        onRunUpdated(await api.getRun(run.id));
      } else {
        onRunStarted(await api.rerunRegressed(run.id, { repeat }));
      }
    } catch (err) {
      setActionError(String(err));
    } finally {
      setAction(null);
    }
  };

  const toggleCompareRun = (id: string) => {
    setCompareIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  if (!run) {
    return (
      <div className="panel empty-state">
        <p style={{ margin: '0 0 8px', fontWeight: 600, color: 'var(--ink)' }}>尚无评测记录</p>
        <p style={{ margin: 0, fontSize: 13 }}>
          前往左侧「测试集与压测」选择示例测试集并点击「运行并发压测」，即可生成压测报表、退化 Diff 和 Trace 瀑布图。
        </p>
      </div>
    );
  }

  const pctDone = run.total_tasks > 0 ? Math.round((run.completed_tasks / run.total_tasks) * 100) : 0;
  const completedHistoryRuns = allRuns.filter((r) => r.status === 'completed');
  const live = run.status === 'running' || run.status === 'pending';
  const repeated = (run.repeat_count ?? 1) > 1;
  const canRerun = !live && (comparisons.some((c) => c.counts.regressed > 0) ||
    targetSummaries.some((s) => s.error_count > 0 || (s.case_count > 0 && s.eval_pass_rate < 1 && !s.judge_error_count)) ||
    results.some(hasFailure));

  return (
    <>
      <header className="page-header">
        <div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <h1 className="page-title">{run.suite_name}</h1>
            {run.label && <span className="badge badge-accent">{run.label}</span>}
            <span
              className={`badge ${
                run.status === 'completed'
                  ? 'badge-success'
                  : run.status === 'failed'
                    ? 'badge-danger'
                    : run.status === 'cancelled' ? 'badge-neutral' : 'badge-accent'
              }`}
            >
              {STATUS_LABELS[run.status]}
            </span>
          </div>
          <p className="page-subtitle num">
            Run ID: <span className="mono">{run.id.slice(0, 8)}</span> · 并发数 {run.concurrency} · 重复 ×{run.repeat_count ?? 1} · 创建于{' '}
            {fmtTime(run.created_at)}
            {run.finished_at ? ` · 结束于 ${fmtTime(run.finished_at)}` : ''}
            {run.status === 'cancelled' && ` · 已执行 ${run.completed_tasks}/${run.total_tasks}`}
          </p>
        </div>

        <div className="btn-group">
          {live ? (
            <button type="button" className="btn btn-sm btn-danger-ghost" disabled={!!action || deleting}
              onClick={() => handleAction('cancel')}>
              {action === 'cancel' ? '中止中…' : '中止压测'}
            </button>
          ) : (
            <>
              {canRerun && (
                <div className="btn-group">
                  <select className="select compact-select" aria-label="复测重复次数" value={repeat}
                    disabled={!!action} onChange={(e) => setRepeat(Number(e.target.value))}>
                    {[1, 3, 5].map((n) => <option key={n} value={n}>×{n}</option>)}
                  </select>
                  <button type="button" className="btn btn-primary btn-sm" disabled={!!action || deleting}
                    onClick={() => handleAction('rerun')}>
                    {action === 'rerun' ? '创建中…' : '复测退化用例'}
                  </button>
                </div>
              )}
              <div className="btn-group export-links">
                导出报告
                {(['markdown', 'json', 'csv'] as const).map((format) => (
                  <a key={format} className="btn btn-sm" href={api.getExportUrl(run.id, format)} download>
                    {format === 'markdown' ? 'MD' : format.toUpperCase()}
                  </a>
                ))}
              </div>
            </>
          )}
        </div>
        <div className="btn-group">
          <div className="filter-bar" role="tablist" aria-label="观测视图切换">
            <button
              type="button"
              role="tab"
              aria-selected={subTab === 'report'}
              className={`filter-pill ${subTab === 'report' ? 'active' : ''}`}
              onClick={() => setSubTab('report')}
            >
              <GitCompare size={13} /> 压测报表与 Diff
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={subTab === 'results'}
              className={`filter-pill ${subTab === 'results' ? 'active' : ''}`}
              onClick={() => setSubTab('results')}
            >
              <Activity size={13} /> 全部 Trace 明细 ({results.length})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={subTab === 'history'}
              className={`filter-pill ${subTab === 'history' ? 'active' : ''}`}
              onClick={() => setSubTab('history')}
            >
              <History size={13} /> 历史版本对比 ({completedHistoryRuns.length})
            </button>
          </div>
          <button
            type="button"
            className="btn btn-sm btn-danger-ghost"
            onClick={handleDelete}
            disabled={deleting || !!action}
            aria-label="删除此次运行记录"
          >
            <Trash2 size={14} />
          </button>
        </div>
      </header>

      {actionError && <div className="alert alert-error" role="alert">{actionError}</div>}
      {resultsError && <div className="alert alert-error" role="alert">Trace 明细加载失败，点击明细页的刷新按钮重试。{resultsError}</div>}
      {live && (
        <section className="panel">
          <div className="panel-body run-progress-bar">
            <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 13 }} role="status" aria-live="polite">
              <span>
                正在并发执行压测（并发数 {run.concurrency}）…
              </span>
              <span className="mono num">
                {run.completed_tasks} / {run.total_tasks} ({pctDone}%)
              </span>
            </div>
            <progress
              className="eval-progress"
              value={run.completed_tasks}
              max={Math.max(1, run.total_tasks)}
              aria-label="压测进度"
            />
          </div>
        </section>
      )}

      {run.status === 'failed' && run.error_message && (
        <div className="alert alert-error mono" style={{ whiteSpace: 'pre-wrap' }}>
          {run.error_message}
        </div>
      )}

      {subTab === 'report' && (
        <>
          {/* Section 1: Benchmark Summary Table */}
          <section className="panel">
            <div className="panel-header">
              <h2 className="panel-title">
                并发压测指标汇总
                <span className="badge badge-neutral">P50 / P95 / P99 仅计成功样本</span>
              </h2>
            </div>
            <div className="table-wrapper" tabIndex={0} role="region" aria-label="并发压测指标汇总表">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>目标 / 模型</th>
                    <th>评测通过率</th>
                    <th>请求成功率</th>
                    <th>Judge 均分</th>
                    <th>TTFT<br />P50 / P95 / P99</th>
                    <th>E2E 延迟<br />P50 / P95 / P99</th>
                    <th>耗时拆解<br />LLM / Tool</th>
                    <th>TPS<br />中位 / 聚合</th>
                    <th>Tokens (入 / 出)</th>
                    <th>预估成本</th>
                  </tr>
                </thead>
                <tbody>
                  {targetSummaries.length === 0 ? (
                    <tr>
                      <td colSpan={10} style={{ textAlign: 'center', color: 'var(--ink-muted)', padding: 24 }}>
                        {live ? '等待执行完成生成聚合指标…' : '本次运行没有聚合指标。'}
                      </td>
                    </tr>
                  ) : (
                    targetSummaries.map((s) => {
                      const isBase = baselineSummary && s.target_id === baselineSummary.target_id;
                      const passDiff =
                        !isBase && baselineSummary ? (s.eval_pass_rate - baselineSummary.eval_pass_rate) * 100 : null;
                      const ttftDiff =
                        !isBase && baselineSummary && s.ttft_p95_ms !== null && baselineSummary.ttft_p95_ms !== null
                          ? s.ttft_p95_ms - baselineSummary.ttft_p95_ms
                          : null;
                      const e2eDiff =
                        !isBase && baselineSummary && s.e2e_p95_ms !== null && baselineSummary.e2e_p95_ms !== null
                          ? s.e2e_p95_ms - baselineSummary.e2e_p95_ms
                          : null;

                      return (
                        <tr key={s.target_id}>
                          <th>
                            <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                              <span style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                                {s.target_id}
                                <span className={`badge ${s.role === 'baseline' ? 'badge-accent' : 'badge-tool'}`}>
                                  {s.role}
                                </span>
                              </span>
                              <span className="mono" style={{ fontSize: 11.5, color: 'var(--ink-muted)', fontWeight: 400 }}>
                                {s.model}
                              </span>
                            </div>
                          </th>
                          <td className="num">
                            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                              <strong style={{ color: s.eval_pass_rate < 0.8 ? 'var(--danger)' : 'var(--success)' }}>
                                {fmtPct(s.eval_pass_rate)}
                              </strong>
                              {renderDelta(passDiff, 'pp', false, (v) => `${v > 0 ? '+' : ''}${v.toFixed(1)}pp`)}
                            </div>
                            {repeated && (
                              <div className="metric-detail">
                                Pass@1 {fmtPct(s.pass_at_1)} / Pass@k {fmtPct(s.pass_at_k)}
                                <div className={s.flaky_case_count ? 'badge badge-warn' : ''}>
                                  抖动 {s.flaky_case_count ?? 0} 例
                                </div>
                              </div>
                            )}
                          </td>
                          <td className="num">
                            {fmtPct(s.request_success_rate)}
                            {s.error_count > 0 && (
                              <span className="badge badge-danger" style={{ marginLeft: 6 }}>
                                {s.error_count} err
                              </span>
                            )}
                          </td>
                          <td className="num">
                            {s.avg_judge_score !== null ? s.avg_judge_score.toFixed(2) : '—'}
                            {!!s.judge_error_count && (
                              <div><span className="badge badge-warn">Judge 异常 ×{s.judge_error_count}</span></div>
                            )}
                          </td>
                          <td className="num">
                            <div>
                              {fmtMs(s.ttft_p50_ms)} / <strong>{fmtMs(s.ttft_p95_ms)}</strong> / {fmtMs(s.ttft_p99_ms)}
                            </div>
                            {renderDelta(ttftDiff, 'ms', true, (v) => `${v > 0 ? '+' : ''}${Math.round(v)}ms P95`)}
                          </td>
                          <td className="num">
                            <div>
                              {fmtMs(s.e2e_p50_ms)} / <strong>{fmtMs(s.e2e_p95_ms)}</strong> / {fmtMs(s.e2e_p99_ms)}
                            </div>
                            {renderDelta(e2eDiff, 'ms', true, (v) => `${v > 0 ? '+' : ''}${Math.round(v)}ms P95`)}
                          </td>
                          <td className="num">
                            <div className="ratio-bar" role="img"
                              aria-label={`LLM ${fmtPct(s.llm_time_ratio)}，Tool ${fmtPct(s.tool_time_ratio)}`}>
                              <span style={{ width: fmtPct(s.llm_time_ratio ?? 0) }} />
                              <span style={{ width: fmtPct(s.tool_time_ratio ?? 0) }} />
                            </div>
                            {fmtMs(s.avg_llm_ms)} / {fmtMs(s.avg_tool_ms)}
                          </td>
                          <td className="num">
                            {s.tps_median !== null ? `${s.tps_median.toFixed(1)}` : '—'} /{' '}
                            <strong>{s.tps_aggregate.toFixed(1)}</strong> tok/s
                          </td>
                          <td className="num mono" style={{ fontSize: 12 }}>
                            {s.total_input_tokens} / {s.total_output_tokens}
                          </td>
                          <td className="num mono">{fmtUsd(s.total_cost_usd)}</td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            </div>
          </section>

          <BenchmarkCharts summaries={targetSummaries} />
          <AnalyticsPanels analytics={run.analytics} />

          {/* Section 2: Canary Regression Diff View */}
          <section className="panel">
            <div className="panel-header">
              <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                <h2 className="panel-title">
                  <ArrowRightLeft size={15} /> 金丝雀退化 Diff 对比
                </h2>
                {comparisons.length > 1 && (
                  <select
                    className="select"
                    style={{ width: 'auto', padding: '4px 8px', fontSize: 12.5 }}
                    value={compIndex}
                    onChange={(e) => setCompIndex(Number(e.target.value))}
                    aria-label="选择对比目标对"
                  >
                    {comparisons.map((c, idx) => (
                      <option key={c.canary_id} value={idx}>
                        {c.baseline_id} vs {c.canary_id}
                      </option>
                    ))}
                  </select>
                )}
                {activeComparison && (
                  <span className="mono" style={{ fontSize: 12, color: 'var(--ink-muted)' }}>
                    {activeComparison.baseline_id} ({activeComparison.baseline_model}) → {activeComparison.canary_id} (
                    {activeComparison.canary_model})
                  </span>
                )}
              </div>

              {activeComparison && (
                <div className="filter-bar">
                  {(
                    [
                      ['all', `全部 (${activeComparison.items.length})`],
                      ['regressed', `退化 (${activeComparison.counts.regressed})`],
                      ['improved', `提升 (${activeComparison.counts.improved})`],
                      ['changed', `变动 (${activeComparison.counts.changed})`],
                      ['unchanged', `一致 (${activeComparison.counts.unchanged})`],
                    ] as const
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      className={`filter-pill ${diffFilter === key ? 'active' : ''}`}
                      onClick={() => setDiffFilter(key)}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              )}
            </div>

            <div className="panel-body" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
              {!activeComparison ? (
                <div className="empty-state" style={{ padding: 20 }}>
                  {run.targets.length < 2
                    ? '本次运行仅包含 1 个模型目标；勾选 ≥2 个目标运行后即可自动生成金丝雀退化 Diff。'
                    : '压测完成后将在此呈现 Baseline vs Canary 退化 Diff。'}
                </div>
              ) : filteredDiffItems.length === 0 ? (
                <div className="empty-state" style={{ padding: 20 }}>
                  当前筛选条件下无用例。
                </div>
              ) : (
                filteredDiffItems.map((item) => (
                  <DiffCaseCard key={item.case_id} item={item} onOpenTrace={onOpenTrace}
                    baseLabel={activeComparison.baseline_id} headLabel={activeComparison.canary_id} />
                ))
              )}
            </div>
          </section>
        </>
      )}

      {subTab === 'results' && (
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">全量单用例结果与 Trace 入口</h2>
            <button type="button" className="btn btn-sm" disabled={refreshing} onClick={() => refreshResults(run)}>
              <RefreshCw size={13} /> {refreshing ? '刷新中…' : '刷新明细'}
            </button>
          </div>
          <div className="table-wrapper" tabIndex={0} role="region" aria-label="单用例结果明细表">
            <table className="data-table">
              <thead>
                <tr>
                  <th>用例 ID</th>
                  {repeated && <th>采样索引</th>}
                  <th>目标 / 模型</th>
                  <th>状态</th>
                  <th>校验结果</th>
                  <th>TTFT</th>
                  <th>E2E 延迟</th>
                  <th>LLM / Tool / 评测</th>
                  <th>TPS</th>
                  <th>Tokens</th>
                  <th>成本</th>
                  <th>链路</th>
                </tr>
              </thead>
              <tbody>
                {results.map((r) => (
                  <tr key={r.id}>
                    <th className="mono">{r.case_id}</th>
                    {repeated && <td className="mono num">{r.repeat_index ?? '—'}</td>}
                    <td>
                      <strong>{r.target_id}</strong>{' '}
                      <span className="mono" style={{ fontSize: 11.5, color: 'var(--ink-muted)' }}>
                        {r.model}
                      </span>
                    </td>
                    <td>
                      <span className={`badge ${r.status === 'ok' ? 'badge-success' : 'badge-danger'}`}>
                        {r.status}
                      </span>
                    </td>
                    <td>
                      {r.evaluators.some(isUncertain) ? (
                        <span className="badge badge-warn">Judge 异常</span>
                      ) : (
                        <span className={`badge ${r.eval_passed ? 'badge-success' : 'badge-danger'}`}>
                          {r.eval_passed ? 'PASS' : 'FAIL'}
                          {r.eval_score != null ? ` (${r.eval_score.toFixed(2)})` : ''}
                        </span>
                      )}
                    </td>
                    <td className="num mono">{fmtMs(r.ttft_ms)}</td>
                    <td className="num mono">{fmtMs(r.e2e_ms)}</td>
                    <td className="num mono">{fmtMs(r.llm_ms)} / {fmtMs(r.tool_ms)} / {fmtMs(r.eval_ms)}</td>
                    <td className="num mono">{r.tps !== null ? `${r.tps.toFixed(1)}` : '—'}</td>
                    <td className="num mono">
                      {r.input_tokens}/{r.output_tokens}
                    </td>
                    <td className="num mono">{fmtUsd(r.cost_usd)}</td>
                    <td>
                      <button type="button" className="btn btn-sm" onClick={() => onOpenTrace(r.trace_id)}>
                        <Clock size={13} /> 瀑布图
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {subTab === 'history' && (
        <>
        <HistoryTrendChart runs={completedHistoryRuns} />
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">SQLite 历史版本横向对比</h2>
            <span className="badge badge-neutral">勾选任意已完成 Run 对比演进趋势</span>
          </div>
          <div className="panel-body" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
              {completedHistoryRuns.map((hr) => (
                <label
                  key={hr.id}
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                    padding: '5px 10px',
                    borderRadius: 6,
                    border: '1px solid var(--border)',
                    background: compareIds.includes(hr.id) ? 'var(--accent-tint)' : 'var(--bg-surface)',
                    cursor: 'pointer',
                    fontSize: 12.5,
                  }}
                >
                  <input
                    type="checkbox"
                    checked={compareIds.includes(hr.id)}
                    onChange={() => toggleCompareRun(hr.id)}
                  />
                  <span>{hr.label || hr.suite_name}</span>
                  <span className="mono" style={{ fontSize: 11, color: 'var(--ink-muted)' }}>
                    {fmtTime(hr.created_at)}
                  </span>
                </label>
              ))}
            </div>

            <div className="table-wrapper" tabIndex={0} role="region" aria-label="历史版本横向对比表">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>历史 Run</th>
                    <th>时间 / 并发</th>
                    <th>目标模型</th>
                    <th>评测通过率</th>
                    <th>Judge 均分</th>
                    <th>TTFT P95</th>
                    <th>E2E P95</th>
                    <th>聚合 TPS</th>
                    <th>成本</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {completedHistoryRuns
                    .filter((hr) => compareIds.includes(hr.id))
                    .flatMap((hr) =>
                      Object.values(hr.summary ?? {}).map((s) => (
                        <tr key={`${hr.id}:${s.target_id}`}>
                          <th>
                            {hr.label || hr.suite_name}{' '}
                            <span className="mono" style={{ fontSize: 11, color: 'var(--ink-faint)' }}>
                              #{hr.id.slice(0, 6)}
                            </span>
                          </th>
                          <td className="num" style={{ fontSize: 12, color: 'var(--ink-muted)' }}>
                            {fmtTime(hr.created_at)} · c={hr.concurrency}
                          </td>
                          <td>
                            <strong>{s.target_id}</strong>{' '}
                            <span className="mono" style={{ fontSize: 11.5, color: 'var(--ink-muted)' }}>
                              {s.model}
                            </span>
                          </td>
                          <td className="num">
                            <strong>{fmtPct(s.eval_pass_rate)}</strong>
                          </td>
                          <td className="num">{s.avg_judge_score !== null ? s.avg_judge_score.toFixed(2) : '—'}</td>
                          <td className="num mono">{fmtMs(s.ttft_p95_ms)}</td>
                          <td className="num mono">{fmtMs(s.e2e_p95_ms)}</td>
                          <td className="num mono">{s.tps_aggregate.toFixed(1)} tok/s</td>
                          <td className="num mono">{fmtUsd(s.total_cost_usd)}</td>
                          <td>
                            <button
                              type="button"
                              className="btn btn-sm"
                              onClick={() => {
                                onSelectRun(hr.id);
                                setSubTab('report');
                              }}
                            >
                              打开详情
                            </button>
                          </td>
                        </tr>
                      )),
                    )}
                </tbody>
              </table>
            </div>
          </div>
        </section>
        <CrossRunPanel runs={completedHistoryRuns} onOpenTrace={onOpenTrace} />
        </>
      )}
    </>
  );
}

function DiffLines({ lines, label }: { lines: DiffLine[]; label: string }) {
  return (
    <div className="unified-diff" aria-label={label}>
      {lines.map((line, index) => (
        <div key={index} className={`diff-line ${line.type}`}>
          {line.type === 'del' ? '- ' : line.type === 'add' ? '+ ' : '  '}{line.text}
        </div>
      ))}
    </div>
  );
}

function DiffCaseCard({ item, baseLabel, headLabel, onOpenTrace }: {
  item: DiffCaseItem;
  baseLabel: string;
  headLabel: string;
  onOpenTrace: (id: string) => void;
}) {
  const meta = VERDICT_META[item.verdict];
  const { deltas } = item;
  return (
    <article className={`diff-card verdict-${item.verdict}`}>
      <div className="diff-card-header">
        <div className="btn-group">
          <strong className="mono">{item.case_id}</strong>
          <span className={`badge ${meta.badge}`}>{meta.label}</span>
          {item.indeterminate && <span className="badge badge-warn">Judge 异常</span>}
          {!item.indeterminate && deltas.pass_rate != null && deltas.pass_rate !== 0 && (
            <span className="metric-detail">通过率 {renderDelta(deltas.pass_rate * 100, 'pp', false)}</span>
          )}
          {deltas.e2e_ms !== null && Math.abs(deltas.e2e_ms) >= 0.5 && (
            <span className="metric-detail">
              E2E {renderDelta(deltas.e2e_ms, 'ms', true, (v) => `${v > 0 ? '+' : ''}${Math.round(v)}ms`)}
            </span>
          )}
          {deltas.judge_score !== null && Math.abs(deltas.judge_score) >= 0.005 && (
            <span className="metric-detail">
              Judge {renderDelta(deltas.judge_score, '', false, (v) => `${v > 0 ? '+' : ''}${v.toFixed(2)}`)}
            </span>
          )}
        </div>
        <div className="btn-group">
          <button type="button" className="btn btn-sm" onClick={() => onOpenTrace(item.baseline.trace_id)}>
            <Clock size={13} /> 基线 Trace
          </button>
          <button type="button" className="btn btn-sm" onClick={() => onOpenTrace(item.canary.trace_id)}>
            <Clock size={13} /> 对比 Trace
          </button>
        </div>
      </div>
      <div className="diff-split">
        {(['baseline', 'canary'] as const).map((key) => {
          const side = item[key];
          const uncertain = side.indeterminate || side.evaluators.some(isUncertain);
          const repeated = (side.repeat_count ?? 1) > 1;
          return (
            <div className="diff-col" key={key}>
              <div className="diff-col-head">
                <div className="btn-group">
                  <strong>{key === 'baseline' ? baseLabel : headLabel}</strong>
                  {uncertain && <span className="badge badge-warn">Judge 异常</span>}
                  {repeated ? (
                    <span className="badge badge-neutral num">{side.pass_count}/{side.repeat_count} PASS</span>
                  ) : !uncertain && (
                    <span className={`badge ${side.eval_passed ? 'badge-success' : 'badge-danger'}`}>
                      {side.eval_passed ? 'PASS' : 'FAIL'}
                    </span>
                  )}
                  {side.flaky && <span className="badge badge-warn">Flaky 抖动</span>}
                </div>
                <span className="mono num metric-detail">
                  TTFT {fmtMs(side.ttft_ms)} · E2E {fmtMs(side.e2e_ms)} · {side.tps != null ? `${side.tps.toFixed(0)} tok/s` : '—'}
                </span>
              </div>
              <pre className="output-pre">{side.output_text || '(空输出)'}</pre>
              <div className="eval-list">
                {side.evaluators.map((ev, idx) => (
                  <div className="eval-row" key={idx}>
                    {isUncertain(ev) ? (
                      <span className="badge badge-warn">{ev.type} 异常</span>
                    ) : (
                      <span className={`badge ${ev.passed ? 'badge-success' : 'badge-danger'} mono`}>
                        {ev.type} {ev.type === 'llm_judge' ? ev.score?.toFixed(2) : ev.passed ? '✓' : '✗'}
                      </span>
                    )}
                    <span>{ev.reason}</span>
                  </div>
                ))}
              </div>
            </div>
          );
        })}
      </div>
      {item.verdict !== 'unchanged' && item.diff_lines.length > 0 && (
        <DiffLines lines={item.diff_lines} label="行级输出差异" />
      )}
    </article>
  );
}

function AnalyticsPanels({ analytics }: { analytics: RunAnalytics | null | undefined }) {
  const tools = analytics?.tool_leaderboard ?? [];
  const tags = analytics?.tag_breakdown ?? [];
  return (
    <div className="analytics-grid">
      <section className="panel">
        <div className="panel-header">
          <h2 className="panel-title">Agent 工具瓶颈榜</h2>
          <span className="badge badge-neutral">按总耗时排序</span>
        </div>
        {tools.length === 0 ? <div className="panel-body metric-detail">暂无工具调用数据</div> : (
          <div className="table-wrapper" tabIndex={0} role="region" aria-label="工具耗时与调用统计">
            <table className="data-table num">
              <thead>
                <tr>
                  <th>工具</th><th>调用次数</th><th>失败率</th><th>P50 / P95 / P99</th>
                  <th>单 Trace<br />最高调用数</th><th>总耗时占比</th>
                </tr>
              </thead>
              <tbody>
                {tools.map((tool) => (
                  <tr key={tool.tool_name}>
                    <th scope="row" className="mono">{tool.tool_name}</th>
                    <td>{tool.call_count}</td>
                    <td className={tool.error_count ? 'delta-neg' : ''}>{fmtPct(tool.error_rate)}</td>
                    <td>{fmtMs(tool.p50_ms)} / {fmtMs(tool.p95_ms)} / {fmtMs(tool.p99_ms)}</td>
                    <td>{tool.max_calls_per_trace}</td>
                    <td>
                      {fmtMs(tool.total_ms)} · {tool.time_share_pct.toFixed(1)}%
                      <progress className="eval-progress" value={tool.time_share_pct} max={100}
                        aria-label={`${tool.tool_name} 总耗时占比`} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      <section className="panel">
        <div className="panel-header">
          <h2 className="panel-title">Tag 能力维度退化分析</h2>
          <span className="badge badge-neutral num">{tags.length} 个标签</span>
        </div>
        {tags.length === 0 ? <div className="panel-body metric-detail">暂无标签数据</div> : (
          <div className="table-wrapper" tabIndex={0} role="region" aria-label="各标签的目标评测表现">
            <table className="data-table num">
              <thead>
                <tr>
                  <th>Tag</th><th>目标</th><th>用例数</th><th>通过率</th><th>Judge 均分</th><th>退化数</th>
                </tr>
              </thead>
              <tbody>
                {tags.flatMap(({ tag, targets }) => Object.entries(targets).map(([id, stats]) => (
                  <tr key={JSON.stringify([tag, id])}>
                    <th scope="row">{tag}</th>
                    <td className="mono">{id}</td>
                    <td>{stats.case_count}</td>
                    <td>{stats.case_count ? fmtPct(stats.pass_rate) : '—'}</td>
                    <td>{stats.avg_judge_score?.toFixed(2) ?? '—'}</td>
                    <td className={stats.regressed_count ? 'delta-neg' : ''}>{stats.regressed_count}</td>
                  </tr>
                )))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}

type RunSelection = { runId: string; targetId: string };

function selectTarget(run?: RunRecord): RunSelection {
  return { runId: run?.id ?? '', targetId: run?.targets[0]?.id ?? '' };
}

function CrossRunPanel({ runs, onOpenTrace }: { runs: RunRecord[]; onOpenTrace: (id: string) => void }) {
  const [base, setBase] = useState(() => selectTarget(runs[1]));
  const [head, setHead] = useState(() => selectTarget(runs[0]));
  const [diff, setDiff] = useState<CrossRunDiffPayload | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const compare = async () => {
    setBusy(true);
    setDiff(null);
    setError('');
    try {
      setDiff(await api.compareCases({
        base_run_id: base.runId,
        base_target_id: base.targetId,
        head_run_id: head.runId,
        head_target_id: head.targetId,
      }));
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  };

  function controls(label: string, value: RunSelection, onChange: (value: RunSelection) => void) {
    const selected = runs.find((r) => r.id === value.runId);
    const update = (next: RunSelection) => {
      setDiff(null);
      setError('');
      onChange(next);
    };
    return (
      <div className="compare-fields">
        <label>{label} Run
          <select className="select" value={value.runId} disabled={busy}
            onChange={(e) => update(selectTarget(runs.find((r) => r.id === e.target.value)))}>
            <option value="" disabled>选择运行记录</option>
            {runs.map((r) => (
              <option key={r.id} value={r.id}>
                {r.label || r.suite_name} · {fmtTime(r.created_at)} · #{r.id.slice(0, 6)}
              </option>
            ))}
          </select>
        </label>
        <label>{label}目标
          <select className="select" value={value.targetId} disabled={busy || !selected}
            onChange={(e) => update({ ...value, targetId: e.target.value })}>
            {selected?.targets.map((t) => <option key={t.id} value={t.id}>{t.id} · {t.model}</option>)}
          </select>
        </label>
      </div>
    );
  }

  return (
    <section className="panel">
      <div className="panel-header">
        <h2 className="panel-title">跨 Run 逐用例回归 &amp; Prompt 快照 Diff</h2>
        <button type="button" className="btn btn-primary btn-sm" onClick={compare}
          disabled={busy || !base.targetId || !head.targetId || base.runId === head.runId}>
          <GitCompare size={14} /> {busy ? '对比中…' : '对比用例'}
        </button>
      </div>
      <div className="panel-body comparison-body">
        {runs.length < 2 ? (
          <div className="metric-detail">至少需要两次已完成的运行才能进行跨 Run 对比。</div>
        ) : (
          <div className="analytics-grid">
            {controls('基线', base, setBase)}
            {controls('对比', head, setHead)}
          </div>
        )}
        {base.runId && base.runId === head.runId && (
          <span className="metric-detail">请选择两次不同的运行。</span>
        )}
        {error && <div role="alert" className="alert alert-error">{error}</div>}
        {diff && (
          <>
            <h3 className="panel-title">
              Prompt / 推理参数漂移 Diff
              <span className={`badge ${diff.prompt_diff.changed ? 'badge-warn' : 'badge-neutral'}`}>
                {diff.prompt_diff.changed ? '已变更' : '无变化'}
              </span>
            </h3>
            {diff.prompt_diff.changed && (
              <DiffLines lines={diff.prompt_diff.diff_lines} label="Prompt 与推理参数行级差异" />
            )}
            <h3 className="panel-title">
              逐用例回归 Diff
              <span className="badge badge-neutral num">
                共 {diff.items.length} · 退化 {diff.counts.regressed} · 提升 {diff.counts.improved}
                {' '}· 变动 {diff.counts.changed} · 一致 {diff.counts.unchanged}
              </span>
            </h3>
            {!diff.items.length && <span className="metric-detail">两个目标没有相同 ID 的用例。</span>}
            {diff.items.map((item) => (
              <DiffCaseCard key={item.case_id} item={item} onOpenTrace={onOpenTrace}
                baseLabel={`#${diff.base_run_id.slice(0, 6)} · ${diff.base_target_id}`}
                headLabel={`#${diff.head_run_id.slice(0, 6)} · ${diff.head_target_id}`} />
            ))}
          </>
        )}
      </div>
    </section>
  );
}
