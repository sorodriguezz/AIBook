import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test, vi } from "vitest";
import PageReview from "../src/components/PageReview";
import { engine } from "../src/lib/api";
import type { PageBlock, PageData, PagesOverview } from "../src/lib/types";

const block = (id: string, text: string, more: Partial<PageBlock> = {}): PageBlock => ({
  id, order: 0, cls: "text", origin: "ocr", polygon: [[0.1, 0.1], [0.9, 0.1], [0.9, 0.2], [0.1, 0.2]], text, corrected: null,
  confidence: 0.9, reasons: [], keep: false, human: false, review: false, editable: true, ...more,
});
const page = (blocks: PageBlock[], more: Partial<PageData> = {}): PageData =>
  ({ page: 1, kind: "scanned", status: "ok", reasons: [], undo: 0, blocks, ...more });
const overview: PagesOverview = {
  job_id: "d", sample: [1, 2], partial: true, bible_stale: false,
  pages: [0, 1, 2].map((n) => ({ page: n, kind: n ? "scanned" : "digital", needs_ocr: n > 0, status: n === 1 ? "ok" : "pending", review: 0, reasons: [] })),
};
const doubtful = block("b", "Une ligne", { reasons: ["low_confidence"], review: true });

beforeEach(() => {
  vi.spyOn(engine, "pages").mockResolvedValue(overview);
  vi.spyOn(engine, "issues").mockResolvedValue([{ page: 1, block: "b", reasons: ["low_confidence"], text: "Une ligne" }]);
  vi.spyOn(engine, "pageUrl").mockResolvedValue("http://127.0.0.1/p.png");
  vi.spyOn(engine, "page").mockResolvedValue(page([block("a", "First"), doubtful]));
});

test("opens on the sample page, at the doubtful region, and says the diagnosis is partial", async () => {
  render(<PageReview jobId="d" initial={overview} />);
  expect(await screen.findByDisplayValue("Une ligne")).toBeTruthy();
  expect(engine.page).toHaveBeenCalledWith("d", 1);
  expect(screen.getByRole("status").textContent).toContain("Páginas por reconocer: 1");
  expect(screen.getAllByText(/Lectura dudosa/).length).toBeGreaterThan(0);
});

test("the keyboard moves between regions, saves, reorders and undoes", async () => {
  const correct = vi.spyOn(engine, "correctPage").mockResolvedValue(page([block("a", "First"), { ...doubtful, corrected: "One line", human: true, review: false }], { undo: 1 }));
  render(<PageReview jobId="d" initial={overview} />);
  const field = await screen.findByDisplayValue("Une ligne");
  await userEvent.clear(field);
  await userEvent.type(field, "One line");
  fireEvent.keyDown(field, { key: "Enter", ctrlKey: true });
  await waitFor(() => expect(correct).toHaveBeenLastCalledWith("d", 1, { action: "text", block: "b", text: "One line" }));
  await screen.findByDisplayValue("One line");
  const root = screen.getByRole("region", { name: "Revisar páginas" });
  fireEvent.keyDown(root, { key: "ArrowUp", altKey: true });
  await waitFor(() => expect(correct).toHaveBeenLastCalledWith("d", 1, { action: "move", block: "b", to: 0 }));
  await waitFor(() => expect((screen.getByRole("button", { name: /Deshacer/ }) as HTMLButtonElement).disabled).toBe(false));
  fireEvent.keyDown(root, { key: "z", metaKey: true });
  await waitFor(() => expect(correct).toHaveBeenLastCalledWith("d", 1, { action: "undo" }));
  await waitFor(() => screen.getByDisplayValue(/First|One line/));
  fireEvent.keyDown(root, { key: "ArrowUp" });
  expect(await screen.findByDisplayValue("First")).toBeTruthy();
});

test("nothing can be changed while the book is being translated", async () => {
  const correct = vi.spyOn(engine, "correctPage");
  render(<PageReview jobId="d" initial={overview} locked />);
  await screen.findByDisplayValue("Une ligne");
  expect(screen.getByText(/Pausa la traducción/)).toBeTruthy();
  fireEvent.keyDown(screen.getByRole("region", { name: "Revisar páginas" }), { key: "z", metaKey: true });
  expect(correct).not.toHaveBeenCalled();
});
