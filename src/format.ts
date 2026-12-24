// Numbers and jobs in words.
import type { Job } from "./api";

const GB = 1e9;
const MB = 1e6;

export const RECOMMENDED = "balanced";

/** The names on the screens. The estimates bring names along, too, but the longer ones for restore.sh. */
export const METHODS = [
  { method: "fast", label: "Fast" },
  { method: "balanced", label: "Balanced" },
  { method: "strong", label: "Strong" },
  { method: "maximum", label: "Maximum" },
];

export const methodLabel = (method: string) =>
  METHODS.find((each) => each.method === method)?.label ?? method;

function inTenths(bytes: number, round: (value: number) => number): string {
  const count = Math.max(0, bytes);
  const [unit, name] = count >= GB ? [GB, "GB"] : [MB, "MB"];
  const tenths = round((count * 10) / unit);
  // 999.95 MB, rounded up
  return tenths >= 10_000 && unit === MB ? "1.0 GB" : `${(tenths / 10).toFixed(1)} ${name}`;
}

/** Rounded down, as in the texts of the backend. */
export const size = (bytes: number) => inTenths(bytes, Math.floor);

/** Rounded up, for the room that something needs. */
export const needed = (bytes: number) => inTenths(bytes, Math.ceil);

export function aboutSize(bytes: number): string {
  if (bytes <= 0) return "nothing";
  if (bytes < MB) return "almost nothing";
  const megabytes = Math.round(bytes / MB);
  if (megabytes < 1000) return `~${megabytes} MB`;
  const gigabytes = bytes / GB;
  return `~${gigabytes < 9.95 ? gigabytes.toFixed(1) : Math.round(gigabytes)} GB`;
}

export function aboutTime(seconds: number): string {
  const minutes = Math.max(1, Math.round(seconds / 60));
  return minutes < 100 ? `~${minutes} min` : `~${Math.round(minutes / 30) / 2} h`;
}

/** How much of the current step is done, or null while that is not known. */
export function percent(done: number, total: number): number | null {
  return total > 0 ? Math.min(100, Math.max(0, (done / total) * 100)) : null;
}

const STEPS: Record<string, string> = {
  prepare: "Getting ready",
  check: "Checking the files",
  compress: "Compressing",
  restore: "Decompressing",
  turn_back: "Turning back",
};

export function jobText(job: Job): string {
  if (job.state === "paused") {
    if (job.paused_by === "game") return "Paused while a game is running.";
    return job.paused_by === "estimate" ? "Paused while a game is being measured." : "Paused.";
  }
  const step = `${STEPS[job.step] ?? "Working"}.`;
  return job.seconds_left === null ? step : `${step} ${aboutTime(job.seconds_left)} left.`;
}
