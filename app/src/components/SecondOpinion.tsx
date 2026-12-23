import { useEffect, useMemo, useState } from "react";
import { engine } from "../lib/api";
import { friendlyError } from "../lib/errors";
import { t, type Key } from "../lib/i18n";
import { askConsent, authorName, cliConfig, COMPANY, PROVIDER_NAME, usable } from "../lib/providers";
import { installedModels, modelSpec, useApp } from "../lib/store";
import type { Doubt, Job, ModelConfig, OpinionPlan, ProviderId } from "../lib/types";
import { plain } from "./Reviewer";
import { Button, Select } from "./ui";

/** Passages with a concrete problem, and what another model would write. Nothing is sent
 *  before its exact text is on screen, and nothing changes until the person takes it. */
export default function SecondOpinion({ job, doubts, onDoubts, onEdited, onFixSource }: {
  job: Job;
  doubts: Doubt[];
  onDoubts: (d: Doubt[]) => void;
  onEdited?: () => void;
  onFixSource?: (at: { page: number; block: string }) => void;
}) {
  const providers = useApp((s) => s.providers).filter(usable);
  const cliModels = useApp((s) => s.settings.cliModels);
  const local = installedModels();
  const [chosen, setChosen] = useState<Set<string>>(new Set());
  const [picked, setWho] = useState<string | null>(null);
  const who = picked ?? (local.find((m) => m.id !== job.model_id) ?? local[0])?.id ?? providers[0]?.id ?? "";
  useEffect(() => { useApp.getState().refreshProviders().catch(() => {}); }, []);
  const [plan, setPlan] = useState<OpinionPlan | null>(null);
  const [busy, setBusy] = useState<"plan" | "ask" | string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const provider = providers.find((p) => p.id === who)?.id as ProviderId | undefined;
  const ids = useMemo(() => doubts.filter((d) => chosen.has(d.seg_id)).map((d) => d.seg_id), [doubts, chosen]);

  const act = async (what: string, run: () => Promise<void>) => {
    setBusy(what);
    setError(null);
    try {
      await run();
    } catch (e) {
      setError(friendlyError(e));
      // Answers that arrived before a failure are kept.
      if (what !== "plan") await engine.doubts(job.id).then(onDoubts).catch(() => {});
    } finally {
      setBusy(null);
    }
  };
  const toggle = (id: string) => {
    setPlan(null);
    setChosen((c) => { const n = new Set(c); if (!n.delete(id)) n.add(id); return n; });
  };
  const show = () => act("plan", async () => setPlan(await engine.previewOpinion(job.id, ids)));
  const ask = () => act("ask", async () => {
    const model: ModelConfig | undefined = provider ? cliConfig(provider, cliModels[provider] ?? "", null) : modelSpec(who)?.spec;
    if (!model || !plan) return;
    if (provider && !(await askConsent(job.input_path, provider, ["second_opinion"]))) return;
    onDoubts(await engine.askOpinion(job.id, ids, plan.digest, model));
    setPlan(null);
    setChosen(new Set());
  });
  const settle = (d: Doubt, accept: boolean) => act(d.seg_id, async () => {
    await engine.settleProposal(job.id, d.seg_id, accept);
    onDoubts(await engine.doubts(job.id));
    if (accept) onEdited?.();
  });

  const selectable = doubts.filter((d) => !d.origin && !d.proposal);
  return (
    <div>
      <p className="mb-3 max-w-[640px] text-[12.5px] text-ink-2">{t("so.intro")}</p>
      {!!selectable.length && (
        <Button variant="quiet" className="-ml-2 mb-1" onClick={() => { setPlan(null); setChosen(new Set(chosen.size ? [] : selectable.map((d) => d.seg_id))); }}>
          {t(chosen.size ? "so.none" : "so.all", { n: selectable.length })}
        </Button>
      )}
      <ul className="border-t border-rule">
        {doubts.map((d) => (
          <li key={d.seg_id} className="border-b border-rule/60 py-3.5">
            <div className="mb-1.5 flex flex-wrap items-center gap-2 text-[11.5px]">
              {!d.proposal && (
                <input type="checkbox" checked={chosen.has(d.seg_id)} onChange={() => toggle(d.seg_id)}
                  aria-label={t("so.pick", { t: plain(d.source).slice(0, 60) })} className="h-4 w-4 accent-[var(--ribbon)]" />
              )}
              {d.kinds.map((k) => <span key={k} className="rounded-full bg-paper-2 px-2 py-0.5 text-ink-2">{t(`so.kind.${k}` as Key)}</span>)}
              {!!d.terms.length && <span className="text-ink-3">{d.terms.join(", ")}</span>}
            </div>
            {d.origin && (
              <div className="mb-2 flex flex-wrap items-center gap-2 rounded-xl bg-paper-2 px-3 py-1.5 text-[12.5px]">
                <span className="flex-1">{t("so.origin", { n: d.origin.page + 1 })}</span>
                {onFixSource && <Button variant="quiet" onClick={() => onFixSource(d.origin!)}>{t("so.fixSource")} →</Button>}
              </div>
            )}
            <div className="grid grid-cols-2 gap-x-10">
              <p className="reading text-ink-3">{plain(d.source)}</p>
              <div>
                {d.proposal && <div className="eyebrow mb-1">{t("so.current")}</div>}
                <p className="reading">{plain(d.text)}</p>
                {d.proposal && (
                  <div className="mt-3 rounded-xl border border-rule bg-card px-3 py-2" role="group" aria-label={t("so.proposal", { m: authorName(d.proposal.model_id) })}>
                    <div className="eyebrow mb-1">{t("so.proposal", { m: authorName(d.proposal.model_id) })}</div>
                    <p className="reading">{plain(d.proposal.text)}</p>
                    {!!d.proposal.problems.length && <p className="mt-1 text-[12px] text-amber">{t("rv.problems", { p: d.proposal.problems.join("; ") })}</p>}
                    {d.proposal.stale && <p className="mt-1 text-[12px] text-ink-2">{t("so.stale")}</p>}
                    <div className="-ml-2 mt-1 flex gap-1">
                      {!d.proposal.stale && <Button variant="quiet" disabled={!!busy} onClick={() => settle(d, true)}>{t("so.take")}</Button>}
                      <Button variant="quiet" disabled={!!busy} onClick={() => settle(d, false)}>{t("so.keep")}</Button>
                    </div>
                  </div>
                )}
              </div>
            </div>
          </li>
        ))}
      </ul>

      {error && <p role="alert" className="mt-4 rounded-xl bg-ribbon-soft px-3 py-2 text-[12.5px]">{error}</p>}
      {!local.length && !providers.length ? <p className="mt-4 text-[12.5px] text-ink-3">{t("so.noModel")}</p> : (
        <div className="sticky bottom-0 z-10 -mx-2 mt-4 flex flex-wrap items-center gap-3 bg-paper px-2 py-3">
          <span className="text-[12.5px] text-ink-2">{t("so.who")}</span>
          <div className="w-[280px]">
            <Select value={who} onChange={setWho} label={t("so.who")}>
              {local.map((m) => <option key={m.id} value={m.id}>{m.name} · {t("so.here")}</option>)}
              {providers.map((p) => <option key={p.id} value={p.id}>{PROVIDER_NAME[p.id]} · {COMPANY[p.id]}</option>)}
            </Select>
          </div>
          <Button disabled={!ids.length || !!busy} onClick={show}>{t("so.preview", { n: ids.length })}</Button>
        </div>
      )}

      {plan && (
        <section aria-label={t("so.planTitle")} className="rise mt-5 rounded-2xl border border-rule bg-card p-5">
          <h3 className="text-[14px] font-medium">{t("so.planTitle")}</h3>
          <p className="mt-1 text-[12.5px] text-ink-2">
            {provider ? t("so.planSent", { c: COMPANY[provider], n: plan.requests.length, k: plan.tokens })
              : t("so.planLocal", { n: plan.requests.length, k: plan.tokens })}
          </p>
          <div className="mt-3 max-h-[320px] space-y-3 overflow-y-auto">
            {plan.requests.map((r, i) => (
              <pre key={i} className="whitespace-pre-wrap break-words rounded-xl bg-paper px-3 py-2 font-mono text-[11.5px] leading-relaxed text-ink-2">{r.system}{"\n\n"}{r.user}</pre>
            ))}
          </div>
          <div className="mt-4 flex justify-end gap-2">
            <Button variant="quiet" disabled={!!busy} onClick={() => setPlan(null)}>{t("rv.cancel")}</Button>
            <Button variant="primary" disabled={!!busy} onClick={ask}>
              {busy === "ask" ? <span className="breathe">{t("so.asking")}</span> : provider ? t("so.send", { c: COMPANY[provider] }) : t("so.askLocal")}
            </Button>
          </div>
        </section>
      )}
    </div>
  );
}
