import { useEffect, useRef } from "react";
import { basename } from "../lib/format";
import { t, type Key } from "../lib/i18n";
import { COMPANY, PROVIDER_NAME, useConsent } from "../lib/providers";
import { Button } from "./ui";

/** Says what leaves the computer and to whom, before anything does. */
export default function ConsentDialog() {
  const request = useConsent((s) => s.request);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => box.current?.focus(), [request]);
  if (!request) return null;
  const { provider, scopes, resolve, path } = request;
  const names = { p: PROVIDER_NAME[provider], c: COMPANY[provider] };
  return (
    <div className="fixed inset-0 z-[70] flex items-center justify-center bg-ink/25 p-6 backdrop-blur-[2px]">
      <div
        ref={box} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="consent-title"
        onKeyDown={(e) => e.key === "Escape" && resolve(false)}
        className="rise max-h-full w-full max-w-[520px] overflow-y-auto rounded-[22px] border border-rule bg-paper p-7 outline-none"
      >
        <h2 id="consent-title" className="display text-[24px] font-light leading-tight">{t("cs.title", names)}</h2>
        <p className="mt-3 text-[13px] text-ink-2">{t("cs.body", names)}</p>
        <div className="mt-4 truncate text-[12.5px] text-ink-3">{basename(path)}</div>
        <ul className="mt-2 space-y-2 rounded-xl border border-rule bg-card px-4 py-3 text-[13px]">
          {scopes.map((s) => (
            <li key={s}><span className="font-medium">{t(`cs.scope.${s}` as Key)}</span><span className="text-ink-2"> — {t(`cs.scope.${s}.hint` as Key)}</span></li>
          ))}
        </ul>
        <p className="mt-3 text-[12px] text-ink-3">{t("cs.terms", names)}</p>
        <div className="mt-6 flex justify-end gap-2">
          <Button variant="quiet" onClick={() => resolve(false)}>{t("cs.no")}</Button>
          <Button variant="primary" onClick={() => resolve(true)}>{t("cs.yes", names)}</Button>
        </div>
      </div>
    </div>
  );
}
