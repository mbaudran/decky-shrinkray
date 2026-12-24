import { definePlugin } from "@decky/api";
import { staticClasses } from "@decky/ui";
import { FaCompressArrowsAlt } from "react-icons/fa";

import { showGame, showMethods } from "./dialogs";
import { log, startLog } from "./log";
import { startMenu } from "./menuPatch";
import { closeDialogs } from "./modal";
import { Panel } from "./Panel";
import { startState } from "./state";
import { startSteam } from "./steam";

export default definePlugin(() => {
  const ends = [
    startLog(),
    startState(),
    startSteam((appid) => showGame(appid, true)),
    startMenu(showMethods, (entry) => showGame(entry.appid)),
    closeDialogs,
  ];
  return {
    name: "ShrinkRay",
    titleView: <div className={staticClasses.Title}>ShrinkRay</div>,
    content: <Panel />,
    icon: <FaCompressArrowsAlt />,
    onDismount() {
      for (const end of ends.reverse()) {
        try {
          end();
        } catch (error) {
          log(`something could not be ended: ${error}`);
        }
      }
    },
  };
});
