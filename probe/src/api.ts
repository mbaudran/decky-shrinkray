import { callable } from "@decky/api";

export interface Game {
  appid: number;
  name: string;
  size: number;
  last_updated: number;
  moved_files: number;
  library: string;
}

export interface OperationResult {
  error?: string;
  moved?: number;
  moved_bytes?: number;
  restored?: number;
  complete?: boolean;
  /** Set on a refused move: true if this attempt cannot have left files aside. */
  moved_nothing?: boolean;
  conflicts?: string[];
  errors?: string[];
}

export const listGames = callable<[], Game[]>("list_games");
export const moveAside = callable<[appid: number], OperationResult>("move_aside");
export const putBack = callable<[appid: number], OperationResult>("put_back");
export const addLog = callable<[line: string], void>("add_log");
export const getLog = callable<[count: number], string[]>("get_log");
export const getReport = callable<[appid: number], string>("report");
export const saveReport = callable<[appid: number], { path: string }>("save_report");
