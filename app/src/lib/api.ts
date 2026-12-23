import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import type {
  Benchmark,
  Bible,
  GlossaryFile,
  BookInfo,
  BookPreview,
  CatalogModel,
  Doubt,
  DownloadProgress,
  EpubReport,
  OpinionPlan,
  Hardware,
  InstalledModel,
  Job,
  ModelConfig,
  ModelSpec,
  PageAction,
  PageData,
  PageIssue,
  PagesOverview,
  Provider,
  ProviderId,
  ProviderProbe,
  Scope,
  Segment,
  SegmentCounts,
  SegmentPage,
  Usage,
} from "./types";

// ---- Rust side ---------------------------------------------------------------

export interface KindleStatus {
  provider: string;
  configured: boolean; // this build can send by email
  connected: boolean;
  sender: string;
  destination: string;
}

export interface KindleLimit {
  name: "attachment" | "message" | "amazon_mail" | "amazon_web";
  limit: number;
  actual: number;
  ok: boolean;
}

export interface KindleAttempt {
  id: string;
  file_name: string;
  size: number;
  edition: string;
  provider: string;
  state: "sending" | "accepted" | "uncertain" | "failed";
  code: string | null;
  at: number;
}

export interface KindleTicket {
  id: string;
  path: string;
  file_name: string;
  format: "pdf" | "epub";
  size: number;
  modified: number;
  edition: string;
  sender: string;
  destination: string;
  provider: string;
  limits: KindleLimit[];
  web: KindleLimit;
  blocked: string | null;
  previous: KindleAttempt | null;
}

/** Failures come as { code, detail }, like the engine's. */
async function kindle<T>(cmd: string, args?: Record<string, unknown>): Promise<T> {
  try {
    return await invoke<T>(cmd, args);
  } catch (e: any) {
    throw e?.code ? new EngineError(e.detail || e.code, 1, e.code) : e;
  }
}

export const native = {
  catalog: () => invoke<{ version: number; models: CatalogModel[] }>("catalog"),
  hardware: () => invoke<Hardware>("hardware_info"),
  installed: () => invoke<InstalledModel[]>("installed_models"),
  partialSize: (file: string) => invoke<number>("partial_size", { file }),
  startDownload: (req: { key: string; url: string; file: string; size: number; sha256: string }) =>
    invoke<void>("start_download", { req }),
  pauseDownload: (key: string) => invoke<void>("pause_download", { key }),
  cancelDownload: (key: string) => invoke<void>("cancel_download", { key }),
  deleteModel: (file: string) => invoke<void>("delete_model", { file }),
  engineLog: () => invoke<string | null>("engine_log"),
  setKeepAwake: (on: boolean) => invoke<void>("set_keep_awake", { on }),
  kindleStatus: () => kindle<KindleStatus>("kindle_status"),
  kindleConfigure: (sender: string, destination: string) => kindle<KindleStatus>("kindle_configure", { sender, destination }),
  /** Opens the system browser and waits for the person to decide. */
  kindleConnect: () => kindle<KindleStatus>("kindle_connect"),
  kindleCancelConnect: () => kindle<void>("kindle_cancel_connect"),
  /** false: forgotten here, but the provider could not be told. */
  kindleDisconnect: () => kindle<boolean>("kindle_disconnect"),
  kindlePrepare: (request: { path: string; edition: string; revision: string }) => kindle<KindleTicket>("kindle_prepare", { request }),
  /** Sends exactly what the ticket shows; the ticket works once. */
  kindleSend: (ticket: string, again: boolean) => kindle<KindleAttempt>("kindle_send", { ticket, again }),
  onDownload: (cb: (p: DownloadProgress) => void): Promise<UnlistenFn> =>
    listen<DownloadProgress>("download-progress", (e) => cb(e.payload)),
};

// ---- Python engine -----------------------------------------------------------

let enginePromise: Promise<{ url: string; token: string }> | null = null;

function engineInfo() {
  if (!enginePromise) {
    enginePromise = invoke<{ url: string; token: string }>("engine_info").catch((e) => {
      enginePromise = null;
      // "engine_start_failed\n<last log lines>" from the Rust side.
      const [code, ...log] = String(e).split("\n");
      throw new EngineError(log.join("\n") || code, 0, code === "engine_start_failed" ? code : "engine_down");
    });
  }
  return enginePromise;
}

export class EngineError extends Error {
  constructor(
    message: string,
    public status: number,
    public code: string | null = null,
    public params: Record<string, string> = {},
  ) {
    super(message);
  }
}

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const { url, token } = await engineInfo();
  let res: Response;
  try {
    res = await fetch(url + path, {
      method,
      headers: { "content-type": "application/json", "x-folio-token": token },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (e) {
    enginePromise = null; // engine may have crashed; the next call restarts it
    throw new EngineError(String(e), 0);
  }
  if (!res.ok) {
    let detail: any = res.statusText;
    try {
      detail = (await res.json()).detail ?? detail;
    } catch {}
    if (detail && typeof detail === "object" && "code" in detail) {
      throw new EngineError(detail.message, res.status, detail.code, detail.params ?? {});
    }
    throw new EngineError(typeof detail === "string" ? detail : JSON.stringify(detail), res.status);
  }
  return res.json() as Promise<T>;
}

export interface LibraryBook {
  path: string;
  title: string;
  author: string;
  language: string | null;
  format: "pdf" | "epub";
  pages?: number;
  chapters?: number;
  size: number;
  added: number;
  cover_id: string;
  has_cover: boolean;
}

export interface Conversion {
  id: string;
  input_path: string;
  output_path: string;
  target: "pdf" | "epub";
  options: Record<string, any>;
  status: "queued" | "running" | "done" | "failed" | "cancelled";
  progress: number;
  error: string | null;
  error_code: string | null;
  title: string;
  created_at: number;
  eta_seconds?: number | null;
}

export interface LlmStatus {
  running: boolean;
  model_path: string | null;
  ctx_size: number | null;
  busy: boolean;
  idle_seconds: number;
  unload_in: number | null;
}

export type { ModelSpec } from "./types";

export interface BookSettings {
  path: string;
  src: string;
  tgt: string;
  quality: string;
  model: ModelConfig;
  honorifics: string;
  glossary_seed: GlossaryFile | null;
  book_type: "literary" | "technical";
  low_memory?: boolean;
  review_scope?: "full" | "flagged";
}

export interface BookSample {
  kind: "epub" | "pdf" | "ocr";
  seconds: number;
  source_tokens: number;
  usage?: Usage | null; // only for a provider's program
  items: { source: string; target: string; chapter: number; flagged: boolean }[];
}

export const engine = {
  inspect: (path: string) => call<BookInfo>("POST", "/inspect", { path }),
  jobs: () => call<Job[]>("GET", "/jobs"),
  job: (id: string) => call<Job>("GET", `/jobs/${id}`),
  createJob: (req: BookSettings & {
    model_id: string;
    review_glossary: boolean;
    output_dir: string | null;
    benchmark: Benchmark | null;
    draft_id?: string | null;
  }) => call<Job>("POST", "/jobs", req),
  sample: (req: BookSettings & { draft_id?: string | null }) => call<BookSample>("POST", "/sample", req),
  pause: (id: string) => call("POST", `/jobs/${id}/pause`),
  /** Continue; with a model, continue with that one instead. */
  resume: (id: string, model?: ModelConfig, modelId = "") =>
    call("POST", `/jobs/${id}/resume${modelId ? `?model_id=${encodeURIComponent(modelId)}` : ""}`, model ?? null),
  resumeLighter: (id: string) => call("POST", `/jobs/${id}/resume?lighter=true`, null),
  cancel: (id: string) => call("POST", `/jobs/${id}/cancel`),
  remove: (id: string) => call("DELETE", `/jobs/${id}`),
  bible: (id: string) => call<Bible>("GET", `/jobs/${id}/bible`),
  saveBible: (id: string, bible: Bible) => call("PUT", `/jobs/${id}/bible`, bible),
  segments: (id: string, opts: { offset?: number; limit?: number; flagged?: boolean; q?: string } = {}) =>
    call<SegmentPage>(
      "GET",
      `/jobs/${id}/segments?offset=${opts.offset ?? 0}&limit=${opts.limit ?? 200}` +
        `&flagged=${!!opts.flagged}&q=${encodeURIComponent(opts.q ?? "")}`,
    ),
  activity: (id: string) => call<{ items: Segment[]; counts: SegmentCounts; saved_at?: number | null }>("GET", `/jobs/${id}/activity`),
  editSegment: (id: string, seg_id: string, text: string) => call<Segment>("PUT", `/jobs/${id}/segment`, { seg_id, text }),
  retranslate: (id: string, seg_id: string, instruction: string) =>
    call<{ text: string; problems: string[] }>("POST", `/jobs/${id}/segment/retranslate`, { seg_id, instruction }),
  /** Lays the EPUB out without exporting it, and each chapter as inert HTML. */
  preview: (id: string) => call<BookPreview>("GET", `/jobs/${id}/preview`),
  previewChapter: (id: string, mark: string, n: number) => call<{ html: string }>("GET", `/jobs/${id}/preview/${mark}/${n}`),
  doubts: (id: string) => call<Doubt[]>("GET", `/jobs/${id}/doubts`),
  /** What would be sent to a second model. Sends nothing. */
  previewOpinion: (id: string, seg_ids: string[]) => call<OpinionPlan>("POST", `/jobs/${id}/second-opinion/preview`, { seg_ids }),
  askOpinion: (id: string, seg_ids: string[], digest: string, model: ModelConfig) =>
    call<Doubt[]>("POST", `/jobs/${id}/second-opinion`, { seg_ids, digest, model }),
  settleProposal: (id: string, seg_id: string, accept: boolean) => call<Segment>("POST", `/jobs/${id}/proposal`, { seg_id, accept }),
  /** Rebuild the book from stored translations; with a label, as a separate partial file. */
  exportBook: (id: string, partialLabel?: string, asEpub = false) =>
    call<{ path: string }>("POST", `/jobs/${id}/export`, { partial_label: partialLabel ?? null, as_epub: asEpub }),
  /** The pages of a PDF before translating it; reused, so earlier corrections are kept. */
  draft: (path: string, src: string, tgt: string) => call<PagesOverview>("POST", "/drafts", { path, src, tgt }),
  pages: (id: string) => call<PagesOverview>("GET", `/jobs/${id}/pages`),
  issues: (id: string) => call<PageIssue[]>("GET", `/jobs/${id}/issues`),
  page: (id: string, n: number) => call<PageData>("GET", `/jobs/${id}/pages/${n}`),
  recognizePage: (id: string, n: number) => call<PageData>("POST", `/jobs/${id}/pages/${n}/recognize`),
  correctPage: (id: string, n: number, req: PageAction) => call<PageData>("POST", `/jobs/${id}/pages/${n}`, req),
  checkEpub: (path: string) => call<EpubReport>("POST", "/epub/check", { path }),
  exportGlossary: (id: string, path: string, bible?: Bible) =>
    call<{ path: string }>("POST", `/jobs/${id}/glossary/export`, { path, bible: bible ?? null }),
  readGlossary: (path: string) => call<GlossaryFile>("POST", "/glossary/read", { path }),
  library: (dir: string) => call<LibraryBook[]>("GET", `/library?dir=${encodeURIComponent(dir)}`),
  libraryImport: (dir: string, paths: string[]) => call<string[]>("POST", "/library/import", { dir, paths }),
  coverUrl: async (coverId: string) => {
    const { url, token } = await engineInfo();
    return `${url}/library/cover/${coverId}?token=${token}`;
  },
  conversions: () => call<Conversion[]>("GET", "/conversions"),
  convert: (req: { path: string; target: "pdf" | "epub"; options: Record<string, any>; out_dir: string | null; title?: string }) =>
    call<Conversion>("POST", "/conversions", req),
  cancelConversion: (id: string) => call("POST", `/conversions/${id}/cancel`),
  conversionView: async (id: string, n: number, which: "source" | "output") => {
    const { url, token } = await engineInfo();
    return `${url}/conversions/${id}/view?n=${n}&which=${which}&token=${token}`;
  },
  removeConversion: (id: string) => call("DELETE", `/conversions/${id}`),
  /** What is installed. Sends nothing and spends nothing. */
  providers: (refresh = false) => call<Provider[]>("GET", `/providers?refresh=${refresh}`),
  /** One real request with a sentence of ours: it may use the person's quota. */
  probeProvider: (id: ProviderId, model: string | null) => call<ProviderProbe>("POST", `/providers/${id}/probe`, { model }),
  consents: (path: string, provider: ProviderId) =>
    call<Scope[]>("GET", `/consents?path=${encodeURIComponent(path)}&provider=${provider}`),
  giveConsent: (path: string, provider: ProviderId, scopes: Scope[]) => call<Scope[]>("POST", "/consents", { path, provider, scopes }),
  withdrawConsent: (path: string, provider: ProviderId) =>
    call("DELETE", `/consents?path=${encodeURIComponent(path)}&provider=${provider}`),
  llmStatus: () => call<LlmStatus>("GET", "/llm/status"),
  llmStop: () => call<LlmStatus>("POST", "/llm/stop"),
  benchmark: (model: ModelSpec, tgt = "es") => call<Benchmark>("POST", "/benchmark", { model, tgt }),
  pageUrl: async (id: string, page: number, which: "source" | "output") => {
    const { url, token } = await engineInfo();
    return `${url}/jobs/${id}/page?n=${page}&which=${which}&token=${token}`;
  },
};

/** Subscribe to engine events, reconnecting if the socket drops. */
export function subscribeEvents(onEvent: (ev: any) => void, onReconnect: () => void): () => void {
  let ws: WebSocket | null = null;
  let closed = false;
  let retry = 500;

  const connect = async () => {
    try {
      const info = engineInfo();
      const { url, token } = await info;
      if (closed) return;
      ws = new WebSocket(url.replace(/^http/, "ws") + `/events?token=${token}`);
      ws.onmessage = (m) => onEvent(JSON.parse(m.data));
      ws.onopen = () => {
        if (retry !== 500) onReconnect();
        retry = 500;
      };
      ws.onclose = () => {
        if (closed) return;
        if (enginePromise === info) enginePromise = null;
        setTimeout(connect, (retry = Math.min(retry * 2, 8000)));
      };
    } catch {
      if (!closed) setTimeout(connect, (retry = Math.min(retry * 2, 8000)));
    }
  };
  connect();
  return () => {
    closed = true;
    ws?.close();
  };
}
