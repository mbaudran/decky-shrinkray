// What can be done with a game, and the dialogs that ask or tell about it.
import { Field, ProgressBar } from "@decky/ui";
import { useEffect } from "react";

import { type Answer, cancel, deleteArchive, type Entry, forgetGame, type Job, restoreCalls, type RestoreKind }
  from "./api";
import { aboutTime, jobText, needed, percent, size } from "./format";
import { MethodModal } from "./MethodModal";
import { type Action, Dialog, type ModalProps, show, useRows } from "./modal";
import { findEntry, forgetIncomplete, reload, stopsLaunch, tell, useKnown } from "./state";

const RESTORE_LABELS: Record<RestoreKind, string> = { decompress: "Decompress", resume: "Continue", undo: "Undo" };

export const isCancellable = (job: Job) => job.kind !== "undo" && job.step !== "turn_back";

// Actions

/** Requests that have no answer yet, so that pressing twice asks once. */
const asking = new Set<string>();

async function ask<T>(key: string, request: () => Promise<Answer<T>>): Promise<Answer<T> | null> {
  if (asking.has(key)) return null;
  asking.add(key);
  try {
    const answer = await request();
    if (!answer.ok && !answer.choice) tell(answer.message);
    if (answer.ok) await reload();
    return answer;
  } finally {
    asking.delete(key);
  }
}

export async function restoreGame(kind: RestoreKind, entry: Entry, evenIfUpdated = false): Promise<void> {
  const { appid } = entry;
  const answer = await ask(`${kind} ${appid}`, () => restoreCalls[kind](appid, evenIfUpdated));
  if (answer && !answer.ok && answer.choice === "updated") {
    show("updated", <UpdatedDialog entry={entry} kind={kind} message={answer.message} />);
  }
}

export const cancelJob = (appid: number) => void ask(`cancel ${appid}`, () => cancel(appid));

async function deleteFiles({ appid, library }: Entry): Promise<void> {
  const answer = await ask(`delete ${appid} ${library}`, () => deleteArchive(appid, library));
  if (answer?.ok) tell(answer.message);
}

const askToCompress = (entry: Entry) => show("methods", <MethodModal appid={entry.appid} name={entry.name} />);
const askToDelete = (entry: Entry) => show("delete", <DeleteDialog entry={entry} />);
const askToForget = (entry: Entry) => show("forget", <ForgetDialog entry={entry} />);

/** What can be done with a game now, with the names that the backend's texts use. */
export function actionsOf(entry: Entry): Action[] {
  const restore = (kind: RestoreKind) => ({
    label: RESTORE_LABELS[kind],
    run: () => void restoreGame(kind, entry),
  });
  return [
    entry.can_compress && { label: "Compress", run: () => askToCompress(entry) },
    entry.can_restore && restore("decompress"),
    entry.can_resume && restore("resume"),
    entry.can_undo && restore("undo"),
    entry.can_delete && { label: "Delete", run: () => askToDelete(entry) },
    entry.can_forget && { label: "Forget", run: () => askToForget(entry) },
  ].filter((each): each is Action => Boolean(each));
}

/** Show a game with everything that can be done. isStopped is for one that could not start. */
export const showGame = (appid: number, isStopped = false) =>
  show("game", <GameDialog appid={appid} isStopped={isStopped} />);

/** For the game menu, which asks for this. */
export const showMethods = askToCompress;

// Dialogs that ask

/** Cancel is the first button here, so that a quick second press changes nothing. */
const cancelFirst = (closeModal: (() => void) | undefined, label: string, run: () => void): Action[] => [
  { label: "Cancel", run: () => closeModal?.() },
  { label, run: () => { closeModal?.(); run(); } },
];

interface UpdatedProps extends ModalProps {
  entry: Entry;
  kind: RestoreKind;
  message: string;
}

function UpdatedDialog({ entry, kind, message, closeModal }: UpdatedProps) {
  return (
    <Dialog title={`${entry.name} was updated`} closeModal={closeModal} buttons={[
      ...cancelFirst(closeModal, RESTORE_LABELS[kind], () => void restoreGame(kind, entry, true)),
      { label: "Delete", run: () => { closeModal?.(); askToDelete(entry); } },
    ]}>
      {message}
    </Dialog>
  );
}

function DeleteDialog({ entry, closeModal }: ModalProps & { entry: Entry }) {
  return (
    <Dialog title={`Delete the compressed files of ${entry.name}?`} closeModal={closeModal}
      buttons={cancelFirst(closeModal, "Delete", () => void deleteFiles(entry))}>
      The files that were compressed are gone for good then. To play the game, Steam has to download them again.
    </Dialog>
  );
}

function ForgetDialog({ entry, closeModal }: ModalProps & { entry: Entry }) {
  return (
    <Dialog title={`Forget ${entry.name}?`} closeModal={closeModal}
      buttons={cancelFirst(closeModal, "Forget", () => void ask(`forget ${entry.appid}`, () => forgetGame(entry.appid)))}>
      ShrinkRay loses its notes about this game, such as which version was compressed. No file on any drive is
      deleted. If the compressed files turn up again, the game is listed again.
    </Dialog>
  );
}

// A game

export function JobProgress({ job, name }: { job: Job; name?: string }) {
  const done = percent(job.done, job.total);
  const amount = job.total > 0 ? ` ${size(job.done)} of ${size(job.total)}.` : "";
  return (
    <Field label={name} description={jobText(job) + amount} childrenLayout="below" bottomSeparator="none"
      focusable>
      <ProgressBar nProgress={done ?? 0} indeterminate={done === null} focusable={false} />
    </Field>
  );
}

/** What decompressing takes, as far as that is known. */
function costText({ can_restore, restore_needs: needs, restore_seconds: seconds, free }: Entry): string {
  if (!can_restore) return "";
  const costs = [];
  if (typeof seconds === "number") costs.push(`takes ${aboutTime(seconds)}`);
  if (needs !== null) costs.push(`needs ${needed(needs)} of free space`);
  if (costs.length === 0) return "";
  return ` Decompressing ${costs.join(" and ")}${needs === null || free === null ? "" : `, and ${size(free)} is free`}.`;
}

/** For a game that was compressed the last time, when the backend doesn't answer at all. */
const brokenText = (appid: number, error: string) =>
  `ShrinkRay isn't working, so it can't tell whether this game is whole. ${error}\n\n` +
  "If the game is still compressed, some of its files are missing, and it may not run. You can get them back " +
  `without ShrinkRay: in Desktop Mode, open steamapps/.shrinkray/${appid}/restore-kit in the Steam library ` +
  "that has the game, and start restore.sh. The folder .shrinkray is hidden: Ctrl+H shows it. README.txt " +
  "beside restore.sh explains the rest.\n\n" +
  "If the game is whole again, choose Start anyway.";

/** This stays open while things change, so it always shows the game as it is now. */
export function GameDialog({ appid, isStopped, closeModal }: ModalProps & { appid: number; isStopped: boolean }) {
  const { job, queue, loaded, error } = useKnown();
  // The list can be old, for example if the drive was away.
  useEffect(() => void reload(), []);
  const entry = findEntry(appid);
  const ownJob = job?.appid === appid ? job : null;
  const waiting = queue.find((each) => each.appid === appid);

  // No list has arrived, so what was remembered the last time is all there is, and it can be wrong.
  const isGuess = isStopped && !loaded && error !== null && !ownJob;

  // Who wanted to play does not want to compress.
  const buttons = ownJob || !entry ? [] : actionsOf(isStopped ? { ...entry, can_compress: false } : entry);
  // Only a compression that is cancelled leaves a game that can be played.
  const canCancel = ownJob?.kind === "compress" && isCancellable(ownJob);
  if (canCancel) {
    buttons.push({ label: "Cancel", run: () => cancelJob(appid) });
  }

  buttons.push({ label: "Close", run: () => closeModal?.() });
  // Steam's own Play button is the sure way to start it, and nothing stops that any more.
  if (isGuess && stopsLaunch(appid)) buttons.push({ label: "Start anyway", run: () => forgetIncomplete(appid) });

  const canStart = "This game can start now. Close this and press Play again.";
  let text = "";
  if (isGuess) text = stopsLaunch(appid) ? brokenText(appid, error) : canStart;
  else if (!loaded) text = error ?? "ShrinkRay is still reading your games. Wait a moment.";
  else if (ownJob) {
    text = "ShrinkRay is working on this game. You get a message when it is done.";
    if (canCancel) text += " Choose Cancel to get the game back as it was.";
  }
  else if (waiting) text = "This game waits for its turn. You get a message when it is done.";
  else if (entry?.reason) text = entry.reason + costText(entry);
  else if (entry?.state === "compressed") {
    text = `This game is compressed. Decompress it before you play.${costText(entry)}`;
  } else if (isStopped && !stopsLaunch(appid)) text = canStart;

  // Without the list, only the title of the plugin is sure.
  const name = entry?.name ?? ownJob?.name ?? "ShrinkRay";
  const isStillStopped = isStopped && stopsLaunch(appid);
  return (
    <Dialog title={isStillStopped && entry ? `${name} can't start now` : name} closeModal={closeModal}
      {...useRows(buttons)}>
      {text}
      {ownJob && <JobProgress job={ownJob} />}
    </Dialog>
  );
}
