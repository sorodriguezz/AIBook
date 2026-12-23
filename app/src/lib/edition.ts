import type { Conversion } from "./api";
import type { Job } from "./types";

export type Edition = "original" | "translated" | "converted" | "partial" | "optimized";

/** A file that can be read elsewhere, and what we know about how current it is. */
export interface Deliverable {
  path: string;
  edition: Edition;
  /** Changes when the book is corrected, so a corrected book counts as a new delivery. */
  revision: string;
  jobId?: string;
  /** The file lacks corrections; "translate": some corrected source text is not translated yet. */
  stale?: "rebuild" | "translate";
}

/** Tells a book's own file from what AIBook made of it, by record rather than by name. */
export function identify(path: string, jobs: Record<string, Job>, conversions: Record<string, Conversion>): Deliverable {
  for (const job of Object.values(jobs)) {
    const s = job.stats ?? {};
    const now = s.edit_revision ?? 0;
    const known = { path, jobId: job.id, revision: `${job.id}:${now}` };
    const pending = s.needs_translation ? ("translate" as const) : undefined;
    if (path === job.output_path) return { ...known, edition: "translated", stale: pending ?? (s.dirty ? "rebuild" : undefined) };
    if (path === s.epub_path) return { ...known, edition: "translated", stale: pending ?? ((s.epub_revision ?? 0) !== now ? "rebuild" : undefined) };
    if (path in (s.partials ?? {})) return { ...known, revision: `${job.id}:${s.partials[path]}`, edition: "partial" };
  }
  const made = Object.values(conversions).find((c) => c.output_path === path && c.status === "done");
  if (made) return { path, edition: made.options?.optimize ? "optimized" : "converted", revision: made.id };
  return { path, edition: "original", revision: "" };
}
