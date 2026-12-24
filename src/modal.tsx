// The frame that all dialogs share.
import { DialogBody, DialogButton, DialogHeader, Focusable, ModalRoot, showModal } from "@decky/ui";
import { type ReactElement, type ReactNode, useRef } from "react";

import { log } from "./log";

/** Steam gives closeModal to the element that showModal gets. */
export interface ModalProps {
  closeModal?: () => void;
}

export interface Action {
  label: string;
  run: () => void;
  /** It is shown, but does nothing. */
  isOff?: boolean;
}

const open = new Map<string, { Close: () => void }>();

function close(key: string): void {
  try {
    open.get(key)?.Close();
  } catch (error) {
    log(`the dialog ${key} could not be closed: ${error}`);
  }
  open.delete(key);
}

/** Show a dialog. An older one with the same key goes away. */
export function show(key: string, dialog: ReactElement): void {
  close(key);
  try {
    open.set(key, showModal(dialog));
  } catch (error) {
    log(`the dialog ${key} could not be shown: ${error}`);
  }
}

export const closeDialogs = () => [...open.keys()].forEach(close);

interface Rows {
  buttons: Action[];
  more: Action[];
}

/**
 * The buttons of a dialog that stays open while things change. Each one keeps its place and its
 * meaning, so that a press never does something else than what was there a moment ago. What is not
 * possible any more can't be pressed, and what is new gets a second row.
 */
export function arrange(before: Rows | null, possible: Action[]): Rows {
  if (!before) return { buttons: possible, more: [] };
  const latest = ({ label }: Action): Action =>
    possible.find((each) => each.label === label) ?? { label, run: () => {}, isOff: true };
  const isNew = ({ label }: Action) => ![...before.buttons, ...before.more].some((each) => each.label === label);
  return { buttons: before.buttons.map(latest), more: [...before.more.map(latest), ...possible.filter(isNew)] };
}

export function useRows(possible: Action[]): Rows {
  const rows = useRef<Rows | null>(null);
  return (rows.current = arrange(rows.current, possible));
}

interface DialogProps extends ModalProps {
  title: string;
  children: ReactNode;
  /** The first one gets the focus. */
  buttons: Action[];
  /** A second row. */
  more?: Action[];
}

export function Dialog({ title, children, buttons, more = [], closeModal }: DialogProps) {
  return (
    <ModalRoot closeModal={closeModal}>
      <DialogHeader>{title}</DialogHeader>
      <DialogBody>
        <div style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere", marginBottom: "20px" }}>{children}</div>
        {[buttons, more].map((row, index) => row.length > 0 && (
          <Focusable key={index} flow-children="horizontal" style={{ display: "flex", gap: "10px", marginBottom: "10px" }}>
            {row.map(({ label, run, isOff }) => (
              // Not disabled, because then it could lose the focus while the user is on it.
              <DialogButton key={label} onClick={isOff ? () => {} : run} aria-disabled={isOff}
                style={{ flex: 1, minWidth: 0, opacity: isOff ? 0.4 : 1 }}>
                {label}
              </DialogButton>
            ))}
          </Focusable>
        ))}
      </DialogBody>
    </ModalRoot>
  );
}
