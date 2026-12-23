const TEXT = "textarea, input:not([type=checkbox], [type=radio], [type=range])";

/** The browser's right-click menu (Reload, Inspect…) has no place in an app; text fields keep copy and paste. */
export function noBrowserMenu(e: Event) {
  if (!(e.target as Element | null)?.closest?.(TEXT)) e.preventDefault();
}
