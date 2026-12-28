import { fmtPct, fmtTime } from '../api';
import type { RunRecord, TargetSummaryMetrics } from '../types';

const metrics = [
  ['ttft_p95_ms', 'TTFT P95', 'var(--judge)'],
  ['e2e_p50_ms', 'E2E P50', 'var(--success)'],
  ['e2e_p95_ms', 'E2E P95', 'var(--accent)'],
  ['e2e_p99_ms', 'E2E P99', 'var(--tool)'],
] as const;
const ticks = [0, 1, 2, 3, 4];

function roleColor(role: string) {
  return role === 'baseline' ? 'var(--accent)' : role === 'canary' ? 'var(--tool)' : 'var(--judge)';
}

function ceiling(values: number[]) {
  const max = Math.max(1, ...values);
  const step = 10 ** Math.floor(Math.log10(max));
  return Math.ceil(max / step) * step;
}

function ms(value: number | null) {
  return value == null ? '—' : `${Number(value.toFixed(2))} ms`;
}

export function BenchmarkCharts({ summaries }: { summaries: TargetSummaryMetrics[] }) {
  if (!summaries.length) return null;
  const max = ceiling(summaries.flatMap(s => metrics.map(([key]) => s[key] ?? 0)));
  const points = summaries.filter(s => s.e2e_p95_ms != null && Number.isFinite(s.eval_pass_rate));
  const maxP95 = ceiling(points.map(s => s.e2e_p95_ms ?? 0));

  return (
    <div className="charts-grid">
      <section className="panel chart">
        <div className="panel-header">
          <h2 className="panel-title">延迟分位对比</h2>
          <span className="metric-detail mono">0 – {max} ms</span>
        </div>
        <div className="chart-scroll">
          <svg role="img" aria-label="各模型目标 TTFT 与 E2E 延迟分位" viewBox={`0 0 440 ${summaries.length * 122 + 12}`}>
            {summaries.map((s, i) => (
              <g key={s.target_id} transform={`translate(0 ${i * 122 + 6})`}>
                <text className="chart-label" x={10} y={17}>{s.target_id} · {s.role}</text>
                {metrics.map(([key, label, color], j) => {
                  const value = s[key];
                  return (
                    <g key={key} transform={`translate(0 ${29 + j * 22})`}>
                      <title>{s.target_id} · {label} · {ms(value)}</title>
                      <text x={10} y={11}>{label}</text>
                      <rect x={86} width={240} height={12} rx={3} fill="var(--bg-subtle)" />
                      {value != null && <rect x={86} width={240 * value / max} height={12} rx={3} fill={color} />}
                      <text x={430} y={11} textAnchor="end">{ms(value)}</text>
                    </g>
                  );
                })}
              </g>
            ))}
          </svg>
        </div>
      </section>
      <section className="panel chart">
        <div className="panel-header">
          <h2 className="panel-title">质量与速度 · Pareto</h2>
          <span className="metric-detail">↖ 更快更准</span>
        </div>
        {points.length ? <>
          <div className="chart-scroll">
            <svg role="img" aria-label="横轴 E2E P95，纵轴评测通过率" viewBox="0 0 440 260">
              <text x={8} y={16}>评测通过率 (%)</text>
              <rect x={54} y={32} width={90} height={45} rx={4} fill="var(--success-tint)" />
              <text x={69} y={59} style={{ fill: 'var(--success)' }}>更快更准</text>
              {ticks.map(t => <g key={t} className="axis">
                <line x1={54} y1={212 - t * 45} x2={414} y2={212 - t * 45} />
                <text x={44} y={216 - t * 45} textAnchor="end">{25 * t}%</text>
                <line x1={54 + t * 90} y1={32} x2={54 + t * 90} y2={212} />
                <text x={54 + t * 90} y={232} textAnchor="middle">{maxP95 * t / 4}</text>
              </g>)}
              <text x={234} y={253} textAnchor="middle">E2E P95 (ms)</text>
              {points.map((s, i) => {
                const x = 54 + 360 * (s.e2e_p95_ms ?? 0) / maxP95;
                const y = 212 - s.eval_pass_rate * 180;
                return <g key={s.target_id}>
                  <title>{s.target_id} · {s.role} · {ms(s.e2e_p95_ms)} · {fmtPct(s.eval_pass_rate)}</title>
                  <circle cx={x} cy={y} r={8} fill={roleColor(s.role)} stroke="var(--bg-surface)" strokeWidth={2} />
                  <text x={x > 234 ? x - 12 : x + 12} y={y + 4} textAnchor={x > 234 ? 'end' : 'start'}
                    className="chart-label">{s.target_id.length <= 16 ? s.target_id : '#' + (i + 1)}</text>
                </g>;
              })}
            </svg>
          </div>
          <div className="chart-legend">
            {points.map((s, i) => <span key={s.target_id} style={{ color: roleColor(s.role) }}>
              ● #{i + 1} {s.target_id} · {s.role} · {ms(s.e2e_p95_ms)} / {fmtPct(s.eval_pass_rate)}
            </span>)}
          </div>
        </> : <div className="empty-state">暂无可用的 P95 延迟数据</div>}
      </section>
    </div>
  );
}

const series = [
  ['best', '最佳通过率', 'var(--success)'],
  ['mean', '平均通过率', 'var(--accent)'],
  ['p95', '平均 P95（右轴）', 'var(--tool)'],
] as const;

function average(values: number[]) {
  return values.reduce((total, value) => total + value, 0) / values.length;
}

export function HistoryTrendChart({ runs }: { runs: RunRecord[] }) {
  const data = runs.filter(r => r.status === 'completed')
    .sort((a, b) => Date.parse(a.created_at) - Date.parse(b.created_at))
    .map(run => {
      const targets = Object.values(run.summary ?? {});
      const rates = targets.map(t => t.eval_pass_rate).filter(Number.isFinite);
      const delays = targets.map(t => t.e2e_p95_ms).filter((v): v is number => v != null && Number.isFinite(v));
      return {
        run, best: rates.length ? Math.max(...rates) : null,
        mean: rates.length ? average(rates) : null, p95: delays.length ? average(delays) : null,
      };
    });
  const max = ceiling(data.map(d => d.p95 ?? 0));
  const width = Math.max(700, data.length * 116 + 140);
  const x = (i: number) => data.length === 1 ? width / 2 : 70 + i * (width - 164) / (data.length - 1);
  const y = (v: number, key: string) => 196 - 168 * v / (key === 'p95' ? max : 1);

  return (
    <section className="panel chart">
      <div className="panel-header">
        <h2 className="panel-title">历史运行趋势</h2>
        <div className="btn-group metric-detail">
          {series.map(([key, name, color]) => <span key={key} style={{ color }}>● {name}</span>)}
        </div>
      </div>
      {!data.length ? <div className="empty-state">暂无已完成的运行</div> :
        <div className="chart-scroll" tabIndex={0} role="region" aria-label="按时间排列的历史运行趋势">
          <svg role="img" aria-label="最佳和平均评测通过率与平均 P95 延迟" viewBox={`0 0 ${width} 252`} style={{ minWidth: width }}>
            {ticks.map(t => <g key={t} className="axis">
              <text x={56} textAnchor="end" y={200 - t * 42}>{t * 25}%</text>
              <line x1={70} x2={width - 94} y1={196 - t * 42} y2={196 - t * 42} />
              <text x={width - 82} y={200 - t * 42}>{ms(max * t / 4)}</text>
            </g>)}
            {series.map(([key, , color]) => (
              <path key={key} fill="none" stroke={color} strokeWidth={2} strokeDasharray={key === 'mean' ? '5 3' : undefined}
                d={data.map((d, i) => {
                  const v = d[key];
                  if (v == null) return '';
                  return `${data[i - 1]?.[key] == null ? 'M' : 'L'}${x(i)} ${y(v, key)}`;
                }).join(' ')} />
            ))}
            {data.map((d, i) => {
              const name = d.run.label || d.run.suite_name;
              return <g key={d.run.id}>
                <title>{name} · {fmtTime(d.run.created_at)} · 最佳 {fmtPct(d.best)} · 平均 {fmtPct(d.mean)} · P95 {ms(d.p95)}</title>
                <rect x={x(i) - 48} width={96} height={248} fill="transparent" />
                {series.map(([key, , color], index) => {
                  const v = d[key];
                  return v == null ? null : <circle key={key} cx={x(i)} cy={y(v, key)} r={6 - index} fill={color}
                    stroke="var(--bg-surface)" strokeWidth={1.5} />;
                })}
                <text className="chart-label" x={x(i)} y={221} textAnchor="middle">{name.length > 8 ? name.slice(0, 7) + '…' : name}</text>
                <text x={x(i)} y={240} textAnchor="middle">{fmtTime(d.run.created_at).slice(0, -3)}</text>
              </g>;
            })}
          </svg>
        </div>}
    </section>
  );
}
