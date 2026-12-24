import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { known, reload, startState } from "../state";
import { compressGame, readDownloads, startSteam } from "../steam";
import { callsOf, decky, entry, fakeBackend, type FakeBackend, fakeSteam, fakeStorage, job, settle, steamParts }
  from "./helpers";

let backend: FakeBackend;
let steam: ReturnType<typeof fakeSteam>;
let logged: string[];
let stopped: number[];
let ends: (() => void)[];

beforeEach(() => {
  vi.useFakeTimers();
  logged = [];
  vi.spyOn(console, "log").mockImplementation((...parts) => void logged.push(parts.join(" ")));
  backend = fakeBackend();
  fakeStorage();
  steam = fakeSteam();
  stopped = [];
  ends = [];
});

afterEach(() => {
  end();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function start() {
  ends = [startState(), startSteam((appid) => stopped.push(appid))];
  await settle();
}

const end = () => ends.splice(0).forEach((each) => each());
const seconds = (count: number) => vi.advanceTimersByTimeAsync(count * 1000);
const wasLogged = (text: RegExp) => logged.some((line) => text.test(line));
const launch = (appid: number, action = "LaunchApp") => steam.happen("launch", 77, String(appid), action, 100);

// Launches

test("a launch is cancelled in the same moment, before anything is asked or shown", async () => {
  backend.games = [entry(1, "compressed")];
  ends = [startState(), startSteam(() => steam.done.push(["dialog"]))];
  await settle();
  decky.calls = [];
  launch(1);
  // No await since the launch.
  expect(steam.done).toEqual([["cancel", 77], ["dialog"]]);
  expect(decky.calls).toEqual([]);
});

test("a whole game starts, and other actions are left alone", async () => {
  backend.games = [entry(1), entry(2, "compressed")];
  await start();
  launch(1);
  launch(2, "InstallApp");
  steam.happen("launch", 78, "not a number", "LaunchApp", 100);
  expect(steam.done).toEqual([]);
  expect(stopped).toEqual([]);
});

test("a launch is stopped before the first list, from what was known the last time", async () => {
  fakeStorage({ "shrinkray.incomplete": "[1]" });
  backend.instead.list_games = () => new Promise(() => {});
  await start();
  launch(1);
  expect(steam.done).toEqual([["cancel", 77]]);
});

test("a cancel that fails is logged, and the dialog still comes", async () => {
  backend.games = [entry(1, "compressed")];
  steam.client.Apps.CancelGameAction = () => { throw new Error("changed"); };
  await start();
  launch(1);
  expect(stopped).toEqual([1]);
  expect(wasLogged(/CancelGameAction.*changed/)).toBe(true);
});

// Running games

const running = () => callsOf("set_running_games").map(([, appids]) => appids);

test("the running games are sent at the start, as a whole list, and only when they change", async () => {
  steamParts.router = { RunningApps: [{ appid: 4 }, { appid: "5" }] };
  await start();
  expect(running()).toEqual([[4, 5]]);
  await seconds(60);
  expect(running()).toEqual([[4, 5]]);
});

test("the start and the end of a game are sent at once, also if Steam's list is behind", async () => {
  await start();
  steam.happen("lifetime", { unAppID: 4, nInstanceID: 1, bRunning: true });
  await settle();
  expect(running()).toEqual([[], [4]]);
  steamParts.router = { RunningApps: [{ appid: 4 }] };
  await seconds(3);
  steam.happen("lifetime", { unAppID: 4, nInstanceID: 1, bRunning: false });
  await settle();
  expect(running()).toEqual([[], [4], []]);
  steamParts.router = { RunningApps: [] };
  await seconds(30);
  expect(running()).toEqual([[], [4], []]);
});

test("a game that Steam's notification has no app id for is found in Steam's list", async () => {
  await start();
  steamParts.router = { RunningApps: [{ appid: 3_000_000_000 }] };
  steam.happen("lifetime", { unAppID: 0, nInstanceID: 1, bRunning: true });
  await seconds(3);
  expect(running().at(-1)).toEqual([3_000_000_000]);
  steamParts.router = { RunningApps: [] };
  steam.happen("lifetime", { unAppID: 0, nInstanceID: 1, bRunning: false });
  await seconds(3);
  expect(running().at(-1)).toEqual([]);
});

test("if Steam has no list, its notifications are counted", async () => {
  steamParts.router = {};
  await start();
  expect(running()).toEqual([[]]);
  expect(wasLogged(/running games/)).toBe(true);
  steam.happen("lifetime", { unAppID: 4, nInstanceID: 1, bRunning: true });
  await seconds(30);
  expect(running()).toEqual([[], [4]]);
  steam.happen("lifetime", { unAppID: 4, nInstanceID: 1, bRunning: false });
  await seconds(30);
  expect(running()).toEqual([[], [4], []]);
});

test("if Steam can tell nothing, an empty list is sent", async () => {
  steamParts.router = { get RunningApps() { throw new Error("changed"); } };
  delete steam.client.GameSessions;
  await start();
  expect(running()).toEqual([[]]);
  expect(wasLogged(/changed/)).toBe(true);
});

test("a list that did not reach the backend is sent again", async () => {
  backend.instead.set_running_games = () => ({ ok: false, message: "No." });
  await start();
  delete backend.instead.set_running_games;
  await seconds(20);
  expect(running()).toEqual([[], []]);
  await seconds(60);
  expect(running()).toHaveLength(2);
});

test("a game that is being started counts as running for as long as Steam works on it", async () => {
  backend.games = [entry(1)];
  await start();
  launch(1);
  // Such as shaders, the cloud, or an agreement that the user has to read.
  await seconds(600);
  expect(running()).toEqual([[], [1]]);
  steamParts.router = { RunningApps: [{ appid: 1 }] };
  steam.happen("launch end", 77);
  await seconds(30);
  expect(running()).toEqual([[], [1]]);
});

test("between the end of the launch and Steam's list of running games, the game still counts", async () => {
  backend.games = [entry(1)];
  await start();
  launch(1);
  steam.happen("launch end", 77);
  await seconds(2);
  steamParts.router = { RunningApps: [{ appid: 1 }] };
  await seconds(30);
  expect(running()).toEqual([[], [1]]);
});

test.each([["launch end", [77]], ["launch error", [77, "1", "LaunchApp", "failed", ""]]])(
  "after a %s, a game that does not run no longer counts", async (what, args) => {
    backend.games = [entry(1)];
    await start();
    launch(1);
    await seconds(1);
    steam.happen(what, ...args);
    await seconds(5);
    expect(running()).toEqual([[], [1], []]);
  });

test("the end of another action changes nothing", async () => {
  backend.games = [entry(1)];
  await start();
  launch(1);
  steam.happen("launch end", 76);
  await seconds(60);
  expect(running()).toEqual([[], [1]]);
});

test("the late end of a first launch does not end the second", async () => {
  backend.games = [entry(1)];
  await start();
  launch(1);
  steam.happen("launch end", 77);
  steam.happen("launch", 78, "1", "LaunchApp", 100);
  await seconds(60);
  expect(running()).toEqual([[], [1]]);
});

test("if Steam never tells about the end of a launch, the jobs do not wait for ever", async () => {
  backend.games = [entry(1)];
  await start();
  launch(1);
  await seconds(4 * 3600);
  expect(running()).toEqual([[], [1], []]);
});

test("a game that was started and closed quickly does not hold up the jobs", async () => {
  backend.games = [entry(1)];
  await start();
  launch(1);
  steam.happen("lifetime", { unAppID: 1, nInstanceID: 1, bRunning: true });
  await seconds(5);
  steam.happen("lifetime", { unAppID: 1, nInstanceID: 1, bRunning: false });
  await settle();
  expect(running().at(-1)).toEqual([]);
});

// The update setting

const steps = () => [
  ...decky.calls.filter(([name]) => name.includes("update_mode") || name === "compress"),
];

test("before compressing: read, save, set, read back, and only then compress", async () => {
  backend.games = [entry(1)];
  steam.modes.set(1, 2);
  await start();
  decky.calls = [];
  const order: string[] = [];
  const set = steam.client.Apps.SetAppAutoUpdateBehavior;
  steam.client.Apps.SetAppAutoUpdateBehavior = (appid: number, mode: number) => {
    order.push(`set ${mode} after ${decky.calls.map(([name]) => name).join()}`);
    set(appid, mode);
  };
  backend.instead.compress = () => {
    order.push(`compress with ${steam.modes.get(1)}`);
    backend.games = [entry(1, "working")];
    return { ok: true };
  };
  const answer = compressGame(1, "balanced");
  await seconds(5);
  expect(await answer).toEqual({ ok: true });
  expect(order).toEqual(["set 1 after save_update_mode", "compress with 1"]);
  expect(steps()).toEqual([["save_update_mode", 1, 2], ["compress", 1, "balanced"]]);
  expect(known().notices).toEqual([]);
});

test("a setting that can't be read is not changed, the user is told, and the game is compressed", async () => {
  steam.client.Apps.RegisterForAppDetails = () => ({ unregister() {} });
  backend.games = [entry(1)];
  await start();
  const answer = compressGame(1, "fast");
  await seconds(10);
  expect(await answer).toEqual({ ok: true });
  expect(steam.done).toEqual([]);
  expect(callsOf("save_update_mode")).toEqual([]);
  expect(callsOf("compress")).toHaveLength(1);
  expect(known().notices[0]).toMatch(/update setting/);
});

test("a setting that can't be saved is not changed, and the user is told", async () => {
  backend.games = [entry(1)];
  backend.instead.save_update_mode = () => ({ ok: false, message: "Not saved." });
  await start();
  void compressGame(1, "fast");
  await seconds(10);
  expect(steam.done).toEqual([]);
  expect(known().notices).toEqual(["Not saved."]);
  expect(callsOf("compress")).toHaveLength(1);
});

test.each([
  ["throws", () => { throw new Error("no"); }],
  ["does nothing", () => {}],
])("if setting it %s, the user is told and the game is compressed", async (_, set) => {
  backend.games = [entry(1)];
  steam.client.Apps.SetAppAutoUpdateBehavior = set;
  await start();
  void compressGame(1, "fast");
  await seconds(20);
  expect(known().notices[0]).toMatch(/did not take/);
  expect(callsOf("compress")).toHaveLength(1);
});

test("a game that is restored gets its own setting back", async () => {
  backend.games = [entry(1, "compressed")];
  backend.modes.set(1, 2);
  steam.modes.set(1, 1);
  await start();
  expect(steam.done).toEqual([]);
  backend.games = [entry(1)];
  decky.emit("library_changed", {});
  await seconds(5);
  expect(steam.done).toEqual([["mode", 1, 2]]);
  expect(steps()).toEqual([["get_update_mode", 1], ["clear_update_mode", 1]]);
  expect(backend.modes.size).toBe(0);
});

test("a game that was restored while the interface was away gets it back at the start", async () => {
  backend.games = [entry(1), entry(2)];
  backend.modes.set(2, 0);
  steam.modes.set(2, 1);
  await start();
  await seconds(5);
  expect(steam.done).toEqual([["mode", 2, 0]]);
  // And nobody asks again without a reason.
  decky.calls = [];
  await reload();
  await seconds(5);
  expect(steps()).toEqual([]);
});

test("a setting that the user changed meanwhile stays", async () => {
  backend.games = [entry(1)];
  backend.modes.set(1, 0);
  steam.modes.set(1, 2);
  await start();
  await seconds(5);
  expect(steam.done).toEqual([]);
  expect(backend.modes.size).toBe(0);
});

test.each([
  ["reading Steam's setting", () => { steam.client.Apps.RegisterForAppDetails = undefined; }],
  ["setting it", () => { steam.client.Apps.SetAppAutoUpdateBehavior = () => { throw new Error("no"); }; }],
  ["reading it back", () => { steam.client.Apps.SetAppAutoUpdateBehavior = () => {}; }],
])("putting it back: if %s fails, the notes stay and the user is told once", async (_, fail) => {
  backend.games = [entry(1)];
  backend.modes.set(1, 0);
  steam.modes.set(1, 1);
  fail();
  await start();
  await seconds(20);
  await reload();
  await seconds(20);
  expect(backend.modes.get(1)).toBe(0);
  expect(known().notices).toHaveLength(1);
  expect(known().notices[0]).toMatch(/Game 1.*Properties/);
});

test.each(["get_update_mode", "clear_update_mode"])("if %s fails, it is tried again with the next list", async (name) => {
  backend.games = [entry(1)];
  backend.modes.set(1, 0);
  steam.modes.set(1, 1);
  backend.instead[name] = () => ({ ok: false, message: "No." });
  await start();
  await seconds(5);
  expect(backend.modes.size).toBe(1);
  delete backend.instead[name];
  await reload();
  await seconds(5);
  expect(backend.modes.size).toBe(0);
  expect(steam.modes.get(1)).toBe(0);
});

test("a refused compression gives the setting back", async () => {
  backend.games = [entry(1)];
  backend.instead.compress = () => ({ ok: false, message: "Close it first." });
  await start();
  const answer = compressGame(1, "fast");
  await seconds(20);
  expect(await answer).toMatchObject({ ok: false });
  expect(known().notices).toEqual(["Close it first."]);
  expect(steam.done).toEqual([["mode", 1, 1], ["mode", 1, 0]]);
  expect(backend.modes.size).toBe(0);
});

test("a list that is older than the compression does not give the setting back too early", async () => {
  backend.games = [entry(1)];
  await start();
  await seconds(1);
  backend.instead.compress = async () => {
    decky.emit("library_changed", {});
    await new Promise((resolve) => setTimeout(resolve, 2000));
    backend.games = [entry(1, "queued")];
    backend.queue = [{ appid: 1, name: "Game 1", kind: "compress" }];
    return { ok: true };
  };
  void compressGame(1, "fast");
  await seconds(20);
  expect(steam.modes.get(1)).toBe(1);
  // It is cancelled while it waits, which sends no job_finished.
  backend.games = [entry(1)];
  backend.queue = [];
  decky.emit("library_changed", {});
  await seconds(5);
  expect(steam.modes.get(1)).toBe(0);
});

test("nor does it if the setting was never looked at before", async () => {
  backend.games = [entry(1)];
  backend.instead.get_update_mode = () => ({ ok: false, message: "No." });
  await start();
  delete backend.instead.get_update_mode;
  backend.instead.compress = async () => {
    decky.emit("library_changed", {});
    await new Promise((resolve) => setTimeout(resolve, 5000));
    backend.games = [entry(1, "compressed")];
    return { ok: true };
  };
  void compressGame(1, "fast");
  await seconds(30);
  expect(steam.done).toEqual([["mode", 1, 1]]);
  expect(backend.modes.get(1)).toBe(0);
});

test("a setting that is right already is kept in the notes, but not set again", async () => {
  backend.games = [entry(1)];
  steam.modes.set(1, 1);
  await start();
  backend.instead.compress = () => {
    backend.games = [entry(1, "compressed")];
    return { ok: true };
  };
  void compressGame(1, "fast");
  await seconds(10);
  expect(steam.done).toEqual([]);
  expect(backend.modes.get(1)).toBe(1);
  // Looking at the setting leaves no listener behind.
  expect(steam.countListeners()).toBe(6);
});

test("if the list can't be read after compressing, the setting stays until it can", async () => {
  backend.games = [entry(1)];
  await start();
  backend.instead.list_games = () => ({ ok: false, message: "No." });
  void compressGame(1, "fast");
  await seconds(1);
  expect(callsOf("compress")).toHaveLength(1);
  await seconds(20);
  expect(steam.modes.get(1)).toBe(1);
  delete backend.instead.list_games;
  backend.games = [entry(1, "compressed")];
  await seconds(60);
  expect(steam.modes.get(1)).toBe(1);
  expect(backend.modes.get(1)).toBe(0);
});

test("pressing Compress twice asks once", async () => {
  backend.games = [entry(1)];
  await start();
  void compressGame(1, "fast");
  expect(known().starting).toEqual([{ appid: 1, name: "Game 1" }]);
  void compressGame(1, "fast");
  await seconds(20);
  expect(callsOf("compress")).toHaveLength(1);
  expect(known().starting).toEqual([]);
});

// Downloads

const real = (...items: object[]) => [{ remote_client_id: "0", item_data: items }];

test("both shapes of the download list are read", () => {
  const item = (appid: number, more = {}) => ({ appid, completed: false, queue_index: 0, ...more });
  expect(readDownloads([item(1), item(2)])).toEqual([1, 2]);
  expect(readDownloads(real(item(1), item(2)))).toEqual([1, 2]);
  expect(readDownloads([...real(item(1)), { remote_client_id: "9", item_data: [item(3)] }])).toEqual([1]);
  expect(readDownloads(real())).toEqual([]);
});

test("what is finished or not scheduled is not in the queue", () => {
  const items = [
    { appid: 1, completed: true, queue_index: 0 },
    { appid: 2, completed: false, queue_index: -1 },
    { appid: 3, completed: false, queue_index: -1, active: true },
    { appid: 4 },
  ];
  expect(readDownloads(real(...items))).toEqual([3, 4]);
});

test.each([[undefined], [null], ["text"], [[null, 5, { other: 1 }]], [[{ item_data: 3 }]], [real({ appid: "x" })]])(
  "an unknown shape is no crash: %j", (items) => {
    expect(readDownloads(items)).toEqual([]);
  });

test("a compressed game is removed from the queue once, and then left alone", async () => {
  backend.games = [entry(1, "compressed"), entry(2)];
  await start();
  const items = real({ appid: 1, queue_index: 0 }, { appid: 2, queue_index: 1 });
  steam.happen("downloads", true, items);
  await settle();
  expect(steam.done).toEqual([["remove", 1]]);
  expect(decky.toasts).toHaveLength(1);
  expect(decky.toasts[0].body).toMatch(/Game 1/);
  steam.happen("downloads", true, real());
  steam.happen("downloads", true, items);
  await seconds(60);
  expect(steam.done).toHaveLength(1);
  expect(decky.toasts).toHaveLength(1);
  expect(wasLogged(/left alone/)).toBe(true);
});

test("also after a restart of the interface it is left alone, until the game was whole again", async () => {
  backend.games = [entry(1, "compressed")];
  await start();
  const items = real({ appid: 1, queue_index: 0 });
  steam.happen("downloads", true, items);
  await settle();
  end();
  await start();
  steam.happen("downloads", true, items);
  await settle();
  expect(steam.done).toHaveLength(1);
  steam.happen("downloads", true, real());
  backend.games = [entry(1)];
  await reload();
  backend.games = [entry(1, "compressed")];
  await reload();
  steam.happen("downloads", true, items);
  await settle();
  expect(steam.done).toHaveLength(2);
});

test("a queue that was there before the list is looked at when the list arrives", async () => {
  let give!: (list: unknown) => void;
  backend.instead.list_games = () => new Promise((resolve) => (give = resolve));
  await start();
  steam.happen("downloads", true, real({ appid: 1, queue_index: 0 }));
  await settle();
  expect(steam.done).toEqual([]);
  delete backend.instead.list_games;
  backend.games = [entry(1, "compressed")];
  give({ ok: true, games: backend.games, leftovers: [], job: null, queue: [] });
  await settle();
  expect(steam.done).toEqual([["remove", 1]]);
});

test("the list is read again before a download is removed", async () => {
  backend.games = [entry(1, "compressed")];
  await start();
  // The user has just deleted the compressed files, and lets Steam repair the game.
  backend.games = [entry(1)];
  steam.happen("downloads", true, real({ appid: 1, queue_index: 0 }));
  await settle();
  expect(steam.done).toEqual([]);
});

test("a download that is gone before it is removed is not told about", async () => {
  backend.games = [entry(1, "compressed")];
  await start();
  steam.happen("downloads", true, real({ appid: 1, queue_index: 0 }));
  steam.happen("downloads", true, real());
  await settle();
  expect(steam.done).toEqual([]);
  expect(decky.toasts).toEqual([]);
});

test.each([
  ["is missing", undefined],
  ["throws", () => { throw new Error("changed"); }],
])("if RemoveFromDownloadList %s, the user is told what to do", async (_, remove) => {
  steam.client.Downloads.RemoveFromDownloadList = remove;
  backend.games = [entry(1, "compressed")];
  await start();
  steam.happen("downloads", true, real({ appid: 1, queue_index: 0 }));
  await settle();
  expect(known().notices[0]).toMatch(/Game 1.*Downloads/);
  expect(wasLogged(/RemoveFromDownloadList/)).toBe(true);
});

test("what Steam really sends is logged, once for each shape", async () => {
  await start();
  steam.happen("downloads", true, [{ surprise: 1 }]);
  steam.happen("downloads", true, [{ surprise: 2 }]);
  expect(logged.filter((line) => /surprise/.test(line))).toHaveLength(1);
});

// Drives

test("a card that comes or goes makes the list be read again", async () => {
  await start();
  decky.calls = [];
  steam.happen("folders", {});
  await settle();
  expect(callsOf("list_games")).toHaveLength(1);
});

// Failure and the end

test("without any of Steam's functions, everything else works", async () => {
  vi.stubGlobal("SteamClient", undefined);
  steamParts.router = undefined;
  backend.games = [entry(1), entry(2, "compressed")];
  await start();
  expect(known().loaded).toBe(true);
  expect(running()).toEqual([[]]);
  void compressGame(1, "fast");
  await seconds(20);
  expect(callsOf("compress")).toEqual([["compress", 1, "fast"]]);
});

test.each([["Apps", 3], ["Downloads", 5], ["GameSessions", 5], ["InstallFolder", 5]] as const)(
  "one missing part (%s) leaves the others", async (part, left) => {
  delete steam.client[part];
  await start();
  expect(steam.countListeners()).toBe(left);
  expect(wasLogged(new RegExp(part))).toBe(true);
});

test("a listener that throws at the end does not keep the others", async () => {
  const register = steam.client.Apps.RegisterForGameActionStart;
  steam.client.Apps.RegisterForGameActionStart = (callback: any) => {
    register(callback);
    return { unregister() { throw new Error("no"); } };
  };
  await start();
  expect(steam.countListeners()).toBe(6);
  end();
  expect(steam.countListeners()).toBe(1);
  expect(decky.countListeners()).toBe(0);
});

test("after the end nothing listens, nothing waits, and nothing is stopped", async () => {
  backend.games = [entry(1, "compressed"), entry(2)];
  backend.modes.set(2, 0);
  steam.modes.set(2, 1);
  steam.client.Apps.SetAppAutoUpdateBehavior = () => {};
  await start();
  // The interface goes away in the middle of putting a setting back.
  expect(steam.countListeners()).toBeGreaterThan(5);
  end();
  expect(steam.countListeners()).toBe(0);
  expect(decky.countListeners()).toBe(0);
  decky.calls = [];
  decky.toasts = [];
  await seconds(120);
  expect(decky.calls).toEqual([]);
  expect(decky.toasts).toEqual([]);
  expect(vi.getTimerCount()).toBe(0);
});

test("a job event of a job that is running at the start stops a launch", async () => {
  backend.games = [entry(1, "working")];
  backend.job = job(1);
  await start();
  launch(1);
  expect(stopped).toEqual([1]);
});

// What the review found

const wanted = real({ appid: 1, queue_index: 0 });

test("while a compression is only being prepared, the game keeps its download", async () => {
  // Another game runs, so the job waits before it has touched anything.
  backend.games = [entry(1, "paused")];
  backend.job = job(1, { step: "prepare", state: "paused", paused_by: "game" });
  await start();
  steam.happen("downloads", true, wanted);
  await seconds(60);
  decky.emit("job_progress", job(1, { step: "check" }));
  await seconds(60);
  expect(steam.done).toEqual([]);
  expect(decky.toasts).toEqual([]);
  launch(1);
  expect(stopped).toEqual([1]);
});

test.each([
  ["check", []],
  ["compress", [["remove", 1]]],
] as const)("a compression that is cancelled during %s", async (step, done) => {
  backend.games = [entry(1, "working")];
  backend.job = job(1, { step });
  await start();
  backend.job = job(1, { step: "turn_back" });
  decky.emit("job_progress", backend.job);
  steam.happen("downloads", true, wanted);
  await settle();
  expect(steam.done).toEqual(done);
});

test("when the compression begins, a download that is still there is looked at again", async () => {
  backend.games = [entry(1, "working")];
  backend.job = job(1, { step: "check" });
  await start();
  steam.happen("downloads", true, wanted);
  await settle();
  backend.job = job(1, { step: "compress" });
  decky.emit("job_progress", backend.job);
  await settle();
  expect(steam.done).toEqual([["remove", 1]]);
});

test.each(["resume", "undo", "decompress"] as const)("a job to %s has files missing from the start", async (kind) => {
  backend.games = [entry(1, "paused")];
  backend.job = job(1, { kind, step: "prepare", state: "paused", paused_by: "game" });
  await start();
  steam.happen("downloads", true, wanted);
  await settle();
  expect(steam.done).toEqual([["remove", 1]]);
});

test("a slow list: nothing is removed before it is there", async () => {
  backend.games = [entry(1, "compressed")];
  await start();
  let give!: (list: unknown) => void;
  backend.instead.list_games = () => new Promise((resolve) => (give = resolve));
  steam.happen("downloads", true, wanted);
  await seconds(20);
  expect(steam.done).toEqual([]);
  // The user had deleted the compressed files.
  delete backend.instead.list_games;
  backend.games = [entry(1)];
  give({ ok: true, games: backend.games, leftovers: [], job: null, queue: [] });
  await seconds(20);
  expect(steam.done).toEqual([]);
  expect(decky.toasts).toEqual([]);
});

test("without a fresh list nothing is removed, and the next one makes up for it", async () => {
  backend.games = [entry(1, "compressed")];
  await start();
  backend.instead.list_games = () => ({ ok: false, message: "No." });
  steam.happen("downloads", true, wanted);
  await seconds(1);
  expect(steam.done).toEqual([]);
  expect(decky.toasts).toEqual([]);
  delete backend.instead.list_games;
  await seconds(60);
  expect(steam.done).toEqual([["remove", 1]]);
  expect(decky.toasts).toHaveLength(1);
});

test("a download that was only about to be removed at the end is not taken for removed", async () => {
  backend.games = [entry(1, "compressed")];
  await start();
  backend.instead.list_games = () => new Promise(() => {});
  steam.happen("downloads", true, wanted);
  end();
  delete backend.instead.list_games;
  await start();
  steam.happen("downloads", true, wanted);
  await settle();
  expect(steam.done).toEqual([["remove", 1]]);
});

test.each([["another device", "8123456789"], ["nobody knows whose", undefined]])(
  "a download of %s is left alone, and logged without the id", async (_, id) => {
    backend.games = [entry(1, "compressed")];
    await start();
    steam.happen("downloads", true, [{ remote_client_id: id, item_data: [{ appid: 1, queue_index: 0 }] }]);
    await seconds(5);
    expect(steam.done).toEqual([]);
    expect(wasLogged(/remote_client_id: another/)).toBe(true);
    expect(wasLogged(/8123456789/)).toBe(false);
  });

test("the setting is not taken for put back when Steam's details are old", async () => {
  backend.games = [entry(1)];
  backend.modes.set(1, 0);
  // Steam has "only on launch", and still tells the old one.
  steam.modes.set(1, 1);
  let isOld = true;
  const register = steam.client.Apps.RegisterForAppDetails;
  steam.client.Apps.RegisterForAppDetails = (appid: number, callback: (details: any) => void) => {
    if (!isOld) return register(appid, callback);
    callback({ eAutoUpdateValue: 0 });
    return { unregister() {} };
  };
  await start();
  isOld = false;
  await seconds(5);
  expect(steam.modes.get(1)).toBe(0);
  expect(backend.modes.size).toBe(0);
});

test("a setting that Steam does not confirm is kept for the next start", async () => {
  backend.games = [entry(1)];
  backend.modes.set(1, 0);
  steam.modes.set(1, 1);
  const set = steam.client.Apps.SetAppAutoUpdateBehavior;
  steam.client.Apps.SetAppAutoUpdateBehavior = () => {};
  let looks = 0;
  const register = steam.client.Apps.RegisterForAppDetails;
  steam.client.Apps.RegisterForAppDetails = (appid: number, callback: (details: any) => void) => {
    if (looks++) return register(appid, callback);
    callback({ eAutoUpdateValue: 0 });
    return { unregister() {} };
  };
  await start();
  await seconds(20);
  expect(backend.modes.get(1)).toBe(0);
  end();
  steam.client.Apps.SetAppAutoUpdateBehavior = set;
  await start();
  await seconds(20);
  expect(steam.modes.get(1)).toBe(0);
  expect(backend.modes.size).toBe(0);
});

// What the log has to tell about a real Deck

test("the download list is logged once for each kind, with no text from it", async () => {
  await start();
  for (const appid of [5, 6]) {
    steam.happen("downloads", true, real());
    steam.happen("downloads", true, real({ appid, queue_index: 0, client_name: "Somebody" }));
  }
  const lines = logged.filter((line) => /download list/.test(line));
  expect(lines).toHaveLength(2);
  expect(lines[0]).toMatch(/remote_client_id: "0", item_data: \[\]/);
  expect(lines[1]).toMatch(/appid: 5, queue_index: 0, client_name: text/);
  expect(wasLogged(/Somebody/)).toBe(false);
});

test("what RunningApps gives is logged once for each kind", async () => {
  await start();
  steamParts.router = { RunningApps: [{ appid: 4, display_name: "Secret" }] };
  await seconds(40);
  steamParts.router = { RunningApps: [{ appid: 5, display_name: "Secret" }] };
  await seconds(40);
  expect(logged.filter((line) => /RunningApps/.test(line))).toHaveLength(2);
  expect(wasLogged(/RunningApps.*appid.*display_name/)).toBe(true);
  expect(wasLogged(/Secret/)).toBe(false);
});

test.each([[true, /download of 1 is gone/], [false, /download of 1 is still there/]])(
  "what RemoveFromDownloadList did is logged (works: %s)", async (works, text) => {
    backend.games = [entry(1, "compressed")];
    steam.client.Downloads.RemoveFromDownloadList = () => {
      if (works) steam.happen("downloads", true, real());
      return { result: 1 };
    };
    await start();
    steam.happen("downloads", true, wanted);
    await seconds(10);
    expect(wasLogged(/RemoveFromDownloadList gave.*result: 1/)).toBe(true);
    expect(wasLogged(text)).toBe(true);
  });

test("many changes of the download list ask for one fresh list of games", async () => {
  backend.games = [entry(1, "compressed")];
  await start();
  decky.calls = [];
  for (let count = 0; count < 5; count++) steam.happen("downloads", true, wanted);
  await settle();
  expect(callsOf("list_games")).toHaveLength(1);
  expect(steam.done).toEqual([["remove", 1]]);
});

test("an item that names another device by itself is not this device's", () => {
  expect(readDownloads([{ appid: 1, remote_client_id: "9" }, { appid: 2, remote_client_id: "0" }])).toEqual([2]);
});

test("if the user had chosen the same setting before, nothing is set", async () => {
  backend.games = [entry(1)];
  backend.modes.set(1, 1);
  steam.modes.set(1, 1);
  await start();
  await seconds(5);
  expect(steam.done).toEqual([]);
  expect(backend.modes.size).toBe(0);
});

test("numbers that stand for a person are not logged", async () => {
  await start();
  steam.happen("downloads", true, real({ appid: 5, owner_account_id: 4711 }));
  steam.happen("lifetime", { unAppID: 4, nInstanceID: 1, bRunning: true, unSteamID: 4712 });
  expect(wasLogged(/owner_account_id: hidden/)).toBe(true);
  expect(wasLogged(/471[12]/)).toBe(false);
});
