// Stands in for @decky/api in the tests and on the development page.
// A backend made of plain functions answers the calls.

type Listener = (...args: any[]) => unknown;

export const decky = {
  /** Every call, in order. */
  calls: [] as [name: string, ...args: any[]][],
  /** Answers a call. It may throw, or never answer. */
  answer: (async () => ({ ok: true })) as (name: string, ...args: any[]) => unknown,
  toasts: [] as { title: string; body: string }[],
  onToast: () => {},
  listeners: new Map<string, Set<Listener>>(),

  emit(event: string, data: unknown): void {
    decky.listeners.get(event)?.forEach((listener) => listener(data));
  },
  countListeners: () => [...decky.listeners.values()].reduce((sum, each) => sum + each.size, 0),
};

export const callable = (name: string) => async (...args: any[]) => {
  decky.calls.push([name, ...args]);
  return decky.answer(name, ...args);
};

export function addEventListener(event: string, listener: Listener): Listener {
  if (!decky.listeners.has(event)) decky.listeners.set(event, new Set());
  decky.listeners.get(event)!.add(listener);
  return listener;
}

export function removeEventListener(event: string, listener: Listener): void {
  decky.listeners.get(event)?.delete(listener);
}

export const toaster = {
  toast(data: { title: string; body: string }) {
    decky.toasts.push(data);
    decky.onToast();
  },
};

export const definePlugin = (make: () => unknown) => make;
