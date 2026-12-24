import { vi } from "vitest";

import { decky } from "../../dev/standins/api";
import { steamParts } from "../../dev/standins/ui";
import type { Entry, Job, Queued } from "../api";

export { decky, steamParts };

export const entry = (appid: number, state: Entry["state"] = "normal", more: Partial<Entry> = {}): Entry => ({
  appid,
  name: `Game ${appid}`,
  library: "/games",
  size: appid * 1e9,
  state,
  unfinished: null,
  saved_bytes: 0,
  method: null,
  can_compress: state === "normal",
  can_restore: state === "compressed",
  can_resume: false,
  can_undo: false,
  can_delete: false,
  can_forget: false,
  updated: false,
  problem: null,
  reason: null,
  restore_needs: null,
  free: 50e9,
  ...more,
});

export const job = (appid: number, more: Partial<Job> = {}): Job => ({
  appid,
  name: `Game ${appid}`,
  kind: "compress",
  step: "compress",
  done: 1,
  total: 4,
  seconds_left: null,
  state: "working",
  paused_by: null,
  ...more,
});

export interface FakeBackend {
  games: Entry[];
  leftovers: Entry[];
  job: Job | null;
  queue: Queued[];
  modes: Map<number, number>;
  /** Answers instead of the usual ones, by the name of the call. */
  instead: Record<string, (...args: any[]) => unknown>;
}

/** A backend that keeps a list of games and Steam's update settings. */
export function fakeBackend(): FakeBackend {
  const backend: FakeBackend = { games: [], leftovers: [], job: null, queue: [], modes: new Map(), instead: {} };
  decky.calls = [];
  decky.toasts = [];
  decky.listeners.clear();
  decky.answer = async (name, ...args) => {
    if (backend.instead[name]) return backend.instead[name](...args);
    const [appid, mode] = args;
    switch (name) {
      case "list_games":
        // Every answer is a new object, as it is when it comes from another process.
        return structuredClone({
          ok: true, games: backend.games, leftovers: backend.leftovers, job: backend.job, queue: backend.queue,
        });
      case "save_update_mode":
        if (!backend.modes.has(appid)) backend.modes.set(appid, mode);
        return { ok: true, mode: backend.modes.get(appid) };
      case "get_update_mode":
        return { ok: true, mode: backend.modes.get(appid) ?? null };
      case "clear_update_mode":
        backend.modes.delete(appid);
        return { ok: true };
      default:
        return { ok: true };
    }
  };
  return backend;
}

export const callsOf = (...names: string[]) => decky.calls.filter(([name]) => names.includes(name));

export function fakeStorage(content: Record<string, string> = {}): Map<string, string> {
  const map = new Map(Object.entries(content));
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => map.get(key) ?? null,
    setItem: (key: string, value: string) => void map.set(key, value),
    removeItem: (key: string) => void map.delete(key),
  });
  return map;
}

/** Steam's side: what it was asked to do, and functions that make things happen in it. */
export function fakeSteam() {
  const registered = new Map<string, Set<(...args: any[]) => void>>();
  const register = (name: string) => (callback: (...args: any[]) => void) => {
    if (!registered.has(name)) registered.set(name, new Set());
    registered.get(name)!.add(callback);
    return { unregister: () => void registered.get(name)!.delete(callback) };
  };
  const steam = {
    done: [] as [what: string, ...args: any[]][],
    modes: new Map<number, number>(),
    happen: (name: string, ...args: any[]) => registered.get(name)?.forEach((callback) => callback(...args)),
    countListeners: () => [...registered.values()].reduce((sum, each) => sum + each.size, 0),
    client: {
      Apps: {
        RegisterForGameActionStart: register("launch"),
        RegisterForGameActionEnd: register("launch end"),
        RegisterForGameActionShowError: register("launch error"),
        CancelGameAction: (id: number) => void steam.done.push(["cancel", id]),
        RegisterForAppDetails: (appid: number, callback: (details: any) => void) => {
          const handle = register("details")(callback);
          callback({ eAutoUpdateValue: steam.modes.get(appid) ?? 0 });
          return handle;
        },
        SetAppAutoUpdateBehavior: (appid: number, mode: number) => {
          steam.done.push(["mode", appid, mode]);
          steam.modes.set(appid, mode);
        },
      } as Record<string, any>,
      Downloads: {
        RegisterForDownloadItems: register("downloads"),
        RemoveFromDownloadList: (appid: number) => void steam.done.push(["remove", appid]),
      } as Record<string, any>,
      GameSessions: { RegisterForAppLifetimeNotifications: register("lifetime") } as Record<string, any>,
      InstallFolder: { RegisterForInstallFolderChanges: register("folders") } as Record<string, any>,
    } as Record<string, any>,
  };
  vi.stubGlobal("SteamClient", steam.client);
  steamParts.router = { RunningApps: [] };
  return steam;
}

/** Let everything run that is not waiting for time to pass. */
export const settle = () => vi.advanceTimersByTimeAsync(0);
