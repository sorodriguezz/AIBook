import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test, vi } from "vitest";
import ReadingPreview from "../src/components/ReadingPreview";
import { engine, EngineError } from "../src/lib/api";
import type { BookPreview, Job } from "../src/lib/types";

const job = (more: Partial<Job> = {}) => ({ id: "j", format: "pdf", status: "done", output_path: "/o.pdf", stats: {}, options: {}, ...more }) as unknown as Job;
const good: BookPreview["checks"] = {
  chapters: { count: 2, toc: 2, broken: [], blank: [] }, tables: { count: 0, wide: [] },
  links: { internal: 1, external: 0, broken: [] }, notes: { linked: 0, broken: [], no_return: 0, loose: 0 } };
const book = (more: Partial<BookPreview> = {}): BookPreview => ({
  mark: "m1", chapters: [{ title: "Uno", listed: true }, { title: "", listed: false }], fixed: false, pages: 3, places: { 0: [0, 0], 2: [1, 4] }, checks: good, ...more });

beforeEach(() => {
  vi.restoreAllMocks();
  vi.spyOn(engine, "pageUrl").mockImplementation(async (_, n, which) => `http://127.0.0.1/${which}/${n}?x`);
});

test("the frame cannot run scripts and follows the page of the PDF", async () => {
  vi.spyOn(engine, "preview").mockResolvedValue(book());
  const chapter = vi.spyOn(engine, "previewChapter").mockResolvedValue({ html: "<p data-n='0'>Hola</p>" });
  render(<ReadingPreview job={job()} />);
  const frame = (await screen.findByTitle("EPUB ajustable")) as HTMLIFrameElement;
  expect(frame.getAttribute("sandbox")).toBe("allow-same-origin");
  expect(frame.getAttribute("srcdoc")).toContain("Hola");
  expect(screen.getByText(/Amazon puede transformar/)).toBeTruthy();
  expect((screen.getByRole("img", { name: /1/ }) as HTMLImageElement).src).toContain("/output/0");
  expect((screen.getByRole("button", { name: "Página anterior" }) as HTMLButtonElement).disabled).toBe(true);

  await userEvent.click(screen.getByRole("button", { name: "Página siguiente" }));
  expect(screen.getByText(/no empieza ningún texto propio/)).toBeTruthy(); // joined to the page before
  await userEvent.click(screen.getByRole("button", { name: "Página siguiente" }));
  await waitFor(() => expect(chapter).toHaveBeenLastCalledWith("j", "m1", 1));
  expect((screen.getByRole("button", { name: "Página siguiente" }) as HTMLButtonElement).disabled).toBe(true);
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Capítulo" }), "Uno");
  await waitFor(() => expect(screen.getByRole("img", { name: /1/ })).toBeTruthy());
});

test("width and letter size change the page", async () => {
  vi.spyOn(engine, "preview").mockResolvedValue(book({ places: null, pages: null }));
  vi.spyOn(engine, "previewChapter").mockResolvedValue({ html: "<p>Hola</p>" });
  render(<ReadingPreview job={job({ format: "epub" })} />);
  const frame = (await screen.findByTitle("EPUB ajustable")) as HTMLIFrameElement;
  expect(screen.queryByRole("img")).toBeNull();
  fireEvent.change(screen.getByLabelText("Ancho"), { target: { value: "300" } });
  expect(frame.style.width).toBe("300px");
  fireEvent.change(screen.getByLabelText("Letra"), { target: { value: "24" } });
  await waitFor(() => expect(frame.contentDocument?.documentElement.style.fontSize).toBe("24px"));
});

test("problems are named and lead to their chapter", async () => {
  vi.spyOn(engine, "preview").mockResolvedValue(book({ checks: {
    chapters: { count: 2, toc: 0, broken: [], blank: [] }, tables: { count: 1, wide: [{ chapter: 1, columns: 8 }] },
    links: { internal: 2, external: 1, broken: [{ chapter: 0, text: "x" }] }, notes: { linked: 3, broken: [], no_return: 1, loose: 2 } } }));
  const chapter = vi.spyOn(engine, "previewChapter").mockResolvedValue({ html: "" });
  render(<ReadingPreview job={job()} />);
  const checks = await screen.findByRole("region", { name: "Comprobaciones del EPUB" });
  for (const text of [/más de 5 columnas.*: 1/, /Sin destino: 1/, /Sin enlace de vuelta al texto: 1/, /Números de nota sin enlace: 2/]) {
    expect(within(checks).getByText(text)).toBeTruthy();
  }
  await userEvent.click(within(checks).getAllByRole("button", { name: "Ver" })[0]);
  await waitFor(() => expect(chapter).toHaveBeenLastCalledWith("j", "m1", 1));
});

test("a book that cannot be laid out says why, and an unfinished one shows the original PDF", async () => {
  vi.spyOn(engine, "preview").mockRejectedValueOnce(new EngineError("x", 409, "export_no_paragraphs"));
  const { unmount } = render(<ReadingPreview job={job()} />);
  expect(await screen.findByRole("alert")).toBeTruthy();
  unmount();
  vi.spyOn(engine, "preview").mockResolvedValue(book());
  vi.spyOn(engine, "previewChapter").mockResolvedValue({ html: "" });
  render(<ReadingPreview job={job({ status: "paused", output_path: null })} />);
  expect(await screen.findByText("PDF original")).toBeTruthy();
});
