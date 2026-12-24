// A backend for the development page. The games are made up, and nothing touches a drive.
import type { Entry, Job, JobKind, Queued } from "../src/api";
import { decky } from "./standins/api";

const VERIFY = 'In Steam, open the game\'s Properties, then Installed Files, and choose "Verify integrity of game files".';
const GB = 1e9;

let lastAppid = 100;

function game(name: string, size: number, more: Partial<Entry> = {}): Entry {
  const state = more.state ?? "normal";
  return {
    appid: ++lastAppid, name, library: "/games", size: size * GB, state, unfinished: null, saved_bytes: 0,
    method: null, can_compress: state === "normal", can_restore: state === "compressed", can_resume: false,
    can_undo: false, can_delete: false, can_forget: false, updated: false, problem: null, reason: null,
    restore_needs: null, restore_seconds: null, free: 14.2 * GB, ...more,
  };
}

const compressed = (name: string, size: number, more: Partial<Entry> = {}) => game(name, size, {
  state: "compressed", saved_bytes: size * 0.36 * GB, method: "balanced", restore_needs: (size * 0.4 + 1) * GB,
  restore_seconds: size * 5, ...more,
});

const plain = () => [
  game("Lantern Hollow", 48.2), game("Tide & Timber", 12.7), game("Orbit Post", 3.4), game("Moss Kingdom", 0.6),
  compressed("Glass Harbour", 31),
];

function everyState(): Entry[] {
  return [
    ...plain(),
    compressed("Paper Falcons", 88),
    compressed("Rust Garden", 22, { can_restore: false, reason: "Rust Garden is running. Close it first." }),
    game("Night Ferry", 26, {
      state: "interrupted", unfinished: "compress", method: "strong", can_resume: true, can_undo: true,
      reason: "The work on Night Ferry was interrupted. Nothing is lost. A part of Night Ferry is compressed. When you are ready, choose Continue to compress the rest, or Undo to get it back.",
    }),
    game("Copper Saints", 18, {
      state: "interrupted", unfinished: "restore", method: "fast", can_resume: true, can_undo: true, can_delete: true,
      problem: "conflict",
      reason: `Other files are where files of Copper Saints belong: data/world.pak, data/music.pak. Nothing was overwritten, and both copies are still there. To keep the files that are there now, choose Delete to remove the compressed ones, and then let Steam check the game. To get the compressed ones back, move the others out of the game's folder and choose Continue. For both, this comes last: ${VERIFY}`,
    }),
    game("Velvet Circuit", 9, {
      state: "damaged", unfinished: "restore", method: "balanced", can_resume: true, can_delete: true, problem: "damaged",
      reason: `One compressed part of Velvet Circuit can't be read. All the others were. Let Steam download the missing files. ${VERIFY} Then choose Continue to finish, or Delete to remove the compressed files.`,
    }),
    game("Winter Relay", 14, {
      state: "blocked",
      reason: "Winter Relay was compressed by a newer version of ShrinkRay. Update ShrinkRay, then try again. Nothing is lost.",
    }),
    compressed("Salt Road", 40, {
      updated: true, can_delete: true,
      reason: `Steam updated Salt Road while it was compressed, so its compressed files are from an older version. You can choose. Decompress gives them back, and then Steam has to bring the game up to date. Delete removes them, and then Steam has to download what is missing. For both, this comes last: ${VERIFY}`,
    }),
    game("Quiet Engines", 0, {
      state: "unavailable", can_forget: true, free: null,
      reason: "The drive with Quiet Engines is not there. Its compressed files are on that drive, so don't format it. Put it back to go on. If you don't have it any more, choose Forget.",
    }),
    game("Hill of Kites", 7.7, {
      can_compress: false,
      reason: "Steam is working on Hill of Kites, such as for an update. Wait until Steam is done, then try again.",
    }),
  ];
}

const leftover = () => game("Old Meridian", 0, {
  state: "leftover", library: "/card", saved_bytes: 4 * GB, can_delete: true,
  reason: "Old Meridian was uninstalled in Steam, but its compressed files are still here. Choose Delete to free the space.",
});

const LONG = "The Exceedingly Long Chronicle of the Seventh Lighthouse Keeper: Definitive Anniversary Edition";
const UNBROKEN = "Supercalifragilisticgameofthecenturywithoutasinglespace";

interface Scene {
  games?: () => Entry[];
  leftovers?: () => Entry[];
  job?: Partial<Job>;
  queue?: JobKind[];
  /** Calls that fail, or that never answer. */
  fail?: string[];
  silent?: string[];
  estimates?: object;
  /** The interface knows from the last time which games are compressed. */
  isRemembered?: boolean;
}

export const SCENES: Record<string, Scene> = {
  states: { games: everyState, leftovers: () => [leftover()] },
  running: { games: plain, job: { done: 21 * GB, total: 48 * GB, seconds_left: 240 }, queue: ["compress", "decompress"] },
  paused: { games: plain, job: { done: 21 * GB, total: 48 * GB, state: "paused", paused_by: "game" } },
  turning: { games: plain, job: { step: "turn_back", done: 0, total: 0 } },
  names: {
    games: () => [game(LONG, 60), game(UNBROKEN, 50), compressed(`${LONG} II`, 40), compressed(UNBROKEN, 30),
      game("<b>Bold</b> & Co", 5)],
    leftovers: () => [{ ...leftover(), name: LONG }],
    job: { done: 1 * GB, total: 60 * GB, seconds_left: 5400 },
  },
  many: { games: () => Array.from({ length: 200 }, (_, index) => index % 8
    ? game(`Sample Game ${index + 1}`, (index * 37) % 90 + 0.4) : compressed(`Sample Game ${index + 1}`, 20)) },
  empty: {},
  loading: { silent: ["list_games"] },
  "failed list": { fail: ["list_games"] },
  broken: { games: plain, fail: ["list_games"], isRemembered: true },
  "failed calls": {
    games: everyState, fail: ["compress", "decompress", "resume", "undo", "delete_archive", "forget_game", "get_estimates"],
  },
  "slow estimate": { games: plain, silent: ["get_estimates"] },
  "not worth it": { games: plain, estimates: { worth_it: false, missing_lists: 2 } },
  "nothing to compress": { games: plain, estimates: { total: 0, worth_it: false } },
};

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** Answer the calls as main.py would. Returns the games, for the tools beside the panel. */
export function startBackend(name: string): Entry[] {
  const scene = SCENES[name];
  let games = scene.games?.() ?? [];
  let leftovers = scene.leftovers?.() ?? [];
  if (scene.isRemembered) {
    const appids = games.filter((each) => each.state === "compressed").map((each) => each.appid);
    localStorage.setItem("shrinkray.incomplete", JSON.stringify(appids));
  }
  const queue: Queued[] = [];
  const modes = new Map<number, number>();
  let job: Job | null = null;
  let isCancelled = false;

  const change = () => decky.emit("library_changed", {});
  const occupy = (each: Entry, state: "queued" | "working" | "paused") => Object.assign(each, {
    state, reason: null, can_compress: false, can_restore: false, can_resume: false, can_undo: false, can_delete: false,
  });
  const become = (appid: number, make: typeof game) => {
    games = games.map((each) => each.appid === appid
      ? { ...make(each.name, each.size / GB), appid, size: each.size } : each);
  };

  if (scene.job) {
    occupy(games[0], scene.job.state ?? "working");
    job = {
      appid: games[0].appid, name: games[0].name, kind: "compress", step: "compress", done: 0, total: 0,
      seconds_left: null, state: "working", paused_by: null, ...scene.job,
    };
  }
  scene.queue?.forEach((kind, index) => {
    const each = games[index + 1];
    occupy(each, "queued");
    queue.push({ appid: each.appid, name: each.name, kind });
  });

  async function work(): Promise<void> {
    for (let next = queue.shift(); next; next = queue.shift()) {
      const each = games.find(({ appid }) => appid === next.appid)!;
      occupy(each, "working");
      isCancelled = false;
      const total = each.size;
      const step = next.kind === "compress" ? "compress" : "restore";
      job = { ...next, step: "prepare", done: 0, total: 0, seconds_left: null, state: "working", paused_by: null };
      change();
      for (let part = 0; part <= 20 && !isCancelled; part++) {
        job = { ...job, step, done: (total * part) / 20, total, seconds_left: (20 - part) * 9 };
        decky.emit("job_progress", { ...job });
        await wait(300);
      }
      const { kind } = next;
      if (isCancelled) {
        decky.emit("job_progress", (job = { ...job, step: "turn_back", done: 0, total: 0, seconds_left: null }));
        await wait(1500);
      }
      become(next.appid, (kind === "compress") !== isCancelled ? compressed : game);
      const ending = kind === "compress" ? "is compressed." : "is decompressed and ready to play.";
      job = null;
      decky.emit("job_finished", {
        ...next, ok: true, message: isCancelled ? `Cancelled. ${each.name} is as it was before.` : `${each.name} ${ending}`,
      });
      change();
    }
  }

  function enqueue(appid: number, kind: JobKind, evenIfUpdated: boolean) {
    const each = games.find((one) => one.appid === appid)!;
    if (each.updated && !evenIfUpdated && kind !== "compress") {
      return { ok: false, choice: "updated", message: each.reason };
    }
    occupy(each, "queued");
    queue.push({ appid, name: each.name, kind });
    if (!job) void work();
    change();
    return { ok: true };
  }

  decky.answer = async (call, appid, option) => {
    if (scene.silent?.includes(call)) return new Promise(() => {});
    await wait(80);
    if (scene.fail?.includes(call)) {
      return { ok: false, message: "Something unexpected went wrong; the details are in ShrinkRay's log." };
    }
    switch (call) {
      case "list_games":
        return structuredClone({ ok: true, games, leftovers, job, queue });
      case "get_estimates": {
        await wait(1200);
        const total = games.find((each) => each.appid === appid)!.size * 0.97;
        const rows = [["fast", "Fast", 0.24, 180], ["balanced", "Balanced (recommended)", 0.36, 240], ["strong", "Strong", 0.4, 3600],
          ["maximum", "Maximum", 0.42, 6600]] as const;
        return {
          ok: true, worth_it: true, total, free: 14.2 * GB, missing_lists: 0,
          estimates: rows.map(([method, label, part, seconds]) => ({
            method, label, saved_bytes: total * part, compress_seconds: seconds, restore_seconds: 130,
            restore_needs: total * part + GB,
          })),
          ...scene.estimates,
        };
      }
      case "compress":
        return enqueue(appid, "compress", false);
      case "decompress":
      case "resume":
      case "undo":
        return enqueue(appid, call, option);
      case "cancel": {
        const place = queue.findIndex((each) => each.appid === appid);
        if (place >= 0) {
          const [{ kind }] = queue.splice(place, 1);
          become(appid, kind === "compress" ? game : compressed);
          change();
        } else isCancelled = true;
        return { ok: true };
      }
      case "delete_archive": {
        const isLeftover = leftovers.some((each) => each.appid === appid && each.library === option);
        const { name: deleted } = [...leftovers, ...games].find((each) => each.appid === appid)!;
        if (isLeftover) leftovers = leftovers.filter((each) => each.appid !== appid);
        else become(appid, game);
        change();
        return { ok: true, message: `The compressed files of ${deleted} are deleted.` };
      }
      case "forget_game":
        games = games.filter((each) => each.appid !== appid);
        change();
        return { ok: true };
      case "get_update_mode":
        return { ok: true, mode: modes.get(appid) ?? null };
      case "save_update_mode":
        if (!modes.has(appid)) modes.set(appid, option);
        return { ok: true, mode: modes.get(appid) };
      case "clear_update_mode":
        modes.delete(appid);
        return { ok: true };
      default:
        return { ok: true };
    }
  };
  return games;
}
