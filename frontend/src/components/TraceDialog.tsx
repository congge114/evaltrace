import { useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, X } from 'lucide-react';
import { api, fmtMs, fmtUsd } from '../api';
import type { SpanRecord, SuiteRecord, TraceDetail } from '../types';

interface TraceDialogProps {
  traceId: string | null;
  onClose: () => void;
  suites: SuiteRecord[];
  onPromoted?: (suite: SuiteRecord) => Promise<void>;
}

interface TreeSpan {
  span: SpanRecord;
  depth: number;
}

function buildSpanTree(spans: SpanRecord[]): TreeSpan[] {
  const byParent = new Map<string | null, SpanRecord[]>();
  for (const sp of spans) {
    const key = sp.parent_span_id ?? null;
    const list = byParent.get(key) ?? [];
    list.push(sp);
    byParent.set(key, list);
  }
  for (const list of byParent.values()) {
    list.sort((a, b) => a.start_ms - b.start_ms);
  }

  const ordered: TreeSpan[] = [];
  const visited = new Set<string>();

  const walk = (parentId: string | null, depth: number) => {
    for (const sp of byParent.get(parentId) ?? []) {
      if (visited.has(sp.id)) continue;
      visited.add(sp.id);
      ordered.push({ span: sp, depth });
      walk(sp.id, depth + 1);
    }
  };
  walk(null, 0);

  // Append any orphan spans defensively
  for (const sp of spans) {
    if (!visited.has(sp.id)) {
      ordered.push({ span: sp, depth: 1 });
    }
  }
  return ordered;
}

const KIND_BADGE: Record<SpanRecord['kind'], { label: string; cls: string }> = {
  root: { label: 'ROOT', cls: 'badge-neutral' },
  llm: { label: 'LLM', cls: 'badge-accent' },
  tool: { label: 'TOOL', cls: 'badge-tool' },
  evaluator: { label: 'EVAL', cls: 'badge-judge' },
};

function PromotionForm({ traceId, suites, onPromoted }: Omit<TraceDialogProps, 'onClose'>) {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!traceId || busy) return;
    const data = new FormData(event.currentTarget);
    setBusy(true);
    setMessage('');
    setError('');
    try {
      const { suite, added_case } = await api.promoteTraceToCase(traceId, {
        suite_id: String(data.get('suite_id')),
        case_id: String(data.get('case_id')).trim() || undefined,
        include_mock_tools: data.has('tools'),
        add_json_schema: data.has('schema'),
        judge_rubric: String(data.get('rubric')).trim() || undefined,
      });
      setMessage(`已将回归用例 ${added_case.id} 写入「${suite.name}」`);
      await onPromoted?.(suite);
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="promotion-form" onSubmit={submit}>
      {suites.length ? <div className="btn-group">
        <select className="select compact-select" aria-label="目标测试集" name="suite_id" required>
          {suites.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
        </select>
        <input className="input" aria-label="自定义 case_id" name="case_id" placeholder="case_id（自动生成）" />
        <label><input type="checkbox" name="tools" defaultChecked /> 提取 Mock 工具</label>
        <label><input type="checkbox" name="schema" /> 生成 JSON Schema</label>
        <input className="input" aria-label="Judge Rubric" name="rubric" placeholder="Judge Rubric（可选）" />
        <button className="btn btn-sm btn-primary" disabled={busy}>{busy ? '写入中…' : '写入测试集'}</button>
      </div> : '请先在测试集页面创建或导入测试集。'}
      {message && <div role="status" className="delta-pos">{message}</div>}
      {error && <div role="alert" className="delta-neg">{error}</div>}
    </form>
  );
}

export function TraceDialog({ traceId, onClose, suites, onPromoted }: TraceDialogProps) {
  const [promoting, setPromoting] = useState(false);
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const [trace, setTrace] = useState<TraceDetail | null>(null);
  const [selectedSpanId, setSelectedSpanId] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Sync native <dialog> showModal / close lifecycle + Safari light-dismiss fallback
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (traceId) {
      if (!dialog.open) {
        dialog.showModal();
      }
    } else if (dialog.open) {
      dialog.close();
    }
  }, [traceId]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    const handleNativeClose = () => {
      dialog.returnValue = '';
      onClose();
    };
    dialog.addEventListener('close', handleNativeClose);

    // Fallback for browsers without native dialog closedby="any" (e.g. Safari)
    let pressedOutside = false;
    const isOutside = (e: PointerEvent) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    const onPointerDown = (e: PointerEvent) => {
      if (!('closedBy' in HTMLDialogElement.prototype)) {
        pressedOutside = isOutside(e);
      }
    };
    const onPointerUp = (e: PointerEvent) => {
      if (!('closedBy' in HTMLDialogElement.prototype) && pressedOutside && isOutside(e)) {
        dialog.close();
      }
      pressedOutside = false;
    };

    dialog.addEventListener('pointerdown', onPointerDown);
    dialog.addEventListener('pointerup', onPointerUp);
    return () => {
      dialog.removeEventListener('close', handleNativeClose);
      dialog.removeEventListener('pointerdown', onPointerDown);
      dialog.removeEventListener('pointerup', onPointerUp);
    };
  }, [onClose]);

  useEffect(() => {
    setPromoting(false);
    setTrace(null);
    if (!traceId) {
      setSelectedSpanId(null);
      return;
    }
    let active = true;
    setLoading(true);
    setError(null);
    api
      .getTrace(traceId)
      .then((data) => {
        if (!active) return;
        setTrace(data);
        setSelectedSpanId(data.spans[0]?.id ?? null);
      })
      .catch((err) => { if (active) setError(err instanceof Error ? err.message : String(err)); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [traceId]);

  const treeSpans = useMemo(() => buildSpanTree(trace?.spans ?? []), [trace]);
  const selectedSpan = useMemo(
    () => trace?.spans.find((s) => s.id === selectedSpanId) ?? trace?.spans[0] ?? null,
    [trace, selectedSpanId],
  );

  const totalMs = Math.max(1, trace?.total_duration_ms ?? 1);

  return (
    <dialog
      ref={dialogRef}
      className="trace-dialog"
      aria-labelledby="trace-dialog-title"
      {...({ closedby: 'any' } as Record<string, string>)}
    >
      <div className="trace-dialog-head">
        <div>
          <h1 id="trace-dialog-title" className="trace-dialog-title">
            链路追踪瀑布流（Trace Waterfall）
            {trace?.source && <span className="badge badge-accent">{trace.source.toUpperCase()}</span>}
            {trace?.result && (
              <span className="badge badge-neutral mono">
                {trace.result.target_id} / {trace.result.case_id}
              </span>
            )}
          </h1>
          {trace?.result && (
            <div className="mono num" style={{ fontSize: 12, color: 'var(--ink-muted)', marginTop: 3 }}>
              Trace: {trace.trace_id.slice(0, 12)} · 模型 {trace.result.model} · 总耗时 {fmtMs(trace.total_duration_ms)} ·
              Tokens {trace.result.input_tokens}/{trace.result.output_tokens} · 成本 {fmtUsd(trace.result.cost_usd)}
            </div>
          )}
        </div>
        <div className="btn-group">
        <button type="button" className="btn btn-sm btn-primary" disabled={!trace}
          aria-expanded={promoting} onClick={() => setPromoting(value => !value)}>
          {promoting ? '收起表单' : '转为回归用例'}
        </button>
        <button
          type="button"
          className="btn btn-sm"
          onClick={() => dialogRef.current?.close()}
          aria-label="关闭链路追踪"
          autoFocus
        >
          <X size={15} /> 关闭
        </button>
        </div>
      </div>
      {promoting && traceId && <PromotionForm key={traceId} traceId={traceId} suites={suites} onPromoted={onPromoted} />}

      {loading && <div className="empty-state">正在加载 Trace Span 数据…</div>}
      {error && (
        <div className="panel-body">
          <div className="alert alert-error">{error}</div>
        </div>
      )}

      {!loading && !error && trace && (
        <div className="trace-layout">
          <div className="waterfall-pane">
            <div className="waterfall-ruler mono num">
              <span>调用层级（Span）</span>
              <div className="ruler-ticks">
                <span>0ms</span>
                <span>{fmtMs(totalMs * 0.25)}</span>
                <span>{fmtMs(totalMs * 0.5)}</span>
                <span>{fmtMs(totalMs * 0.75)}</span>
                <span>{fmtMs(totalMs)}</span>
              </div>
              <span style={{ textAlign: 'right' }}>耗时</span>
            </div>

            {treeSpans.map(({ span, depth }) => {
              const leftPct = Math.max(0, Math.min(99, (span.start_ms / totalMs) * 100));
              const widthPct = Math.max(1.2, Math.min(100 - leftPct, (span.duration_ms / totalMs) * 100));
              const ttftRelPct =
                span.kind === 'llm' && span.ttft_ms !== null && span.duration_ms > 0
                  ? Math.min(100, (span.ttft_ms / span.duration_ms) * 100)
                  : null;
              const badge = KIND_BADGE[span.kind] ?? { label: span.kind, cls: 'badge-neutral' };

              return (
                <button
                  key={span.id}
                  type="button"
                  className={`span-row ${selectedSpan?.id === span.id ? 'selected' : ''}`}
                  onClick={() => setSelectedSpanId(span.id)}
                >
                  <div className="span-label" style={{ paddingInlineStart: depth * 16 }}>
                    <span className={`badge ${badge.cls} mono`} style={{ fontSize: 10, padding: '1px 5px' }}>
                      {badge.label}
                    </span>
                    <span className="span-name mono" title={span.name}>
                      {span.name}
                    </span>
                    {span.status === 'error' && <AlertTriangle size={13} color="var(--danger)" />}
                  </div>

                  <div className="span-track" aria-hidden="true">
                    <div
                      className={`span-bar kind-${span.kind} ${span.status === 'error' ? 'is-error' : ''}`}
                      style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
                    >
                      {ttftRelPct !== null && (
                        <span
                          className="ttft-tick"
                          style={{ left: `${ttftRelPct}%` }}
                          title={`TTFT: ${fmtMs(span.ttft_ms)}`}
                        />
                      )}
                    </div>
                  </div>

                  <span className="mono num" style={{ textAlign: 'right', fontSize: 12, color: 'var(--ink-muted)' }}>
                    {fmtMs(span.duration_ms)}
                  </span>
                </button>
              );
            })}

            <div style={{ display: 'flex', gap: 12, fontSize: 11.5, color: 'var(--ink-muted)', marginTop: 8, flexWrap: 'wrap' }}>
              <span>图例：</span>
              <span style={{ color: 'var(--accent)' }}>■ LLM 调用（白线 = TTFT）</span>
              <span style={{ color: 'var(--tool)' }}>■ Agent 工具调用</span>
              <span style={{ color: 'var(--judge)' }}>■ 校验器 / Judge</span>
              <span style={{ color: 'var(--danger)' }}>■ 报错 Span</span>
            </div>
          </div>

          <div className="span-inspector">
            {selectedSpan && (
              <>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                  <h2 style={{ margin: 0, fontSize: 14 }} className="mono">
                    {selectedSpan.name}
                  </h2>
                  <span className={`badge ${selectedSpan.status === 'ok' ? 'badge-success' : 'badge-danger'}`}>
                    {selectedSpan.status.toUpperCase()}
                  </span>
                </div>

                <div className="kv-grid num">
                  <div className="kv-box">
                    <div className="kv-label">起止偏移 / 耗时</div>
                    <div className="kv-val mono">
                      {fmtMs(selectedSpan.start_ms)} → {fmtMs(selectedSpan.end_ms)} ({fmtMs(selectedSpan.duration_ms)})
                    </div>
                  </div>
                  <div className="kv-box">
                    <div className="kv-label">首字延迟 (TTFT)</div>
                    <div className="kv-val mono">{fmtMs(selectedSpan.ttft_ms)}</div>
                  </div>
                  <div className="kv-box">
                    <div className="kv-label">模型</div>
                    <div className="kv-val mono">{selectedSpan.model || '—'}</div>
                  </div>
                  <div className="kv-box">
                    <div className="kv-label">Tokens (入 / 出)</div>
                    <div className="kv-val mono">
                      {selectedSpan.input_tokens} / {selectedSpan.output_tokens}
                    </div>
                  </div>
                </div>

                {(selectedSpan.error_message || selectedSpan.error_traceback) && (
                  <div className="field">
                    <label style={{ color: 'var(--danger)' }}>报错信息与堆栈（Error Traceback）</label>
                    <pre className="traceback-box">
                      {[selectedSpan.error_message, selectedSpan.error_traceback].filter(Boolean).join('\n\n')}
                    </pre>
                  </div>
                )}

                <div className="field">
                  <label>入参（Input）</label>
                  <pre className="output-pre">
                    {selectedSpan.input !== null && selectedSpan.input !== undefined
                      ? JSON.stringify(selectedSpan.input, null, 2)
                      : '(无)'}
                  </pre>
                </div>

                <div className="field">
                  <label>出参（Output）</label>
                  <pre className="output-pre">
                    {selectedSpan.output !== null && selectedSpan.output !== undefined
                      ? JSON.stringify(selectedSpan.output, null, 2)
                      : '(无)'}
                  </pre>
                </div>
              </>
            )}
          </div>
        </div>
      )}
    </dialog>
  );
}
