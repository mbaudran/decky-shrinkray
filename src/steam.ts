// Everything that talks to the Steam client. Valve doesn't document these functions, and they can
// change with any update. So each one can be missing or fail, which is logged and harms nothing else.
import { Router } from "@decky/ui";

import {
  type Answer, clearUpdateMode, compress, getUpdateMode, saveUpdateMode, setRunningGames,
} from "./api";
import { log } from "./log";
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
/**
 * Steam tells when a launch is over. This is only for one that it never tells about, so that no job
 * waits for ever. Shaders, the cloud or an agreement can take a long time.
 */
const LAUNCH_SECONDS = 1800;
/** When to look whether a download that was removed is gone. */
const REMOVED_SECONDS = 5;
/** Steam's id for this device, as the test plugin saw it on a Deck. Items of any other are ignored. */
const THIS_DEVICE = "0";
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

const isObject = (value: any): boolean => typeof value === "object" && value !== null;

/** What something from Steam looks like, for the log. It has no texts, and no id of a person or a device. */
function describe(value: any, name = "", depth = 4): string {
  if (name === "remote_client_id") return value === THIS_DEVICE ? `"${THIS_DEVICE}"` : `another ${typeof value}`;
  if (/account|steamid|user|owner|friend/i.test(name)) return "hidden";
  if (typeof value === "string") return "text";
  if (!isObject(value)) return String(value);
  if (depth === 0) return "...";
  if (Array.isArray(value)) return value.length === 0 ? "[]" : `[${value.length} of ${describe(value[0], "", depth - 1)}]`;
  return `{${Object.keys(value).map((key) => `${key}: ${describe(value[key], key, depth - 1)}`).join(", ")}}`;
}

const keysOf = (value: any) => (isObject(value) ? Object.keys(value).sort().join() : typeof value);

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
  removing.clear();
  launching.clear();
  started.clear();
  sent = null;

  listenTo("Apps.RegisterForGameActionStart", () =>
    client().Apps.RegisterForGameActionStart((actionId: number, app: unknown, action: string) => {
      if (action !== "LaunchApp") return;
      const appid = Number(app);
      if (!stopsLaunch(appid)) {
        expectRunning(appid, actionId);
        return;
      }
      // First of all: everything else is slower than the launch.
      attempt("Apps.CancelGameAction", () => client().Apps.CancelGameAction(actionId));
      log(`stopped the launch of ${appid}`);
      attempt("the dialog about a stopped launch", () => onLaunchStopped(appid));
    }));
  listenTo("Apps.RegisterForGameActionEnd", () => client().Apps.RegisterForGameActionEnd(onLaunchOver));
  listenTo("Apps.RegisterForGameActionShowError", () =>
    client().Apps.RegisterForGameActionShowError(onLaunchOver));
  listenTo("GameSessions.RegisterForAppLifetimeNotifications", () =>
    client().GameSessions.RegisterForAppLifetimeNotifications(onLifetime));
  listenTo("Downloads.RegisterForDownloadItems", () =>
    client().Downloads.RegisterForDownloadItems((_: unknown, items: unknown) => onDownloads(items)));
  // Such as a microSD card that comes or goes. The backend doesn't notice that by itself.
  listenTo("InstallFolder.RegisterForInstallFolderChanges", () =>
    client().InstallFolder.RegisterForInstallFolderChanges(() => void reload()));

  const lacking = () => {
    const { job } = known();
    return job && lacksFiles(job.appid) ? job.appid : null;
  };
  let { games } = known();
  let lackingBefore = lacking();
  const unsubscribe = subscribe(() => {
    const isNewList = games !== known().games;
    const isNewJob = lackingBefore !== lacking();
    games = known().games;
    lackingBefore = lacking();
    if (isNewList || isNewJob) checkDownloads();
    if (isNewList) void putModesBack();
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
/** Launches that Steam has begun: app id -> the action, and the function that ends the waiting for the game. */
const launching = new Map<number, { actionId: number; end: () => void }>();
/** The list that the backend has. */
let sent: string | null = null;

/** Steam's own list, or undefined if it can't tell. */
function steamsRunningGames(): number[] | undefined {
  try {
    const apps: Iterable<any> | undefined = (Router as any)?.RunningApps;
    if (apps) {
      const all = Array.from(apps);
      const first = all.length === 0 ? "nothing" : `${typeof all[0]?.appid} appid in ${keysOf(all[0])}`;
      logOnce(`RunningApps gives ${first}`.slice(0, 600));
      return all.map((app) => Number(app?.appid)).filter(Number.isInteger);
    }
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
  logOnce(`a game started or ended: ${describe(event)}`, `lifetime ${keysOf(event)} ${event?.bRunning}`);
  const appid = Number(event?.unAppID);
  if (event?.bRunning) started.set(event.nInstanceID, appid);
  else started.delete(event?.nInstanceID);
  launching.get(appid)?.end();
  // Steam's own list may be behind.
  const running = new Set(steamsRunningGames() ?? started.values());
  if (event?.bRunning) running.add(appid);
  else running.delete(appid);
  sendRunning(running);
  after(RUNNING_DELAY_SECONDS, lookAtRunning);
}

/** Count a game that is being started as running, so that no job begins to work on it meanwhile. */
function expectRunning(appid: number, actionId: number, seconds = LAUNCH_SECONDS): void {
  if (!Number.isInteger(appid)) return;
  launching.get(appid)?.end();
  const cancelTimer = after(seconds, () => {
    launching.delete(appid);
    lookAtRunning();
  });
  launching.set(appid, {
    actionId,
    end() {
      cancelTimer();
      launching.delete(appid);
    },
  });
  lookAtRunning();
}

/** A launch is over: the game runs, or it failed. Which of the two, Steam's list tells in a moment. */
function onLaunchOver(actionId: number): void {
  const found = [...launching].find(([, launch]) => launch.actionId === actionId);
  if (found) expectRunning(found[0], actionId, RUNNING_DELAY_SECONDS);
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

/** Give a game the setting that was kept. Returns whether Steam has one that the user wants. */
async function isModeRight(appid: number, kept: number): Promise<boolean> {
  // ShrinkRay has not changed it.
  if (kept === ON_LAUNCH) return true;
  const mode = await readMode(appid);
  if (mode === undefined) return false;
  // Neither what ShrinkRay has set nor what was there before: the user has changed it. That one stays.
  if (mode !== ON_LAUNCH && mode !== kept) return true;
  // Also if Steam says that it is right already: what it says can be old.
  return setMode(appid, kept);
}

/** Returns whether there is nothing left to do. If not, the next list tries again. */
async function putModeBack(appid: number): Promise<boolean> {
  if (!isWhole(appid)) return false;
  const kept = await getUpdateMode(appid);
  if (!kept.ok) return false;
  if (typeof kept.mode !== "number") return true;
  if (!await isModeRight(appid, kept.mode)) {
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
/** Games whose download is about to be removed. */
const removing = new Set<number>();

/**
 * What Steam sends, as groups of items: [{remote_client_id, item_data: [item]}], although [item] is
 * what is documented. That one names no device, so it can only be about this one.
 */
function groupsOf(sent: unknown): { isOwn: boolean; items: any[]; group: any }[] {
  return (Array.isArray(sent) ? sent : [sent]).map((group) => {
    const isGroup = Array.isArray(group?.item_data);
    const device = isGroup ? group.remote_client_id : group?.remote_client_id ?? THIS_DEVICE;
    return { isOwn: device === THIS_DEVICE, items: isGroup ? group.item_data : [group], group };
  });
}

/** The app ids in this device's download queue. */
export function readDownloads(sent: unknown): number[] {
  // What is done stays in the list. An index of -1 is for what is not scheduled.
  const isQueued = (item: any) => Number.isInteger(item?.appid)
    && (item.active === true || (!item.completed && (item.queue_index ?? 0) >= 0));
  const own = groupsOf(sent).filter(({ isOwn }) => isOwn).flatMap(({ items }) => items);
  return [...new Set<number>(own.filter(isQueued).map((item) => item.appid))];
}

/** Each kind of item once, because this comes with every change of the progress. */
function logDownloads(sent: unknown): void {
  for (const { isOwn, items, group } of groupsOf(sent)) {
    for (const item of items.length > 0 ? items : [null]) {
      const shown = Array.isArray(group?.item_data) ? { ...group, item_data: item === null ? [] : [item] } : group;
      const kind = `downloads ${isOwn} ${keysOf(group)} ${item === null ? "none" : keysOf(item)}`;
      if (!logged.has(kind)) logOnce(`the download list has ${describe(shown)}`, kind);
    }
  }
}

function onDownloads(sent: unknown): void {
  attempt("logging the downloads", () => logDownloads(sent));
  const latest = readDownloads(sent);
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
  if (removing.has(appid)) return;
  removing.add(appid);
  // The user may just have deleted the compressed files, to let Steam download the game. So only a
  // fresh list counts. Without one, nothing is done: the next list leads here again.
  const isFresh = await reload();
  if (!isOn) return;
  removing.delete(appid);
  if (!isFresh || !lacksFiles(appid) || !queued.has(appid) || removed.has(appid)) return;
  // Before Steam is asked, because it can answer with a new list at once.
  keepRemoved([...removed, appid]);
  const name = nameOf(appid);
  const isDone = await order("Downloads.RemoveFromDownloadList", async () => {
    const answer = await client().Downloads.RemoveFromDownloadList(appid);
    logOnce(`RemoveFromDownloadList gave ${describe(answer)}`);
  });
  if (!isOn) return;
  after(REMOVED_SECONDS, () =>
    log(`after RemoveFromDownloadList, the download of ${appid} is ${queued.has(appid) ? "still there" : "gone"}`));
  tell(isDone
    ? `Steam wanted to download ${name}, but ShrinkRay has some of its files. So the download was taken ` +
      "out of the queue. Decompress the game first."
    : `Steam wants to download ${name}, but ShrinkRay has some of its files. Remove the download in ` +
      "Steam's Downloads, and decompress the game first.");
}
