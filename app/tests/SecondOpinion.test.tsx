import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test, vi } from "vitest";
import ConsentDialog from "../src/components/ConsentDialog";
import Reviewer from "../src/components/Reviewer";
import { engine } from "../src/lib/api";
import { useApp } from "../src/lib/store";
import type { Doubt, Job, OpinionPlan, Provider } from "../src/lib/types";

const job = { id: "j", input_path: "/b/book.pdf", format: "pdf", src: "en", tgt: "es", quality: "high", status: "done", model_id: "m",
  options: { model_path: "/m.gguf" }, stats: {} } as unknown as Job;
const doubt = (id: string, more: Partial<Doubt> = {}): Doubt => ({
  seg_id: id, chapter: 0, source: `source ${id}`, text: `texto ${id}`, kinds: ["numbers"], terms: [], origin: null, proposal: null, ...more,
});
const plan: OpinionPlan = { requests: [{ seg_ids: ["a"], system: "REGLAS", user: '<seg id="1">source a</seg>' }], digest: "d1", tokens: 30 };
const claude = { id: "claude", name: "Claude Code", state: "ready" } as unknown as Provider;

beforeEach(() => {
  vi.restoreAllMocks();
  useApp.setState({ providers: [], refreshProviders: async () => useApp.setState({ providers: [claude] }), catalog: [], installed: [], settings: { ...useApp.getState().settings, cliModels: {} } });
  vi.spyOn(engine, "segments").mockResolvedValue({ items: [], total: 1, counts: { total: 1, translated: 1, flagged: 0, edited: 0 } });
});
const click = async (name: RegExp | string) => userEvent.click(await screen.findByRole("button", { name }));

test("a book without doubts shows nothing new", async () => {
  vi.spyOn(engine, "doubts").mockResolvedValue([]);
  render(<Reviewer job={job} />);
  await screen.findByText("Todo");
  expect(screen.queryByText(/Dudas/)).toBeNull();
});

test("the exact text is shown, then consent is asked, and only then is it sent", async () => {
  const proposed = doubt("a", { proposal: { text: "propuesta a", model_id: "claude:default", problems: [], stale: false } });
  const doubts = vi.spyOn(engine, "doubts").mockResolvedValue([doubt("a"), doubt("b")]);
  const preview = vi.spyOn(engine, "previewOpinion").mockResolvedValue(plan);
  const ask = vi.spyOn(engine, "askOpinion").mockResolvedValue([proposed, doubt("b")]);
  vi.spyOn(engine, "consents").mockResolvedValue(["translation", "review"]);
  vi.spyOn(engine, "giveConsent").mockResolvedValue([]);
  const settle = vi.spyOn(engine, "settleProposal").mockResolvedValue({} as never);
  const onEdited = vi.fn();
  render(<><Reviewer job={job} onEdited={onEdited} /><ConsentDialog /></>);
  await click("Dudas · 2");
  await userEvent.click(screen.getByRole("checkbox", { name: /source a/ }));
  await click("Ver lo que se enviará (1)");
  const shown = await screen.findByRole("region", { name: "Texto exacto de la consulta" });
  expect(preview).toHaveBeenCalledWith("j", ["a"]);
  expect(within(shown).getByText(/REGLAS/).textContent).toBe(`REGLAS\n\n${plan.requests[0].user}`);
  expect(within(shown).getByText(/De tu libro se enviará esto a Anthropic/)).toBeTruthy();

  await click("Enviar a Anthropic");
  await click("No enviar");
  expect(ask).not.toHaveBeenCalled();
  await click("Enviar a Anthropic");
  await click(/Permitir y enviar/);
  await waitFor(() => expect(ask).toHaveBeenCalledWith("j", ["a"], "d1", { kind: "cli", provider: "claude", model: null, max_requests: null }));

  const group = await screen.findByRole("group", { name: "Propuesta de Claude Code" });
  expect(within(group).getByText("propuesta a")).toBeTruthy();
  expect(screen.getByText("texto a")).toBeTruthy(); // both are on screen, and nothing was changed
  expect(settle).not.toHaveBeenCalled();
  doubts.mockResolvedValue([doubt("b")]);
  await click("Usar la propuesta");
  await waitFor(() => expect(onEdited).toHaveBeenCalled());
  expect(settle).toHaveBeenCalledWith("j", "a", true);
  expect(screen.queryByText("texto a")).toBeNull();
});

test("changing the selection discards what was shown", async () => {
  vi.spyOn(engine, "doubts").mockResolvedValue([doubt("a"), doubt("b")]);
  vi.spyOn(engine, "previewOpinion").mockResolvedValue(plan);
  render(<Reviewer job={job} />);
  await click("Dudas · 2");
  await userEvent.click(screen.getByRole("checkbox", { name: /source a/ }));
  await click(/Ver lo que se enviará/);
  await screen.findByRole("region", { name: "Texto exacto de la consulta" });
  await userEvent.click(screen.getByRole("checkbox", { name: /source b/ }));
  expect(screen.queryByRole("region", { name: "Texto exacto de la consulta" })).toBeNull();
});

test("a misread page is fixed first, and the person's text is never replaced", async () => {
  vi.spyOn(engine, "doubts").mockResolvedValue([
    doubt("a", { origin: { page: 3, block: "r1" } }),
    doubt("b", { proposal: { text: "vieja", model_id: "m2", problems: [], stale: true } }), doubt("c")]);
  const fix = vi.fn();
  render(<Reviewer job={job} onFixSource={fix} />);
  await click("Dudas · 3");
  await click(/Corregir el origen/);
  expect(fix).toHaveBeenCalledWith({ page: 3, block: "r1" });
  expect(screen.queryByRole("button", { name: "Usar la propuesta" })).toBeNull();
  await click("Seleccionar los 1"); // neither the misread one nor the one already answered
  expect((screen.getByRole("checkbox", { name: /source c/ }) as HTMLInputElement).checked).toBe(true);
  expect((screen.getByRole("checkbox", { name: /source a/ }) as HTMLInputElement).checked).toBe(false);
});
