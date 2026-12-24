// The screen where a method is chosen, with what each would do to this game.
import { DialogButton, Focusable, NavEntryPositionPreferences } from "@decky/ui";
import { useEffect, useState } from "react";
import { FaCheckCircle, FaRegCircle } from "react-icons/fa";

import { type Answer, cancelEstimates, type Estimates, getEstimates } from "./api";
import { aboutSize, aboutTime, METHODS, needed, RECOMMENDED, size } from "./format";
import { type Action, Dialog, type ModalProps } from "./modal";
import { compressGame } from "./steam";

/** Measure the game while the screen is open. null while that takes. */
function useEstimates(appid: number, attempt: number): Answer<Estimates> | null {
  const [answer, setAnswer] = useState<Answer<Estimates> | null>(null);
  useEffect(() => {
    let isOpen = true;
    setAnswer(null);
    void getEstimates(appid).then((latest) => isOpen && setAnswer(latest));
    return () => {
      isOpen = false;
      void cancelEstimates();
    };
  }, [appid, attempt]);
  return answer;
}

function notesOn(found: Estimates, method: string): string[] {
  if (found.total === 0) return ["Nothing in this game can be compressed safely."];
  const chosen = found.estimates.find((each) => each.method === method);
  const notes = [];
  if (chosen) {
    const free = found.free === null ? "" : ` ${size(found.free)} is free now, before compressing.`;
    notes.push(`Decompressing it later takes ${aboutTime(chosen.restore_seconds)} and needs ` +
      `~${needed(chosen.restore_needs)} of free space.${free}`);
  }
  if (!found.worth_it) notes.push("This game hardly gets smaller, so compressing it isn't worth it. You still can.");
  if (found.missing_lists > 0) {
    notes.push("Steam's list of files is missing for a part of this game. Those files stay as they are.");
  }
  return notes;
}

interface Choices {
  compress: () => void;
  retry: () => void;
  close: () => void;
}

/** Compress can only be pressed when it is known that there is something to compress. */
export function buttonsOf(answer: Answer<Estimates> | null, { compress, retry, close }: Choices): Action[] {
  const first = answer && !answer.ok
    ? { label: "Try again", run: retry }
    : { label: "Compress", run: compress, isOff: !answer || answer.total === 0 };
  return [first, { label: "Cancel", run: close }];
}

interface ScreenProps extends ModalProps {
  name: string;
  method: string;
  choose: (method: string) => void;
  /** null while the game is being measured. */
  answer: Answer<Estimates> | null;
  buttons: Action[];
}

export function MethodScreen({ name, method, choose, answer, buttons, closeModal }: ScreenProps) {
  const found = answer?.ok ? answer : null;
  let notes = ["Measuring what each method would do. This can take about 20 seconds."];
  if (found) notes = notesOn(found, method);
  else if (answer && !answer.ok) notes = [answer.message];

  return (
    <Dialog title={`Compress ${name}`} closeModal={closeModal} buttons={buttons}>
      {/* The chosen method has the focus, so that a second press of the button that led here changes nothing. */}
      <Focusable navEntryPreferPosition={NavEntryPositionPreferences.PREFERRED_CHILD}
        style={{ display: "flex", flexDirection: "column", gap: "8px", marginBottom: "16px" }}>
        {METHODS.map((each) => {
          const estimate = found?.estimates.find((one) => one.method === each.method);
          return (
            <DialogButton key={each.method} onClick={() => choose(each.method)} preferredFocus={each.method === method}
              style={{ display: "flex", alignItems: "center", gap: "12px", textAlign: "left" }}>
              {each.method === method ? <FaCheckCircle /> : <FaRegCircle />}
              <span style={{ flex: 1 }}>
                {estimate?.label ?? each.label}{each.method === RECOMMENDED && " (recommended)"}
              </span>
              <span>
                {estimate && found?.total !== 0
                  && `saves ${aboutSize(estimate.saved_bytes)}, takes ${aboutTime(estimate.compress_seconds)}`}
              </span>
            </DialogButton>
          );
        })}
      </Focusable>
      {notes.map((note) => <div key={note} style={{ marginTop: "8px" }}>{note}</div>)}
    </Dialog>
  );
}

export function MethodModal({ appid, name, closeModal }: ModalProps & { appid: number; name: string }) {
  const [method, setMethod] = useState(RECOMMENDED);
  const [attempt, setAttempt] = useState(0);
  const answer = useEstimates(appid, attempt);
  const buttons = buttonsOf(answer, {
    compress: () => {
      closeModal?.();
      void compressGame(appid, method);
    },
    retry: () => setAttempt(attempt + 1),
    close: () => closeModal?.(),
  });
  return <MethodScreen {...{ name, method, answer, buttons, closeModal }} choose={setMethod} />;
}
