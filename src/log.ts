// The log. Every line goes to the console of Steam's interface, and to the backend's log, which a
// user can send. The backend may be too old for that, or gone: then only the console has it.
import { callable } from "@decky/api";

const LENGTH = 1000;
/** Time between two lines, so that a flood here is none there. */
const PAUSE_MS = 250;
const ANSWER_MS = 5000;
const WAITING = 200;
/** After so many failures in a row, nothing more is sent until the next start. */
const FAILURES = 5;

const addLog = callable<[line: string], { ok: boolean }>("add_log");

let waiting: string[] = [];
/** Ends the sending. null when there is none. */
let stop: (() => void) | null = null;
let wake = () => {};

export function log(line: string): void {
  console.log("[ShrinkRay]", line);
  if (!stop || waiting.length >= WAITING) return;
  waiting.push(line.slice(0, LENGTH));
  wake();
}

/** Begin to send the lines to the backend, one after the other. Returns the function that ends it. */
export function startLog(): () => void {
  stop?.();
  let isOn = true;
  let isSending = false;
  let failures = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let skip = () => {};

  const pause = (ms: number) => new Promise<void>((resolve) => {
    skip = resolve;
    timer = setTimeout(resolve, ms);
  });

  async function send(): Promise<void> {
    if (isSending) return;
    isSending = true;
    while (isOn && waiting.length > 0) {
      // A failure is not logged: that would be the next line to fail.
      const isDone = await Promise.race([
        addLog(waiting.shift()!).then((answer) => answer?.ok === true, () => false),
        pause(ANSWER_MS).then(() => false),
      ]);
      clearTimeout(timer);
      failures = isDone ? 0 : failures + 1;
      if (failures >= FAILURES) end();
      else if (isOn) await pause(PAUSE_MS);
    }
    isSending = false;
  }

  function end(): void {
    if (!isOn) return;
    isOn = false;
    clearTimeout(timer);
    skip();
    waiting = [];
    wake = () => {};
    stop = null;
  }

  stop = end;
  wake = () => void send();
  return end;
}
