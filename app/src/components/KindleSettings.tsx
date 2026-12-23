import { openUrl } from "@tauri-apps/plugin-opener";
import { useEffect, useState } from "react";
import { native, type KindleStatus } from "../lib/api";
import { friendlyError } from "../lib/errors";
import { t } from "../lib/i18n";
import { Button, Field } from "./ui";

const input = "h-10 w-full select-text rounded-xl border border-rule bg-card px-3.5 text-[13.5px] outline-none focus:border-ink-2 disabled:opacity-60";

export default function KindleSettings() {
  const [status, setStatus] = useState<KindleStatus | null>(null);
  const [sender, setSender] = useState("");
  const [destination, setDestination] = useState("");
  const [busy, setBusy] = useState<"save" | "connect" | "disconnect" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const show = (s: KindleStatus) => {
    setStatus(s);
    setSender(s.sender);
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
  const save = async () => show(await native.kindleConfigure(sender, destination));
  const connect = () => run("connect", async () => {
    await save();
    show(await native.kindleConnect());
  });
  const disconnect = () => run("disconnect", async () => {
    const told = await native.kindleDisconnect();
    show(await native.kindleStatus());
    setNote(t(told ? "kd.disconnected" : "kd.disconnectedOffline"));
  });
  const changed = !!status && (sender !== status.sender || destination !== status.destination);

  return (
    <section aria-label={t("kd.settings")}>
      <div className="eyebrow mb-2">{t("kd.settings")}</div>
      <div className="rounded-2xl border border-rule bg-card/60 p-5">
        <p className="text-[12.5px] leading-relaxed text-ink-2">{t("kd.settingsHint")}</p>
        {status && !status.configured ? (
          <p className="mt-3 rounded-xl bg-paper-2 px-4 py-3 text-[12.5px] text-ink-2">{t("err.kindle_not_configured")}</p>
        ) : status && (
          <>
            <ol className="mt-4 list-decimal space-y-1.5 pl-5 text-[12.5px] leading-relaxed text-ink-2">
              <li>{t("kd.step1")}</li>
              <li>{t("kd.step2")} <button className="underline underline-offset-2 hover:text-ink" onClick={() => openUrl("https://www.amazon.com/mycd")}>{t("kd.openAmazon")}</button></li>
              <li>{t("kd.step3")}</li>
            </ol>
            <div className="mt-5 grid gap-4 sm:grid-cols-2">
              <Field label={t("kd.destination")}>
                <input className={input} type="email" value={destination} placeholder="nombre_123@kindle.com" onChange={(e) => setDestination(e.target.value)} />
              </Field>
              <Field label={t("kd.sender")}>
                <input className={input} type="email" value={sender} disabled={status.connected} placeholder="nombre@gmail.com" onChange={(e) => setSender(e.target.value)} />
              </Field>
            </div>
            <div className="mt-4 flex flex-wrap items-center gap-2">
              {changed && <Button disabled={!!busy} onClick={() => run("save", save)}>{t("rv.save")}</Button>}
              {status.connected ? (
                <Button variant="quiet" disabled={!!busy} onClick={disconnect}>{t("kd.disconnect")}</Button>
              ) : busy === "connect" ? (
                <Button onClick={() => native.kindleCancelConnect()}>{t("kd.cancelConnect")}</Button>
              ) : (
                <Button variant="primary" disabled={!!busy || !sender.trim() || !destination.trim()} onClick={connect}>{t("kd.connect")}</Button>
              )}
              <span role="status" className={`text-[12.5px] ${status.connected ? "text-moss" : "text-ink-3"}`}>
                {busy === "connect" ? t("kd.waiting") : t(status.connected ? "kd.connected" : "kd.notConnected")}
              </span>
            </div>
            <p className="mt-3 text-[12px] leading-relaxed text-ink-3">{t("kd.permission")}</p>
          </>
        )}
        {note && <p role="status" className="mt-3 text-[12.5px] text-ink-2">{note}</p>}
        {error && <p role="alert" className="mt-3 rounded-xl bg-ribbon-soft px-4 py-3 text-[13px]">{error}</p>}
      </div>
    </section>
  );
}
