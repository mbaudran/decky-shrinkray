import { expect, test } from "vitest";

import { aboutSize, aboutTime, jobText, methodLabel, needed, percent, size } from "../format";
import { job } from "./helpers";

test("sizes are written as the backend writes them", () => {
  expect(size(0)).toBe("0.0 MB");
  expect(size(1_500_000)).toBe("1.5 MB");
  expect(size(999_999_999)).toBe("999.9 MB");
  expect(size(1e9)).toBe("1.0 GB");
  expect(size(12_390_000_000)).toBe("12.3 GB");
  expect(size(-5)).toBe("0.0 MB");
});

test("what is needed is rounded up", () => {
  expect(needed(12_310_000_000)).toBe("12.4 GB");
  expect(needed(12_300_000_000)).toBe("12.3 GB");
  expect(needed(999_999_999)).toBe("1.0 GB");
});

test("estimates are marked as such", () => {
  expect(aboutSize(18_400_000_000)).toBe("~18 GB");
  expect(aboutSize(1_840_000_000)).toBe("~1.8 GB");
  expect(aboutSize(9_990_000_000)).toBe("~10 GB");
  expect(aboutSize(340_000_000)).toBe("~340 MB");
  expect(aboutSize(999_900_000)).toBe("~1.0 GB");
  expect(aboutSize(1000)).toBe("almost nothing");
  expect(aboutSize(0)).toBe("nothing");
  expect(aboutSize(-3)).toBe("nothing");
});

test("times are rough", () => {
  expect(aboutTime(0)).toBe("~1 min");
  expect(aboutTime(89)).toBe("~1 min");
  expect(aboutTime(240)).toBe("~4 min");
  expect(aboutTime(90 * 60)).toBe("~90 min");
  expect(aboutTime(100 * 60)).toBe("~1.5 h");
  expect(aboutTime(3 * 3600)).toBe("~3 h");
});

test("a percentage is only given when it is known, and never leaves its range", () => {
  expect(percent(5, 0)).toBeNull();
  expect(percent(1, 4)).toBe(25);
  expect(percent(9, 4)).toBe(100);
  expect(percent(-1, 4)).toBe(0);
});

test("a job says what it is doing", () => {
  expect(jobText(job(1, { step: "check", seconds_left: 240 }))).toBe("Checking the files. ~4 min left.");
  expect(jobText(job(1, { step: "turn_back" }))).toBe("Turning back.");
  expect(jobText(job(1, { step: "something new" }))).toBe("Working.");
});

test("a paused job says why, and tells no time", () => {
  const paused = { state: "paused", seconds_left: 60 } as const;
  expect(jobText(job(1, { ...paused, paused_by: "game" }))).toBe("Paused while a game is running.");
  expect(jobText(job(1, { ...paused, paused_by: "estimate" }))).toBe("Paused while a game is being measured.");
  expect(jobText(job(1, { ...paused, paused_by: null }))).toBe("Paused.");
});

test("a method that this version doesn't know is shown as it is", () => {
  expect(methodLabel("balanced")).toBe("Balanced");
  expect(methodLabel("future")).toBe("future");
});
