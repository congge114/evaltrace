import { useEffect, useRef, useState } from 'react';
import { CheckCircle2, FileUp, Play, Plus, RotateCcw, Save, Trash2 } from 'lucide-react';
import { api } from '../api';
import { ProviderProbe } from './PlaygroundView';
import type { RunRecord, SuiteRecord, TemplateItem } from '../types';

interface SuitesViewProps {
  suites: SuiteRecord[];
  selectedSuiteId: string | null;
  onSelectSuite: (id: string | null) => void;
  onSuitesChanged: (nextSelectId?: string) => Promise<void>;
  onRunStarted: (run: RunRecord) => void;
}

const NEW_SUITE_TEMPLATE = `version: "0.1"
name: "new-canary-eval"
description: "对比两个 OpenAI 兼容模型或不同 Prompt 版本"

defaults:
  concurrency: 4
  timeout_ms: 30000
  stream: true
  judge:
    provider: openai_compat
    model: gpt-4o-mini
    base_url: "https://api.openai.com/v1"
    api_key_env: OPENAI_API_KEY

targets:
  - id: baseline
    role: baseline
    provider: openai_compat
    model: gpt-4o-mini
    base_url: "https://api.openai.com/v1"
    api_key_env: OPENAI_API_KEY
    params: { temperature: 0.0, max_tokens: 512 }

  - id: canary
    role: canary
    provider: openai_compat
    model: gpt-4.1-mini
    base_url: "https://api.openai.com/v1"
    api_key_env: OPENAI_API_KEY
    params: { temperature: 0.0, max_tokens: 512 }

cases:
  - id: json-summary
    tags: ["json"]
    input: '用 JSON 输出 {"status": "ok", "summary": "一句话说明什么是 TTFT"}。'
    evaluators:
      - type: json_schema
        schema:
          type: object
          required: ["status", "summary"]
          properties:
            status: { type: string }
            summary: { type: string }
`;

export function SuitesView({
  suites,
  selectedSuiteId,
  onSelectSuite,
  onSuitesChanged,
  onRunStarted,
}: SuitesViewProps) {
  const activeSuite = suites.find((s) => s.id === selectedSuiteId) ?? null;

  const [draftContent, setDraftContent] = useState('');
  const [draftFormat, setDraftFormat] = useState<'yaml' | 'json'>('yaml');
  const [isNewMode, setIsNewMode] = useState(false);

  const [concurrency, setConcurrency] = useState(4);
  const [repeat, setRepeat] = useState(1);
  const [runLabel, setRunLabel] = useState('');
  const [selectedTargets, setSelectedTargets] = useState<string[]>([]);
  const [apiKeys, setApiKeys] = useState<Record<string, string>>({});

  const [statusMsg, setStatusMsg] = useState<{ kind: 'success' | 'error'; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    setApiKeys({});
  }, [activeSuite?.id, isNewMode]);

  useEffect(() => {
    if (isNewMode) return;
    if (activeSuite) {
      setDraftContent(activeSuite.raw_content);
      setDraftFormat(activeSuite.format);
      setConcurrency(activeSuite.parsed?.defaults?.concurrency ?? 4);
      setRepeat(activeSuite.parsed.defaults.repeat ?? 1);
      setSelectedTargets((activeSuite.parsed?.targets ?? []).map((t) => t.id));
      setStatusMsg(null);
    }
  }, [activeSuite?.id, activeSuite?.updated_at, isNewMode]);

  const [templates, setTemplates] = useState<TemplateItem[]>([]);
  const [templateError, setTemplateError] = useState('');
  useEffect(() => {
    let active = true;
    api.listTemplates()
      .then(items => { if (active) setTemplates(items); })
      .catch(err => { if (active) setTemplateError(String(err)); });
    return () => { active = false; };
  }, []);

  async function importTemplate(id: string) {
    setBusy(true);
    setTemplateError('');
    try {
      const suite = await api.createSuiteFromTemplate(id);
      await onSuitesChanged(suite.id);
      setIsNewMode(false);
    } catch (err) {
      setTemplateError(String(err));
    } finally {
      setBusy(false);
    }
  }

  const handleFileImport = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    const text = await file.text();
    const fmt = file.name.toLowerCase().endsWith('.json') ? 'json' : 'yaml';
    setIsNewMode(true);
    setDraftContent(text);
    setDraftFormat(fmt);
    setStatusMsg({ kind: 'success', text: `已载入文件 ${file.name}，点击「保存测试集」即可入库。` });
    e.target.value = '';
  };

  const handleValidate = async () => {
    setStatusMsg(null);
    try {
      const res = await api.validateSuite(draftContent, draftFormat);
      setStatusMsg({
        kind: 'success',
        text: `校验通过：${res.name}（${res.target_count} 个模型目标，${res.case_count} 条用例，格式 ${res.format.toUpperCase()}）`,
      });
    } catch (err) {
      setStatusMsg({ kind: 'error', text: err instanceof Error ? err.message : String(err) });
    }
  };

  const handleSave = async () => {
    setBusy(true);
    setStatusMsg(null);
    try {
      const saved =
        isNewMode || !activeSuite
          ? await api.createSuite(draftContent, draftFormat)
          : await api.updateSuite(activeSuite.id, draftContent, draftFormat);
      setIsNewMode(false);
      await onSuitesChanged(saved.id);
      setStatusMsg({ kind: 'success', text: `已保存测试集「${saved.name}」` });
    } catch (err) {
      setStatusMsg({ kind: 'error', text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteSuite = async () => {
    if (!activeSuite) return;
    setBusy(true);
    try {
      await api.deleteSuite(activeSuite.id);
      await onSuitesChanged();
      setStatusMsg({ kind: 'success', text: `已删除测试集「${activeSuite.name}」` });
    } catch (err) {
      setStatusMsg({ kind: 'error', text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy(false);
    }
  };

  const handleSeedSample = async () => {
    setBusy(true);
    try {
      const seeded = await api.seedSampleSuite();
      setIsNewMode(false);
      await onSuitesChanged(seeded.id);
      setStatusMsg({ kind: 'success', text: `已导入示例测试集「${seeded.name}」` });
    } catch (err) {
      setStatusMsg({ kind: 'error', text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy(false);
    }
  };

  const handleLaunchRun = async () => {
    if (!activeSuite) {
      setStatusMsg({ kind: 'error', text: '请先保存当前测试集后再发起压测。' });
      return;
    }
    if (selectedTargets.length === 0) {
      setStatusMsg({ kind: 'error', text: '请至少勾选一个模型目标。' });
      return;
    }
    setBusy(true);
    setStatusMsg(null);
    try {
      // Save unsaved draft changes first if modified
      if (!isNewMode && draftContent !== activeSuite.raw_content) {
        await api.updateSuite(activeSuite.id, draftContent, draftFormat);
        await onSuitesChanged(activeSuite.id);
      }
      const cleanKeys: Record<string, string> = {};
      for (const { id } of keyTargets) {
        const value = apiKeys[id]?.trim();
        if (selectedTargets.includes(id) && value) cleanKeys[id] = value;
      }
      const run = await api.createRun({
        suite_id: activeSuite.id,
        label: runLabel.trim(),
        concurrency,
        repeat,
        target_ids: selectedTargets,
        api_key_overrides: cleanKeys,
      });
      onRunStarted(run);
    } catch (err) {
      setStatusMsg({ kind: 'error', text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy(false);
    }
  };

  const toggleTarget = (id: string) => {
    setSelectedTargets((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  const parsedTargets = activeSuite?.parsed?.targets ?? [];
  const parsedCases = activeSuite?.parsed?.cases ?? [];
  const keyTargets = parsedTargets.filter((t) => t.provider === 'openai_compat' || t.provider === 'anthropic');
  const hasRealProvider = keyTargets.length > 0;

  return (
    <>
      <header className="page-header">
        <div>
          <h1 className="page-title">测试集与并发压测</h1>
          <p className="page-subtitle">
            导入或编辑 YAML/JSON 声明式测试集，自定义并发数同时运行多个模型版本进行金丝雀对比。
          </p>
        </div>
        <div className="btn-group">
          <input
            ref={fileInputRef}
            type="file"
            accept=".yaml,.yml,.json"
            hidden
            onChange={handleFileImport}
          />
          <button type="button" className="btn" onClick={() => fileInputRef.current?.click()}>
            <FileUp size={15} /> 导入 YAML / JSON
          </button>
          <button
            type="button"
            className="btn"
            onClick={() => {
              setIsNewMode(true);
              setDraftContent(NEW_SUITE_TEMPLATE);
              setDraftFormat('yaml');
              setStatusMsg(null);
            }}
          >
            <Plus size={15} /> 新建空白集
          </button>
          <button type="button" className="btn" onClick={handleSeedSample} disabled={busy}>
            <RotateCcw size={15} /> 载入示例集
          </button>
        </div>
      </header>

      <section className="template-strip" aria-label="模板库">
        <h2 className="panel-title">模板库</h2>
        {templates.map(item => (
          <button key={item.id} className="panel template-item" disabled={busy}
            title={[item.description, ...item.tags].join(' · ')} onClick={() => importTemplate(item.id)}>
            <strong><Plus size={14} /> {item.name}</strong>
            <span className="metric-detail">{item.target_count} 个目标 · {item.case_count} 条用例</span>
            <span className="metric-detail">{item.description}</span>
          </button>
        ))}
      </section>
      {templateError && <div role="alert" className="alert alert-error">{templateError}</div>}

      <div className="suite-tabs" role="tablist" aria-label="已保存测试集">
        {suites.map((s) => (
          <button
            key={s.id}
            type="button"
            role="tab"
            aria-selected={!isNewMode && s.id === selectedSuiteId}
            className={`suite-tab ${!isNewMode && s.id === selectedSuiteId ? 'active' : ''}`}
            onClick={() => {
              setIsNewMode(false);
              onSelectSuite(s.id);
            }}
          >
            <span>{s.name}</span>
            <span className="mono" style={{ opacity: 0.72, fontSize: 11 }}>
              {s.target_count}×{s.case_count}
            </span>
          </button>
        ))}
        {isNewMode && (
          <span className="suite-tab active">
            <span>未保存的新测试集 *</span>
          </span>
        )}
      </div>

      {statusMsg && (
        <div className={`alert ${statusMsg.kind === 'error' ? 'alert-error' : 'alert-success'}`} role="status">
          {statusMsg.text}
        </div>
      )}

      <div className="suites-grid">
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">
              声明式配置
              <span className="badge badge-neutral mono">{draftFormat.toUpperCase()}</span>
            </h2>
            <div className="btn-group">
              <button type="button" className="btn btn-sm" onClick={handleValidate} disabled={busy}>
                <CheckCircle2 size={14} /> 校验 Schema
              </button>
              <button type="button" className="btn btn-sm btn-primary" onClick={handleSave} disabled={busy}>
                <Save size={14} /> {isNewMode ? '保存为新测试集' : '保存修改'}
              </button>
              {!isNewMode && activeSuite && (
                <button
                  type="button"
                  className="btn btn-sm btn-danger-ghost"
                  onClick={handleDeleteSuite}
                  disabled={busy}
                  aria-label="删除测试集"
                >
                  <Trash2 size={14} />
                </button>
              )}
            </div>
          </div>
          <div className="panel-body">
            <textarea
              className="code-editor"
              value={draftContent}
              onChange={(e) => setDraftContent(e.target.value)}
              spellCheck={false}
              aria-label="测试集 YAML 或 JSON 编辑器"
            />
          </div>
        </section>

        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          <section className="panel">
            <div className="panel-header">
              <h2 className="panel-title">启动并发对比压测</h2>
              {!isNewMode && activeSuite && (
                <span className="badge badge-accent num">
                  共 {selectedTargets.length * parsedCases.length * repeat} 次请求
                </span>
              )}
            </div>
            <div className="panel-body" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
              {isNewMode || !activeSuite ? (
                <p style={{ margin: 0, color: 'var(--ink-muted)', fontSize: 13 }}>
                  请先点击左侧「保存为新测试集」，保存后即可在此配置并发数并启动对比压测。
                </p>
              ) : (
                <>
                  <div className="field">
                    <label htmlFor="run-label">本次运行标签（用于历史版本横向对比）</label>
                    <input
                      id="run-label"
                      className="input"
                      placeholder="如：v0.1-q8-vs-q4 或 prompt-r2"
                      value={runLabel}
                      onChange={(e) => setRunLabel(e.target.value)}
                    />
                  </div>

                  <div className="field">
                    <label htmlFor="run-concurrency">并发数（Concurrency）</label>
                    <input
                      id="run-concurrency"
                      type="number"
                      min={1}
                      max={64}
                      className="input num"
                      value={concurrency}
                      onChange={(e) => setConcurrency(Math.max(1, Math.min(64, Number(e.target.value) || 1)))}
                    />
                  </div>

                  <div className="field">
                    <label htmlFor="run-repeat">重复采样次数（1–20）</label>
                    <input
                      id="run-repeat"
                      type="number"
                      min={1}
                      max={20}
                      step={1}
                      className="input num"
                      value={repeat}
                      onChange={(e) => setRepeat(Math.max(1, Math.min(20, Math.trunc(Number(e.target.value)) || 1)))}
                    />
                  </div>

                  <div className="field">
                    <label>参与对比的模型目标（勾选 ≥2 个生成退化 Diff）</label>
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                      {parsedTargets.map((t) => (
                        <div className="target-line" key={t.id}>
                          <label className="btn-group">
                            <input type="checkbox" checked={selectedTargets.includes(t.id)}
                              onChange={() => toggleTarget(t.id)} />
                            <strong>{t.id}</strong>
                            <span className="mono metric-detail">{t.model}</span>
                            <span className={`badge ${t.role === 'baseline' ? 'badge-accent' : 'badge-tool'}`}>
                              {t.role}
                            </span>
                            <span className="badge badge-neutral mono">{t.provider}</span>
                          </label>
                          <ProviderProbe compact target={{ ...t, api_key: apiKeys[t.id] }} />
                        </div>
                      ))}
                    </div>
                  </div>

                  {hasRealProvider && (
                    <details>
                      <summary style={{ cursor: 'pointer', fontSize: 12.5, color: 'var(--ink-muted)', fontWeight: 600 }}>
                        临时 API Key 覆盖（仅内存传递，不写入 SQLite）
                      </summary>
                      <div style={{ display: 'flex', flexDirection: 'column', gap: 8, marginTop: 8 }}>
                        {keyTargets.map((t) => (
                            <div className="field" key={t.id}>
                              <label htmlFor={`key-${t.id}`}>{t.id} API Key（留空则读环境变量）</label>
                              <input
                                id={`key-${t.id}`}
                                type="password"
                                className="input mono"
                                placeholder="sk-..."
                                value={apiKeys[t.id] ?? ''}
                                onChange={(e) => setApiKeys((prev) => ({ ...prev, [t.id]: e.target.value }))}
                              />
                            </div>
                          ))}
                      </div>
                    </details>
                  )}

                  <button
                    type="button"
                    className="btn btn-primary"
                    style={{ width: '100%', paddingBlock: 10 }}
                    onClick={handleLaunchRun}
                    disabled={busy || selectedTargets.length === 0}
                  >
                    <Play size={15} /> 运行并发压测
                  </button>
                </>
              )}
            </div>
          </section>

          {!isNewMode && activeSuite && (
            <section className="panel">
              <div className="panel-header">
                <h2 className="panel-title">用例与校验器预览 ({parsedCases.length})</h2>
              </div>
              <div className="panel-body" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                {parsedCases.map((c) => (
                  <div
                    key={c.id}
                    style={{
                      padding: '8px 10px',
                      border: '1px solid var(--border)',
                      borderRadius: 6,
                      background: 'var(--bg-subtle)',
                    }}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                      <span className="mono" style={{ fontWeight: 600, fontSize: 12.5 }}>
                        {c.id}
                      </span>
                      <span style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                        {(c.mock_tools ?? []).length > 0 && (
                          <span className="badge badge-tool">
                            Tool ×{c.mock_tools?.length}
                          </span>
                        )}
                        {c.evaluators.map((ev, i) => (
                          <span key={i} className="badge badge-judge mono">
                            {ev.type}
                          </span>
                        ))}
                      </span>
                    </div>
                    <p
                      style={{
                        margin: '5px 0 0',
                        fontSize: 12.5,
                        color: 'var(--ink-muted)',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {c.input || '(多轮 messages)'}
                    </p>
                  </div>
                ))}
              </div>
            </section>
          )}
        </div>
      </div>
    </>
  );
}
