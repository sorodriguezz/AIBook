import { useMemo, useState } from "react";
import { engine } from "../lib/api";
import { friendlyError } from "../lib/errors";
import { recommend } from "../lib/estimate";
import { t } from "../lib/i18n";
import { askConsent, COMPANY, scopesFor } from "../lib/providers";
import { installedModels, modelSpec, useApp } from "../lib/store";
import type { Job, ProviderId, Usage } from "../lib/types";
import { Button } from "./ui";

/** Who has been reading this book and how much, with a way to stop it. Nothing for local books. */
export function ProviderNote({ job }: { job: Job }) {
  const [note, setNote] = useState<string | null>(null);
  if (job.options.kind !== "cli") return null;
  const provider = job.options.provider as ProviderId;
  const usage: Usage = job.stats?.usage ?? {};
  const tokens = (usage.prompt_tokens ?? 0) + (usage.completion_tokens ?? 0);
  const withdraw = async () => {
    try {
      await engine.withdrawConsent(job.input_path, provider);
      setNote(t("job.withdrawn", { c: COMPANY[provider] }));
    } catch (e) {
      setNote(friendlyError(e));
    }
  };
  return (
    <div className="mt-1.5 flex flex-wrap items-center gap-x-3 text-[12px] text-ink-3">
      <span>{t("job.sentTo", { c: COMPANY[provider] })}</span>
      {!!usage.requests && <span className="tabular">{t(usage.estimated ? "job.usageGuess" : "job.usage", { r: usage.requests, n: tokens.toLocaleString() })}</span>}
      <button className="underline-offset-2 hover:text-ink-2 hover:underline" onClick={() => void withdraw()}>{t("job.withdraw")}</button>
      {note && <span role="status" className="w-full text-ink-2">{note}</span>}
    </div>
  );
}

/** Why a book is waiting on its provider, and what can be done. The change of model is always the person's. */
export default function ProviderPanel({ job }: { job: Job }) {
  const { catalog, installed, settings, hardware } = useApp();
  const [more, setMore] = useState("100");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const code: string = job.stats.error_code;
  const params: Record<string, string> = job.stats.error_params ?? {};
  const usage: Usage = job.stats.usage ?? {};
  const { provider, model, max_requests, max_tokens } = job.options;

  const local = useMemo(() => {
    const here = installedModels();
    const pick = here.length ? recommend(here, job.src, job.tgt, settings.ctxSize, hardware) ?? here[0] : null;
    return pick && modelSpec(pick.id);
  }, [catalog, installed, settings.ctxSize, hardware, job.src, job.tgt]);

  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
    } catch (e) {
      setError(friendlyError(e));
    } finally {
      setBusy(false);
    }
  };
  const allow = async () => {
    if (await askConsent(job.input_path, provider, scopesFor(job.quality))) await engine.resume(job.id);
  };
  const extend = () => {
    const extra = Math.max(1, Math.floor(Number(more)) || 1);
    return engine.resume(job.id, {
      kind: "cli", provider, model: model ?? null,
      max_requests: params.unit === "requests" ? (usage.requests ?? 0) + extra : max_requests ?? null,
      max_tokens: params.unit === "tokens" ? null : max_tokens ?? null,
    });
  };
  return (
    <div className="mt-6 rounded-xl bg-ribbon-soft px-4 py-3 text-[13px]" role="status">
      <div className="font-medium">{friendlyError(new Error(job.error ?? ""), code, params)}</div>
      <div className="mt-1 text-ink-2">{t("job.waitingProvider")}</div>
      {params.detail && <div className="mt-1 break-words text-[12px] text-ink-3">{t("job.providerSaid", { d: params.detail })}</div>}
      <div className="mt-3 flex flex-wrap items-center gap-3">
        {code === "provider_consent" && <Button disabled={busy} onClick={() => void act(allow)}>{t("job.allow")}</Button>}
        {code === "provider_budget" && <>
          {params.unit === "requests" && (
            <label className="flex items-center gap-2 text-[12.5px]">{t("job.moreRequests")}
              <input type="number" min={1} value={more} onChange={(e) => setMore(e.target.value)} className="h-9 w-[90px] rounded-full border border-rule bg-card px-3 outline-none focus:border-ink-3" />
            </label>
          )}
          <Button disabled={busy} onClick={() => void act(extend)}>{t("job.continueWithMore")}</Button>
        </>}
        {local && job.options.kind === "cli" && (
          <Button variant="quiet" disabled={busy} onClick={() => void act(() => engine.resume(job.id, local.spec, local.model.id))}>
            {t("job.continueLocal", { m: local.model.name })}
          </Button>
        )}
      </div>
      {error && <p role="alert" className="mt-2 text-ribbon">{error}</p>}
    </div>
  );
}
