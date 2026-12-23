import { openUrl } from "@tauri-apps/plugin-opener";
import { useEffect, useState, type ReactNode } from "react";
import { native, type KindleStatus } from "../lib/api";
import { friendlyError } from "../lib/errors";
import { t } from "../lib/i18n";
import { Button } from "./ui";

const input = "h-10 w-full select-text rounded-xl border border-rule bg-card px-3.5 text-[13.5px] outline-none focus:border-ink-2 disabled:opacity-60";

export default function KindleSettings() {
  const [status, setStatus] = useState<KindleStatus | null>(null);
  const [destination, setDestination] = useState("");
  const [busy, setBusy] = useState<"save" | "connect" | "disconnect" | "copy" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const show = (s: KindleStatus) => {
    setStatus(s);
    setDestination(s.destination);
  };
  useEffect(() => { native.kindleStatus().then(show).catch((e) => setError(friendlyError(e))); }, []);

  const run = async (what: NonNullable<typeof busy>, work: () => Promise<unknown>) => {
    setBusy(what);
    setError(null);
    setNote(null);
    try {
      await work();
    } catch (e) {
      setError(friendlyError(e));
    } finally {
      setBusy(null);
    }
  };
  const save = () => run("save", async () => {
    show(await native.kindleConfigure(destination));
    setNote(t("kd.saved"));
  });
  const connect = () => run("connect", async () => {
    const s = await native.kindleConnect();
    setStatus(s); // an address typed meanwhile stays as it is
  });
  const disconnect = () => run("disconnect", async () => {
    const told = await native.kindleDisconnect();
    setStatus(await native.kindleStatus());
    setNote(t(told ? "kd.disconnected" : "kd.disconnectedOffline"));
  });
  const copy = () => run("copy", async () => {
    await navigator.clipboard.writeText(status!.sender);
    setNote(t("kd.copied"));
  });
  const changed = !!status && destination.trim() !== status.destination;

  return (
    <section aria-label={t("kd.settings")}>
      <div className="eyebrow mb-2">{t("kd.settings")}</div>
      <div className="rounded-2xl border border-rule bg-card/60 p-5">
        <p className="text-[12.5px] leading-relaxed text-ink-2">{t("kd.settingsHint")}</p>
        {status && !status.configured ? (
          <p className="mt-3 rounded-xl bg-paper-2 px-4 py-3 text-[12.5px] text-ink-2">{t("err.kindle_not_configured")}</p>
        ) : status && (
          <>
            <ol className="mt-5 space-y-5">
              <Step n={1} done={status.connected} title={t("kd.step1")}>
                {status.connected ? (
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                    <span role="status" className="select-text break-all text-moss">{t("kd.connected")}: {status.sender}</span>
                    <Button variant="quiet" disabled={!!busy} onClick={disconnect}>{t("kd.disconnect")}</Button>
                  </div>
                ) : (
                  <>
                    <p>{t("kd.step1Hint")}</p>
                    <div className="mt-2.5 flex flex-wrap items-center gap-3">
                      {busy === "connect"
                        ? <Button onClick={() => native.kindleCancelConnect()}>{t("kd.cancelConnect")}</Button>
                        : <Button variant="primary" disabled={!!busy} onClick={connect}>{t("kd.connect")}</Button>}
                      {busy === "connect" && <span role="status" className="breathe">{t("kd.waiting")}</span>}
                    </div>
                  </>
                )}
              </Step>
              <Step n={2} title={t("kd.step2")}>
                <p>{t("kd.step2Hint", { email: (status.connected && status.sender) || t("kd.yourGmail") })}</p>
                <div className="mt-2.5 flex flex-wrap gap-2">
                  <Button onClick={() => openUrl("https://www.amazon.com/mycd")}>{t("kd.openAmazon")}</Button>
                  {status.connected && <Button disabled={!!busy} onClick={copy}>{t("kd.copyEmail")}</Button>}
                </div>
              </Step>
              <Step n={3} done={!!status.destination && !changed} title={t("kd.step3")}>
                <p>{t("kd.step3Hint")}</p>
                <form className="mt-2.5 flex gap-2" onSubmit={(e) => { e.preventDefault(); if (changed && !busy) void save(); }}>
                  <input className={input} type="text" inputMode="email" autoCapitalize="off" autoCorrect="off" spellCheck={false} aria-label={t("kd.destination")}
                    value={destination} placeholder="nombre_123@kindle.com" onChange={(e) => setDestination(e.target.value)} />
                  {changed && <Button type="submit" variant="primary" disabled={!!busy}>{t("rv.save")}</Button>}
                </form>
              </Step>
            </ol>
            <p className="mt-5 text-[12px] leading-relaxed text-ink-3">{t("kd.permission")}</p>
          </>
        )}
        {note && <p role="status" className="mt-3 text-[12.5px] text-ink-2">{note}</p>}
        {error && <p role="alert" className="mt-3 rounded-xl bg-ribbon-soft px-4 py-3 text-[13px]">{error}</p>}
      </div>
    </section>
  );
}

function Step({ n, done, title, children }: { n: number; done?: boolean; title: string; children: ReactNode }) {
  return (
    <li className="flex gap-3.5">
      <span aria-hidden className={`tabular flex h-6 w-6 shrink-0 items-center justify-center rounded-full border text-[12px] ${done ? "border-moss text-moss" : "border-rule text-ink-2"}`}>{done ? "✓" : n}</span>
      <div className="min-w-0 flex-1 text-[12.5px] leading-relaxed text-ink-2">
        <h3 className="mb-1 text-[14px] font-medium leading-6 text-ink">{title}</h3>
        {children}
      </div>
    </li>
  );
}
