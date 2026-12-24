# Testing ShrinkRay on a Steam Deck

This is the first version that really compresses games. It was tested a lot on computers, but **never on a Steam Deck**. That is what you are testing.

> [!WARNING]
> Only use a game that you can download again and whose progress you would not mind losing. ShrinkRay deletes the original files after it has checked the compressed copy.

## Before you start

1. **If you have the old test plugin (ShrinkRay Probe):** press **Put back** for every game, turn off **Update only on launch** and **Block launch**, and then uninstall it.
2. Choose a small single-player game, 1 to 5 GB, on the internal drive. No online games with anti-cheat.
3. Start it once and look at your progress. Then close it.
4. Plug in the charger.

## Install

1. Copy the zip to the Deck. Don't unzip it.
2. In Gaming Mode, press **…**, open Decky (the plug), then the gear. Under **General**, turn on **Developer mode**.
3. Under **Developer**, find **Install Plugin from ZIP File**, press **Browse** and pick the zip. Decky warns about plugins from outside its store. That is normal here, so confirm it.

ShrinkRay appears in Decky. If it doesn't, or the panel shows an error, stop here and send the log.

## The test

Take a photo of anything that looks wrong.

| | Do this | What should happen |
|---|---|---|
| 1 | Open the panel. Move through it with the buttons only | Your games are listed, and you can reach every button |
| 2 | Open the game's menu in the library | It has **Compress…** above **Properties…** |
| 3 | Choose Compress, and look at the four methods | Savings and times appear within about a minute. Take a photo |
| 4 | Start **Balanced** | The bar moves. At the end, the panel says how much was saved. Write down how long it took |
| 5 | Press **Play** on that game | It doesn't start, and a window offers **Decompress** |
| 6 | Restart the Deck, and look at Downloads | Steam downloads nothing for that game |
| 7 | Choose **Decompress** | The bar moves, and a message says that the game is ready. Write down how long it took |
| 8 | In Steam: the game's **Properties**, **Installed Files**, **Verify integrity of game files** | All files are fine, and nothing is downloaded |
| 9 | Play | It starts, and your progress is there |
| 10 | Compress it again with **Strong**, which is slower, and choose **Cancel** halfway | The game comes back as it was |
| 11 | Compress it again with **Strong**, and start **another** game meanwhile | The job pauses, and goes on after you close that game. You can cancel it then |

If all of that worked, and you feel like it:

- Leave the game compressed overnight, with the Deck asleep. In the morning, look at Downloads again.
- Do steps 3 to 9 with a game on a microSD card.
- Do steps 3 to 9 with a game that keeps its saves in its own folder.

## Send back

- What happened at each step, your two times, and the photos.
- The log: in Desktop Mode, open `/home/deck/homebrew/logs/decky-shrinkray/` and send **all** files in it. They have the names of your games in them. Each restart makes a new file and only the last few are kept, so don't restart more often than the steps say.

## If something goes wrong

- **A job stopped halfway:** open the panel and choose **Continue** or **Undo**.
- **ShrinkRay doesn't open any more:** your files are still there. In Desktop Mode, open the file manager and press Ctrl+H to see hidden folders. Go to `/home/deck/.local/share/Steam/steamapps/.shrinkray/`, open the folder with the game's number, then `restore-kit`, and start `restore.sh`. `README.txt` beside it explains more. For a game on a microSD card, `steamapps/.shrinkray` is on the card.
- **Don't delete the folder `.shrinkray`.** It holds the only copy of your compressed files.
- **Don't uninstall ShrinkRay while a game is compressed.** Decompress it first.
- **As a last resort,** uninstall the game in Steam, choose **Delete** for it in ShrinkRay, and then download it again. Saves inside the game's own folder are lost that way.
