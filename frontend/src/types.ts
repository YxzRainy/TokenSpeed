export type Protocol = 'chat_completions' | 'responses' | 'anthropic'
export interface Connection {
  id: string; name: string; base_url: string; model: string; protocol: Protocol;
  api_key_env?: string; has_api_key?: boolean; secret_storage?: 'session' | 'keychain';
  max_tokens_parameter?: string; send_temperature?: boolean;
  is_demo?: boolean; target_id?: string; source_kind?: 'api' | 'codex_cli' | 'qoder_cli'; transport?: string;
}
export interface ModelCatalog { models: { id: string; name?: string }[]; count: number; truncated?: boolean }
export interface TestTarget { connection_id: string; model: string }
export interface Preset { id: string; name: string; description: string; prompt: string }
export interface Measurement {
  id: string; connection_id: string; connection_name: string; model: string; protocol: Protocol;
  status: string; error?: string | null; duration_ms?: number | null; ttft_ms?: number | null;
  first_text_ms?: number | null; input_tokens?: number | null; output_tokens?: number | null;
  reasoning_tokens?: number | null; cache_read_tokens?: number | null; avg_tps?: number | null;
  request_effort?: string | null; request_effort_at?: string | null;
  token_source?: string; text_chars?: number; reasoning_chars?: number; tool_chars?: number;
  started_at?: string; end_time?: string; source?: string; transport?: string; timing_source?: string; client_version?: string;
  duration_scope?: string; turn_ttft_ms?: number | null; match_method?: 'cursor_attempt_window';
  speed_unavailable_reason?: string | null;
  thread_id?: string; is_subagent?: boolean; total_tokens?: number | null; turn_id?: string;
}
export interface ConnectionSummary {
  connection_id: string; connection_name: string; model: string; completed: number; success: number;
  success_rate: number; avg_tps?: number | null; ttft_ms?: number | null; first_text_ms?: number | null;
  duration_ms?: number | null; output_tokens?: number | null; p50_ttft_ms?: number | null; p95_ttft_ms?: number | null;
  target_id?: string; min_tps?: number | null; max_tps?: number | null; p50_tps?: number | null; p95_tps?: number | null;
  tps_stddev?: number | null; p50_duration_ms?: number | null; p95_duration_ms?: number | null; known_speed_samples?: number;
}
export interface Summary {
  total: number; completed: number; success: number; error: number; cancelled: number; success_rate: number;
  avg_tps?: number | null; ttft_ms?: number | null; duration_ms?: number | null; output_tokens?: number | null;
  p50_ttft_ms?: number | null; p95_ttft_ms?: number | null; by_connection: ConnectionSummary[];
  min_tps?: number | null; max_tps?: number | null; p50_tps?: number | null; p95_tps?: number | null;
  tps_stddev?: number | null; p50_duration_ms?: number | null; p95_duration_ms?: number | null; known_speed_samples?: number;
}
export interface Run {
  id: string; status: string; engine: string; created_at: string;
  config: Record<string, unknown>; connection_snapshots: Connection[]; results: Measurement[]; summary: Summary; error?: string;
  guidellm_reports?: { connection_id: string; connection_name: string; model?: string; engine: string; status: string; report?: unknown; error?: string }[];
}
export interface Health { status: string; version: string; guidellm: { available: boolean; installed: boolean; version?: string }; observing: boolean }
export interface ToolCall { id: string; name: string; start_time?: string | number; end_time?: string | number; duration_ms?: number | null; status: string; phases?: {id: string; name: string; phase: string; duration_ms?: number | null; status: string}[] }
export interface AgentSession {
  details_pending?: boolean
  details_version?: number
  id: string; agent: string; client_version?: string; model?: string; started_at?: string; last_seen?: string;
  source: string; turn_count?: number; capabilities: string[]; calls: Measurement[]; trace_calls?: Measurement[]; tools: ToolCall[];
  turns: { id: string; duration_ms?: number | null; status: string }[];
  output_tokens?: number | null; request_count: number; avg_tps?: number | null; speed_unavailable_reason?: string | null;
  throughput_tps?: number | null; throughput_window_ms?: number | null;
  throughput_output_tokens?: number | null; throughput_known_samples?: number;
}
export interface WorkBuddyState {
  status: 'watching' | 'waiting' | 'not_installed' | 'unavailable' | 'paused' | 'stopped' | 'unknown';
  running?: boolean | null;
  installed: boolean; version?: string; message: string; supported: boolean;
  last_scan_at?: string | null; last_received?: string | null; capabilities: string[];
  read_mode?: 'history' | 'log'; listening?: boolean; last_record_at?: string | null
  usage_available?: boolean; timing_available?: boolean; received?: number;
  active_sessions?: { session_id: string; state: string; last_seen: string; turn_id?: string;
    model?: string; request_effort?: string; request_effort_at?: string }[];
}
export type QoderState = WorkBuddyState & { model_labels?: Record<string, string> }
export type CursorState = WorkBuddyState
export interface ConversationSummary {
  id: string; agent: import('./localAgentMetrics').LocalAgent; session_id: string; root_turn_id?: string;
  started_at?: string; observed_at?: string; end_time?: string; last_seen: string;
  status: 'running' | 'completed' | 'incomplete' | 'error' | 'cancelled';
  primary_models?: string[]
  auto_review_call_count?: number
  reasoning_effort?: string | null
  request_effort?: string | null
  request_effort_at?: string | null
  service_tier?: string | null
  service_tier_mixed?: boolean
  speed_baseline?: { turn_count: number; avg_tps: number } | null
  service_tier_at?: string | null
  service_tier_source?: 'turn_context' | 'feedback_tags' | null
  duration_ms: number | null; duration_scope: 'conversation' | 'observed_calls' | 'unknown';
  avg_tps: number | null; input_tokens: number | null; cache_read_tokens: number | null;
  output_tokens: number | null; reasoning_tokens: number | null; total_tokens: number | null;
  uncached_input_tokens: number | null; call_count: number; subagent_count: number;
  usage_complete: boolean; boundary_complete: boolean; models: string[]; single_model?: string | null; calls: Measurement[];
  source: string; speed_unavailable_reason?: string | null;
}
export type CodexTier = 'standard' | 'fast' | 'ultrafast'
export type CodexTierFilter = 'all' | CodexTier
export type CodexTierCounts = Partial<Record<CodexTier | 'mixed' | 'unknown', number>>
export interface CodexTokenWindow {
  target_tokens: number
  total_tokens: number
  output_tokens: number | null
  duration_ms: number | null
  avg_tps: number | null
  turn_count: number
  tier_counts?: CodexTierCounts
  chart?: { end_time: string; avg_tps: number; models: string[] }[]
  session_count: number
  skipped_turns: number
  start_time: string | null
  end_time: string | null
  estimated: boolean
}
export interface DailyUsage {
  response_count: number
  total_tokens: number | null
  input_tokens: number | null
  output_tokens: number | null
  cache_read_tokens: number | null
  missing_totals: number
}

export interface CloudEstimate {
  session: string
  day: string
  model: string | null
  label: string | null
  turns: number
  failed: number
  messages: number
  assistant: number
  commands: number
  truncated: boolean
}

export interface CodexTierSnapshot {
  token_window: CodexTokenWindow
  models: { id: string; token_window: CodexTokenWindow }[]
  older: ConversationSummary[]
}
export interface AgentState extends Partial<Record<import('./localAgentMetrics').NativeLocalAgent, WorkBuddyState>> {
  loading_history?: boolean
  history_error?: boolean
  codex_live?: ConversationSummary[]
  latest_speeds?: Partial<Record<import('./localAgentMetrics').NativeLocalAgent, ConversationSummary>>
  codex_fast?: CodexTierSnapshot
  codex_standard?: CodexTierSnapshot
  codex_ultrafast?: CodexTierSnapshot
  codex_session_titles?: Record<string, string>
  codex_model_sessions?: { model: string; session_id: string; turn_count: number; response_count: number; total_tokens: number; last_seen: string }[]
  cloud_estimates?: { as_of: string; tokenizer: string; sessions: CloudEstimate[] } | null
  codex_today?: DailyUsage & { date: string; turn_count: number; models: (DailyUsage & { model: string | null })[] }
  chatgpt_today?: { count: number; sessions: { id: string; updated_at: string; work: boolean }[] } | null
  observing: boolean; sessions: AgentSession[]; conversations?: ConversationSummary[]; codex_last_response_at?: string | null; codex_token_window?: CodexTokenWindow; codex_models?: { id: string; token_window: CodexTokenWindow }[]; codex_model_catalog?: { id: string; label: string }[]; diagnostics?: Record<string, unknown>; workbuddy?: WorkBuddyState; qoder?: QoderState; cursor?: CursorState; opencode?: WorkBuddyState; zcode?: WorkBuddyState; kimi?: WorkBuddyState; minimax?: WorkBuddyState }
export interface Setup { supported?: boolean; title: string; instructions: string[]; snippet: string; notes: string[]; capabilities: string[]; docs_url: string }
export interface LivePoint { time: number; rate: number }
export interface LiveRequest { id: string; model?: string; connection_name?: string; elapsed_ms: number; text_chars: number; reasoning_chars: number; tool_chars: number; char_rate: number; preview: string; points: LivePoint[] }
