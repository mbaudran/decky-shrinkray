import { afterEach, beforeEach, expect, test, vi } from "vitest";

import {
  clearNotices, findEntry, forgetIncomplete, known, lacksFiles, reload, showMore, startState, stopsLaunch, subscribe, tell,
} from "../state";
import { callsOf, decky, entry, fakeBackend, type FakeBackend, fakeStorage, job, settle } from "./helpers";

let backend: FakeBackend;
let storage: Map<string, string>;
let stop: () => void;

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(console, "log").mockImplementation(() => {});
  backend = fakeBackend();
  storage = fakeStorage();
  stop = () => {};
});

afterEach(() => {
  stop();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function start() {
  stop = startState();
  await settle();
}

/** An answer that comes when it is told to. */
function later<T>() {
  let give!: (value: T) => void;
  const promise = new Promise<T>((resolve) => (give = resolve));
  return { promise, give };
}

const list = (games = backend.games, more = {}) => ({ ok: true, games, leftovers: [], job: null, queue: [], ...more });

test("the list is read at the start, and again when the backend says so", async () => {
  backend.games = [entry(1)];
  await start();
  expect(known()).toMatchObject({ loaded: true, error: null, games: [{ appid: 1 }] });
  backend.games = [entry(1), entry(2)];
  decky.emit("library_changed", {});
  await settle();
  expect(known().games).toHaveLength(2);
});

test("many changes at once lead to one more reading, which begins after the last of them", async () => {
  await start();
  const slow = later<unknown>();
  backend.instead.list_games = () => slow.promise;
  decky.calls = [];
  decky.emit("library_changed", {});
  decky.emit("library_changed", {});
  decky.emit("library_changed", {});
  await settle();
  expect(callsOf("list_games")).toHaveLength(1);
  slow.give(list([entry(1)]));
  backend.instead.list_games = () => list([entry(2)]);
  await settle();
  expect(callsOf("list_games")).toHaveLength(2);
  expect(known().games[0].appid).toBe(2);
});

test("reload is over when a list has arrived that was asked for after the call", async () => {
  await start();
  const old = later<unknown>();
  backend.instead.list_games = () => old.promise;
  const first = reload();
  backend.instead.list_games = () => list([entry(7)]);
  const second = reload();
  old.give(list([]));
  await first;
  await second;
  expect(known().games[0].appid).toBe(7);
});

test("a list that can't be read is said so, the old one stays, and it is tried again", async () => {
  backend.games = [entry(1)];
  await start();
  backend.instead.list_games = () => ({ ok: false, message: "No luck." });
  decky.emit("library_changed", {});
  await settle();
  expect(known()).toMatchObject({ error: "No luck.", games: [{ appid: 1 }] });
  delete backend.instead.list_games;
  await vi.advanceTimersByTimeAsync(2000);
  expect(known().error).toBeNull();
});

test.each([
  ["throws", () => { throw new Error("gone"); }],
  ["answers nothing", () => undefined],
  ["answers nonsense", () => ({ ok: true })],
  ["never answers", () => new Promise(() => {})],
])("a backend that %s leaves an error, not a crash", async (_, answer) => {
  backend.instead.list_games = answer;
  await start();
  await vi.advanceTimersByTimeAsync(60_000);
  expect(known().loaded).toBe(false);
  expect(known().error).toMatch(/did not answer/);
});

test("nothing is read or tried again after the end", async () => {
  backend.instead.list_games = () => ({ ok: false, message: "No." });
  await start();
  stop();
  decky.calls = [];
  await vi.advanceTimersByTimeAsync(120_000);
  expect(decky.calls).toEqual([]);
  expect(decky.countListeners()).toBe(0);
});

test("it waits longer each time that the list can't be read", async () => {
  backend.instead.list_games = () => ({ ok: false, message: "No." });
  await start();
  await vi.advanceTimersByTimeAsync(2000);
  expect(callsOf("list_games")).toHaveLength(2);
  await vi.advanceTimersByTimeAsync(4000);
  expect(callsOf("list_games")).toHaveLength(2);
  await vi.advanceTimersByTimeAsync(1000);
  expect(callsOf("list_games")).toHaveLength(3);
});

test("an answer from before a restart of the interface is ignored", async () => {
  const slow = later<unknown>();
  backend.instead.list_games = () => slow.promise;
  await start();
  stop();
  delete backend.instead.list_games;
  backend.games = [entry(2)];
  await start();
  slow.give(list([entry(1)]));
  await settle();
  expect(known().games[0].appid).toBe(2);
});

test("a job can be known before the first list", async () => {
  const slow = later<unknown>();
  backend.instead.list_games = () => slow.promise;
  await start();
  decky.emit("job_progress", job(5));
  expect(known().job).toMatchObject({ appid: 5 });
  expect(stopsLaunch(5)).toBe(true);
});

test("an event that came after the question beats the job in the answer", async () => {
  await start();
  const slow = later<unknown>();
  backend.instead.list_games = () => slow.promise;
  void reload();
  decky.emit("job_progress", job(5, { done: 3 }));
  slow.give(list([entry(5, "working")], { job: job(5, { done: 1 }) }));
  await settle();
  expect(known().job?.done).toBe(3);
});

test("a job that ended meanwhile does not come back with an old answer", async () => {
  backend.job = job(5);
  await start();
  const slow = later<unknown>();
  backend.instead.list_games = () => slow.promise;
  void reload();
  decky.emit("job_finished", { appid: 5, name: "Game 5", kind: "compress", ok: true, message: "Done." });
  backend.instead.list_games = () => new Promise(() => {});
  slow.give(list([entry(5, "working")], { job: job(5) }));
  await settle();
  expect(known().games[0].state).toBe("working");
  expect(known().job).toBeNull();
});

test("without events, the job in the answer counts, also if there is none any more", async () => {
  backend.job = job(5);
  await start();
  expect(known().job?.appid).toBe(5);
  backend.job = null;
  await reload();
  expect(known().job).toBeNull();
});

test("the end of a job is told in a notification and stays in the panel", async () => {
  await start();
  decky.emit("job_finished", { appid: 5, name: "Game 5", kind: "compress", ok: false, message: "It stopped." });
  expect(decky.toasts).toEqual([{ title: "ShrinkRay", body: "It stopped." }]);
  expect(known().notices).toEqual(["It stopped."]);
  clearNotices();
  expect(known().notices).toEqual([]);
});

test("only the latest notices stay, and none is there twice", async () => {
  await start();
  ["a", "b", "a", "c", "d"].forEach(tell);
  expect(known().notices).toEqual(["a", "c", "d"]);
});

test("who listens is told, until they stop", async () => {
  await start();
  const heard = vi.fn();
  const end = subscribe(heard);
  tell("x");
  expect(heard).toHaveBeenCalledTimes(1);
  end();
  tell("y");
  expect(heard).toHaveBeenCalledTimes(1);
});

test("how much of a list is shown outlives the panel", async () => {
  await start();
  const before = known().shown.installed;
  showMore("installed");
  expect(known().shown.installed).toBeGreaterThan(before);
  expect(known().shown.compressed).toBe(before);
});

test("an entry is found by its app id and library", async () => {
  backend.games = [entry(1)];
  backend.leftovers = [entry(1, "leftover", { library: "/card" })];
  await start();
  expect(findEntry(1)?.state).toBe("normal");
  expect(findEntry(1, "/card")?.state).toBe("leftover");
  expect(findEntry(1, "/other")).toBeUndefined();
});

// Launches

test.each([
  ["normal", false], ["compressed", true], ["interrupted", true], ["damaged", true], ["blocked", true],
  ["working", true], ["paused", true],
  // Steam only starts it if its drive is back, and then the list is out of date.
  ["unavailable", true],
] as const)("a game that is %s: launch stopped is %s", async (state, stopped) => {
  backend.games = [entry(1, state)];
  await start();
  expect(stopsLaunch(1)).toBe(stopped);
});

test.each([["compress", false], ["decompress", true], ["resume", true], ["undo", true]] as const)(
  "a game that waits for %s: launch stopped is %s", async (kind, stopped) => {
    backend.games = [entry(1, "queued")];
    backend.queue = [{ appid: 1, name: "Game 1", kind }];
    await start();
    expect(stopsLaunch(1)).toBe(stopped);
  });

test("a job that has just begun stops a launch before the list knows of it", async () => {
  backend.games = [entry(1)];
  await start();
  decky.emit("job_progress", job(1, { step: "prepare" }));
  expect(stopsLaunch(1)).toBe(true);
});

test("a leftover does not stop the game that is installed elsewhere", async () => {
  backend.games = [entry(1)];
  backend.leftovers = [entry(1, "leftover")];
  await start();
  expect(stopsLaunch(1)).toBe(false);
});

test("an unknown game is let through", async () => {
  await start();
  expect(stopsLaunch(999)).toBe(false);
});

test("before the first list, what was known the last time counts", async () => {
  backend.games = [entry(1, "compressed"), entry(2), entry(3, "unavailable")];
  await start();
  stop();
  backend.instead.list_games = () => new Promise(() => {});
  await start();
  expect([1, 2, 3].map(stopsLaunch)).toEqual([true, false, true]);
});

test("after the list has arrived, what was known the last time is forgotten", async () => {
  storage.set("shrinkray.incomplete", "[1]");
  backend.games = [entry(1)];
  await start();
  expect(stopsLaunch(1)).toBe(false);
  expect(storage.get("shrinkray.incomplete")).toBe("[]");
});

test("a game that a job works on is kept for the next start at once", async () => {
  await start();
  decky.emit("job_progress", job(8));
  expect(storage.get("shrinkray.incomplete")).toBe("[8]");
});

test.each(["{", "null", '{"a":1}', '["x"]'])("damaged storage (%s) does no harm", async (content) => {
  storage.set("shrinkray.incomplete", content);
  backend.instead.list_games = () => new Promise(() => {});
  await start();
  expect(stopsLaunch(1)).toBe(false);
});

test("storage that refuses does no harm", async () => {
  const refuse = () => { throw new Error("no storage"); };
  vi.stubGlobal("localStorage", { getItem: refuse, setItem: refuse, removeItem: refuse });
  backend.games = [entry(1, "compressed")];
  await start();
  expect(stopsLaunch(1)).toBe(true);
});

// Which downloads are unwanted

test("a damaged game may download: that is how it is repaired", async () => {
  backend.games = [
    entry(1, "compressed"), entry(2, "damaged"), entry(3), entry(4, "interrupted"), entry(5, "unavailable"),
  ];
  await start();
  expect([1, 2, 3, 4, 5].map(lacksFiles)).toEqual([true, false, false, true, false]);
});

test.each([
  ["compress", "prepare", false], ["compress", "check", false], ["compress", "compress", true],
  ["compress", "turn_back", true], ["resume", "prepare", true], ["resume", "check", true],
  ["undo", "prepare", true], ["decompress", "prepare", true],
] as const)("a job to %s in the step %s: files missing is %s, and it can't start", async (kind, step, missing) => {
  for (const state of ["working", "paused"] as const) {
    backend.games = [entry(1, state), entry(2, "compressed")];
    backend.job = job(1, { kind, step, state });
    await start();
    expect(lacksFiles(1)).toBe(missing);
    expect(lacksFiles(2)).toBe(true);
    expect(stopsLaunch(1)).toBe(true);
    stop();
  }
});

test("one remembered game can be forgotten, for a backend that never answers", async () => {
  storage.set("shrinkray.incomplete", "[1,2]");
  backend.instead.list_games = () => ({ ok: false, message: "No." });
  await start();
  forgetIncomplete(1);
  expect([1, 2].map(stopsLaunch)).toEqual([false, true]);
  stop();
  await start();
  expect([1, 2].map(stopsLaunch)).toEqual([false, true]);
});

test("reload tells whether a list has arrived", async () => {
  await start();
  expect(await reload()).toBe(true);
  backend.instead.list_games = () => ({ ok: false, message: "No." });
  expect(await reload()).toBe(false);
  stop();
  expect(await reload()).toBe(false);
});
