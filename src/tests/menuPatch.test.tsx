import { createElement } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { startMenu } from "../menuPatch";
import { startState } from "../state";
import { entry, fakeBackend, type FakeBackend, fakeStorage, settle, steamParts } from "./helpers";

// How Steam's menu looks to the plugin: a class whose render returns a menu with items. The items
// are only known by the source of their handler.
const AppProperties = () => {};
const play = createElement("item", { key: "play", onSelected: () => "launchSource" } as any, "Play");
const properties = createElement("item", { key: "last", onSelected: () => AppProperties() } as any, "Properties...");

function makeMenu(items: () => any = () => [play, null, properties]) {
  class Menu {
    props: any;
    constructor(props: any) {
      this.props = props;
    }
    AddToNewCollection() {}
    AddToFavorites() {}
    BuildManageSubmenu() {}
    render(): any {
      return createElement("menu", { label: "Game" } as any, items());
    }
  }
  return Menu;
}

let backend: FakeBackend;
let logged: string[];
let opened: any[];
let ends: (() => void)[];

beforeEach(async () => {
  vi.useFakeTimers();
  logged = [];
  opened = [];
  vi.spyOn(console, "log").mockImplementation((...parts) => void logged.push(parts.join(" ")));
  vi.spyOn(console, "debug").mockImplementation(() => {});
  backend = fakeBackend();
  fakeStorage();
  backend.games = [
    entry(1), entry(2, "compressed"), entry(3, "interrupted"), entry(4, "normal", { can_compress: false, reason: "No." }),
  ];
  ends = [startState()];
  await settle();
});

afterEach(() => {
  ends.splice(0).forEach((each) => each());
  steamParts.vars = [];
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function start(Menu: any) {
  steamParts.vars = [() => {}, null, "text", Menu];
  const end = startMenu((game) => opened.push(["compress", game.appid]), (game) => opened.push(["game", game.appid]));
  ends.push(end);
  return end;
}

const itemsOf = (tree: any) => tree.props.children.filter(Boolean);
const texts = (tree: any) => itemsOf(tree).map((item: any) => item.props.children);
const show = (Menu: any, appid: number) => new Menu({ overview: { appid } }).render();

test.each([[1, "Compress…"], [2, "Decompress…"], [3, "ShrinkRay…"], [4, "Compress…"]])(
  "game %i gets %s just before Properties", (appid, text) => {
    const Menu = makeMenu();
    start(Menu);
    expect(texts(show(Menu, appid))).toEqual(["Play", text, "Properties..."]);
  });

test("the entry opens the method screen, or the game when it can't be compressed", () => {
  const Menu = makeMenu();
  start(Menu);
  for (const appid of [1, 2, 3, 4]) itemsOf(show(Menu, appid))[1].props.onSelected();
  expect(opened).toEqual([["compress", 1], ["game", 2], ["game", 3], ["game", 4]]);
});

test("a game that ShrinkRay doesn't know gets no entry", () => {
  const Menu = makeMenu();
  start(Menu);
  expect(texts(show(Menu, 99))).toEqual(["Play", "Properties..."]);
});

test("the menu that Steam made is not changed, so an entry never comes twice", () => {
  const items = [play, properties];
  const Menu = makeMenu(() => items);
  start(Menu);
  const menu = new Menu({ overview: { appid: 1 } });
  menu.render();
  expect(texts(menu.render())).toEqual(["Play", "Compress…", "Properties..."]);
  expect(items).toHaveLength(2);
});

test("a menu that replaces its own render after the first time keeps the entry", () => {
  const Menu = makeMenu();
  const original = Menu.prototype.render;
  // As MobX does it: the prototype is only asked once for each menu.
  Menu.prototype.render = function (this: any) {
    this.render = () => original.call(this);
    return this.render();
  };
  start(Menu);
  const menu = new Menu({ overview: { appid: 1 } });
  expect(texts(menu.render())).toHaveLength(3);
  expect(texts(menu.render())).toHaveLength(3);
  expect(texts(menu.render())).toHaveLength(3);
  // Also while it is open.
  ends.pop()!();
  expect(texts(menu.render())).toEqual(["Play", "Properties..."]);
});

test("a menu whose own render asks the prototype again is changed only once", () => {
  const Menu = makeMenu();
  const original = Menu.prototype.render;
  Menu.prototype.render = function (this: any) {
    if (!Object.hasOwn(this, "render")) this.render = () => Menu.prototype.render.call(this);
    return original.call(this);
  };
  start(Menu);
  const menu: any = new Menu({ overview: { appid: 1 } });
  menu.render();
  const { render } = menu;
  expect(texts(menu.render())).toHaveLength(3);
  menu.render();
  expect(menu.render).toBe(render);
});

test("the app id is also found inside the menu", () => {
  const Menu = makeMenu(() => [createElement("item", { app: { appid: 2 } } as any, "x"), properties]);
  start(Menu);
  expect(texts(new Menu({}).render())[1]).toBe("Decompress…");
});

test.each([
  ["no Properties", () => [play]],
  ["no list of items", () => play],
  ["nothing", () => undefined],
])("a menu with %s stays as it is, and that is logged", (_, items) => {
  const Menu = makeMenu(items);
  const before = show(Menu, 1);
  start(Menu);
  expect(show(Menu, 1)).toEqual(before);
  expect(logged.some((line) => /menu/.test(line))).toBe(true);
});

test("a menu that can't be found is logged", () => {
  steamParts.vars = [];
  ends.push(startMenu(() => {}, () => {}));
  expect(logged.some((line) => /menu.*not found/.test(line))).toBe(true);
});

test("after the end the menu is as it was, also one that is still open", () => {
  const Menu = makeMenu();
  const original = Menu.prototype.render;
  const end = start(Menu);
  const open = new Menu({ overview: { appid: 1 } });
  open.render();
  end();
  expect(Menu.prototype.render).toBe(original);
  expect(texts(open.render())).toEqual(["Play", "Properties..."]);
  expect(texts(show(Menu, 1))).toEqual(["Play", "Properties..."]);
});

test("the app id inside the menu counts more than the one outside, and a difference is logged", () => {
  const Menu = makeMenu(() => [createElement("item", { app: { appid: 2 } } as any, "x"), properties]);
  start(Menu);
  // The one outside can be left over from the menu of another game.
  expect(texts(show(Menu, 1))[1]).toBe("Decompress…");
  show(Menu, 1);
  expect(logged.filter((line) => /menu.*two.*app ids/.test(line))).toHaveLength(1);
});

test("two app ids that are the same are no difference", () => {
  const Menu = makeMenu(() => [createElement("item", { app: { appid: "2" } } as any, "x"), properties]);
  start(Menu);
  show(Menu, 2);
  expect(logged.some((line) => /two.*app ids/.test(line))).toBe(false);
});

test("a menu whose render can't be replaced is still drawn", () => {
  const Menu = makeMenu();
  const original = Menu.prototype.render;
  Menu.prototype.render = function (this: any) {
    const value = () => original.call(this);
    if (!Object.hasOwn(this, "render")) Object.defineProperty(this, "render", { value, writable: false });
    return original.call(this);
  };
  start(Menu);
  expect(texts(show(Menu, 1))).toEqual(["Play", "Compress…", "Properties..."]);
  expect(logged.some((line) => /menu.*render/.test(line))).toBe(true);
});

test("how the menu was found is logged once", () => {
  const Menu = makeMenu();
  start(Menu);
  show(Menu, 1);
  show(Menu, 2);
  expect(logged.filter((line) => /the game menu was found/.test(line))).toHaveLength(1);
  expect(logged.filter((line) => /the game menu has its entry/.test(line))).toHaveLength(1);
});
