// The frame that all dialogs share.
import { DialogBody, DialogButton, DialogHeader, Focusable, ModalRoot, showModal } from "@decky/ui";
import type { ReactElement, ReactNode } from "react";

import { log } from "./api";

/** Steam gives closeModal to the element that showModal gets. */
export interface ModalProps {
  closeModal?: () => void;
}

export interface Action {
  label: string;
  run: () => void;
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

interface DialogProps extends ModalProps {
  title: string;
  children: ReactNode;
  /** The first one gets the focus. */
  buttons: Action[];
}

export function Dialog({ title, children, buttons, closeModal }: DialogProps) {
  return (
    <ModalRoot closeModal={closeModal}>
      <DialogHeader>{title}</DialogHeader>
      <DialogBody>
        <div style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere", marginBottom: "20px" }}>{children}</div>
        <Focusable flow-children="horizontal" style={{ display: "flex", gap: "10px" }}>
          {buttons.map(({ label, run }) => (
            <DialogButton key={label} onClick={run} style={{ flex: 1, minWidth: 0 }}>{label}</DialogButton>
          ))}
        </Focusable>
      </DialogBody>
    </ModalRoot>
  );
}
