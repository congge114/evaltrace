import { useEffect, useRef, useState } from 'react';
import { Activity, Play, Plus, Trash2 } from 'lucide-react';
import { api, fmtMs, fmtUsd } from '../api';
import type {
  PlaygroundRunResponse, PlaygroundVariantInput, ProviderTestInput, SuiteRecord, TargetSpec,
} from '../types';

export function ProviderProbe({ target, compact = false }: { target: ProviderTestInput; compact?: boolean }) {
  const { provider, model, base_url, api_key, api_key_env } = target;
  const [pending, setPending] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
  const version = useRef(0);
  useEffect(() => {
    version.current++;
    setPending(false);
    setResult(null);
  }, [provider, model, base_url, api_key, api_key_env]);

  async function test() {
    const current = ++version.current;
    setPending(true);
    setResult(null);
    try {
      const data = await api.testProvider({
        provider, model, base_url: base_url || undefined, api_key: api_key?.trim() || undefined,
        api_key_env: api_key_env || undefined,
      });
      if (current === version.current) setResult({
        ok: data.ok,
        text: `${data.ok ? '已连通' : data.error || '连接失败'} · ${data.latency_ms} ms`,
      });
    } catch (err) {
      if (current === version.current) setResult({ ok: false, text: String(err) });
    } finally {
      if (current === version.current) setPending(false);
    }
  }

  return (
    <div className="btn-group probe">
      <button type="button" className="btn btn-sm" onClick={test} disabled={pending || !model.trim()}>
        <Activity size={13} /> {pending ? '测速中…' : compact ? '测速' : '测速连通'}
      </button>
      {result && <span role="status" className={result.ok ? 'delta-pos' : 'delta-neg'}>{result.text}</span>}
    </div>
  );
}

const letters = ['a', 'b', 'c', 'd'];
function newVariant(id: string, target?: TargetSpec): PlaygroundVariantInput {
  const regressed = id === 'variant-b';
  const provider = target?.provider ?? 'mock';
  return {
    id, provider, label: target?.id ?? (regressed ? 'Canary' : id === 'variant-a' ? 'Baseline' : 'Candidate'),
    model: target?.model ?? 'mock-chat',
    mock_profile: provider === 'mock' ? target?.mock_profile ?? (regressed ? 'canary_regressed' : 'baseline') : undefined,
    base_url: target?.base_url ?? undefined,
    api_key_env: target?.api_key_env ?? undefined,
    system_prompt: target?.system_prompt ?? '你是售后客服，请简洁说明处理流程与预计时间。',
    params: { temperature: 0, ...target?.params },
  };
}

interface PlaygroundProps {
  suites: SuiteRecord[];
  selectedSuiteId: string | null;
  onOpenTrace: (id: string) => void;
  onPromoted: (suite: SuiteRecord) => Promise<void>;
}

export function PlaygroundView({ suites, selectedSuiteId, onOpenTrace, onPromoted }: PlaygroundProps) {
  const [variants, setVariants] = useState(() => [newVariant('variant-a'), newVariant('variant-b')]);
  const [input, setInput] = useState('订单 A1024 昨天签收后发现商品破损，如何申请退货退款？款项多久能到账？');
  const [jsonCheck, setJsonCheck] = useState(false);
  const [pattern, setPattern] = useState('');
  const [running, setRunning] = useState(false);
  const [response, setResponse] = useState<PlaygroundRunResponse | null>(null);
  const [error, setError] = useState('');
  const [destination, setDestination] = useState('');
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState('');
  const current = suites.find(s => s.id === selectedSuiteId);
  const suiteId = suites.find(s => s.id === destination)?.id ?? current?.id ?? suites[0]?.id ?? '';

  function change(next: PlaygroundVariantInput[]) {
    setVariants(next);
    setResponse(null);
    setNotice('');
    setError('');
  }

  function add(target?: TargetSpec) {
    const id = letters.map(letter => 'variant-' + letter).find(key => !variants.some(v => v.id === key));
    if (id) change([...variants, newVariant(id, target)].sort((a, b) => a.id.localeCompare(b.id)));
  }

  async function run() {
    change(variants);
    setRunning(true);
    try {
      const evaluators = [];
      if (pattern.trim()) evaluators.push({ type: 'regex', pattern });
      if (jsonCheck) evaluators.push({ type: 'json_schema', schema: {} });
      setResponse(await api.playgroundRun({
        input, evaluators, stream: true, save_live_traces: true,
        variants: variants.map(v => ({
          ...v, model: v.model.trim(), label: v.label?.trim() || v.id,
          base_url: v.base_url?.trim() || undefined, api_key: v.api_key?.trim() || undefined,
        })),
      }));
    } catch (err) {
      setError(String(err));
    } finally {
      setRunning(false);
    }
  }

  async function promote(traceId: string) {
    setSaving(true);
    setError('');
    setNotice('');
    try {
      const { suite, added_case } = await api.promoteTraceToCase(traceId, { suite_id: suiteId });
      setNotice(`已将用例 ${added_case.id} 写入「${suite.name}」`);
      await onPromoted(suite);
    } catch (err) {
      setError(String(err));
    } finally {
      setSaving(false);
    }
  }

  return (
    <>
      <header className="page-header">
        <div>
          <h1 className="page-title">Prompt &amp; Model Arena</h1>
          <p className="page-subtitle">用相同输入比较 2–4 个变体。默认 Mock 免费试跑，结果保存为 Live Trace。</p>
        </div>
        <div className="btn-group">
          <select className="select compact-select" aria-label="从当前测试集导入模型目标" value=""
            disabled={running || saving || variants.length >= 4 || !current?.parsed.targets.length}
            onChange={e => add(current?.parsed.targets.find(t => t.id === e.target.value))}>
            <option value="" disabled>从当前测试集导入模型目标</option>
            {current?.parsed.targets.map(t => <option key={t.id} value={t.id}>{t.id} · {t.model}</option>)}
          </select>
          <button className="btn" disabled={running || saving || variants.length >= 4} onClick={() => add()}>
            <Plus size={14} /> 添加变体 {variants.length}/4
          </button>
        </div>
      </header>
      <form className="arena-form" onSubmit={e => { e.preventDefault(); void run(); }}>
        <fieldset className="arena-grid" disabled={running || saving}>
          {variants.map(v => {
            const patch = (updates: Partial<PlaygroundVariantInput>) =>
              change(variants.map(item => item.id === v.id ? { ...v, ...updates } : item));
            return (
              <section key={v.id} className="panel">
                <div className="panel-header">
                  <h2 className="panel-title"><span className="badge badge-accent mono">{v.id}</span>
                    {v.id === 'variant-a' ? '比较基准' : v.label}</h2>
                  {v.id !== 'variant-a' && <button type="button" className="btn btn-sm btn-danger-ghost"
                    aria-label={`删除 ${v.id}`} onClick={() => change(variants.filter(item => item !== v))}>
                    <Trash2 size={14} /> 删除
                  </button>}
                </div>
                <div className="panel-body form-grid">
                  <label>名称<input className="input" value={v.label ?? ''} onChange={e => patch({ label: e.target.value })} /></label>
                  <label>Provider<select className="select" value={v.provider}
                    onChange={e => patch({
                      provider: e.target.value as TargetSpec['provider'], api_key: undefined, api_key_env: undefined,
                      model: e.target.value === 'mock' ? 'mock-chat' : '', base_url: undefined,
                      mock_profile: e.target.value === 'mock' ? 'baseline' : undefined,
                    })}>
                    {['mock', 'openai_compat', 'anthropic', 'ollama'].map(p => <option key={p}>{p}</option>)}
                  </select></label>
                  <label>Model<input className="input" required value={v.model} onChange={e => patch({ model: e.target.value })} /></label>
                  <label>Temperature<input className="input" type="number" min={0} max={2} step="any" required
                    value={String(v.params?.temperature ?? '')} onChange={e => patch({
                      params: { ...v.params, temperature: e.target.value === '' ? undefined : Number(e.target.value) },
                    })} /></label>
                  {v.provider === 'mock' && <label className="wide">Mock profile<select className="select"
                    value={v.mock_profile} onChange={e => patch({ mock_profile: e.target.value })}>
                    {[...new Set(['baseline', 'canary_regressed', v.mock_profile])].map(p => p && <option key={p}>{p}</option>)}
                  </select></label>}
                  <label className="wide">Base URL<input className="input" placeholder="使用默认地址" value={v.base_url ?? ''}
                    onChange={e => patch({ base_url: e.target.value, api_key: undefined, api_key_env: undefined })} /></label>
                  <label className="wide">API Key<input className="input" type="password" autoComplete="off"
                    placeholder={v.api_key_env || '选填，仅用于本次会话'} value={v.api_key ?? ''}
                    onChange={e => patch({ api_key: e.target.value })} /></label>
                  <label className="wide">System Prompt<textarea className="textarea" rows={2} value={v.system_prompt ?? ''}
                    onChange={e => patch({ system_prompt: e.target.value })} /></label>
                  <div className="wide"><ProviderProbe target={v} /></div>
                </div>
              </section>
            );
          })}
        </fieldset>
        <section className="panel panel-body arena-input">
          <label>共享用户输入<textarea className="textarea" rows={3} required disabled={running || saving} value={input}
            onChange={e => { setInput(e.target.value); change(variants); }} /></label>
          <div className="btn-group">
            <input className="input regex-input" placeholder="Regex 正则匹配（可选）" aria-label="Regex 正则匹配"
              value={pattern} disabled={running || saving} onChange={e => { setPattern(e.target.value); change(variants); }} />
            <label><input type="checkbox" checked={jsonCheck} disabled={running || saving}
              onChange={e => { setJsonCheck(e.target.checked); change(variants); }} /> JSON 合法性</label>
            <button className="btn btn-primary" type="submit"
              disabled={running || saving || variants.length < 2 || !input.trim() || variants.some(v => !v.model.trim())}>
              <Play size={14} /> {running ? '对比运行中…' : '同屏并发对比运行'}
            </button>
          </div>
        </section>
      </form>
      {error && <div role="alert" className="alert alert-error">{error}</div>}
      {notice && <div role="status" className="alert alert-success">{notice}</div>}
      {response && <>
        <div className="page-header">
          <h2 className="panel-title">对比结果 · 基准 {response.baseline_id}</h2>
          <label>回归测试集 <select className="select compact-select" disabled={!suites.length || saving}
            value={suiteId} onChange={e => setDestination(e.target.value)}>
            {!suites.length && <option value="">请先创建测试集</option>}
            {suites.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
          </select></label>
        </div>
        <div className="arena-grid">
          {response.results.map(r => (
            <section className="panel" key={r.id}>
              <div className="panel-header">
                <h3 className="panel-title">{r.label || r.id} · {r.model}</h3>
                <span className={`badge ${r.status === 'ok' && r.eval_passed !== false ? 'badge-success' : 'badge-danger'}`}>
                  {r.status} {r.evaluators?.length ? r.eval_passed ? '· 通过' : '· 未通过' : ''}
                </span>
              </div>
              <div className="panel-body arena-output">
                <div className="btn-group metric-detail num">
                  <span>TTFT {fmtMs(r.ttft_ms)}</span><span>E2E {fmtMs(r.e2e_ms)}</span>
                  <span>TPS {r.tps?.toFixed(1) ?? '—'}</span><span>Tokens {r.input_tokens} / {r.output_tokens}</span>
                  <span>Cost {fmtUsd(r.cost_usd)}</span>
                </div>
                {r.error_message && <div className="alert alert-error">{r.error_message}</div>}
                <pre className="output-pre">{r.output_text || '（无输出）'}</pre>
                {r.evaluators?.map((ev, i) => <div key={i} className={ev.passed ? 'delta-pos' : 'delta-neg'}>
                  {ev.type} · {ev.passed ? '通过' : '未通过'} {ev.reason}
                </div>)}
                {r.id !== response.baseline_id && <div className="unified-diff">
                  <strong>Diff · 相对 Variant A</strong>
                  {r.diff_lines?.map((line, i) => <div key={i} className={`diff-line ${line.type}`}>
                    {line.type === 'add' ? '+ ' : line.type === 'del' ? '- ' : '  '}{line.text}
                  </div>)}
                </div>}
                <div className="btn-group">
                  <button className="btn btn-sm" disabled={!r.trace_id} onClick={() => r.trace_id && onOpenTrace(r.trace_id)}>查看 Trace 瀑布图</button>
                  <button className="btn btn-sm btn-primary" disabled={!r.trace_id || !suiteId || saving}
                    onClick={() => r.trace_id && promote(r.trace_id)}>沉淀为测试集用例</button>
                </div>
              </div>
            </section>
          ))}
        </div>
      </>}
    </>
  );
}
