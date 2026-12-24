// The development page: the whole plugin beside some tools, with stand-ins for Decky and Steam.
import { cloneElement, createElement, Fragment, type ReactNode, useEffect, useReducer } from "react";
import { createRoot } from "react-dom/client";

import plugin from "../src/index";
import { SCENES, startBackend } from "./backend";
import { decky } from "./standins/api";
import { MenuItem, modals, steamParts } from "./standins/ui";

// Steam

const listeners: Record<string, (...args: any[]) => void> = {};
const register = (name: string) => (callback: (...args: any[]) => void) => {
  listeners[name] = callback;
  return { unregister: () => void delete listeners[name] };
};
const updateModes = new Map<number, number>();
(globalThis as any).SteamClient = {
  Apps: {
    RegisterForGameActionStart: register("launch"),
    RegisterForGameActionEnd: register("launch end"),
    RegisterForGameActionShowError: register("launch error"),
    CancelGameAction: () => {},
    RegisterForAppDetails: (appid: number, callback: (details: object) => void) => {
      setTimeout(() => callback({ eAutoUpdateValue: updateModes.get(appid) ?? 0 }), 50);
      return { unregister() {} };
    },
    SetAppAutoUpdateBehavior: (appid: number, mode: number) => void updateModes.set(appid, mode),
  },
  Downloads: { RegisterForDownloadItems: register("downloads"), RemoveFromDownloadList: () => {} },
  GameSessions: { RegisterForAppLifetimeNotifications: register("lifetime") },
  InstallFolder: { RegisterForInstallFolderChanges: register("folders") },
};

const AppProperties = () => {};
class GameMenu {
  constructor(public props: { overview: { appid: number } }) {}
  AddToNewCollection() {}
  AddToFavorites() {}
  BuildManageSubmenu() {}
  render() {
    const item = (text: string, onSelected: () => void) =>
      createElement(MenuItem, { key: text, onSelected }, text);
    return createElement("div", { className: "menu" }, [item("Play", () => {}), item("Properties…", () => AppProperties())]);
  }
}
steamParts.vars = [GameMenu];
steamParts.router = { RunningApps: [] };

// The page

const scene = new URLSearchParams(location.search).get("scene") ?? "states";
const games = startBackend(scene);
const { content, titleView } = (plugin as any)() as { content: ReactNode; titleView: ReactNode };

function Page() {
  const [, redraw] = useReducer((count: number) => count + 1, 0);
  useEffect(() => {
    modals.changed = redraw;
    decky.onToast = redraw;
  }, []);
  const menu = new GameMenu({ overview: { appid: games[0]?.appid } }).render();
  const toast = decky.toasts.at(-1);
  return (
    <>
      <div className="tools">
        <p>{Object.keys(SCENES).map((name) => (
          <a key={name} className={name === scene ? "on" : ""} href={`?scene=${name}`}>{name}</a>
        ))}</p>
        <p>Press Play on: {games.slice(0, 20).map(({ appid, name }) => (
          <button key={appid} onClick={() => listeners.launch?.(1, String(appid), "LaunchApp", 0)}>{name}</button>
        ))}</p>
        <button onClick={redraw}>Open the menu of the first game again</button>
        {cloneElement(menu)}
      </div>
      <div className="panel">{titleView}{content}</div>
      {modals.items.map(({ id, element }) => <Fragment key={id}>{element}</Fragment>)}
      {toast && <div className="toast"><b>{toast.title}</b><div>{toast.body}</div></div>}
    </>
  );
}

createRoot(document.getElementById("root")!).render(<Page />);
