// Everything that talks to the Steam client. These calls are undocumented by Valve.
import { toaster } from "@decky/api";

import { addLog, Game, listGames } from "./api";

const BLOCK_KEY = "shrinkray-probe.block";
const PREVIOUS_KEY = "shrinkray-probe.update.";
const UPDATE_ON_LAUNCH = 1;

type Handle = { unregister: () => void };

const handles: Handle[] = [];
const pending = new Set<Handle>();
const moved = new Set<number>();
const logWatchers = new Set<() => void>();
const seen = new Map<string, string>();

export async function log(line: string): Promise<void> {
  console.log("[ShrinkRay Probe]", line);
  try {
    await addLog(line);
    logWatchers.forEach((watcher) => watcher());
  } catch (error) {
    console.error("[ShrinkRay Probe] could not log", error);
  }
}

export function watchLog(watcher: () => void): () => void {
  logWatchers.add(watcher);
  return () => void logWatchers.delete(watcher);
}

export async function refreshGames(): Promise<Game[]> {
  const games = await listGames();
  moved.clear();
  games.filter((game) => game.moved_files > 0).forEach((game) => moved.add(game.appid));
  return games;
}

export const isBlocking = () => localStorage.getItem(BLOCK_KEY) === "1";

export function setBlocking(on: boolean): void {
  localStorage.setItem(BLOCK_KEY, on ? "1" : "0");
  log(`Block launch turned ${on ? "on" : "off"}`);
}

function logChange(key: string, line: string): void {
  if (seen.get(key) === line) return;
  seen.set(key, line);
  log(line);
}

function register(name: string, subscribe: () => Handle): void {
  try {
    handles.push(subscribe());
  } catch (error) {
    log(`Could not listen to ${name}: ${error}`);
  }
}

export function startListeners(): void {
  register("game action start", () =>
    SteamClient.Apps.RegisterForGameActionStart((actionId, appId, action, source) => {
      // Cancel first: logging is slower than the launch.
      const block = isBlocking() && action === "LaunchApp" && moved.has(Number(appId));
      if (block) SteamClient.Apps.CancelGameAction(actionId);
      log(`GameActionStart id=${actionId} app=${appId} action=${action} source=${source}`);
      if (block) {
        log(`Launch of app ${appId} cancelled by the probe`);
        toaster.toast({ title: "ShrinkRay Probe", body: "Launch blocked: this game's files are moved aside." });
      }
    }));
  register("game action task", () =>
    SteamClient.Apps.RegisterForGameActionTaskChange((actionId, appId, action, requested) => {
      log(`GameActionTask id=${actionId} app=${appId} action=${action} task=${requested}`);
    }));
  register("game action error", () =>
    SteamClient.Apps.RegisterForGameActionShowError((actionId, appId, action, error) => {
      log(`GameActionShowError id=${actionId} app=${appId} action=${action} error=${error}`);
    }));
  register("game action end", () =>
    SteamClient.Apps.RegisterForGameActionEnd((actionId) => {
      log(`GameActionEnd id=${actionId}`);
    }));
  // These fire constantly while downloading, so only changes of state are logged.
  register("download items", () =>
    SteamClient.Downloads.RegisterForDownloadItems((downloading, items) => {
      logChange("downloading", `Downloading=${downloading}`);
      items.forEach((item) => logChange(`item${item.appid}`,
        `DownloadItem app=${item.appid} active=${item.active} completed=${item.completed} paused=${item.paused}` +
        ` queue=${item.queue_index} result=${item.update_result} build=${item.buildid} target=${item.target_buildid}`));
    }));
  register("download overview", () =>
    SteamClient.Downloads.RegisterForDownloadOverview((overview) => {
      logChange("overview",
        `DownloadOverview app=${overview.update_appid} state=${overview.update_state} paused=${overview.paused}`);
    }));
}

export function stopListeners(): void {
  [...handles.splice(0), ...pending].forEach((handle) => handle.unregister());
  pending.clear();
  logWatchers.clear();
  seen.clear();
}

/** The game's current automatic update setting, or undefined if Steam doesn't answer. */
export function updateBehaviour(appid: number): Promise<number | undefined> {
  return new Promise((resolve) => {
    let handle: Handle | undefined;
    let done = false;
    const finish = (value: number | undefined) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      // Deferred, because the callback can run before the handle is returned.
      setTimeout(() => {
        if (handle) {
          handle.unregister();
          pending.delete(handle);
        }
      }, 0);
      resolve(value);
    };
    const timer = setTimeout(() => finish(undefined), 3000);
    try {
      handle = SteamClient.Apps.RegisterForAppDetails(appid, (details) => finish(details.eAutoUpdateValue));
      pending.add(handle);
    } catch (error) {
      log(`Could not read app details: ${error}`);
      finish(undefined);
    }
  });
}

export const isUpdateOnLaunch = async (appid: number) => (await updateBehaviour(appid)) === UPDATE_ON_LAUNCH;

/** Turning it off puts back the setting the game had before. */
export async function setUpdateOnLaunch(appid: number, on: boolean): Promise<boolean> {
  const before = await updateBehaviour(appid);
  if (on && before !== undefined && before !== UPDATE_ON_LAUNCH) {
    localStorage.setItem(PREVIOUS_KEY + appid, String(before));
  }
  const wanted = on ? UPDATE_ON_LAUNCH : Number(localStorage.getItem(PREVIOUS_KEY + appid) ?? 0);
  SteamClient.Apps.SetAppAutoUpdateBehavior(appid, wanted);
  await new Promise((resolve) => setTimeout(resolve, 1000));
  const after = await updateBehaviour(appid);
  await log(`Update setting app=${appid} before=${before} asked=${wanted} after=${after}`);
  return after === UPDATE_ON_LAUNCH;
}
