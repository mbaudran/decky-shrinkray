import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { log, startLog } from "../log";
import { callsOf, decky, fakeBackend, type FakeBackend, settle } from "./helpers";

let backend: FakeBackend;
let shown: string[];
let end: () => void;

beforeEach(() => {
  vi.useFakeTimers();
  shown = [];
  vi.spyOn(console, "log").mockImplementation((...parts) => void shown.push(parts.join(" ")));
  backend = fakeBackend();
  end = startLog();
});

afterEach(() => {
  end();
  vi.useRealTimers();
});

const sent = () => callsOf("add_log").map(([, line]) => line);
const many = (count: number) => Array.from({ length: count }, (_, index) => `line ${index}`);

test("every line goes to the console at once, and to the backend in order", async () => {
  many(5).forEach(log);
  expect(shown).toHaveLength(5);
  await vi.advanceTimersByTimeAsync(5000);
  expect(sent()).toEqual(many(5));
});

test("only a few lines are sent in a second", async () => {
  many(50).forEach(log);
  await vi.advanceTimersByTimeAsync(1000);
  expect(sent().length).toBeGreaterThan(1);
  expect(sent().length).toBeLessThanOrEqual(5);
  await vi.advanceTimersByTimeAsync(30_000);
  expect(sent()).toEqual(many(50));
});

test("a long line is cut", async () => {
  log("x".repeat(5000));
  await settle();
  expect(sent()).toEqual(["x".repeat(1000)]);
});

test.each([
  ["fails", () => { throw new Error("no add_log"); }],
  ["refuses", () => ({ ok: false, message: "No." })],
])("a backend that %s leads to no new line, and is left alone after a while", async (_, answer) => {
  backend.instead.add_log = answer;
  many(50).forEach(log);
  await vi.advanceTimersByTimeAsync(60_000);
  expect(shown).toHaveLength(50);
  expect(sent().length).toBeLessThan(10);
  expect(vi.getTimerCount()).toBe(0);
});

test("one line that fails does not hold up the next", async () => {
  let isFirst = true;
  backend.instead.add_log = () => {
    if (!isFirst) return { ok: true };
    isFirst = false;
    throw new Error("no");
  };
  many(12).forEach(log);
  await vi.advanceTimersByTimeAsync(10_000);
  expect(sent()).toEqual(many(12));
});

test("a backend that never answers does not hold up the lines for ever", async () => {
  backend.instead.add_log = (line: string) => line === "line 0" ? new Promise(() => {}) : { ok: true };
  many(2).forEach(log);
  await vi.advanceTimersByTimeAsync(20_000);
  expect(sent()).toEqual(many(2));
});

test("a flood is limited", async () => {
  many(5000).forEach(log);
  await vi.advanceTimersByTimeAsync(3_600_000);
  expect(sent().length).toBeLessThan(500);
});

test("nothing is sent after the end", async () => {
  many(5).forEach(log);
  await settle();
  end();
  decky.calls = [];
  log("late");
  await vi.advanceTimersByTimeAsync(60_000);
  expect(sent()).toEqual([]);
  expect(vi.getTimerCount()).toBe(0);
});
