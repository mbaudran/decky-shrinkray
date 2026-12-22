import { ButtonItem, DropdownItem, Field, PanelSection, PanelSectionRow, Router, staticClasses, ToggleField } from "@decky/ui";
import { definePlugin } from "@decky/api";
import { useEffect, useRef, useState } from "react";
import { FaFlask } from "react-icons/fa";

import { Game, getLog, getReport, moveAside, OperationResult, putBack, saveReport } from "./api";
import {
  isBlocking, isUpdateOnLaunch, log, refreshGames, setBlocking, setUpdateOnLaunch, startListeners,
  stopListeners, watchLog,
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
    lines.push(`${name}: nothing was moved aside.`);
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

let lastSelected = 0;

function Content() {
  const [games, setGames] = useState<Game[]>([]);
  const [selected, setSelected] = useState(lastSelected);
  const [onLaunch, setOnLaunch] = useState(false);
  const [blocking, setBlockingState] = useState(isBlocking());
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  const [lines, setLines] = useState<string[]>([]);
  const anchor = useRef<HTMLDivElement>(null);

  const reload = () => refreshGames().then(setGames).catch((error) => setStatus(`Could not list games: ${error}`));

  useEffect(() => {
    const readLog = () => void getLog(12).then(setLines).catch(() => {});
    reload();
    readLog();
    return watchLog(readLog);
  }, []);

  useEffect(() => {
    lastSelected = selected;
    setOnLaunch(false);
    let current = true;
    if (selected) isUpdateOnLaunch(selected).then((on) => current && setOnLaunch(on));
    return () => { current = false; };
  }, [selected]);

  const game = games.find((entry) => entry.appid === selected);
  const movedGames = games.filter((entry) => entry.moved_files > 0);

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
    return describe(target.name, await moveAside(target.appid));
  });
  const restore = (target: Game) => run(async () => describe(target.name, await putBack(target.appid)));

  return (
    <div ref={anchor}>
      <PanelSection title="Moved aside now">
        {movedGames.length === 0 && <PanelSectionRow><div>Nothing. All games are in place.</div></PanelSectionRow>}
        {movedGames.map((entry) => (
          <PanelSectionRow key={entry.appid}>
            <ButtonItem layout="below" disabled={busy} onClick={() => restore(entry)}
              description={`${entry.moved_files} files are moved aside`}>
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
            onChange={(option) => setSelected(option.data as number)} />
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy || !game} onClick={() => game && move(game)}>
            Move aside
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy || !game} onClick={() => game && restore(game)}>
            Put back
          </ButtonItem>
        </PanelSectionRow>
        {status && <PanelSectionRow><div style={wrap}>{status}</div></PanelSectionRow>}
        <PanelSectionRow>
          <ToggleField label="Update only on launch" description="For the chosen game. Off restores its old setting."
            checked={onLaunch} disabled={busy || !game}
            onChange={(on) => {
              setOnLaunch(on);
              setUpdateOnLaunch(selected, on).then(setOnLaunch);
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
