// Everything that talks to the Steam client. These calls are undocumented by Valve.
import { toaster } from "@decky/api";

import { addLog, Game, listGames, moveAside, OperationResult, putBack } from "./api";

const BLOCK_KEY = "shrinkray-probe.block";
const MOVED_KEY = "shrinkray-probe.moved";
const PREVIOUS_KEY = "shrinkray-probe.update.";
const UPDATE_ON_LAUNCH = 1;

type Handle = { unregister: () => void };

const handles: Handle[] = [];
const pending = new Set<Handle>();
// Stands in for localStorage if it throws.
const memory = new Map<string, string | null>();
/** Games the last listing showed, or null if the list could not be read. */
let visible: Set<number> | null = null;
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

function load(key: string): string | null {
  if (memory.has(key)) return memory.get(key) ?? null;
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function store(key: string, value: string | null): void {
  memory.set(key, value);
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch (error) {
    console.error("[ShrinkRay Probe] could not save", key, error);
  }
}

// Games that may have files aside, by app id, with their names. "Block launch" uses this, so it is
// kept across restarts and a game is never dropped just because a listing does not show it.
export function remembered(): Record<string, string> {
  try {
    return JSON.parse(load(MOVED_KEY) ?? "{}") ?? {};
  } catch {
    return {};
  }
}

const isRemembered = (appid: number) => String(appid) in remembered();

const remember = (appid: number, name: string) =>
  store(MOVED_KEY, JSON.stringify({ ...remembered(), [appid]: name }));

function forget(appid: number): void {
  const games = remembered();
  delete games[String(appid)];
  store(MOVED_KEY, JSON.stringify(games));
}

export async function refreshGames(): Promise<Game[]> {
  let games: Game[];
  try {
    games = await listGames();
  } catch (error) {
    visible = null;
    throw error;
  }
  visible = new Set(games.map((game) => game.appid));
  games.filter((game) => game.moved_files > 0).forEach((game) => remember(game.appid, game.name));
  return games;
}

export async function moveGame(appid: number, name: string): Promise<OperationResult> {
  const before = isRemembered(appid);
  // Remembered first: the move can be cut off halfway.
  remember(appid, name);
  const result = await moveAside(appid);
  if (!before && (result.moved === 0 || result.moved_nothing)) forget(appid);
  return result;
}

export async function restoreGame(appid: number): Promise<OperationResult> {
  const result = await putBack(appid);
  await refreshGames().catch(() => {});
  // With the card out there is nothing to find, which also counts as "complete".
  if (result.complete && !result.error && (result.restored || visible?.has(appid))) forget(appid);
  return result;
}

export const isBlocking = () => load(BLOCK_KEY) === "1";

export function setBlocking(on: boolean): void {
  store(BLOCK_KEY, on ? "1" : "0");
  log(`Block launch turned ${on ? "on" : "off"}`);
}

function logChange(key: string, line: string): void {
  if (seen.get(key) === line) return;
  seen.set(key, line);
  log(line);
}

/** Leaves out values that change all the time during a download, which would flood the log. */
const withoutCounters = (key: string, value: unknown) =>
  /bytes|time|progress|rate|speed|percent/i.test(key) ? undefined : value;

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
      const block = isBlocking() && action === "LaunchApp" && isRemembered(Number(appId));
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
      // Some Steam versions send items in another shape. Log those as they come.
      items.forEach((item, index) => logChange(`item${item?.appid ?? `#${index}`}`, item?.appid === undefined
        ? `DownloadItem unknown shape: ${JSON.stringify(item, withoutCounters)?.slice(0, 600)}` :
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

/** undefined means Steam does not report the setting. */
export async function isUpdateOnLaunch(appid: number): Promise<boolean | undefined> {
  const value = await updateBehaviour(appid);
  return value === undefined ? undefined : value === UPDATE_ON_LAUNCH;
}

/** Turning it off puts back the setting the game had before, and only if that is known. */
export async function setUpdateOnLaunch(appid: number, on: boolean): Promise<{ state?: boolean; note: string }> {
  const byHand = "Check it in the game's Properties, under Updates.";
  try {
    const before = await updateBehaviour(appid);
    const stored = load(PREVIOUS_KEY + appid);
    if (on && before !== undefined && (before !== UPDATE_ON_LAUNCH || stored === null)) {
      store(PREVIOUS_KEY + appid, String(before));
    }
    if (!on && stored === null) {
      await log(`Update setting app=${appid} not changed: old value unknown`);
      return {
        state: before === undefined ? undefined : before === UPDATE_ON_LAUNCH,
        note: `The old update setting is not known, so nothing was changed. ${byHand}`,
      };
    }
    const wanted = on ? UPDATE_ON_LAUNCH : Number(stored);
    SteamClient.Apps.SetAppAutoUpdateBehavior(appid, wanted);
    await new Promise((resolve) => setTimeout(resolve, 1000));
    const after = await updateBehaviour(appid);
    await log(`Update setting app=${appid} before=${before} asked=${wanted} after=${after}`);
    if (!on && after === wanted) store(PREVIOUS_KEY + appid, null);
    let note = "";
    if (after === undefined) note = `Steam does not report the update setting. ${byHand}`;
    else if (after !== wanted) note = `Steam did not change the update setting. ${byHand}`;
    else if (on && load(PREVIOUS_KEY + appid) === null) {
      note = `The old update setting is not known, so the probe cannot restore it. ${byHand}`;
    }
    return { state: after === undefined ? undefined : after === UPDATE_ON_LAUNCH, note };
  } catch (error) {
    await log(`Update setting app=${appid} failed: ${error}`);
    return { state: await isUpdateOnLaunch(appid), note: `Could not change the update setting: ${error}` };
  }
}
