export type LangCode = "en" | "es" | "fr" | "de" | "it" | "ja" | "zh";
export type Quality = "fast" | "high" | "best";
export type QuantKey = string;

export interface Quant {
  file: string;
  url: string;
  size: number;
  sha256: string;
}

export interface Geometry {
  architecture: string;
  layers: number;
  kv_layers: number;
  kv_heads: number;
  key_length: number;
  value_length: number;
  sliding_window: number | null;
  context_length: number;
}

export interface CatalogModel {
  id: string;
  name: string;
  family: string;
  repo: string;
  tier: "light" | "balanced" | "literary" | "premium" | "specialist";
  license: string;
  description: string;
  moe?: boolean;
  default_quant: QuantKey;
  quants: Record<QuantKey, Quant>;
  strengths: Record<LangCode, number>;
  geometry: Geometry;
}

export interface Hardware {
  os: string;
  arch: string;
  cpu: string;
  cores: number;
  ram_bytes: number;
  available_ram_bytes: number;
  unified_memory: boolean;
  gpus: { name: string; vram_bytes: number }[];
  gpu_budget_bytes: number;
  backend: string;
}

export interface InstalledModel {
  file: string;
  path: string;
  size: number;
}

export interface DownloadProgress {
  key: string;
  state: "downloading" | "verifying" | "done" | "paused" | "cancelled" | "error";
  downloaded: number;
  total: number;
  bytes_per_sec: number;
  eta_seconds: number | null;
  elapsed_seconds: number;
  error: string | null;
}

export interface Benchmark {
  prompt_tps: number | null;
  gen_tps: number | null;
  wall_seconds: number;
  sample_output: string;
  est_hours_300_pages: number | null;
  measured_at: number;
}

export type JobStatus =
  | "queued"
  | "running"
  | "paused"
  | "awaiting_glossary"
  | "done"
  | "failed"
  | "cancelled";

export interface Job {
  id: string;
  input_path: string;
  output_path: string | null;
  format: "epub" | "pdf";
  title: string | null;
  src: LangCode;
  tgt: LangCode;
  quality: Quality;
  model_id: string;
  options: Record<string, any> & { cover?: string };
  status: JobStatus;
  phase: string | null;
  progress: number;
  error: string | null;
  stats: Record<string, any>;
  created_at: number;
  updated_at: number;
  bible?: Bible | null;
}

export interface ProgressEvent {
  type: "progress";
  job_id: string;
  phase: string;
  detail: string;
  detail_kind?: "paragraphs" | "pages" | "chapters" | "sections" | "";
  progress: number;
  eta_seconds: number | null;
  elapsed_seconds: number;
  prompt_tps?: number;
  gen_tps?: number;
  preview?: { source: string; target: string };
}

export type ProviderId = "codex" | "claude" | "gemini-api" | "gemini";
export type Scope = "sample" | "analysis" | "translation" | "review" | "retranslate" | "second_opinion";

/** A passage with a concrete problem, and what another model proposed for it. */
export interface Doubt {
  seg_id: string;
  chapter: number;
  source: string;
  text: string;
  kinds: ("numbers" | "omission" | "terms" | "format")[];
  terms: string[];
  origin: { page: number; block: string } | null; // recognised with doubts: fix that first
  proposal: { text: string; model_id: string; problems: string[]; stale: boolean } | null;
}

/** Word for word what would be sent. */
export interface OpinionPlan {
  requests: { seg_ids: string[]; system: string; user: string }[];
  digest: string;
  tokens: number;
}

/** The EPUB as it would be exported now. `places`: page of the PDF → [chapter, element]. */
export interface BookPreview {
  mark: string;
  chapters: { title: string; listed: boolean }[];
  fixed: boolean;
  pages: number | null;
  places: Record<string, [number, number]> | null;
  checks: {
    chapters: { count: number; toc: number; broken: string[]; blank: number[] };
    tables: { count: number; wide: { chapter: number; columns: number }[] };
    links: { internal: number; external: number; broken: { chapter: number; text: string }[] };
    notes: { linked: number; broken: { chapter: number; text: string }[]; no_return: number; loose: number };
  };
}

/** llama-server on this computer. `kind` is missing in what earlier versions saved. */
export interface ModelSpec {
  kind?: "local";
  model_path: string;
  ctx_size: number;
  gpu_layers: number;
  threads?: number;
  cache_ram_mb?: number;
  batch_size?: number;
  micro_batch_size?: number;
  kv_cache?: "f16" | "q8_0" | "q4_0";
}

/** A provider's own program: chosen by name, never by path or command. */
export interface CliSpec {
  kind: "cli";
  provider: ProviderId;
  model: string | null; // null: the program's default
  max_requests?: number | null;
  max_tokens?: number | null;
}

export type ModelConfig = ModelSpec | CliSpec;

export interface Provider {
  id: ProviderId;
  name: string;
  // "unverified": installed and maybe signed in, but nothing has been asked yet.
  state: "missing" | "incompatible" | "unsafe" | "auth" | "unverified" | "ready" | "quota" | "network";
  version: string | null;
  path: string | null;
  login: string;
  api_only: boolean;
  models: string[];
  default_model: boolean;
  context_tokens: number;
  context_known: boolean;
  detail: string;
}

export interface ProviderProbe {
  status: Provider;
  text: string;
  seconds: number;
  prompt_tokens: number;
  completion_tokens: number;
  estimated: boolean;
}

export interface Usage {
  requests?: number;
  prompt_tokens?: number;
  completion_tokens?: number;
  seconds?: number;
  estimated?: boolean;
}

export interface BookInfo {
  format: "epub" | "pdf";
  title: string;
  detected_language: LangCode | null;
  cover?: string;
  pages?: number;
  chapters?: number;
  segments?: number;
  tokens?: number;
  scanned_pages?: number[];
  mixed_pages?: number[];
  book_type?: BookType;
}

export type BookType = "literary" | "technical";

export interface BibleCharacter {
  source: string;
  target?: string;
  aliases?: string[];
  gender?: string;
  voice?: string;
  address?: string;
}
export interface BibleTerm {
  source: string;
  target?: string;
  note?: string;
}
export interface Bible {
  style: { genre?: string; tone?: string; narration?: string; register?: string; notes?: string };
  characters: BibleCharacter[];
  terms: BibleTerm[];
  honorifics?: "adapt" | "keep";
}

export interface Segment {
  seg_id: string;
  kind: string;
  chapter: number; // chapter index (EPUB) or page number (PDF)
  source: string;
  draft: string | null;
  final: string | null;
  flags: string | null;
  edited: number;
}

export interface SegmentCounts {
  total: number;
  translated: number;
  flagged: number;
  edited: number;
}

export interface SegmentPage {
  items: Segment[];
  total: number;
  counts: SegmentCounts;
}

export interface ExportEvent {
  type: "export";
  job_id: string;
  state: "running" | "done" | "failed";
  progress: number;
  path: string;
  error: string | null;
  error_code: string | null;
  at: number;
  layout_issues?: LayoutIssue[];
}

export interface LayoutIssue {
  code: string;
  page?: number; // from 1
  count?: number;
  block?: string;
}

export type PageKind = "digital" | "scanned" | "mixed" | "illustration" | "empty";

/** One region of a page. Coordinates go from 0 to 1 over the displayed page. */
export interface PageBlock {
  id: string;
  order: number;
  cls: string;
  origin: "native" | "ocr" | "hidden_layer";
  polygon: [number, number][];
  text: string | null;
  corrected: string | null;
  confidence: number | null; // the engine's own score, not a probability
  reasons: string[];
  keep: boolean;
  human: boolean;
  review: boolean;
  editable: boolean;
}

export interface PageData {
  page: number;
  kind: PageKind;
  status: "ok" | "failed";
  reasons: string[];
  blocks: PageBlock[];
  undo: number;
}

export interface PagesOverview {
  job_id: string;
  pages: { page: number; kind: PageKind; needs_ocr: boolean; status: "ok" | "failed" | "pending"; review: number; reasons: string[] }[];
  sample: number[];
  partial: boolean;
  bible_stale: boolean;
}

export interface PageIssue {
  page: number;
  block: string | null;
  reasons: string[];
  text: string;
}

export interface PageAction {
  action: "text" | "accept" | "keep" | "use" | "move" | "merge" | "split" | "retry" | "undo";
  block?: string;
  blocks?: string[];
  text?: string;
  at?: number;
  to?: number;
}

export interface EpubReport {
  tool: "epubcheck" | "internal";
  valid: boolean;
  messages: { severity: string; id: string; message: string }[];
}

/** An AIBook glossary file, or another translation's bible used as one. */
export interface GlossaryFile extends Partial<Bible> {
  title?: string | null;
  src?: LangCode | null;
  tgt?: LangCode | null;
}
