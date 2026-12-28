import { useEffect, useState } from 'react';
import { RefreshCw, Trash2 } from 'lucide-react';
import { api, fmtMs, fmtTime, fmtUsd } from '../api';
import type { TraceListItem } from '../types';

const example = `from evaltrace_sdk import EvalTraceClient

client = EvalTraceClient(base_url="http://localhost:8000",
                         service_name="support-bot")
with client.trace("order-support", input="订单状态？") as trace:
    answer = "订单已发货"
    trace.set_output(answer)
print(answer)`;

interface ExplorerProps {
  onOpenTrace: (id: string) => void;
  onIngest: () => Promise<void>;
  ingesting: boolean;
  ingested: number | null;
}

export function TraceExplorerView({ onOpenTrace, onIngest, ingesting, ingested }: ExplorerProps) {
  const [q, setQ] = useState('');
  const [source, setSource] = useState<'all' | 'live' | 'run'>('all');
  const [status, setStatus] = useState<'' | 'ok' | 'error'>('');
  const [minimum, setMinimum] = useState(0);
  const [revision, setRevision] = useState(0);
  const [rows, setRows] = useState<TraceListItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [deleting, setDeleting] = useState('');
  const [copyStatus, setCopyStatus] = useState('');

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError('');
    const timer = window.setTimeout(() => {
      api.listTraces({ q, source, status, min_e2e_ms: minimum })
        .then(data => { if (active) setRows(data); })
        .catch(err => { if (active) { setRows([]); setError(String(err)); } })
        .finally(() => { if (active) setLoading(false); });
    }, q ? 250 : 0);
    return () => { active = false; window.clearTimeout(timer); };
  }, [q, source, status, minimum, revision]);

  async function remove(id: string) {
    if (!window.confirm('确定删除这条 Live 链路？此操作无法撤销。')) return;
    setDeleting(id);
    try {
      const { deleted } = await api.deleteTrace(id);
      if (!deleted) throw new Error('链路未删除，请刷新后重试。');
      setRows(list => list.filter(row => row.trace_id !== id));
      setRevision(n => n + 1);
    } catch (err) {
      setError(String(err));
    } finally {
      setDeleting('');
    }
  }

  async function copy() {
    try {
      await navigator.clipboard.writeText(example);
      setCopyStatus('已复制');
    } catch {
      setCopyStatus('复制失败，请手动复制');
    }
  }

  return (
    <>
      <header className="page-header">
        <div>
          <h1 className="page-title">实时链路 · Live Trace Explorer</h1>
          <p className="page-subtitle">查看最近 100 条匹配记录，点击链路打开瀑布图或生成回归用例。</p>
        </div>
        <div className="btn-group">
          <button className="btn" disabled={loading} onClick={() => setRevision(n => n + 1)}>
            <RefreshCw size={14} /> 刷新
          </button>
          <button className="btn btn-primary" disabled={ingesting} onClick={onIngest}>
            {ingesting ? '注入中…' : '注入 3 条演示链路'}
          </button>
        </div>
      </header>
      {ingested !== null && <div className="alert alert-success" role="status">已注入 {ingested} 条演示链路</div>}
      <details className="panel sdk-card">
        <summary>Python 零依赖 SDK 接入</summary>
        <div className="panel-body">
          <pre className="output-pre">{example}</pre>
          <div className="btn-group"><button className="btn btn-sm" onClick={copy}>复制代码</button>
            <span role="status" className="metric-detail">{copyStatus}</span>
          </div>
        </div>
      </details>
      <section className="panel trace-explorer">
        <div className="panel-header">
          <input className="input" type="search" aria-label="搜索链路" placeholder="搜索链路、服务、模型或输入内容"
            value={q} onChange={e => setQ(e.target.value)} />
          <select className="select compact-select" aria-label="来源" value={source} onChange={e => setSource(e.target.value as typeof source)}>
            <option value="all">全部来源</option><option value="live">实时 Live</option><option value="run">压测 Run</option>
          </select>
          <select className="select compact-select" aria-label="状态" value={status} onChange={e => setStatus(e.target.value as typeof status)}>
            <option value="">全部状态</option><option value="ok">ok</option><option value="error">error</option>
          </select>
          <select className="select compact-select" aria-label="慢链路" value={minimum} onChange={e => setMinimum(Number(e.target.value))}>
            <option value={0}>全部耗时</option><option value={500}>&gt; 500 ms</option><option value={1000}>&gt; 1000 ms</option>
          </select>
          <span className="metric-detail num" role="status">{loading ? '加载中…' : `${rows.length} 条`}</span>
        </div>
        {error && <div role="alert" className="alert alert-error">{error}</div>}
        <div className="table-wrapper" role="region" aria-label="链路列表" tabIndex={0} aria-busy={loading}>
          <table className="data-table num" aria-label="Trace 记录">
            <thead><tr>
              {['来源', '服务 / 测试集 · 名称', '模型', '状态', 'TTFT', 'E2E', 'Tokens 入 / 出', '成本', 'Tags', '时间', '操作']
                .map(title => <th key={title} scope="col">{title}</th>)}
            </tr></thead>
            <tbody>
              {rows.map(row => {
                const live = row.source === 'live';
                return <tr key={row.trace_id} onClick={() => onOpenTrace(row.trace_id)}>
                  <td><span className={`badge ${live ? 'badge-success' : 'badge-accent'}`}>{row.source.toUpperCase()}</span></td>
                  <th scope="row">
                    <button className="trace-name" title={row.trace_id}>
                      {row.name || row.case_id || row.trace_id}
                    </button>
                    <div className="metric-detail">{row.service_name || row.run_id || '—'}</div>
                  </th>
                  <td>{row.model || '—'}</td>
                  <td><span title={row.error_message ?? ''} className={`badge ${row.status === 'ok' ? 'badge-success' : 'badge-danger'}`}>{row.status}</span></td>
                  <td>{fmtMs(row.ttft_ms)}</td><td>{fmtMs(row.e2e_ms)}</td>
                  <td>{row.input_tokens} / {row.output_tokens}</td><td>{fmtUsd(row.cost_usd)}</td>
                  <td>{row.tags?.map(tag => <span className="badge badge-neutral" key={tag}>{tag}</span>)}</td>
                  <td>{fmtTime(row.created_at)}</td>
                  <td>{live && <button className="btn btn-sm btn-danger-ghost" aria-label={`删除链路 ${row.name}`}
                    disabled={!!deleting} onClick={e => { e.stopPropagation(); void remove(row.trace_id); }}>
                    <Trash2 size={14} /> 删除
                  </button>}</td>
                </tr>;
              })}
            </tbody>
          </table>
          {!loading && !error && !rows.length && <div className="empty-state">暂无匹配链路。调整筛选条件或注入演示数据。</div>}
        </div>
      </section>
    </>
  );
}
