// Everything that talks to the Steam client. Valve doesn't document these functions, and they can
// change with any update. So each one can be missing or fail, which is logged and harms nothing else.
import { Router } from "@decky/ui";

import {
  type Answer, clearUpdateMode, compress, getUpdateMode, log, saveUpdateMode, setRunningGames,
} from "./api";
import {
  known, lacksFiles, loadAppids, nameOf, reload, setStarting, stopsLaunch, storeAppids, subscribe, tell,
} from "./state";

/** Steam's setting "only update this game when I launch it". */
const ON_LAUNCH = 1;
const READ_SECONDS = 3;
/** Steam needs a moment to take a setting. */
const TAKE_SECONDS = 0.5;
const TAKE_LOOKS = 4;
const RUNNING_LOOK_SECONDS = 15;
/** How far Steam's list of running games may be behind its notification. */
const RUNNING_DELAY_SECONDS = 3;
/** After this time, a launch that Steam has not told about has failed. */
const LAUNCH_SECONDS = 45;
const REMOVED_KEY = "shrinkray.removed-downloads";

type Handle = { unregister: () => void };

let isOn = false;
const handles = new Set<Handle>();
const timers = new Set<ReturnType<typeof setTimeout>>();
/** What was logged already, for things that would flood the log. */
const logged = new Set<string>();

const client = (): any => (globalThis as any).SteamClient;

function logOnce(line: string, key = line): void {
  if (logged.has(key)) return;
  logged.add(key);
  log(line);
}

/** Call Steam. If that fails, log it and return undefined. */
function attempt<T>(what: string, run: () => T): T | undefined {
  try {
    return run();
  } catch (error) {
    log(`${what} failed: ${error}`);
    return undefined;
  }
}

/** Call a function of Steam that gives nothing back. Returns whether it seems to have worked. */
async function order(what: string, run: () => unknown): Promise<boolean> {
  try {
    await run();
    return true;
  } catch (error) {
    log(`${what} failed: ${error}`);
    return false;
  }
}

function after(seconds: number, run: () => void): () => void {
  const timer = setTimeout(() => {
    timers.delete(timer);
    run();
  }, seconds * 1000);
  timers.add(timer);
  return () => {
    clearTimeout(timer);
    timers.delete(timer);
  };
}

/** It never ends if the interface is stopped meanwhile, so nothing is done after that. */
const sleep = (seconds: number) => new Promise<void>((resolve) => void after(seconds, resolve));

function listenTo(what: string, register: () => Handle): Handle | undefined {
  const handle = attempt(what, register);
  if (typeof handle?.unregister !== "function") {
    if (handle !== undefined) log(`${what} can't be ended`);
    return undefined;
  }
  handles.add(handle);
  return handle;
}

function stopListening(handle: Handle | undefined): void {
  if (handle && handles.delete(handle)) attempt("unregister", () => handle.unregister());
}

/**
 * Begin to follow Steam. onLaunchStopped is told the app id of a game that could not start.
 * Returns the function that ends it.
 */
export function startSteam(onLaunchStopped: (appid: number) => void): () => void {
  isOn = true;
  logged.clear();
  turns.clear();
  settled.clear();
  isSettling = false;
  queued = new Set();
  removed = loadAppids(REMOVED_KEY);
  launching.clear();
  started.clear();
  sent = null;

  listenTo("Apps.RegisterForGameActionStart", () =>
    client().Apps.RegisterForGameActionStart((actionId: number, app: unknown, action: string) => {
      if (action !== "LaunchApp") return;
      const appid = Number(app);
      if (!stopsLaunch(appid)) {
        expectRunning(appid);
        return;
      }
      // First of all: everything else is slower than the launch.
      attempt("Apps.CancelGameAction", () => client().Apps.CancelGameAction(actionId));
      log(`stopped the launch of ${appid}`);
      attempt("the dialog about a stopped launch", () => onLaunchStopped(appid));
    }));
  listenTo("GameSessions.RegisterForAppLifetimeNotifications", () =>
    client().GameSessions.RegisterForAppLifetimeNotifications(onLifetime));
  listenTo("Downloads.RegisterForDownloadItems", () =>
    client().Downloads.RegisterForDownloadItems((_: unknown, items: unknown) => onDownloads(items)));
  // Such as a microSD card that comes or goes. The backend doesn't notice that by itself.
  listenTo("InstallFolder.RegisterForInstallFolderChanges", () =>
    client().InstallFolder.RegisterForInstallFolderChanges(() => void reload()));

  let games = known().games;
  const unsubscribe = subscribe(() => {
    if (games === known().games) return;
    games = known().games;
    checkDownloads();
    void putModesBack();
  });
  lookAgain();

  return () => {
    isOn = false;
    unsubscribe();
    for (const handle of [...handles]) stopListening(handle);
    for (const timer of timers) clearTimeout(timer);
    timers.clear();
  };
}

// Running games

/** Started, says Steam's notification: instance -> app id. */
const started = new Map<number, number>();
/** Launches that Steam has begun, with the function that ends the waiting for the game. */
const launching = new Map<number, () => void>();
/** The list that the backend has. */
let sent: string | null = null;

/** Steam's own list, or undefined if it can't tell. */
function steamsRunningGames(): number[] | undefined {
  try {
    const apps: Iterable<any> | undefined = (Router as any)?.RunningApps;
    if (apps) return Array.from(apps, (app) => Number(app?.appid)).filter(Number.isInteger);
    logOnce("Steam has no list of the running games");
  } catch (error) {
    logOnce(`Steam's list of the running games failed: ${error}`);
  }
  return undefined;
}

function sendRunning(running: Iterable<number>): void {
  const appids = [...new Set([...running, ...launching.keys()])].sort((a, b) => a - b);
  const list = JSON.stringify(appids);
  if (list === sent) return;
  sent = list;
  log(`running games: ${list}`);
  void setRunningGames(appids).then((answer) => {
    // The next look sends it again.
    if (!answer.ok && sent === list) sent = null;
  });
}

const lookAtRunning = () => sendRunning(steamsRunningGames() ?? started.values());

/** In case that a notification is missed: a job would wait for ever. */
function lookAgain(): void {
  lookAtRunning();
  after(RUNNING_LOOK_SECONDS, lookAgain);
}

function onLifetime(event: any): void {
  logOnce(`a game started or ended: ${JSON.stringify(event)}`, "lifetime");
  const appid = Number(event?.unAppID);
  if (event?.bRunning) started.set(event.nInstanceID, appid);
  else started.delete(event?.nInstanceID);
  launching.get(appid)?.();
  // Steam's own list may be behind.
  const running = new Set(steamsRunningGames() ?? started.values());
  if (event?.bRunning) running.add(appid);
  else running.delete(appid);
  sendRunning(running);
  after(RUNNING_DELAY_SECONDS, lookAtRunning);
}

/** Count a game that is being started as running, so that no job begins to work on it meanwhile. */
function expectRunning(appid: number): void {
  if (!Number.isInteger(appid)) return;
  launching.get(appid)?.();
  const cancelTimer = after(LAUNCH_SECONDS, () => {
    launching.delete(appid);
    lookAtRunning();
  });
  launching.set(appid, () => {
    cancelTimer();
    launching.delete(appid);
  });
  lookAtRunning();
}

// The update setting

/** One thing at a time for each game: app id -> the end of the latest. */
const turns = new Map<number, Promise<unknown>>();
/** Games that are whole and have the user's own setting. */
const settled = new Set<number>();
let isSettling = false;

function inTurn<T>(appid: number, work: () => Promise<T>): Promise<T> {
  const turn = (turns.get(appid) ?? Promise.resolve()).then(work);
  const end = turn.catch(() => {}).then(() => {
    if (turns.get(appid) === end) turns.delete(appid);
  });
  turns.set(appid, end);
  return turn;
}

/** A game's update setting, or undefined if Steam doesn't tell. */
function readMode(appid: number): Promise<number | undefined> {
  return new Promise((resolve) => {
    let handle: Handle | undefined;
    let isOver = false;
    const finish = (mode: number | undefined) => {
      if (isOver) return;
      isOver = true;
      cancelTimer();
      // The answer can come before the handle is there.
      stopListening(handle);
      resolve(mode);
    };
    const cancelTimer = after(READ_SECONDS, () => {
      log(`Steam did not tell the update setting of ${appid}`);
      finish(undefined);
    });
    handle = listenTo("Apps.RegisterForAppDetails", () =>
      client().Apps.RegisterForAppDetails(appid, (details: any) => {
        const mode = details?.eAutoUpdateValue;
        if (Number.isInteger(mode)) finish(mode);
        else logOnce(`app details without an update setting: ${Object.keys(details ?? {})}`, "details");
      }));
    if (isOver) stopListening(handle);
    else if (!handle) finish(undefined);
  });
}

/** Change a game's update setting, and look whether Steam has taken it. */
async function setMode(appid: number, mode: number): Promise<boolean> {
  const isDone = await order("Apps.SetAppAutoUpdateBehavior", () =>
    client().Apps.SetAppAutoUpdateBehavior(appid, mode));
  for (let look = 0; isDone && look < TAKE_LOOKS; look++) {
    await sleep(TAKE_SECONDS);
    if (await readMode(appid) === mode) return true;
  }
  log(`Steam did not take the update setting ${mode} for ${appid}`);
  return false;
}

/** Let Steam update a game only when it is launched. The user's own setting is kept first. */
async function holdUpdates(appid: number): Promise<void> {
  const byHand = "Steam may try to update the game while it is compressed. To avoid that, open its " +
    "Properties in Steam, then Updates, and choose to update it only when you launch it.";
  const mode = await readMode(appid);
  if (mode === undefined) {
    tell(`The update setting of ${nameOf(appid)} could not be read, so it was not changed. ${byHand}`);
    return;
  }
  const answer = await saveUpdateMode(appid, mode);
  if (!answer.ok) {
    tell(answer.message);
    return;
  }
  if (mode !== ON_LAUNCH && !await setMode(appid, ON_LAUNCH)) {
    tell(`Steam did not take the update setting for ${nameOf(appid)}. ${byHand}`);
  }
}

/** Compress a game. The answer is that of the backend, and a refusal is also told. */
export async function compressGame(appid: number, method: string): Promise<Answer | null> {
  if (known().starting.some((each) => each.appid === appid)) return null;
  setStarting(appid, true);
  await inTurn(appid, () => holdUpdates(appid));
  if (!isOn) return null;
  const answer = await compress(appid, method);
  if (!answer.ok) tell(answer.message);
  // Until a list has arrived that is newer, the game looks as if it was not compressed.
  await reload();
  if (!isOn) return answer;
  settled.delete(appid);
  setStarting(appid, false);
  void putModesBack();
  return answer;
}

/** Whether the game is sure to be whole. With an old list, that can't be told. */
function isWhole(appid: number): boolean {
  const { games, starting, error } = known();
  return error === null && games.some((each) => each.appid === appid && each.state === "normal")
    && !starting.some((each) => each.appid === appid);
}

/** Give every game that is whole again its own update setting back. */
async function putModesBack(): Promise<void> {
  if (isSettling) return;
  isSettling = true;
  const seen = new Set<number>();
  // The list can change meanwhile, so it is looked at afresh each time.
  const next = () => known().games.find(({ appid }) => !settled.has(appid) && !seen.has(appid) && isWhole(appid));
  for (let game = next(); game && isOn; game = next()) {
    const { appid } = game;
    seen.add(appid);
    if (await inTurn(appid, () => putModeBack(appid)) && isWhole(appid)) settled.add(appid);
  }
  isSettling = false;
}

/** Returns whether there is nothing left to do. If not, the next list tries again. */
async function putModeBack(appid: number): Promise<boolean> {
  if (!isWhole(appid)) return false;
  const kept = await getUpdateMode(appid);
  if (!kept.ok) return false;
  if (typeof kept.mode !== "number") return true;
  const mode = await readMode(appid);
  // If it is another one than ShrinkRay has set, the user has changed it. That one stays.
  const isOurs = mode === ON_LAUNCH && kept.mode !== ON_LAUNCH;
  if (mode === undefined || (isOurs && !await setMode(appid, kept.mode))) {
    if (!logged.has(`mode ${appid}`)) {
      tell(`The update setting of ${nameOf(appid)} could not be put back. Check it in Steam: open the ` +
        "game's Properties, then Updates.");
    }
    logged.add(`mode ${appid}`);
    return false;
  }
  return (await clearUpdateMode(appid)).ok;
}

// Downloads

/** The games in Steam's download queue. */
let queued = new Set<number>();
/** Games that were removed from it once. They are not removed again until they were whole. */
let removed = new Set<number>();

/**
 * The app ids in Steam's download queue.
 *
 * Steam sends [{remote_client_id, item_data: [item]}], although [item] is what is documented.
 * unknown is what is neither of the two.
 */
export function readDownloads(items: unknown): { queued: number[]; items: any[]; unknown: unknown[] } {
  const all: any[] = [];
  const unknown: unknown[] = [];
  for (const each of Array.isArray(items) ? items : [items]) {
    for (const item of Array.isArray(each?.item_data) ? each.item_data : [each]) {
      (Number.isInteger(item?.appid) ? all : unknown).push(item);
    }
  }
  // What is done stays in the list. An index of -1 is for what is not scheduled.
  const isQueued = (item: any) => item.active === true || (!item.completed && (item.queue_index ?? 0) >= 0);
  return { queued: [...new Set<number>(all.filter(isQueued).map((item) => item.appid))], items: all, unknown };
}

const shapeOf = (value: any) =>
  value && typeof value === "object" ? Object.keys(value).sort().join() : typeof value;

function onDownloads(sentItems: unknown): void {
  const { queued: latest, items, unknown } = readDownloads(sentItems);
  for (const each of [...unknown, ...items]) {
    logOnce(`a download item: ${JSON.stringify(each)?.slice(0, 600)}`, `item ${shapeOf(each)}`);
  }
  for (const appid of latest) {
    if (!queued.has(appid) && removed.has(appid) && lacksFiles(appid)) {
      log(`the download of ${appid} is there again and is left alone`);
    }
  }
  queued = new Set(latest);
  checkDownloads();
}

function checkDownloads(): void {
  const { games } = known();
  const isBack = (appid: number) => games.some((each) => each.appid === appid && each.state === "normal");
  const kept = [...removed].filter((appid) => !isBack(appid));
  if (kept.length < removed.size) keepRemoved(kept);
  for (const appid of queued) {
    if (lacksFiles(appid) && !removed.has(appid)) void removeDownload(appid);
  }
}

function keepRemoved(appids: Iterable<number>): void {
  removed = new Set(appids);
  storeAppids(REMOVED_KEY, removed);
}

async function removeDownload(appid: number): Promise<void> {
  // At once, so that it is not done twice.
  keepRemoved([...removed, appid]);
  // The user may just have deleted the compressed files, to let Steam download the game.
  await Promise.race([reload(), sleep(RUNNING_DELAY_SECONDS)]);
  if (!isOn) return;
  if (!lacksFiles(appid) || !queued.has(appid)) {
    keepRemoved([...removed].filter((each) => each !== appid));
    return;
  }
  const name = nameOf(appid);
  const isDone = await order("Downloads.RemoveFromDownloadList", () =>
    client().Downloads.RemoveFromDownloadList(appid));
  log(`the download of ${appid} was ${isDone ? "" : "not "}removed from the queue`);
  tell(isDone
    ? `Steam wanted to download ${name}, but ShrinkRay has some of its files. So the download was taken ` +
      "out of the queue. Decompress the game first."
    : `Steam wants to download ${name}, but ShrinkRay has some of its files. Remove the download in ` +
      "Steam's Downloads, and decompress the game first.");
}
