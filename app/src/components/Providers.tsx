import { useEffect, useState } from "react";
import { engine } from "../lib/api";
import { friendlyError } from "../lib/errors";
import { t, type Key } from "../lib/i18n";
import { COMPANY, usable } from "../lib/providers";
import { useApp } from "../lib/store";
import type { Provider, ProviderProbe } from "../lib/types";
import { Button } from "./ui";

const TONE: Record<Provider["state"], string> = {
  ready: "text-moss", unverified: "text-ink-2", auth: "text-amber", quota: "text-amber", network: "text-amber",
  missing: "text-ink-3", incompatible: "text-ribbon", unsafe: "text-ribbon",
};

/** Codex, Claude Code and Gemini, when the person already has them. AIBook never signs in for them. */
export default function Providers() {
  const { providers, refreshProviders } = useApp();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const refresh = async (again: boolean) => {
    setBusy(true);
    setError(null);
    try {
      await refreshProviders(again);
    } catch (e) {
      setError(friendlyError(e));
    } finally {
      setBusy(false);
    }
  };
  useEffect(() => { void refresh(false); }, []);
  return (
    <section className="mt-14">
      <div className="flex items-end justify-between gap-6">
        <div>
          <h2 className="display text-[26px] font-light">{t("pv.title")}</h2>
          <p className="mt-2 max-w-[600px] text-[13px] text-ink-2">{t("pv.intro")}</p>
        </div>
        <Button disabled={busy} onClick={() => void refresh(true)}>{busy ? <span className="breathe">{t("pv.looking")}</span> : t("pv.refresh")}</Button>
      </div>
      {error && <p role="alert" className="mt-3 text-[13px] text-ribbon">{error}</p>}
      <div className="mt-5 divide-y divide-rule rounded-[20px] border border-rule bg-card">
        {providers.map((p) => <Row key={p.id} p={p} onChange={(next) => useApp.setState({ providers: providers.map((x) => (x.id === next.id ? next : x)) })} />)}
      </div>
    </section>
  );
}

function Row({ p, onChange }: { p: Provider; onChange: (p: Provider) => void }) {
  const { settings, updateSettings } = useApp();
  const [probing, setProbing] = useState(false);
  const [result, setResult] = useState<ProviderProbe | null>(null);
  const [error, setError] = useState<string | null>(null);
  const model = settings.cliModels[p.id] ?? "";
  const probe = async () => {
    setProbing(true);
    setError(null);
    setResult(null);
    try {
      const r = await engine.probeProvider(p.id, model.trim() || null);
      setResult(r);
      onChange(r.status);
    } catch (e) {
      setError(friendlyError(e));
      engine.providers().then((list) => { const now = list.find((x) => x.id === p.id); if (now) onChange(now); }).catch(() => {});
    } finally {
      setProbing(false);
    }
  };
  return (
    <div className="px-6 py-5">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className="text-[15px] font-medium">{p.name}</span>
        <span className="text-[12px] text-ink-3">{COMPANY[p.id]}{p.version ? ` · ${p.version}` : ""}</span>
        <span role="status" className={`ml-auto text-[12.5px] ${TONE[p.state]}`}>{t(`pv.state.${p.state}` as Key)}</span>
      </div>
      <p className="mt-1.5 text-[12.5px] text-ink-2">{t(`pv.about.${p.id}` as Key)}</p>
      {p.state === "auth" && <p className="mt-1.5 text-[12.5px]">{t(p.id === "gemini" ? "pv.keyHint" : "pv.loginHint", { cmd: p.login })}</p>}
      {(p.state === "incompatible" || p.state === "unsafe") && p.detail && (
        <p className="mt-1.5 text-[12.5px] text-ink-2">{t(p.state === "incompatible" ? "pv.lacks" : "pv.unsafe", { d: p.detail })}</p>
      )}
      {usable(p) && (
        <div className="mt-3 flex flex-wrap items-center gap-3">
          <input
            aria-label={t("pv.model")} list={`models-${p.id}`} value={model} spellCheck={false}
            onChange={(e) => void updateSettings({ cliModels: { ...settings.cliModels, [p.id]: e.target.value } })}
            placeholder={t(p.default_model ? "pv.modelDefault" : "pv.modelNeeded")}
            className="h-9 w-[230px] rounded-full border border-rule bg-paper px-4 text-[13px] outline-none focus:border-ink-3"
          />
          <datalist id={`models-${p.id}`}>{p.models.map((m) => <option key={m} value={m} />)}</datalist>
          <Button disabled={probing || (!p.default_model && !model.trim())} onClick={() => void probe()}>
            {probing ? <span className="breathe">{t("pv.probing")}</span> : t("pv.probe")}
          </Button>
          <span className="flex-1 text-[11.5px] text-ink-3">{t("pv.probeHint")}</span>
        </div>
      )}
      {result && (
        <p role="status" className="mt-3 text-[12.5px] text-ink-2">
          {t("pv.probeOk", { s: result.seconds, n: result.prompt_tokens + result.completion_tokens })}{result.estimated ? ` (${t("pv.estimated")})` : ""} «{result.text}»
        </p>
      )}
      {error && <p role="alert" className="mt-3 text-[12.5px] text-ribbon">{error}</p>}
    </div>
  );
}
