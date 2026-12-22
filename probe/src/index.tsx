import { ButtonItem, DropdownItem, Field, PanelSection, PanelSectionRow, Router, staticClasses, ToggleField } from "@decky/ui";
import { definePlugin } from "@decky/api";
import { useEffect, useRef, useState } from "react";
import { FaFlask } from "react-icons/fa";

import { Game, getLog, getReport, OperationResult, saveReport } from "./api";
import {
  isBlocking, isUpdateOnLaunch, log, moveGame, refreshGames, remembered, restoreGame, setBlocking,
  setUpdateOnLaunch, startListeners, stopListeners, watchLog,
} from "./steam";

const gigabytes = (bytes: number) => `${(bytes / 1024 ** 3).toFixed(1)} GB`;
const wrap: React.CSSProperties = { whiteSpace: "pre-wrap", wordBreak: "break-word", fontSize: "12px" };

function describe(name: string, result: OperationResult): string {
  if (result.error) return result.error;
  const lines: string[] = [];
  if (result.moved !== undefined) {
    lines.push(`${name}: moved aside ${result.moved} files (${gigabytes(result.moved_bytes ?? 0)}).`);
  }
  if (result.restored === 0 && result.complete) {
    lines.push(`${name}: no moved files were found, so nothing was put back.`);
  } else if (result.restored !== undefined) {
    lines.push(`${name}: put back ${result.restored} files.`);
    lines.push(result.complete ? "Everything is back." : "NOT everything is back. See below.");
  }
  if (result.conflicts?.length) {
    lines.push(`${result.conflicts.length} files already exist in the game, so both copies were kept:`,
      ...result.conflicts.slice(0, 5));
  }
  if (result.errors?.length) lines.push(`${result.errors.length} problems:`, ...result.errors.slice(0, 5));
  return lines.join("\n");
}

function copy(text: string, owner: Document): boolean {
  const area = owner.createElement("textarea");
  area.value = text;
  owner.body.appendChild(area);
  area.select();
  const copied = owner.execCommand("copy");
  area.remove();
  return copied;
}

// Steam replaces the whole panel while the game menu is open, so the choice can arrive from a panel
// that is already gone. It is kept here, and whichever panel is showing now is told about it.
let currentChoice = 0;
const choiceWatchers = new Set<(appid: number) => void>();

function choose(appid: number): void {
  currentChoice = appid;
  choiceWatchers.forEach((watcher) => watcher(appid));
}

function Content() {
  const [games, setGames] = useState<Game[]>([]);
  const [selected, setSelected] = useState(currentChoice);
  const [onLaunch, setOnLaunch] = useState<boolean | undefined>(undefined);
  const [listState, setListState] = useState<"reading" | "read" | "failed">("reading");
  const chosen = useRef(selected);
  const [blocking, setBlockingState] = useState(isBlocking());
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  const [lines, setLines] = useState<string[]>([]);
  const anchor = useRef<HTMLDivElement>(null);

  const reload = () => refreshGames()
    .then((list) => {
      setGames(list);
      setListState("read");
    })
    .catch((error) => {
      setListState("failed");
      log(`Could not list games: ${error}`);
    });

  useEffect(() => {
    const readLog = () => void getLog(12).then(setLines).catch(() => {});
    reload();
    readLog();
    return watchLog(readLog);
  }, []);

  useEffect(() => {
    choiceWatchers.add(setSelected);
    // In case the choice changed between drawing this panel and now.
    setSelected(currentChoice);
    return () => void choiceWatchers.delete(setSelected);
  }, []);

  useEffect(() => {
    chosen.current = selected;
    setOnLaunch(undefined);
    if (selected) isUpdateOnLaunch(selected).then((on) => chosen.current === selected && setOnLaunch(on));
  }, [selected]);

  const game = games.find((entry) => entry.appid === selected);
  // Everything the listing says is aside, plus everything remembered that it may not be showing.
  const aside = new Map(Object.entries(remembered()).map(([id, name]) => [Number(id), name]));
  games.filter((entry) => entry.moved_files > 0).forEach((entry) => aside.set(entry.appid, entry.name));
  const movedGames = [...aside].map(([appid, name]) => {
    const listed = listState === "read" ? games.find((entry) => entry.appid === appid) : undefined;
    let note = "NOT VISIBLE right now. Is the microSD card in?";
    if (listState !== "read") note = "The game list could not be read";
    else if (listed?.moved_files) note = `${listed.moved_files} files are moved aside`;
    else if (listed) note = "No moved files found. Press to clear it from this list.";
    return { appid, name, note };
  });

  const run = async (action: () => Promise<string>) => {
    setBusy(true);
    setStatus("Working...");
    try {
      setStatus(await action());
    } catch (error) {
      setStatus(`Failed: ${error}`);
    }
    await reload();
    setBusy(false);
  };

  const move = (target: Game) => run(async () => {
    if (Number(Router.MainRunningApp?.appid) === target.appid) return "Close the game first.";
    return describe(target.name, await moveGame(target.appid, target.name));
  });
  const restore = (appid: number, name: string) => run(async () => describe(name, await restoreGame(appid)));

  return (
    <div ref={anchor}>
      <PanelSection title="Moved aside now">
        {listState === "reading" && <PanelSectionRow><div>Reading games...</div></PanelSectionRow>}
        {listState === "failed" && (
          <PanelSectionRow>
            <div style={wrap}>WARNING: the game list could not be read. Do not assume every game is in place.</div>
          </PanelSectionRow>
        )}
        {listState === "read" && movedGames.length === 0 && (
          <PanelSectionRow><div>Nothing. All games are in place.</div></PanelSectionRow>
        )}
        {movedGames.map((entry) => (
          <PanelSectionRow key={entry.appid}>
            <ButtonItem layout="below" disabled={busy} onClick={() => restore(entry.appid, entry.name)}
              description={entry.note}>
              Put back {entry.name}
            </ButtonItem>
          </PanelSectionRow>
        ))}
        {movedGames.length > 0 && (
          <PanelSectionRow>
            <div style={wrap}>WARNING: use "Put back" for every game here before uninstalling the probe.</div>
          </PanelSectionRow>
        )}
      </PanelSection>

      <PanelSection title="Test a game">
        <PanelSectionRow>
          <DropdownItem label="Game" menuLabel="Game" strDefaultLabel="Choose a game"
            rgOptions={games.map((entry) => ({
              data: entry.appid,
              label: `${entry.moved_files ? "[MOVED] " : ""}${entry.name} (${gigabytes(entry.size)})`,
            }))}
            selectedOption={selected || null}
            onChange={(option) => choose(option.data as number)} />
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy || !game} onClick={() => game && move(game)}>
            Move aside
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy || !game} onClick={() => game && restore(game.appid, game.name)}>
            Put back
          </ButtonItem>
        </PanelSectionRow>
        {status && <PanelSectionRow><div style={wrap}>{status}</div></PanelSectionRow>}
        <PanelSectionRow>
          <ToggleField label="Update only on launch"
            description={`Now: ${onLaunch === undefined ? "unknown" : onLaunch ? "on" : "off"}. Off restores the old setting.`}
            checked={onLaunch === true} disabled={busy || !game}
            onChange={(on) => {
              const appid = selected;
              setOnLaunch(on);
              setUpdateOnLaunch(appid, on).then(({ state, note }) => {
                if (chosen.current !== appid) return;
                setOnLaunch(state);
                setStatus(note);
              });
            }} />
        </PanelSectionRow>
        <PanelSectionRow>
          <ToggleField label="Block launch" description="Stops Play on games that are moved aside."
            checked={blocking}
            onChange={(on) => {
              setBlocking(on);
              setBlockingState(on);
            }} />
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title="Report">
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy} onClick={() => run(async () => {
            const report = await getReport(selected);
            const owner = anchor.current?.ownerDocument ?? document;
            return copy(report, owner) ? "Report copied." : "Copy failed. Use Save report instead.";
          })}>
            Copy report
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy}
            onClick={() => run(async () => `Saved to ${(await saveReport(selected)).path}`)}>
            Save report to a file
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <Field label="Latest events" childrenLayout="below" focusable={true}>
            <div style={wrap}>{lines.join("\n")}</div>
          </Field>
        </PanelSectionRow>
      </PanelSection>
    </div>
  );
}

export default definePlugin(() => {
  startListeners();
  log(`Probe started. Block launch is ${isBlocking() ? "on" : "off"}`);
  // Needed for "Block launch" to know what is moved aside before the panel is opened.
  refreshGames().catch((error) => log(`Could not list games: ${error}`));

  return {
    name: "ShrinkRay Probe",
    titleView: <div className={staticClasses.Title}>ShrinkRay Probe</div>,
    content: <Content />,
    icon: <FaFlask />,
    onDismount() {
      stopListeners();
    },
  };
});
