export interface PricingSpec {
  input_per_1m: number;
  output_per_1m: number;
}

export interface TargetSpec {
  id: string;
  role: 'baseline' | 'canary' | 'candidate';
  provider: 'openai_compat' | 'anthropic' | 'ollama' | 'mock';
  model: string;
  base_url?: string | null;
  api_key_env?: string | null;
  system_prompt?: string | null;
  mock_profile?: string | null;
  params?: Record<string, unknown>;
  pricing?: PricingSpec | null;
}

export interface CaseSpec {
  id: string;
  tags: string[];
  system?: string | null;
  input?: string | null;
  mock_tools?: Array<{ name: string; mock_latency_ms?: number; mock_error?: string | null }>;
  evaluators: Array<{ type: string; [key: string]: unknown }>;
}

export interface SuiteParsed {
  version: string;
  name: string;
  description: string;
  defaults: {
    concurrency: number;
    repeat?: number;
    warmup?: number;
    timeout_ms: number;
    stream: boolean;
    max_tool_turns: number;
    judge_drop_threshold: number;
    judge?: { provider: string; model: string } | null;
  };
  targets: TargetSpec[];
  cases: CaseSpec[];
}

export interface SuiteRecord {
  id: string;
  name: string;
  description: string;
  format: 'yaml' | 'json';
  raw_content: string;
  parsed: SuiteParsed;
  target_count: number;
  case_count: number;
  created_at: string;
  updated_at: string;
}

export interface TargetSummaryMetrics {
  target_id: string;
  role: string;
  model: string;
  provider: string;
  case_count: number;
  ok_count: number;
  error_count: number;
  request_success_rate: number;
  eval_pass_rate: number;
  avg_judge_score: number | null;
  judge_error_count?: number;
  pass_at_1?: number;
  pass_at_k?: number;
  flaky_case_count?: number;
  ttft_p50_ms: number | null;
  ttft_p95_ms: number | null;
  ttft_p99_ms: number | null;
  e2e_p50_ms: number | null;
  e2e_p95_ms: number | null;
  e2e_p99_ms: number | null;
  avg_llm_ms?: number;
  avg_tool_ms?: number;
  avg_eval_ms?: number;
  llm_time_ratio?: number;
  tool_time_ratio?: number;
  tps_median: number | null;
  tps_aggregate: number;
  total_input_tokens: number;
  total_output_tokens: number;
  total_cost_usd: number;
  wall_clock_ms: number;
}

export interface EvaluatorOutcome {
  type: string;
  passed: boolean;
  score: number | null;
  status?: 'passed' | 'failed' | 'error';
  indeterminate?: boolean;
  reason: string;
  required: boolean;
  details?: Record<string, unknown>;
}

export interface DiffSideMetrics {
  pass_count?: number;
  repeat_count?: number;
  pass_rate?: number;
  flaky?: boolean;
  indeterminate?: boolean;
  trace_id: string;
  status: string;
  eval_passed: boolean;
  eval_score: number | null;
  judge_score: number | null;
  ttft_ms: number | null;
  e2e_ms: number;
  tps: number | null;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
  output_text: string;
  evaluators: EvaluatorOutcome[];
}

export interface DiffLine {
  type: 'equal' | 'del' | 'add';
  text: string;
}

export interface DiffCaseItem {
  case_id: string;
  indeterminate?: boolean;
  verdict: 'regressed' | 'improved' | 'changed' | 'unchanged';
  baseline: DiffSideMetrics;
  canary: DiffSideMetrics;
  deltas: {
    pass_rate?: number | null;
    ttft_ms: number | null;
    e2e_ms: number | null;
    tps: number | null;
    judge_score: number | null;
    cost_usd: number | null;
  };
  diff_lines: DiffLine[];
}

export interface DiffComparison {
  baseline_id: string;
  baseline_model: string;
  canary_id: string;
  canary_model: string;
  counts: {
    regressed: number;
    improved: number;
    changed: number;
    unchanged: number;
  };
  items: DiffCaseItem[];
}

export interface RunDiffPayload {
  baseline_id: string | null;
  comparisons: DiffComparison[];
}

export interface ToolLeaderboardItem {
  tool_name: string;
  call_count: number;
  error_count: number;
  error_rate: number;
  p50_ms: number;
  p95_ms: number;
  p99_ms: number;
  total_ms: number;
  time_share_pct: number;
  max_calls_per_trace: number;
}

export interface TagBreakdownItem {
  tag: string;
  targets: Record<string, {
    case_count: number;
    pass_rate: number;
    avg_judge_score: number | null;
    regressed_count: number;
  }>;
}

export interface RunAnalytics {
  tool_leaderboard: ToolLeaderboardItem[];
  tag_breakdown: TagBreakdownItem[];
}

interface PromptSnapshot {
  system_prompt: string;
  params: Record<string, unknown>;
}

export interface CrossRunDiffPayload {
  base_run_id: string;
  base_target_id: string;
  head_run_id: string;
  head_target_id: string;
  counts: DiffComparison['counts'];
  items: DiffCaseItem[];
  prompt_diff: {
    base: PromptSnapshot;
    head: PromptSnapshot;
    changed: boolean;
    diff_lines: DiffLine[];
  };
}

export interface RunRecord {
  id: string;
  suite_id: string;
  suite_name: string;
  label: string;
  status: 'pending' | 'running' | 'completed' | 'failed' | 'cancelled';
  repeat_count?: number;
  parent_run_id?: string | null;
  analytics?: RunAnalytics | null;
  concurrency: number;
  total_tasks: number;
  completed_tasks: number;
  targets: Array<{ id: string; role: string; provider: string; model: string; base_url?: string }>;
  summary: Record<string, TargetSummaryMetrics> | null;
  diff: RunDiffPayload | null;
  error_message: string | null;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
}

export interface RunResultRecord {
  id: string;
  run_id: string;
  repeat_index?: number;
  llm_ms?: number;
  tool_ms?: number;
  eval_ms?: number;
  tags?: string[];
  target_id: string;
  target_role: string;
  model: string;
  case_id: string;
  trace_id: string;
  status: 'ok' | 'error' | 'timeout';
  output_text: string | null;
  error_message: string | null;
  error_traceback: string | null;
  ttft_ms: number | null;
  e2e_ms: number;
  tps: number | null;
  input_tokens: number;
  output_tokens: number;
  token_source: string;
  cost_usd: number;
  eval_passed: boolean;
  eval_score: number | null;
  evaluators: EvaluatorOutcome[];
  created_at: string;
}

export interface SpanRecord {
  id: string;
  trace_id: string;
  run_id: string;
  parent_span_id: string | null;
  name: string;
  kind: 'root' | 'llm' | 'tool' | 'evaluator';
  status: 'ok' | 'error';
  start_ms: number;
  end_ms: number;
  duration_ms: number;
  input_tokens: number;
  output_tokens: number;
  ttft_ms: number | null;
  model: string | null;
  input: unknown;
  output: unknown;
  error_message: string | null;
  error_traceback: string | null;
  metadata: Record<string, unknown>;
}

export interface TraceDetail {
  source?: 'run' | 'live';
  trace_id: string;
  result: RunResultRecord | null;
  total_duration_ms: number;
  spans: SpanRecord[];
}

export interface TemplateItem {
  id: string;
  name: string;
  description: string;
  target_count: number;
  case_count: number;
  tags: string[];
}

export interface TraceListItem {
  trace_id: string;
  source: 'run' | 'live';
  service_name: string | null;
  name: string;
  run_id: string | null;
  target_id: string | null;
  case_id: string | null;
  model: string | null;
  status: string;
  eval_passed: boolean | null;
  ttft_ms: number | null;
  e2e_ms: number;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
  tags: string[];
  input_preview: string | null;
  output_preview: string | null;
  error_message: string | null;
  created_at: string;
}

export interface PromoteTracePayload {
  suite_id: string;
  case_id?: string;
  tags?: string[];
  include_mock_tools?: boolean;
  add_json_schema?: boolean;
  judge_rubric?: string;
}

export interface ProviderTestInput {
  provider: TargetSpec['provider'];
  model: string;
  base_url?: string | null;
  api_key?: string;
  api_key_env?: string | null;
  timeout_ms?: number;
}

export interface ProviderTestResult {
  ok: boolean;
  latency_ms: number;
  ttft_ms: number | null;
  model: string;
  provider: string;
  preview: string;
  error: string | null;
}

export interface PlaygroundVariantInput extends Omit<ProviderTestInput, 'timeout_ms'> {
  id: string;
  label?: string;
  system_prompt?: string;
  params?: Record<string, unknown>;
  mock_profile?: string;
}

export interface PlaygroundResultItem {
  id: string;
  label: string;
  provider: TargetSpec['provider'];
  model: string;
  status: string;
  output_text: string | null;
  error_message: string | null;
  ttft_ms: number | null;
  e2e_ms: number;
  tps: number | null;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
  evaluators: EvaluatorOutcome[];
  eval_passed: boolean | null;
  eval_score: number | null;
  trace_id: string | null;
  diff_lines: DiffLine[];
}

export interface PlaygroundRunResponse {
  baseline_id: string;
  results: PlaygroundResultItem[];
}
