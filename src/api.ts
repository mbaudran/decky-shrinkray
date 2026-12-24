// The calls to the backend and its events. main.py lists them, too.
import { addEventListener, callable, removeEventListener } from "@decky/api";

export type GameState =
  | "normal" | "queued" | "working" | "paused" | "compressed" | "interrupted" | "leftover" | "damaged"
  | "blocked" | "unavailable";
export type JobKind = "compress" | "decompress" | "resume" | "undo";
/** The jobs that Steam may have made impossible by updating the game meanwhile. */
export type RestoreKind = Exclude<JobKind, "compress">;

/** A game in the list. An app id alone does not identify a leftover: its library does, too. */
export interface Entry {
  appid: number;
  name: string;
  library: string;
  size: number;
  state: GameState;
  unfinished: "compress" | "restore" | null;
  saved_bytes: number;
  method: string | null;
  can_compress: boolean;
  can_restore: boolean;
  can_resume: boolean;
  can_undo: boolean;
  can_delete: boolean;
  can_forget: boolean;
  updated: boolean;
  problem: "conflict" | "damaged" | null;
  reason: string | null;
  restore_needs: number | null;
  free: number | null;
}

export interface Queued {
  appid: number;
  name: string;
  kind: JobKind;
}

export interface Job extends Queued {
  /** prepare, check, compress, restore or turn_back. */
  step: string;
  done: number;
  /** 0 while it is not known. */
  total: number;
  seconds_left: number | null;
  state: "working" | "paused";
  paused_by: "game" | "estimate" | null;
}

export interface Finished extends Queued {
  ok: boolean;
  message: string;
}

export interface GameList {
  games: Entry[];
  leftovers: Entry[];
  job: Job | null;
  queue: Queued[];
}

export interface Estimate {
  method: string;
  label: string;
  saved_bytes: number;
  compress_seconds: number;
  restore_seconds: number;
  restore_needs: number;
}

export interface Estimates {
  estimates: Estimate[];
  worth_it: boolean;
  total: number;
  free: number | null;
  missing_lists: number;
}

export interface Refusal {
  ok: false;
  message: string;
  /** Steam updated the game while it was compressed, so the user has to choose. */
  choice?: "updated";
  cancelled?: boolean;
}

export type Answer<T = object> = ({ ok: true } & T) | Refusal;

interface Events {
  job_progress: Job;
  job_finished: Finished;
  library_changed: object;
}

const NO_ANSWER = "ShrinkRay did not answer. Try again. If this comes back, restart the Deck.";
const ANSWER_SECONDS = 30;
/** An estimate reads a part of the game, and can wait for the one before it to stop. */
const ESTIMATE_SECONDS = 180;

/** Only the console of Steam's interface gets these lines: the backend has no call for a log. */
export function log(line: string): void {
  console.log("[ShrinkRay]", line);
}

/** A call that always answers: a backend that fails, or is gone, is a refusal too. */
function call<Args extends unknown[], T = object>(
  name: string, isSound: (answer: any) => boolean = () => true, seconds = ANSWER_SECONDS,
) {
  const ask = callable<Args, Answer<T>>(name);
  return async (...args: Args): Promise<Answer<T>> => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const late = new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(new Error(`no answer in ${seconds} seconds`)), seconds * 1000);
    });
    try {
      const answer = await Promise.race([ask(...args), late]);
      if (answer?.ok === false && typeof answer.message === "string") return answer;
      if (answer?.ok === true && isSound(answer)) return answer;
      log(`${name} answered ${JSON.stringify(answer)?.slice(0, 300)}`);
    } catch (error) {
      log(`${name} failed: ${error}`);
    } finally {
      clearTimeout(timer);
    }
    return { ok: false, message: NO_ANSWER };
  };
}

const isList = (answer: any) => [answer.games, answer.leftovers, answer.queue].every(Array.isArray);

export const listGames = call<[], GameList>("list_games", isList);
export const getEstimates = call<[appid: number], Estimates>(
  "get_estimates", (answer) => Array.isArray(answer.estimates), ESTIMATE_SECONDS);
export const cancelEstimates = call<[]>("cancel_estimates");
export const compress = call<[appid: number, method: string]>("compress");
export const restoreCalls = {
  decompress: call<[appid: number, evenIfUpdated: boolean]>("decompress"),
  resume: call<[appid: number, evenIfUpdated: boolean]>("resume"),
  undo: call<[appid: number, evenIfUpdated: boolean]>("undo"),
};
export const cancel = call<[appid: number]>("cancel");
export const deleteArchive = call<[appid: number, library: string], { message: string }>("delete_archive");
export const forgetGame = call<[appid: number]>("forget_game");
export const setRunningGames = call<[appids: number[]]>("set_running_games");
export const getUpdateMode = call<[appid: number], { mode: number | null }>("get_update_mode");
export const saveUpdateMode = call<[appid: number, mode: number], { mode: number }>("save_update_mode");
export const clearUpdateMode = call<[appid: number]>("clear_update_mode");

/** Listen to an event of the backend. Returns the function that ends it. */
export function listen<Name extends keyof Events>(name: Name, listener: (data: Events[Name]) => void): () => void {
  addEventListener<[Events[Name]]>(name, listener);
  return () => removeEventListener<[Events[Name]]>(name, listener);
}
