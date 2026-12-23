import { create } from "zustand";
import { engine } from "./api";
import type { BookInfo, ModelConfig, Provider, ProviderId, Quality, Scope } from "./types";

/** Who receives the text. The program runs here; the model does not. */
export const COMPANY: Record<ProviderId, string> = { codex: "OpenAI", claude: "Anthropic", "gemini-api": "Google", gemini: "Google" };
export const PROVIDER_NAME: Record<ProviderId, string> = { codex: "Codex", claude: "Claude Code", "gemini-api": "Gemini API", gemini: "Gemini CLI" };

export const scopesFor = (quality: Quality): Scope[] =>
  ({ fast: ["translation"], high: ["analysis", "translation"], best: ["analysis", "translation", "review"] } as Record<Quality, Scope[]>)[quality];

/** States in which asking it for something makes sense. */
export const usable = (p: Provider | undefined) => !!p && !["missing", "incompatible", "unsafe"].includes(p.state);

/** The name of a job's model, for people. */
export function modelName(options: Record<string, any>, modelId: string, catalogName?: string): string {
  if (options.kind !== "cli") return catalogName ?? modelId;
  const name = PROVIDER_NAME[options.provider as ProviderId] ?? options.provider;
  return options.model ? `${name} · ${options.model}` : name;
}

/** Who wrote a stored proposal: "claude:default", "codex:gpt-5" or the file name of a local model. */
export function authorName(modelId: string): string {
  const [provider, ...model] = modelId.split(":");
  const name = PROVIDER_NAME[provider as ProviderId];
  if (!name) return modelId;
  return model.join(":") === "default" ? name : `${name} · ${model.join(":")}`;
}

/** How many times a book will be sent, very roughly: enough to choose a limit. */
export function roughRequests(info: BookInfo, quality: Quality): number | null {
  if (!info.tokens) return null;
  const analysis = quality === "fast" ? 0 : (quality === "best" ? info.tokens / 9000 : Math.min(24, info.tokens / 9000)) + 3;
  if (info.format === "pdf") return Math.ceil(analysis + (info.pages ?? 1) * 2.5);
  const pieces = info.tokens / 2000 + (info.chapters ?? 0);
  return Math.ceil(analysis + pieces * (quality === "best" ? 2 : 1));
}

export interface ConsentRequest {
  path: string;
  provider: ProviderId;
  scopes: Scope[];
  resolve: (given: boolean) => void;
}

export const useConsent = create<{ request: ConsentRequest | null }>(() => ({ request: null }));

/** Asks the person before a book is sent anywhere, once per book, provider and use. */
export async function askConsent(path: string, provider: ProviderId, scopes: Scope[]): Promise<boolean> {
  const given = await engine.consents(path, provider);
  const missing = scopes.filter((s) => !given.includes(s));
  if (!missing.length) return true;
  const agreed = await new Promise<boolean>((resolve) => useConsent.setState({ request: { path, provider, scopes: missing, resolve } }));
  useConsent.setState({ request: null });
  if (agreed) await engine.giveConsent(path, provider, missing);
  return agreed;
}

export const cliConfig = (provider: ProviderId, model: string, maxRequests: number | null): ModelConfig =>
  ({ kind: "cli", provider, model: model.trim() || null, max_requests: maxRequests });
