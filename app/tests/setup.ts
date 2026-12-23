import { cleanup } from "@testing-library/react";
import { afterEach, beforeEach, vi } from "vitest";
import { setUiLang } from "../src/lib/i18n";

// No Tauri here: anything a test does not stub must not reach the system.
vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn(async (cmd: string) => { throw new Error(`unexpected native call: ${cmd}`); }) }));
vi.mock("@tauri-apps/api/event", () => ({ listen: vi.fn(async () => () => {}) }));
vi.mock("@tauri-apps/api/path", () => ({ documentDir: async () => "/docs", join: async (...p: string[]) => p.join("/") }));
vi.mock("@tauri-apps/api/webview", () => ({ getCurrentWebview: () => ({ onDragDropEvent: async () => () => {} }) }));
vi.mock("@tauri-apps/plugin-dialog", () => ({ open: vi.fn(), save: vi.fn() }));
vi.mock("@tauri-apps/plugin-opener", () => ({ openPath: vi.fn(async () => {}), openUrl: vi.fn(async () => {}), revealItemInDir: vi.fn(async () => {}) }));
vi.mock("@tauri-apps/plugin-notification", () => ({ isPermissionGranted: async () => false, requestPermission: async () => "denied", sendNotification: vi.fn() }));
vi.mock("@tauri-apps/plugin-store", () => ({ LazyStore: class { get = async () => undefined; set = async () => {}; save = async () => {}; } }));

Object.defineProperty(window, "matchMedia", { value: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }) });
beforeEach(() => setUiLang("es"));
afterEach(cleanup);
