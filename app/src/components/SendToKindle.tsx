import { openUrl, revealItemInDir } from "@tauri-apps/plugin-opener";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { engine, native, type Conversion, type KindleAttempt, type KindleStatus, type KindleTicket } from "../lib/api";
import { identify, type Deliverable } from "../lib/edition";
import { friendlyError } from "../lib/errors";
import { bytes } from "../lib/format";
import { t, type Key } from "../lib/i18n";
import { outputDir, useApp } from "../lib/store";
import { Button } from "./ui";

export const KINDLE_WEB = "https://www.amazon.com/sendtokindle";

/** The same action everywhere: library, finished translation and conversions. */
export function KindleButton({ path, className, variant }: { path: string; className?: string; variant?: "ghost" | "quiet" }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button className={className} variant={variant} onClick={() => setOpen(true)}>{t("kd.send")}</Button>
      {open && <SendToKindle path={path} onClose={() => setOpen(false)} />}
    </>
  );
}

export function SendToKindle({ path: first, onClose }: { path: string; onClose: () => void }) {
  const { jobs, conversions, exports, go } = useApp();
  const [path, setPath] = useState(first);
  const [status, setStatus] = useState<KindleStatus | null>(null);
  const [ticket, setTicket] = useState<KindleTicket | null>(null);
  const [again, setAgain] = useState(false);
  const [busy, setBusy] = useState<"send" | "rebuild" | null>(null);
  const [result, setResult] = useState<KindleAttempt | null>(null);
  const [web, setWeb] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copyId, setCopyId] = useState<string | null>(null);
  const panel = useRef<HTMLDivElement>(null);
  const item = identify(path, jobs, conversions);
  const { stale, edition, revision, jobId } = item;
  const copy = copyId ? conversions[copyId] : null;

  const prepare = useCallback(async () => {
    setTicket(null);
    setAgain(false);
    setError(null);
    try {
      setStatus(await native.kindleStatus());
      setTicket(await native.kindlePrepare({ path, edition, revision }));
    } catch (e) {
      setError(friendlyError(e));
    }
  }, [path, edition, revision]);
  useEffect(() => { if (!stale) void prepare(); }, [stale, prepare]);

  useEffect(() => {
    const before = document.activeElement as HTMLElement | null;
    panel.current?.focus();
    return () => before?.focus?.();
  }, []);

  const rebuilding = jobId ? exports[jobId] : undefined;
  useEffect(() => { // wait for the rebuild to end well before going on
    if (busy !== "rebuild" || !rebuilding || rebuilding.state === "running" || rebuilding.path !== path) return;
    setBusy(null);
    if (rebuilding.state === "failed") setError(friendlyError(new Error(rebuilding.error ?? ""), rebuilding.error_code));
  }, [busy, rebuilding, path]);
  const rebuild = async () => {
    setBusy("rebuild");
    setError(null);
    useApp.setState((s) => { const e = { ...s.exports }; delete e[jobId!]; return { exports: e }; });
    try {
      await engine.exportBook(jobId!, undefined, path.toLowerCase().endsWith(".epub") && jobs[jobId!].format === "pdf");
    } catch (e) {
      setBusy(null);
      setError(friendlyError(e));
    }
  };

  const send = async () => {
    if (!ticket || busy) return;
    setBusy("send");
    setError(null);
    try {
      if (jobId) { // it may have been corrected since this window opened
        const job = await engine.job(jobId);
        useApp.setState((s) => ({ jobs: { ...s.jobs, [jobId]: { ...s.jobs[jobId], ...job } } }));
        const fresh: Deliverable = identify(path, { [jobId]: job }, {});
        if (fresh.stale || fresh.revision !== revision) return;
      }
      setResult(await native.kindleSend(ticket.id, again));
    } catch (e) {
      await prepare();
      setError(friendlyError(e));
    } finally {
      setBusy(null);
    }
  };

  const openWeb = async () => {
    setError(null);
    try {
      await revealItemInDir(ticket?.path ?? path);
      await openUrl(KINDLE_WEB);
      setWeb(true);
    } catch (e) {
      setError(friendlyError(e));
    }
  };
  const lighter = async () => {
    setError(null);
    try {
      const c = await engine.convert({ path, target: ticket!.format, options: { optimize: true, label: t("kd.optimizedLabel") }, out_dir: outputDir() });
      useApp.setState((s) => ({ conversions: { ...s.conversions, [c.id]: c } }));
      setCopyId(c.id);
    } catch (e) {
      setError(friendlyError(e));
    }
  };

  const tooBig = !!ticket && (!ticket.web.ok || ticket.limits.some((l) => !l.ok));
  const canMail = !!ticket && !ticket.blocked;

  return (
    <div className="fixed inset-0 z-[60] flex items-center justify-center bg-ink/25 p-6 backdrop-blur-[2px]" onClick={() => !busy && onClose()}>
      <div ref={panel} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="kindle-title"
        onClick={(e) => e.stopPropagation()}
        onKeyDown={(e) => { e.stopPropagation(); if (e.key === "Escape" && !busy) onClose(); }}
        className="rise max-h-full w-[560px] overflow-y-auto rounded-[22px] border border-rule bg-paper p-7 text-left outline-none">
        <div className="flex items-start justify-between gap-4">
          <h2 id="kindle-title" className="display text-[26px]">{t("kd.title")}</h2>
          <button aria-label={t("kd.close")} disabled={!!busy} onClick={onClose} className="text-[18px] text-ink-3 hover:text-ink">×</button>
        </div>
        {error && <p role="alert" className="mt-4 rounded-xl bg-ribbon-soft px-4 py-3 text-[13px]">{error}</p>}

        {result ? <Outcome result={result} onRetry={() => { setResult(null); void prepare(); }} onClose={onClose} />
        : stale === "translate" ? (
          <Notice text={t("kd.needsTranslation")}>
            <Button variant="primary" onClick={() => { onClose(); go({ name: "job", id: jobId! }); }}>{t("kd.openJob")}</Button>
          </Notice>
        ) : stale ? (
          <Notice text={t("kd.dirty")}>
            <Button variant="primary" disabled={busy === "rebuild"} onClick={rebuild}>
              {busy === "rebuild" ? <span className="breathe">{t("rv.rebuilding", { p: Math.round((rebuilding?.progress ?? 0) * 100) })}</span> : t("kd.rebuildFirst")}
            </Button>
          </Notice>
        ) : !ticket ? !error && <p className="breathe mt-5 text-[13px] text-ink-3">{t("kd.checking")}</p> : (
          <>
            <dl className="mt-5 grid grid-cols-[110px_1fr] gap-y-2 text-[13px]">
              <Row k={t("kd.file")}><span className="break-all">{ticket.file_name}</span></Row>
              <Row k={t("kd.version")}><strong className="font-medium">{t(`kd.edition.${ticket.edition}` as Key)}</strong> · {new Date(ticket.modified * 1000).toLocaleString()}</Row>
              <Row k={t("lib.size")}>{bytes(ticket.size)} · {ticket.format.toUpperCase()}</Row>
              {status?.configured && ticket.sender && <Row k={t("kd.from")}><span className="break-all">{ticket.sender}</span></Row>}
              {status?.configured && ticket.destination && <Row k={t("kd.to")}><span className="break-all">{ticket.destination}</span></Row>}
            </dl>
            {ticket.edition === "partial" && <p className="mt-3 text-[12.5px] text-amber">{t("kd.partial")}</p>}

            <section className="mt-6 border-t border-rule pt-5">
              <h3 className="text-[14px] font-medium">{t("kd.mail")}</h3>
              {canMail ? (
                <>
                  <p className="mt-1 text-[12.5px] text-ink-2">{t("kd.mailHint")}</p>
                  {ticket.previous && (
                    <label className="mt-3 flex items-start gap-3 rounded-xl bg-ribbon-soft px-4 py-3 text-[13px]">
                      <input type="checkbox" checked={again} onChange={(e) => setAgain(e.target.checked)} className="mt-0.5 h-4 w-4 accent-[var(--ribbon)]" />
                      <span>{t(ticket.previous.state === "accepted" ? "kd.sentBefore" : "kd.uncertainBefore", { d: new Date(ticket.previous.at * 1000).toLocaleString() })}</span>
                    </label>
                  )}
                  <Button variant="primary" className="mt-4" disabled={!!busy || (!!ticket.previous && !again)} onClick={send}>
                    {busy === "send" ? <span className="breathe">{t("kd.sending")}</span> : t("kd.confirm")}
                  </Button>
                </>
              ) : (
                <>
                  <p className="mt-1 text-[12.5px] text-ink-2">{t(`err.${ticket.blocked}` as Key)}</p>
                  {ticket.blocked === "kindle_too_large" && (
                    <ul className="mt-2 space-y-0.5 text-[12.5px] text-ink-2">
                      {ticket.limits.map((l) => <li key={l.name}>{l.ok ? "✓" : "✕"} {t(`kd.limit.${l.name}` as Key, { a: bytes(l.actual), l: bytes(l.limit) })}</li>)}
                    </ul>
                  )}
                  {(ticket.blocked === "kindle_not_connected" || ticket.blocked === "kindle_addresses") && (
                    <Button className="mt-3" onClick={() => { onClose(); go({ name: "settings" }); }}>{t("kd.configure")}</Button>
                  )}
                </>
              )}
            </section>

            <section className="mt-6 border-t border-rule pt-5">
              <h3 className="text-[14px] font-medium">{t("kd.web")}</h3>
              <p className="mt-1 text-[12.5px] text-ink-2">{ticket.web.ok ? t("kd.webHint") : t("kd.limit.amazon_web", { a: bytes(ticket.web.actual), l: bytes(ticket.web.limit) })}</p>
              <Button className="mt-3" disabled={!ticket.web.ok} onClick={openWeb}>{t("kd.openWeb")}</Button>
              {web && <p role="status" className="mt-3 text-[12.5px] text-ink-2">{t("kd.webOpened")}</p>}
            </section>

            {(tooBig || copy) && (
              <section className="mt-6 border-t border-rule pt-5">
                <h3 className="text-[14px] font-medium">{t("kd.lighter")}</h3>
                <p className="mt-1 text-[12.5px] text-ink-2">{t("kd.lighterHint")}</p>
                {!copy ? <Button className="mt-3" onClick={lighter}>{t("kd.makeLighter")}</Button>
                  : copy.status === "failed" ? <p role="alert" className="mt-3 text-[13px] text-ribbon">{friendlyError(new Error(copy.error ?? ""), copy.error_code)}</p>
                  : copy.status !== "done" ? <p className="breathe mt-3 text-[13px]">{t("ex.running", { p: Math.round(copy.progress * 100) })}</p>
                  : copy.output_path !== path && <Compare copy={copy} onUse={() => { setPath(copy.output_path); setWeb(false); }} />}
              </section>
            )}
          </>
        )}
      </div>
    </div>
  );
}

function Row({ k, children }: { k: string; children: ReactNode }) {
  return <><dt className="text-ink-3">{k}</dt><dd className="min-w-0 select-text">{children}</dd></>;
}

function Notice({ text, children }: { text: string; children: ReactNode }) {
  return <div className="mt-5"><p className="mb-4 text-[13.5px] text-ink-2">{text}</p>{children}</div>;
}

function Outcome({ result, onRetry, onClose }: { result: KindleAttempt; onRetry: () => void; onClose: () => void }) {
  return (
    <div role="status" className="mt-5">
      <p className={`display text-[20px] ${result.state === "accepted" ? "text-moss" : result.state === "uncertain" ? "text-amber" : "text-ribbon"}`}>
        {t(`kd.state.${result.state}` as Key)}
      </p>
      <p className="mt-2 text-[13px] text-ink-2">
        {result.state === "failed" ? friendlyError(new Error(result.code ?? ""), result.code) : t(`kd.state.${result.state}.hint` as Key)}
      </p>
      <div className="mt-5 flex gap-2">
        <Button variant="primary" onClick={onClose}>{t("kd.close")}</Button>
        {result.state !== "accepted" && <Button onClick={onRetry}>{t("kd.review")}</Button>}
      </div>
    </div>
  );
}

/** The same page before and after, to judge the quality before using the copy. */
function Compare({ copy, onUse }: { copy: Conversion; onUse: () => void }) {
  const [n, setN] = useState(0);
  const [urls, setUrls] = useState<string[]>([]);
  const [missing, setMissing] = useState(false);
  useEffect(() => {
    setMissing(false);
    Promise.all([engine.conversionView(copy.id, n, "source"), engine.conversionView(copy.id, n, "output")]).then(setUrls);
  }, [copy.id, n]);
  return (
    <div className="mt-3">
      <div className="grid grid-cols-2 gap-3">
        {urls.map((u, i) => (
          <figure key={i}>
            <figcaption className="eyebrow mb-1">{t(i ? "kd.edition.optimized" : "job.original")}</figcaption>
            {!missing && <img src={u} onError={() => setMissing(true)} alt="" className="w-full bg-white" />}
          </figure>
        ))}
      </div>
      {missing && <p className="text-[12.5px] text-ink-3">{t("kd.noMore")}</p>}
      <div className="mt-3 flex items-center gap-2">
        <Button variant="quiet" aria-label={t("pr.prevPage")} disabled={!n} onClick={() => setN(n - 1)}>←</Button>
        <span className="tabular text-[12.5px]">{n + 1}</span>
        <Button variant="quiet" aria-label={t("pr.nextPage")} disabled={missing} onClick={() => setN(n + 1)}>→</Button>
        <span className="flex-1" />
        <Button variant="primary" onClick={onUse}>{t("kd.useCopy")}</Button>
      </div>
    </div>
  );
}
