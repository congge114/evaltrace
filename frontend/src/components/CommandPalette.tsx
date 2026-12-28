import { useEffect, useRef, useState } from 'react';
import { Activity, BarChart3, FileCode2, GitCompare } from 'lucide-react';
import { fmtTime } from '../api';
import type { RunRecord, SuiteRecord } from '../types';

export const pages = [
  { id: 'suites', label: '测试集与压测', icon: FileCode2 },
  { id: 'observatory', label: '观测报表与 Diff', icon: BarChart3 },
  { id: 'arena', label: 'Prompt Arena', icon: GitCompare },
  { id: 'traces', label: '实时链路 Traces', icon: Activity },
] as const;

export type Page = typeof pages[number]['id'];

interface PaletteProps {
  suites: SuiteRecord[];
  runs: RunRecord[];
  onNavigate: (page: Page, id?: string) => void;
  toggleTheme: () => void;
  onIngest: () => Promise<void>;
  ingesting: boolean;
}

function matches(text: string, query: string) {
  const value = text.toLowerCase();
  let start = 0;
  for (const char of query.toLowerCase().replace(/\s/g, '')) {
    const index = value.indexOf(char, start);
    if (index < 0) return false;
    start = index + 1;
  }
  return true;
}

export function CommandPalette({ suites, runs, onNavigate, toggleTheme, onIngest, ingesting }: PaletteProps) {
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const [query, setQuery] = useState('');
  const [selected, setSelected] = useState(0);
  function open() {
    setQuery('');
    setSelected(0);
    dialog.current?.showModal();
    input.current?.focus();
  }

  useEffect(() => {
    function shortcut(event: KeyboardEvent) {
      if (!(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== 'k') return;
      event.preventDefault();
      if (event.repeat) return;
      if (dialog.current?.open) dialog.current.close();
      else open();
    }
    window.addEventListener('keydown', shortcut);
    return () => window.removeEventListener('keydown', shortcut);
  }, []);

  const actions = [
    ...pages.map(p => ({ group: '页面', name: p.label, key: p.id, run: () => onNavigate(p.id) })),
    { group: '操作', name: '切换浅色 / 深色主题', key: 'theme', run: toggleTheme },
    ...ingesting ? [] : [{ group: '操作', name: '注入 3 条演示链路', key: 'demo', run: onIngest }],
    ...suites.map(s => ({ group: '测试集', name: s.name, key: 'suite-' + s.id, run: () => onNavigate('suites', s.id) })),
    ...runs.slice(0, 15).map(r => ({
      group: '最近 Run', name: `${r.label || r.suite_name} · ${fmtTime(r.created_at)}`,
      key: 'run-' + r.id, run: () => onNavigate('observatory', r.id),
    })),
  ].filter(a => matches(`${a.group} ${a.name} ${a.key}`, query));
  const index = Math.min(selected, actions.length - 1);

  useEffect(() => {
    if (dialog.current?.open) dialog.current.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest' });
  }, [index, query]);

  function choose(i: number) {
    if (!actions[i]) return;
    dialog.current?.close();
    actions[i].run();
  }

  return (
    <>
      <button className="btn" onClick={open} aria-keyshortcuts="Meta+k Control+k">命令 <kbd>⌘K</kbd></button>
      <dialog ref={dialog} className="command-palette" aria-label="全局命令面板"
        onClick={e => { if (e.target === e.currentTarget) dialog.current?.close(); }}>
        <div className="panel-header">
          <input ref={input} className="input" value={query} role="combobox" aria-label="搜索命令"
            aria-expanded="true" aria-controls="commands" aria-activedescendant={index >= 0 ? 'cmd-' + index : undefined}
            placeholder="搜索页面、测试集、Run 或操作…" onChange={e => { setQuery(e.target.value); setSelected(0); }}
            onKeyDown={e => {
              if (e.nativeEvent.isComposing || !actions.length) return;
              if (e.key === 'Enter') choose(index);
              if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                e.preventDefault();
                setSelected((index + (e.key === 'ArrowDown' ? 1 : -1) + actions.length) % actions.length);
              }
            }} />
          <button className="btn btn-sm" onClick={() => dialog.current?.close()}>Esc</button>
        </div>
        <div role="listbox" aria-label="命令" id="commands">
          {actions.map((action, i) => (
            <button type="button" role="option" tabIndex={-1} id={'cmd-' + i} aria-selected={index === i}
              key={action.key} onClick={() => choose(i)}>
              <span className="metric-detail">{action.group}</span>{action.name}
            </button>
          ))}
          {!actions.length && <div className="empty-state">没有匹配的命令</div>}
        </div>
        <div className="metric-detail">↑ ↓ 选择　↵ 执行　Esc 关闭</div>
      </dialog>
    </>
  );
}
