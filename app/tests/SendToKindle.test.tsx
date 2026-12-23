import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { openUrl, revealItemInDir } from "@tauri-apps/plugin-opener";
import { beforeEach, expect, test, vi } from "vitest";
import KindleSettings from "../src/components/KindleSettings";
import { KINDLE_WEB, SendToKindle } from "../src/components/SendToKindle";
import { engine, EngineError, native, type KindleAttempt, type KindleTicket } from "../src/lib/api";
import { identify } from "../src/lib/edition";
import { noBrowserMenu } from "../src/lib/menu";
import { useApp } from "../src/lib/store";
import type { Job } from "../src/lib/types";

const MB = 1024 * 1024;
const ok = { limit: 25 * MB, actual: MB, ok: true };
const ticket = (more: Partial<KindleTicket> = {}): KindleTicket => ({
  id: "t1", path: "/b/book.epub", file_name: "book.epub", format: "epub", size: MB, modified: 1, edition: "original",
  sender: "me@example.com", destination: "me@kindle.com", provider: "gmail", blocked: null, previous: null,
  limits: [{ name: "attachment", ...ok }, { name: "message", ...ok }, { name: "amazon_mail", ...ok }], web: { name: "amazon_web", ...ok }, ...more,
});
const sent = (state: KindleAttempt["state"], code: string | null = null): KindleAttempt =>
  ({ id: "t1", file_name: "book.epub", size: MB, edition: "original", provider: "gmail", state, code, at: 1 });
const status = { provider: "gmail", configured: true, connected: true, sender: "me@example.com", destination: "me@kindle.com" };
const job = (stats: Record<string, unknown>): Job =>
  ({ id: "j", format: "epub", output_path: "/b/book.epub", stats, options: {}, status: "done" }) as unknown as Job;
const button = (name: RegExp) => screen.getByRole("button", { name }) as HTMLButtonElement;

beforeEach(() => {
  useApp.setState({ jobs: {}, conversions: {}, exports: {} });
  vi.spyOn(native, "kindleStatus").mockResolvedValue(status);
  vi.spyOn(native, "kindlePrepare").mockResolvedValue(ticket());
  vi.mocked(openUrl).mockClear();
  vi.mocked(revealItemInDir).mockClear();
});

test("shows what is sent, from whom and to whom, and claims only what Gmail said", async () => {
  const send = vi.spyOn(native, "kindleSend").mockResolvedValue(sent("accepted"));
  render(<SendToKindle path="/b/book.epub" onClose={() => {}} />);
  for (const text of ["book.epub", "Archivo original", "me@example.com", "me@kindle.com"]) expect(await screen.findByText(text)).toBeTruthy();
  await userEvent.dblClick(button(/Enviar ahora/));
  expect(await screen.findByText("Aceptado por Gmail")).toBeTruthy();
  expect(screen.getByText(/Amazon aún puede pedirte/)).toBeTruthy();
  expect(send).toHaveBeenCalledTimes(1);
  expect(send).toHaveBeenCalledWith("t1", false);
});

test("an uncertain result asks for a decision before sending again", async () => {
  const send = vi.spyOn(native, "kindleSend").mockResolvedValue(sent("uncertain"));
  render(<SendToKindle path="/b/book.epub" onClose={() => {}} />);
  await userEvent.click(await screen.findByRole("button", { name: "Enviar ahora" }));
  expect(await screen.findByText("Resultado incierto")).toBeTruthy();
  vi.mocked(native.kindlePrepare).mockResolvedValue(ticket({ id: "t2", previous: sent("uncertain") }));
  await userEvent.click(button(/Revisar y decidir/));
  await screen.findByRole("checkbox");
  expect(button(/Enviar ahora/).disabled).toBe(true);
  await userEvent.click(screen.getByRole("checkbox"));
  await userEvent.click(button(/Enviar ahora/));
  await waitFor(() => expect(send).toHaveBeenLastCalledWith("t2", true));
});

test("a corrected book is rebuilt first, and only then can be sent", async () => {
  useApp.setState({ jobs: { j: job({ dirty: true, edit_revision: 4 }) } });
  const rebuild = vi.spyOn(engine, "exportBook").mockResolvedValue({ path: "/b/book.epub" });
  render(<SendToKindle path="/b/book.epub" onClose={() => {}} />);
  expect(native.kindlePrepare).not.toHaveBeenCalled();
  await userEvent.click(button(/Regenerar y continuar/));
  expect(rebuild).toHaveBeenCalledWith("j", undefined, false);
  act(() => useApp.setState({
    jobs: { j: job({ dirty: false, edit_revision: 4 }) },
    exports: { j: { type: "export", job_id: "j", state: "done", progress: 1, path: "/b/book.epub", error: null, error_code: null, at: 1 } },
  }));
  await waitFor(() => expect(native.kindlePrepare).toHaveBeenCalledWith({ path: "/b/book.epub", edition: "translated", revision: "j:4" }));
  // Corrected again while the window was open: nothing leaves.
  const send = vi.spyOn(native, "kindleSend");
  vi.spyOn(engine, "job").mockResolvedValue(job({ dirty: true, edit_revision: 5 }));
  await userEvent.click(await screen.findByRole("button", { name: "Enviar ahora" }));
  expect(await screen.findByText(/no incluye tus últimas correcciones/)).toBeTruthy();
  expect(send).not.toHaveBeenCalled();
});

test("too big for email: says how much fits, keeps the website and offers a lighter copy", async () => {
  const big = { limit: 25 * MB, actual: 40 * MB, ok: false };
  vi.mocked(native.kindlePrepare).mockResolvedValue(ticket({ blocked: "kindle_too_large", limits: [{ name: "attachment", ...big }, { name: "message", ...ok }, { name: "amazon_mail", ...ok }] }));
  render(<SendToKindle path="/b/book.epub" onClose={() => {}} />);
  expect(await screen.findByText(/caben hasta 25 MB/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Enviar ahora" })).toBeNull();
  expect(button(/Crear y comparar/)).toBeTruthy();
  await userEvent.click(button(/Abrir la web/));
  expect(revealItemInDir).toHaveBeenCalledWith("/b/book.epub");
  expect(openUrl).toHaveBeenCalledWith(KINDLE_WEB);
  expect(await screen.findByText(/no sabe si completas la carga/)).toBeTruthy();
});

test("without distribution credentials only the website is offered", async () => {
  vi.mocked(native.kindleStatus).mockResolvedValue({ ...status, configured: false, connected: false });
  vi.mocked(native.kindlePrepare).mockResolvedValue(ticket({ blocked: "kindle_not_configured" }));
  render(<><SendToKindle path="/b/book.epub" onClose={() => {}} /><KindleSettings /></>);
  expect((await screen.findAllByText(/no incluye el envío directo/)).length).toBe(2);
  expect(button(/Abrir la web/).disabled).toBe(false);
  expect(screen.queryByRole("button", { name: /Conectar Gmail/ })).toBeNull();
});

test("settings: Gmail is only connected, never typed, and a declined permission is explained", async () => {
  const off = { ...status, connected: false, sender: "", destination: "" };
  vi.mocked(native.kindleStatus).mockResolvedValue(off);
  const save = vi.spyOn(native, "kindleConfigure").mockResolvedValue({ ...status });
  vi.spyOn(native, "kindleConnect").mockRejectedValueOnce(new EngineError("access_denied", 1, "kindle_denied")).mockResolvedValue({ ...status, destination: "" });
  render(<KindleSettings />);
  await userEvent.click(await screen.findByRole("button", { name: "Conectar Gmail" }));
  expect((await screen.findByRole("alert")).textContent).toMatch(/No se concedió el permiso/);
  expect(screen.getAllByRole("textbox").length).toBe(1);
  await userEvent.type(screen.getByLabelText("Dirección de Kindle"), "me@kindle.com");
  await userEvent.click(button(/Conectar Gmail/));
  expect(await screen.findByText("Conectado: me@example.com")).toBeTruthy();
  expect(screen.getByText(/añade me@example.com a los correos autorizados/)).toBeTruthy();
  // What was typed before connecting is still there, waiting to be saved.
  expect((screen.getByLabelText("Dirección de Kindle") as HTMLInputElement).value).toBe("me@kindle.com");
  expect(save).not.toHaveBeenCalled();
  await userEvent.click(button(/Guardar/));
  expect(save).toHaveBeenCalledWith("me@kindle.com");
  expect(await screen.findByText("Guardado")).toBeTruthy();
});

test("opens over the whole window, and closing it leaves what is behind alone", async () => {
  const [close, behind] = [vi.fn(), vi.fn()];
  const { container } = render(<div onClick={behind} onKeyDown={behind}><SendToKindle path="/b/book.epub" onClose={close} /></div>);
  const dialog = await screen.findByRole("dialog");
  expect(container.contains(dialog)).toBe(false); // an animated panel would trap it
  await userEvent.click(dialog);
  expect(close).not.toHaveBeenCalled();
  await userEvent.keyboard("{Escape}");
  await userEvent.click(dialog.parentElement!);
  expect(close).toHaveBeenCalledTimes(2);
  expect(behind).not.toHaveBeenCalled();
});

test("the browser's menu only stays in text fields", () => {
  render(<div onContextMenu={(e) => noBrowserMenu(e.nativeEvent)}><p>texto</p><input aria-label="campo" /><input type="range" aria-label="tamaño" /></div>);
  expect(fireEvent.contextMenu(screen.getByText("texto"))).toBe(false);
  expect(fireEvent.contextMenu(screen.getByLabelText("tamaño"))).toBe(false);
  expect(fireEvent.contextMenu(screen.getByLabelText("campo"))).toBe(true);
});

test("a file is told apart by what made it, not by its name", () => {
  const jobs = { j: { ...job({ edit_revision: 2, partials: { "/b/p.epub": 1 }, epub_path: "/b/e.epub", epub_revision: 1 }) } };
  expect(identify("/b/book.epub", jobs, {})).toMatchObject({ edition: "translated", stale: undefined });
  expect(identify("/b/e.epub", jobs, {})).toMatchObject({ edition: "translated", stale: "rebuild" });
  expect(identify("/b/p.epub", jobs, {})).toMatchObject({ edition: "partial", revision: "j:1" });
  expect(identify("/b/x — parcial.epub", jobs, {})).toMatchObject({ edition: "original" });
});
