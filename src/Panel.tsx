// The panel in Decky's menu.
import { ButtonItem, Field, PanelSection, PanelSectionRow } from "@decky/ui";
import { type ReactNode, useEffect } from "react";

import type { Entry, JobKind } from "./api";
import { actionsOf, cancelJob, isCancellable, JobProgress } from "./dialogs";
import { methodLabel, needed, size } from "./format";
import type { Action } from "./modal";
import { clearNotices, reload, type Section, showMore, stopsLaunch, useKnown } from "./state";

const KIND_LABELS: Record<JobKind, string> = {
  compress: "Compress", decompress: "Decompress", resume: "Continue", undo: "Undo",
};

const isOccupied = ({ state }: Entry) => state === "queued" || state === "working" || state === "paused";

function needsDecision(entry: Entry): boolean {
  if (isOccupied(entry) || entry.state === "unavailable") return false;
  return ["interrupted", "damaged", "blocked", "leftover"].includes(entry.state)
    || entry.updated || entry.problem !== null;
}

const isPlainlyCompressed = (entry: Entry) => entry.state === "compressed" && !needsDecision(entry);

const keyOf = ({ appid, library }: Entry) => `${appid} ${library}`;

/** A text that the controller can reach, so that a long panel scrolls to it. */
function Text({ label, children }: { label?: string; children?: ReactNode }) {
  return (
    <PanelSectionRow>
      <Field label={label} description={children} bottomSeparator="none" focusable />
    </PanelSectionRow>
  );
}

function Button({ label, run, title, description }: Action & { title?: string; description?: ReactNode }) {
  return (
    <PanelSectionRow>
      <ButtonItem layout="below" bottomSeparator="none" label={title} description={description} onClick={run}>
        {label}
      </ButtonItem>
    </PanelSectionRow>
  );
}

function Game({ entry, children }: { entry: Entry; children?: ReactNode }) {
  const actions = actionsOf(entry);
  // One step for the controller instead of two. A longer text has to be reached by itself.
  if (actions.length === 1 && !entry.reason) {
    return <Button {...actions[0]} title={entry.name} description={children} />;
  }
  return (
    <>
      <Text label={entry.name}>{children}</Text>
      {actions.map((action) => <Button key={action.label} {...action} />)}
    </>
  );
}

/** A list that grows on request, because a panel with hundreds of games is slow. */
function Games({ entries, section, children }: {
  entries: Entry[]; section: Section; children: (entry: Entry) => ReactNode;
}) {
  const count = useKnown().shown[section];
  return (
    <>
      {entries.slice(0, count).map((entry) => <Game key={keyOf(entry)} entry={entry}>{children(entry)}</Game>)}
      {entries.length > count
        && <Button label={`Show more (${entries.length - count})`} run={() => showMore(section)} />}
    </>
  );
}

function savings(entry: Entry): string {
  const { saved_bytes: saved, method, reason, restore_needs: needs, free } = entry;
  const texts = [`Saves ${size(saved)}${method ? ` (${methodLabel(method)})` : ""}.`];
  if (reason) texts.push(reason);
  else if (needs !== null && free !== null && free < needs) {
    texts.push(`Decompressing needs ${needed(needs)} of free space, and ${size(free)} is free.`);
  }
  return texts.join(" ");
}

export function Panel() {
  const { games, leftovers, job, queue, starting, loaded, error, notices } = useKnown();
  // The backend doesn't tell when Steam installs a game, so opening the panel reads the list.
  useEffect(() => void reload(), []);

  const isStarting = (entry: Entry) => starting.some(({ appid }) => appid === entry.appid);
  const waiting = queue.filter(({ appid }) => appid !== job?.appid);
  const undecided = [...games, ...leftovers].filter(needsDecision);
  const compressed = games.filter(isPlainlyCompressed);
  const away = games.filter(({ state }) => state === "unavailable");
  const installed = games.filter((entry) => entry.state === "normal" && !needsDecision(entry) && !isStarting(entry))
    .sort((a, b) => b.size - a.size);
  const saved = games.reduce((sum, entry) => sum + Math.max(0, entry.saved_bytes), 0);
  const hasArchives = leftovers.length > 0 || games.some(({ appid }) => stopsLaunch(appid));

  return (
    <>
      {notices.length > 0 && (
        <PanelSection title="Messages">
          {notices.map((notice) => <Text key={notice}>{notice}</Text>)}
          <Button label="OK" run={clearNotices} />
        </PanelSection>
      )}

      {(job || waiting.length > 0 || starting.length > 0) && (
        <PanelSection title="Now">
          {job && <PanelSectionRow><JobProgress job={job} name={job.name} /></PanelSectionRow>}
          {job && isCancellable(job) && <Button label="Cancel" run={() => cancelJob(job.appid)} />}
          {starting.filter(({ appid }) => appid !== job?.appid && !waiting.some((each) => each.appid === appid))
            .map(({ appid, name }) => <Text key={appid} label={name}>Preparing to compress.</Text>)}
          {waiting.map(({ appid, name, kind }) => (
            <div key={appid}>
              <Text label={name}>{`In the queue: ${KIND_LABELS[kind] ?? kind}.`}</Text>
              <Button label="Cancel" run={() => cancelJob(appid)} />
            </div>
          ))}
        </PanelSection>
      )}

      {error !== null && (
        <PanelSection title="Problem">
          <Text>{loaded ? `This list may be out of date. ${error}` : error}</Text>
          <Button label="Try again" run={() => void reload()} />
        </PanelSection>
      )}
      {!loaded && error === null && <PanelSection><Text>Reading your games. This can take a moment.</Text></PanelSection>}

      {undecided.length > 0 && (
        <PanelSection title="Needs your decision">
          {undecided.map((entry) => <Game key={keyOf(entry)} entry={entry}>{entry.reason}</Game>)}
        </PanelSection>
      )}

      {compressed.length > 0 && (
        <PanelSection title={`Compressed (${compressed.length})`}>
          <Games entries={compressed} section="compressed">{savings}</Games>
        </PanelSection>
      )}
      {away.length > 0 && (
        <PanelSection title={`Not here now (${away.length})`}>
          <Games entries={away} section="away">{(entry) => entry.reason}</Games>
        </PanelSection>
      )}

      {hasArchives && (
        <PanelSection><Text>Decompress your games before you remove ShrinkRay.</Text></PanelSection>
      )}

      {loaded && (
        <PanelSection title={`Installed games (${installed.length})`}>
          {installed.length === 0 && (
            <Text>{games.length === 0 ? "Steam has no installed games." : "There are no other games."}</Text>
          )}
          <Games entries={installed} section="installed">
            {(entry) => (entry.reason ? `${size(entry.size)}. ${entry.reason}` : size(entry.size))}
          </Games>
        </PanelSection>
      )}

      {saved > 0 && <PanelSection title="Total saved"><Text label={size(saved)} /></PanelSection>}
    </>
  );
}
