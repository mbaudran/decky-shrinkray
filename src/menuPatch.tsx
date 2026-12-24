// An entry in the menu of a game, just before "Properties…". Steam has no function for that, so the
// menu's own drawing is changed. If Steam looks different, there is no entry, and the panel does it all.
import { afterPatch, findInReactTree, findModuleExport, findVar, MenuItem, type Patch } from "@decky/ui";
import { cloneElement, isValidElement, type ReactElement } from "react";

import { type Entry, log } from "./api";
import { findEntry } from "./state";

const KEY = "shrinkray";

type Open = (entry: Entry) => void;

const isGameMenu = (each: any) => Boolean(
  each?.prototype?.AddToNewCollection && each.prototype.AddToFavorites && each.prototype.BuildManageSubmenu);

/** The items have no names that stay, but the code of "Properties…" says what it opens. */
const isProperties = (item: any) => Boolean(findInReactTree(item, (part: any) =>
  typeof part?.onSelected === "function" && part.onSelected.toString().includes("AppProperties")));

function appidOf(menu: any, tree: any): number | undefined {
  const appid = menu?.props?.overview?.appid
    ?? findInReactTree(tree, (part: any) => part?.app?.appid)?.app.appid;
  return appid === undefined ? undefined : Number(appid);
}

function textFor(entry: Entry): string {
  if (entry.state === "normal") return "Compress…";
  return entry.state === "compressed" ? "Decompress…" : "ShrinkRay…";
}

/** Add the entry to every game menu. Returns the function that ends it. */
export function startMenu(openMethods: Open, openGame: Open): () => void {
  let isOn = true;
  const logged = new Set<string>();
  const logOnce = (line: string) => {
    if (!logged.has(line)) log(line);
    logged.add(line);
  };

  function withEntry(menu: any, tree: any): any {
    if (!isOn) return tree;
    try {
      const items = isValidElement(tree) ? (tree as ReactElement<any>).props.children : undefined;
      const place = Array.isArray(items) ? items.findIndex(isProperties) : -1;
      if (place < 0) {
        logOnce(`the game menu looks different: ${Array.isArray(items) ? `${items.length} items` : typeof items}`);
        return tree;
      }
      const appid = appidOf(menu, tree);
      const entry = appid === undefined ? undefined : findEntry(appid);
      if (appid === undefined) logOnce(`the game menu has no app id: ${Object.keys(menu?.props ?? {})}`);
      if (!entry || items.some((item: any) => item?.key === KEY)) return tree;
      const own = (
        <MenuItem key={KEY} onSelected={() => (entry.can_compress ? openMethods : openGame)(entry)}>
          {textFor(entry)}
        </MenuItem>
      );
      logOnce("the game menu has its entry");
      // A copy, because Steam may use its own list again.
      return cloneElement(tree, undefined, ...items.slice(0, place), own, ...items.slice(place));
    } catch (error) {
      logOnce(`the entry in the game menu failed: ${error}`);
      return tree;
    }
  }

  let patch: Patch | undefined;
  try {
    // Older versions of Decky have no findVar.
    const Menu = (findVar ?? findModuleExport)(isGameMenu);
    if (Menu) {
      patch = afterPatch(Menu.prototype, "render", function (this: any, _: unknown, tree: any) {
        // MobX gives a menu its own render when it is drawn for the first time. From then on, the
        // one that is patched here is not asked any more.
        if (isOn && this && Object.prototype.hasOwnProperty.call(this, "render") && !this.render.isShrinkRays) {
          const render = this.render;
          this.render = (...args: unknown[]) => withEntry(this, render.apply(this, args));
          this.render.isShrinkRays = true;
        }
        return withEntry(this, tree);
      });
    } else log("the game menu was not found");
  } catch (error) {
    log(`the game menu could not be changed: ${error}`);
  }

  return () => {
    if (!isOn) return;
    isOn = false;
    patch?.unpatch();
  };
}
