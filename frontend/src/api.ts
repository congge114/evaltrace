import type {
  CaseSpec, CrossRunDiffPayload, PlaygroundRunResponse, PlaygroundVariantInput,
  PromoteTracePayload, ProviderTestInput, ProviderTestResult, RunRecord, RunResultRecord,
  SuiteRecord, TemplateItem, TraceDetail, TraceListItem,
} from './types';

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(path, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
    ...init,
  });
  if (!resp.ok) {
    let detail = `${resp.status} ${resp.statusText}`;
    try {
      const body = await resp.json();
      if (body?.detail) {
        detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail);
      }
    } catch {
      // ignore non-json error bodies
    }
    throw new Error(detail);
  }
  return resp.json() as Promise<T>;
}

function post<T>(path: string, payload: unknown) {
  return request<T>(path, { method: 'POST', body: JSON.stringify(payload) });
}

function runPlayground(payload: {
  input: string;
  variants: PlaygroundVariantInput[];
  evaluators?: CaseSpec['evaluators'];
  stream?: boolean;
  timeout_ms?: number;
  save_live_traces?: boolean;
}) {
  return post<PlaygroundRunResponse>('/api/playground/run', payload);
}

export const api = {
  listTemplates: () => request<TemplateItem[]>('/api/templates'),
  createSuiteFromTemplate: (template_id: string) =>
    post<SuiteRecord>('/api/suites/from-template', { template_id }),
  listTraces: (filters: {
    source?: 'all' | 'live' | 'run';
    status?: 'ok' | 'error' | '';
    q?: string;
    min_e2e_ms?: number;
  } = {}) => {
    const query = new URLSearchParams({ source: filters.source ?? 'all', limit: '100' });
    if (filters.status) query.set('status', filters.status);
    if (filters.q?.trim()) query.set('q', filters.q.trim());
    if (filters.min_e2e_ms) query.set('min_e2e_ms', String(filters.min_e2e_ms));
    return request<TraceListItem[]>(`/api/traces?${query}`);
  },
  demoIngestTraces: () => request<{ ingested: number; trace_ids: string[] }>(
    '/api/traces/demo-ingest', { method: 'POST' },
  ),
  deleteTrace: (traceId: string) =>
    request<{ deleted: boolean }>(`/api/traces/${encodeURIComponent(traceId)}`, { method: 'DELETE' }),
  promoteTraceToCase: (traceId: string, payload: PromoteTracePayload) =>
    post<{ suite: SuiteRecord; added_case: CaseSpec }>(
      `/api/traces/${encodeURIComponent(traceId)}/promote-case`, payload,
    ),
  runPlayground,
  playgroundRun: runPlayground,
  testProvider: (payload: ProviderTestInput) => post<ProviderTestResult>('/api/providers/test', payload),

  listSuites: () => request<SuiteRecord[]>('/api/suites'),
  validateSuite: (raw_content: string, format?: 'yaml' | 'json') =>
    request<{ valid: boolean; format: string; name: string; target_count: number; case_count: number }>(
      '/api/suites/validate',
      { method: 'POST', body: JSON.stringify({ raw_content, format }) },
    ),
  createSuite: (raw_content: string, format?: 'yaml' | 'json') =>
    request<SuiteRecord>('/api/suites', { method: 'POST', body: JSON.stringify({ raw_content, format }) }),
  updateSuite: (id: string, raw_content: string, format?: 'yaml' | 'json') =>
    request<SuiteRecord>(`/api/suites/${id}`, { method: 'PUT', body: JSON.stringify({ raw_content, format }) }),
  deleteSuite: (id: string) => request<{ deleted: boolean }>(`/api/suites/${id}`, { method: 'DELETE' }),
  seedSampleSuite: () => request<SuiteRecord>('/api/suites/seed-sample', { method: 'POST' }),

  listRuns: (suiteId?: string) =>
    request<RunRecord[]>(suiteId ? `/api/runs?suite_id=${encodeURIComponent(suiteId)}` : '/api/runs'),
  createRun: (payload: {
    suite_id: string;
    label?: string;
    concurrency?: number;
    repeat?: number;
    case_ids?: string[];
    parent_run_id?: string;
    target_ids?: string[];
    api_key_overrides?: Record<string, string>;
  }) => request<RunRecord>('/api/runs', { method: 'POST', body: JSON.stringify(payload) }),
  getRun: (id: string) => request<RunRecord>(`/api/runs/${id}`),
  cancelRun: (id: string) =>
    request<{ run_id: string; status: string; cancelled: boolean }>(`/api/runs/${id}/cancel`, { method: 'POST' }),
  rerunRegressed: (id: string, payload?: { repeat?: number; concurrency?: number; label?: string }) =>
    request<RunRecord>(`/api/runs/${id}/rerun-regressed`, { method: 'POST', body: JSON.stringify(payload ?? {}) }),
  getExportUrl: (id: string, format: 'markdown' | 'json' | 'csv') => `/api/runs/${id}/export?format=${format}`,
  compareCases: (params: {
    base_run_id: string;
    base_target_id: string;
    head_run_id: string;
    head_target_id: string;
  }) => request<CrossRunDiffPayload>(`/api/compare/cases?${new URLSearchParams(params)}`),
  deleteRun: (id: string) => request<{ deleted: boolean }>(`/api/runs/${id}`, { method: 'DELETE' }),
  getRunResults: (id: string) => request<RunResultRecord[]>(`/api/runs/${id}/results`),
  getTrace: (traceId: string) => request<TraceDetail>(`/api/traces/${encodeURIComponent(traceId)}`),
};

export function fmtMs(val: number | null | undefined): string {
  if (val === null || val === undefined || Number.isNaN(val)) return 'N/A';
  if (val >= 1000) return `${(val / 1000).toFixed(2)}s`;
  return `${Math.round(val)}ms`;
}

export function fmtPct(val: number | null | undefined): string {
  if (val === null || val === undefined) return 'N/A';
  return `${(val * 100).toFixed(1)}%`;
}

export function fmtUsd(val: number | null | undefined): string {
  if (val === null || val === undefined) return '$0.0000';
  if (val === 0) return '$0.00';
  if (val < 0.01) return `$${val.toFixed(5)}`;
  return `$${val.toFixed(4)}`;
}

export function fmtTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  });
}
