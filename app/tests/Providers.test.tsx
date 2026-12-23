import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test, vi } from "vitest";
import ConsentDialog from "../src/components/ConsentDialog";
import ProviderPanel, { ProviderNote } from "../src/components/ProviderPanel";
import Providers from "../src/components/Providers";
import Reviewer from "../src/components/Reviewer";
import { engine, EngineError, native } from "../src/lib/api";
import { askConsent, modelName, scopesFor } from "../src/lib/providers";
import { useApp } from "../src/lib/store";
import type { BookInfo, Job, Provider } from "../src/lib/types";
import Configure from "../src/screens/Configure";

const provider = (more: Partial<Provider>): Provider => ({
  id: "claude", name: "Claude Code", state: "unverified", version: "2.1", path: "/bin/claude", login: "claude auth login", api_only: false,
  models: ["sonnet"], default_model: true, context_tokens: 200000, context_known: false, detail: "", ...more,
});
const book: BookInfo = { format: "epub", title: "Libro", detected_language: "en", chapters: 10, tokens: 100000 };
const job = (more: Partial<Job> = {}): Job => ({
  id: "j", input_path: "/b/book.epub", format: "epub", src: "en", tgt: "es", quality: "best", status: "paused", error: "x", model_id: "claude:sonnet",
  options: { kind: "cli", provider: "claude", model: "sonnet", max_requests: 40 }, stats: {}, ...more,
}) as unknown as Job;
const button = (name: RegExp) => screen.findByRole("button", { name }) as Promise<HTMLButtonElement>;
const local = { ...useApp.getState().settings };

beforeEach(() => {
  vi.restoreAllMocks();
  useApp.setState({ jobs: {}, providers: [], catalog: [], installed: [], settings: { ...local, backend: "local", cliModels: {}, maxRequests: null }, refreshProviders: async () => {} });
  vi.spyOn(engine, "inspect").mockResolvedValue(book);
  vi.spyOn(native, "hardware").mockRejectedValue(new Error("none"));
});

test("without provider programs, the screen is the same as always", async () => {
  useApp.setState({ providers: [provider({ state: "missing" })] });
  render(<Configure path="/b/book.epub" />);
  expect((await screen.findAllByText("Libro")).length).toBeTruthy();
  expect(screen.queryByText("Dónde se traduce")).toBeNull();
  expect(screen.getByText("Descarga un modelo para empezar")).toBeTruthy();
});

test("a provider needs no downloaded model, hides local controls, and asks before sending", async () => {
  useApp.setState({ providers: [provider({})] });
  const consents = vi.spyOn(engine, "consents").mockResolvedValue([]);
  const give = vi.spyOn(engine, "giveConsent").mockResolvedValue([]);
  const create = vi.spyOn(engine, "createJob").mockResolvedValue(job({ status: "queued" }));
  render(<><Configure path="/b/book.epub" /><ConsentDialog /></>);
  await userEvent.selectOptions(await screen.findByDisplayValue("En este equipo"), "claude");
  expect(screen.queryByText("Consumo de memoria")).toBeNull();
  expect(screen.queryByText("Descarga un modelo para empezar")).toBeNull();
  await userEvent.type(screen.getByLabelText(/Límite de solicitudes/), "50");

  await userEvent.click(await button(/→$/));
  const dialog = await screen.findByRole("dialog");
  expect(within(dialog).getByText(/Puede enviar el libro entero/)).toBeTruthy();
  expect(create).not.toHaveBeenCalled();
  await userEvent.click(within(dialog).getByRole("button", { name: "No enviar" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(create).not.toHaveBeenCalled();
  expect(give).not.toHaveBeenCalled();

  await userEvent.click(await button(/→$/));
  await userEvent.click(await button(/Permitir y enviar a Anthropic/));
  await waitFor(() => expect(create).toHaveBeenCalled());
  expect(give).toHaveBeenCalledWith("/b/book.epub", "claude", ["analysis", "translation", "review"]);
  expect(create.mock.calls[0][0].model).toEqual({ kind: "cli", provider: "claude", model: null, max_requests: 50 });
  expect(consents).toHaveBeenCalled();
});

test("consent is asked once for each use", async () => {
  vi.spyOn(engine, "consents").mockResolvedValue(["analysis", "translation"]);
  expect(await askConsent("/b", "claude", scopesFor("high"))).toBe(true);
  render(<ConsentDialog />);
  const answer = askConsent("/b", "claude", scopesFor("best"));
  const dialog = await screen.findByRole("dialog");
  expect(within(dialog).getByText("Revisión editorial")).toBeTruthy();
  expect(within(dialog).queryByText("Traducción")).toBeNull();
  await userEvent.keyboard("{Escape}");
  expect(await answer).toBe(false);
});

test("each state says what is known, and the test is the person's decision", async () => {
  const list = [provider({ id: "codex", name: "Codex", state: "auth", login: "codex login" }), provider({}),
    provider({ id: "gemini", name: "Gemini CLI", state: "incompatible", detail: "--approval-mode" }), provider({ id: "gemini-api", name: "Gemini API", state: "missing", api_only: true })];
  useApp.setState({ providers: list });
  const probe = vi.spyOn(engine, "probeProvider").mockRejectedValue(new EngineError("x", 503, "provider_quota"));
  vi.spyOn(engine, "providers").mockResolvedValue([provider({ state: "quota" })]);
  render(<Providers />);
  for (const text of [/Falta iniciar sesión/, /codex login/, /sin comprobar/, /--approval-mode/, /No instalado/]) expect(screen.getByText(text)).toBeTruthy();
  expect(probe).not.toHaveBeenCalled();
  await userEvent.click(screen.getAllByRole("button", { name: "Probar" })[1]);
  expect((await screen.findByRole("alert")).textContent).toMatch(/Se agotó la cuota/);
  expect(await screen.findByText("Cuota agotada")).toBeTruthy();
});

test("a book over its limit continues only with what the person adds", async () => {
  const resume = vi.spyOn(engine, "resume").mockResolvedValue({});
  render(<ProviderPanel job={job({ stats: { error_code: "provider_budget", error_params: { unit: "requests", limit: "40" }, usage: { requests: 40 } } })} />);
  await userEvent.clear(screen.getByRole("spinbutton"));
  await userEvent.type(screen.getByRole("spinbutton"), "25");
  await userEvent.click(await button(/Ampliar y continuar/));
  expect(resume).toHaveBeenCalledWith("j", { kind: "cli", provider: "claude", model: "sonnet", max_requests: 65, max_tokens: null });
});

test("the job says who receives it, how much was used, and lets it be stopped", async () => {
  const withdraw = vi.spyOn(engine, "withdrawConsent").mockResolvedValue({});
  const { container } = render(<ProviderNote job={job({ stats: { usage: { requests: 3, prompt_tokens: 100, completion_tokens: 20, estimated: true } } })} />);
  expect(screen.getByText("Enviado a Anthropic")).toBeTruthy();
  expect(screen.getByText(/3 solicitudes · unos 120 tokens/)).toBeTruthy();
  await userEvent.click(await button(/Retirar el permiso/));
  expect(withdraw).toHaveBeenCalledWith("/b/book.epub", "claude");
  expect(container.textContent).toMatch(/No se enviará nada más/);
  const { container: none } = render(<ProviderNote job={job({ options: { model_path: "/m.gguf" } })} />);
  expect(none.textContent).toBe("");
  expect(modelName({}, "qwen", "Qwen")).toBe("Qwen");
  expect(modelName({ kind: "cli", provider: "codex", model: null }, "codex:default")).toBe("Codex");
});

test("retranslating a paragraph asks for its own permission", async () => {
  vi.spyOn(engine, "consents").mockResolvedValue(["translation"]);
  const retranslate = vi.spyOn(engine, "retranslate");
  vi.spyOn(engine, "segments").mockResolvedValue({ total: 1, counts: { total: 1, translated: 1, flagged: 0, edited: 0 },
    items: [{ seg_id: "s", kind: "para", chapter: 0, source: "Hello", draft: null, final: "Hola", flags: null, edited: 0 }] });
  render(<><Reviewer job={job()} /><ConsentDialog /></>);
  await userEvent.click(await screen.findByText("Hola"));
  const ask = await button(/Retraducir/);
  await userEvent.click(ask);
  await userEvent.click(await button(/No enviar/));
  expect(retranslate).not.toHaveBeenCalled();
  await waitFor(() => expect(ask.disabled).toBe(false));
});
