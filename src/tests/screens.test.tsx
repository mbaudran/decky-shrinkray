import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { modals } from "../../dev/standins/ui";
import type { Entry } from "../api";
import { actionsOf, GameDialog, restoreGame, showGame } from "../dialogs";
import { Panel } from "../Panel";
import { known, setStarting, startState } from "../state";
import { callsOf, decky, entry, fakeBackend, type FakeBackend, fakeStorage, job, settle } from "./helpers";

let backend: FakeBackend;
let end: () => void;

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(console, "log").mockImplementation(() => {});
  backend = fakeBackend();
  fakeStorage();
  modals.items = [];
  end = () => {};
});

afterEach(() => {
  end();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function start() {
  end = startState();
  await settle();
}

const panel = () => renderToStaticMarkup(<Panel />);
const dialog = (appid: number, isStopped = false) =>
  renderToStaticMarkup(<GameDialog appid={appid} isStopped={isStopped} />);
const buttons = (html: string) => [...html.matchAll(/<button[^>]*>(.*?)<\/button>/g)].map(([, text]) => text);
/** The dialog that is open on top, as the user sees it. */
const top = () => renderToStaticMarkup(<>{modals.items.at(-1)?.element}</>);

function press(text: string) {
  const find = (node: any): any => {
    if (!node || typeof node !== "object") return null;
    if (Array.isArray(node)) return node.map(find).find(Boolean);
    if (node.props?.onClick && node.props.children === text) return node;
    // The children come first: ModalRoot has hooks, which can't be called like this.
    return find(node.props?.children) ?? (typeof node.type === "function" ? find(node.type(node.props)) : null);
  };
  find(modals.items.at(-1)?.element).props.onClick();
}

test("only what is possible has a button", () => {
  const labels = (more: Partial<Entry>) => actionsOf(entry(1, "blocked", more)).map(({ label }) => label);
  expect(labels({})).toEqual([]);
  expect(labels({ can_resume: true, can_undo: true })).toEqual(["Continue", "Undo"]);
  expect(labels({ can_restore: true, can_delete: true })).toEqual(["Decompress", "Delete"]);
  expect(labels({ can_compress: true })).toEqual(["Compress"]);
  expect(labels({ can_forget: true })).toEqual(["Forget"]);
});

test("the panel says that it is reading, and then that there is nothing", async () => {
  backend.instead.list_games = () => new Promise(() => {});
  end = startState();
  expect(panel()).toMatch(/Reading your games/);
  end();
  delete backend.instead.list_games;
  await start();
  expect(panel()).toMatch(/no installed games/);
});

test("a list that can't be read has a reason and a button", async () => {
  backend.instead.list_games = () => ({ ok: false, message: "It failed." });
  await start();
  expect(panel()).toMatch(/It failed\./);
  expect(buttons(panel())).toEqual(["Try again"]);
});

test("each state is in its place, with its reason and buttons", async () => {
  backend.games = [
    entry(1, "interrupted", { reason: "Reason one.", can_resume: true }),
    entry(2, "compressed", { saved_bytes: 3e9, method: "balanced" }),
    entry(3, "compressed", { updated: true, reason: "Reason three.", can_delete: true, saved_bytes: 1e9 }),
    entry(4, "unavailable", { reason: "Reason four.", can_forget: true, can_compress: false }),
    entry(5, "normal", { can_compress: false, reason: "Reason five." }),
    entry(6),
  ];
  backend.leftovers = [entry(6, "leftover", { library: "/card", reason: "Reason six.", can_delete: true })];
  await start();
  const html = panel();
  const sections = Object.fromEntries(html.split("<section>").slice(1).map((each) =>
    [each.match(/<h2>(.*?)<\/h2>/)?.[1], each]));
  expect(Object.keys(sections)).toEqual(
    ["Needs your decision", "Compressed (1)", "Not here now (1)", "undefined", "Installed games (2)", "Total saved"]);
  expect(buttons(sections["Needs your decision"])).toEqual(["Continue", "Decompress", "Delete", "Delete"]);
  expect(sections["Needs your decision"]).toMatch(/Reason one.*Reason three.*Reason six/);
  expect(sections["undefined"]).toMatch(/before you remove ShrinkRay/);
  expect(buttons(sections["Not here now (1)"])).toEqual(["Forget"]);
  // By size: 6 GB before 5 GB. A game that can't be compressed has no button.
  expect(sections["Installed games (2)"]).toMatch(/Game 6.*Game 5.*Reason five/);
  expect(buttons(sections["Installed games (2)"])).toEqual(["Compress"]);
  expect(sections["Total saved"]).toMatch(/4\.0 GB/);
});

test("the job and the queue are shown once, with Cancel where that is possible", async () => {
  backend.games = [entry(1, "working"), entry(2, "queued"), entry(3)];
  backend.job = job(1);
  backend.queue = [{ appid: 2, name: "Game 2", kind: "decompress" }];
  await start();
  expect(buttons(panel())).toEqual(["Cancel", "Cancel", "Compress"]);
  expect(panel()).toMatch(/data-progress="25"/);
  decky.emit("job_progress", job(1, { step: "turn_back" }));
  expect(buttons(panel())).toEqual(["Cancel", "Compress"]);
  decky.emit("job_progress", job(1, { kind: "undo" }));
  expect(buttons(panel())).toEqual(["Cancel", "Compress"]);
});

test("a game that is about to be compressed has no second button", async () => {
  backend.games = [entry(1), entry(2)];
  await start();
  setStarting(1, true);
  expect(panel()).toMatch(/Now.*Game 1.*Preparing.*Installed games \(1\).*Game 2/);
  expect(buttons(panel())).toEqual(["Compress"]);
});

test("the warning about removing ShrinkRay is there for every game that is not whole", async () => {
  backend.games = [entry(1)];
  await start();
  expect(panel()).not.toMatch(/before you remove ShrinkRay/);
  end();
  backend.games = [entry(1, "interrupted")];
  await start();
  expect(panel()).toMatch(/before you remove ShrinkRay/);
});

test("a long list comes in parts", async () => {
  backend.games = Array.from({ length: 200 }, (_, index) => entry(index + 1));
  await start();
  expect(buttons(panel())).toHaveLength(11);
  expect(buttons(panel()).at(-1)).toBe("Show more (190)");
});

test("names and reasons are text, not HTML", async () => {
  backend.games = [entry(1, "blocked", { name: "<img src=x>", reason: "<b>no</b>" })];
  await start();
  expect(panel()).toContain("&lt;img src=x&gt;");
  expect(panel()).toContain("&lt;b&gt;no&lt;/b&gt;");
});

test.each([
  ["compressed", { restore_needs: 12e9, free: 3e9 }, /compressed.*12\.0 GB.*3\.0 GB/, ["Decompress", "Close"]],
  ["blocked", { reason: "Update ShrinkRay." }, /Update ShrinkRay/, ["Close"]],
  ["interrupted", { reason: "It stopped.", can_undo: true }, /It stopped/, ["Undo", "Close"]],
  ["normal", {}, /press Play again/, ["Close"]],
] as const)("a stopped launch of a game that is %s", async (state, more, text, expected) => {
  backend.games = [entry(1, state, more)];
  await start();
  expect(dialog(1, true)).toMatch(text);
  expect(buttons(dialog(1, true))).toEqual(expected);
});

test("a stopped launch while a job works on the game", async () => {
  backend.games = [entry(1, "working")];
  backend.job = job(1);
  await start();
  expect(dialog(1, true)).toMatch(/Compressing/);
  expect(buttons(dialog(1, true))).toEqual(["Cancel", "Close"]);
  decky.emit("job_progress", job(1, { kind: "decompress", step: "restore" }));
  expect(buttons(dialog(1, true))).toEqual(["Close"]);
});

test("a stopped launch before the first list", async () => {
  backend.instead.list_games = () => new Promise(() => {});
  await start();
  expect(dialog(1, true)).toMatch(/still reading/);
});

test("an updated game: both ways and Cancel, and nothing happens before a choice", async () => {
  backend.games = [entry(1, "compressed", { can_delete: true })];
  await start();
  backend.instead.decompress = (_, evenIfUpdated) =>
    evenIfUpdated ? { ok: true } : { ok: false, message: "Steam updated it.", choice: "updated" };
  await restoreGame("decompress", known().games[0]);
  expect(top()).toMatch(/Steam updated it\./);
  expect(buttons(top())).toEqual(["Decompress", "Delete", "Cancel"]);
  expect(callsOf("decompress")).toEqual([["decompress", 1, false]]);
  press("Decompress");
  await settle();
  expect(modals.items).toHaveLength(0);
  expect(callsOf("decompress")).toEqual([["decompress", 1, false], ["decompress", 1, true]]);
});

test("Delete asks first, says what is lost, and names the library", async () => {
  backend.leftovers = [entry(1, "leftover", { library: "/card", can_delete: true })];
  await start();
  actionsOf(known().leftovers[0])[0].run();
  expect(top()).toMatch(/download/);
  expect(callsOf("delete_archive")).toEqual([]);
  press("Cancel");
  expect(modals.items).toHaveLength(0);
  expect(callsOf("delete_archive")).toEqual([]);
  actionsOf(known().leftovers[0])[0].run();
  backend.instead.delete_archive = () => ({ ok: true, message: "Deleted." });
  press("Delete");
  await settle();
  expect(callsOf("delete_archive")).toEqual([["delete_archive", 1, "/card"]]);
  expect(known().notices).toEqual(["Deleted."]);
});

test("Forget asks first, too", async () => {
  backend.games = [entry(1, "unavailable", { can_forget: true })];
  await start();
  actionsOf(known().games[0])[0].run();
  expect(callsOf("forget_game")).toEqual([]);
  press("Forget");
  await settle();
  expect(callsOf("forget_game")).toEqual([["forget_game", 1]]);
});

test("a refusal is told, and pressing twice asks once", async () => {
  backend.games = [entry(1, "compressed")];
  await start();
  backend.instead.decompress = () => ({ ok: false, message: "Not now." });
  const { run } = actionsOf(known().games[0])[0];
  run();
  run();
  await settle();
  expect(callsOf("decompress")).toHaveLength(1);
  expect(known().notices).toEqual(["Not now."]);
});

test("a dialog about a game is there once", async () => {
  await start();
  showGame(1, true);
  showGame(1, true);
  expect(modals.items).toHaveLength(1);
});
