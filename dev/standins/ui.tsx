// Stands in for @decky/ui in the tests and on the development page: the same names and props,
// drawn with plain HTML that looks roughly like Steam.
import type { CSSProperties, ReactNode } from "react";
import { cloneElement, isValidElement, useEffect, useRef } from "react";

export { afterPatch } from "@decky/ui/dist/utils/patcher.js";

type Props = Record<string, any> & { children?: ReactNode };

/** What the stand-ins for Steam give to findVar and Router. */
export const steamParts: { vars: any[]; router: any } = { vars: [], router: {} };

export const Router = new Proxy({} as any, { get: (_, name) => steamParts.router?.[name] });
export const findVar = (filter: (each: any) => unknown) => steamParts.vars.find((each) => filter(each));
export const findModuleExport = findVar;

export function findInReactTree(node: any, filter: (each: any) => unknown): any {
  if (!node || typeof node !== "object") return null;
  if (filter(node)) return node;
  if (Array.isArray(node)) return node.map((each) => findInReactTree(each, filter)).find(Boolean);
  return ["props", "children", "child", "sibling"].map((key) => findInReactTree(node[key], filter)).find(Boolean);
}

export const staticClasses = { Title: "title" };

export const PanelSection = ({ title, children }: Props) => (
  <section>
    {title && <h2>{title}</h2>}
    {children}
  </section>
);
export const PanelSectionRow = ({ children }: Props) => <div className="row">{children}</div>;

export function Field(props: Props) {
  const { label, description, icon, children, childrenLayout, focusable, onClick, onActivate, bottomSeparator } = props;
  const act = onActivate ?? onClick;
  return (
    <div
      className={`field ${childrenLayout === "below" ? "below" : ""} ${bottomSeparator === "none" ? "" : "line"}`}
      tabIndex={focusable || act ? 0 : undefined}
      role={act ? "button" : undefined}
      onClick={act}
      onKeyDown={(event) => event.key === "Enter" && act?.(event)}
    >
      <div className="main">
        {(label || icon) && <div className="label">{icon}{label && <span>{label}</span>}</div>}
        {children && <div className="children">{children}</div>}
      </div>
      {description && <div className="description">{description}</div>}
    </div>
  );
}

/** What the buttons of dialogs do that were drawn, by their text, so that a test can press them. */
export const drawn = new Map<unknown, () => void>();

export function DialogButton({ onClick, disabled, preferredFocus, children, style, ...rest }: Props) {
  if (!disabled) drawn.set(children, onClick);
  return (
    <button className="button" onClick={onClick} disabled={disabled} style={style as CSSProperties}
      data-preferred={preferredFocus || undefined} aria-disabled={rest["aria-disabled"]}>{children}</button>
  );
}
export const DialogButtonPrimary = ({ onClick, disabled, children, style }: Props) => (
  <button className="button primary" onClick={onClick} disabled={disabled} style={style as CSSProperties}>{children}</button>
);

export const ButtonItem = ({ onClick, disabled, children, ...field }: Props) => (
  <Field {...field} childrenLayout="below">
    <DialogButton onClick={onClick} disabled={disabled}>{children}</DialogButton>
  </Field>
);

export const ProgressBar = ({ nProgress, indeterminate }: Props) => (
  <div className={`bar ${indeterminate ? "unknown" : ""}`} data-progress={nProgress}>
    <div style={{ width: `${indeterminate ? 30 : nProgress}%` }} />
  </div>
);

export enum NavEntryPositionPreferences { FIRST, LAST, MAINTAIN_X, MAINTAIN_Y, PREFERRED_CHILD }

export const Focusable = ({ children, style, navEntryPreferPosition: entry }: Props) => (
  <div style={style as CSSProperties}
    data-entry={entry === NavEntryPositionPreferences.PREFERRED_CHILD ? "preferred" : undefined}>{children}</div>
);
export const DialogHeader = ({ children }: Props) => <h1>{children}</h1>;
export const DialogBody = ({ children }: Props) => <div className="body">{children}</div>;
export const DialogBodyText = ({ children }: Props) => <p>{children}</p>;
export const DialogFooter = ({ children }: Props) => <footer>{children}</footer>;

export function ModalRoot({ children, closeModal }: Props) {
  const box = useRef<HTMLDivElement>(null);
  // Steam gives the focus to the first thing that can have it, or to the one that its group prefers. B closes.
  useEffect(() => {
    const first = box.current?.querySelector<HTMLElement>("button:enabled, [tabindex]");
    const preferred = first?.closest("[data-entry=preferred]")?.querySelector<HTMLElement>("[data-preferred]");
    (preferred ?? first)?.focus();
  }, []);
  return (
    <div className="shade" onKeyDown={(event) => event.key === "Escape" && closeModal?.()}>
      <div className="modal" ref={box}>{children}</div>
    </div>
  );
}

export const MenuItem = ({ children, onSelected }: Props) => (
  <button className="menuitem" onClick={onSelected}>{children}</button>
);

/** The dialogs that are open, the latest last. */
export const modals: { items: { id: number; element: ReactNode }[]; changed: () => void } = {
  items: [],
  changed: () => {},
};
let lastModal = 0;

export function showModal(element: ReactNode) {
  const id = ++lastModal;
  const Close = () => {
    modals.items = modals.items.filter((each) => each.id !== id);
    modals.changed();
  };
  const withClose = isValidElement(element) ? cloneElement(element as any, { closeModal: Close }) : element;
  modals.items = [...modals.items, { id, element: withClose }];
  modals.changed();
  return { Close };
}
