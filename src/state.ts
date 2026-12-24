// What the interface knows. It lives outside the components, because Steam destroys the panel and
// makes a new one whenever a dialog or a dropdown opens.
import { toaster } from "@decky/api";
import { useSyncExternalStore } from "react";

import { type Entry, type GameList, type GameState, type Job, listen, listGames } from "./api";
import { log } from "./log";

export type Section = "compressed" | "away" | "installed";

export interface Known extends GameList {
  /** Whether a list has arrived. */
  loaded: boolean;
  /** Why the latest list could not be read. */
  error: string | null;
  /** Texts for the user that stay in the panel until they are closed. */
  notices: string[];
  /** Games that are about to be compressed, before the backend knows. */
  starting: { appid: number; name: string }[];
  /** How many games each section shows. */
  shown: Record<Section, number>;
}

const PART = 10;
const NOTICES = 3;
const RETRY_SECONDS = [2, 5, 15, 30];
const INCOMPLETE_KEY = "shrinkray.incomplete";

const nothing = (): Known => ({
  games: [], leftovers: [], job: null, queue: [],
  loaded: false, error: null, notices: [], starting: [],
  shown: { compressed: PART, away: PART, installed: PART },
});

let now = nothing();
const watchers = new Set<() => void>();
/** Tells an answer for this start of the interface from one for an earlier start. 0 when stopped. */
let session = 0;
let sessions = 0;
let reading: Promise<boolean> | null = null;
let readingAgain: Promise<boolean> | null = null;
let failures = 0;
let retry: ReturnType<typeof setTimeout> | undefined;
/** Counts the events about jobs, to notice one that came while a list was on its way. */
let jobEvents = 0;
/** The game of a compression that had not touched it, up to the end of that job. */
let untouched: number | null = null;
/** App ids whose files were not all there the last time. */
let remembered = new Set<number>();

export const known = () => now;

export function subscribe(watcher: () => void): () => void {
  watchers.add(watcher);
  return () => void watchers.delete(watcher);
}

export const useKnown = () => useSyncExternalStore(subscribe, known, known);

function change(part: Partial<Known>): void {
  now = { ...now, ...part };
  for (const watcher of [...watchers]) watcher();
}

// Storage

/** The app ids kept under a key. Damaged or missing content is an empty set. */
export function loadAppids(key: string): Set<number> {
  try {
    const content = JSON.parse(localStorage.getItem(key) ?? "[]");
    return new Set(Array.isArray(content) ? content.filter(Number.isInteger) : []);
  } catch (error) {
    log(`${key} could not be read: ${error}`);
    return new Set();
  }
}

export function storeAppids(key: string, appids: Iterable<number>): void {
  try {
    localStorage.setItem(key, JSON.stringify([...appids]));
  } catch (error) {
    log(`${key} could not be stored: ${error}`);
  }
}

// The list

export function startState(): () => void {
  session = ++sessions;
  now = nothing();
  reading = readingAgain = null;
  failures = 0;
  remembered = loadAppids(INCOMPLETE_KEY);
  const ends = [
    listen("library_changed", () => void reload()),
    listen("job_progress", (job) => {
      jobEvents++;
      const isNew = now.job?.appid !== job.appid;
      noteJob(job);
      change({ job });
      if (isNew) rememberIncomplete();
    }),
    listen("job_finished", (end) => {
      jobEvents++;
      noteJob(null);
      change({ job: null });
      tell(end.message);
      void reload();
    }),
  ];
  void reload();
  return () => {
    session = 0;
    clearTimeout(retry);
    ends.forEach((end) => end());
    watchers.clear();
  };
}

/** Read the list. The answer is whether one has arrived that was asked for after this call. */
export function reload(): Promise<boolean> {
  if (!session) return Promise.resolve(false);
  if (!reading) return (reading = read());
  readingAgain ??= reading.then(() => {
    readingAgain = null;
    return (reading = read());
  });
  return readingAgain;
}

async function read(): Promise<boolean> {
  const mine = session;
  if (!mine) return false;
  clearTimeout(retry);
  const eventsBefore = jobEvents;
  const answer = await listGames();
  if (session !== mine) return false;
  reading = null;
  if (!answer.ok) {
    change({ error: answer.message });
    const wait = RETRY_SECONDS[Math.min(failures++, RETRY_SECONDS.length - 1)];
    clearTimeout(retry);
    retry = setTimeout(() => void reload(), wait * 1000);
    return false;
  }
  failures = 0;
  const { games, leftovers, queue } = answer;
  // An event that came meanwhile is newer than the job in this answer, or as good.
  const job = jobEvents === eventsBefore ? answer.job ?? null : now.job;
  // Before anybody is told, so that what they ask next is right.
  noteJob(job);
  now = { ...now, games, leftovers, queue, job, loaded: true, error: null };
  rememberIncomplete();
  change({});
  return true;
}

export const findEntry = (appid: number, library?: string): Entry | undefined =>
  library === undefined
    ? now.games.find((each) => each.appid === appid)
    : [...now.games, ...now.leftovers].find((each) => each.appid === appid && each.library === library);

export const nameOf = (appid: number) => findEntry(appid)?.name ?? "this game";

// Which games are not whole

/** A queued game is not here: that depends on what it waits for. */
const INCOMPLETE: GameState[] = ["compressed", "interrupted", "damaged", "blocked", "working", "paused"];

function isIncomplete(entry: Entry): boolean {
  if (entry.state !== "queued") return INCOMPLETE.includes(entry.state);
  return now.queue.find((each) => each.appid === entry.appid)?.kind !== "compress";
}

/** Whether a game must not start now. This has to be known at once, so nobody is asked. */
export function stopsLaunch(appid: number): boolean {
  if (now.job?.appid === appid) return true;
  if (!now.loaded) return remembered.has(appid);
  const entry = findEntry(appid);
  // If Steam starts a game whose drive was away, the drive is back and the list is old.
  return entry !== undefined && (entry.state === "unavailable" || isIncomplete(entry));
}

/**
 * A compression has not touched the game while it is prepared and checked. That can take hours. If it
 * is cancelled then, its step is turn_back, and the game is still whole.
 */
function noteJob(job: Job | null): void {
  if (job?.kind === "compress" && (job.step === "prepare" || job.step === "check")) untouched = job.appid;
  else if (job?.appid !== untouched || job?.step !== "turn_back") untouched = null;
}

/**
 * Whether Steam should not download this game now, because ShrinkRay has some of its files.
 * A damaged game is repaired by a download, so that one is wanted.
 */
export function lacksFiles(appid: number): boolean {
  if (now.job?.appid === appid && untouched === appid) return false;
  const entry = findEntry(appid);
  return entry !== undefined && entry.state !== "damaged" && isIncomplete(entry);
}

/** Keep them for the seconds before the first list of the next start. */
function rememberIncomplete(): void {
  const appids = new Set(now.loaded ? now.games.map((each) => each.appid).filter(stopsLaunch) : remembered);
  if (now.job) appids.add(now.job.appid);
  remembered = appids;
  storeAppids(INCOMPLETE_KEY, appids);
}

/** The user knows better about this one: without a list, its launch is not stopped any more. */
export function forgetIncomplete(appid: number): void {
  remembered.delete(appid);
  rememberIncomplete();
  change({});
}

// What the user is told, and how the panel looks

/** A notification, and a text in the panel, where it can be read in full. */
export function tell(text: string): void {
  if (!session) return;
  change({ notices: [...now.notices.filter((each) => each !== text), text].slice(-NOTICES) });
  try {
    toaster.toast({ title: "ShrinkRay", body: text });
  } catch (error) {
    log(`a notification failed: ${error}`);
  }
}

export const clearNotices = () => change({ notices: [] });

export const showMore = (section: Section) =>
  change({ shown: { ...now.shown, [section]: now.shown[section] + PART } });

export function setStarting(appid: number, isStarting: boolean): void {
  const others = now.starting.filter((each) => each.appid !== appid);
  change({ starting: isStarting ? [...others, { appid, name: nameOf(appid) }] : others });
}
