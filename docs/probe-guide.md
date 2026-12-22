# Testing ShrinkRay Probe on your Steam Deck

> **Only test with games whose progress you would not mind losing.** This includes the Steam Cloud game in check 7. If losing a save would upset you, don't use that game.
>
> A large save file (1 MB or more) inside a game's folder may be moved aside along with the game files.

ShrinkRay will compress games you aren't playing. Before building it, we need to know how Steam behaves when a game's big files are missing. This small test plugin answers that.

**What it does:** it moves a game's big files into another folder on the same drive, and moves them back. It does not compress or delete anything.

**What is untested:** this plugin has never run on a real Steam Deck. Its file handling was tested on a computer with a fake Steam library. The buttons, the Steam controls and everything Steam does in response are untested. That is what you are testing.

## Before you start

1. **Choose small games** you can download again, and whose progress you would not mind losing.
2. For check 7 you need, if you have them:
   - one game that saves **inside its own folder**
   - one game that uses **Steam Cloud**
3. For each game, write down where you are (level, playtime) or take a screenshot.
4. You will **copy each game's saves yourself** during check 6, before anything is moved. **Steam Cloud is not a backup:** it can copy a missing or new save over your good one.
5. Keep the Deck plugged in.

## Install

You need [Decky Loader](https://decky.xyz) already installed.

1. Copy `shrinkray-probe-v0.1.0.zip` to the Deck (for example, download it in Desktop Mode into `Downloads`). Don't unzip it. Go back to Gaming Mode.
2. Press the **…** button, open the Decky tab (plug icon), then the gear.
3. Under **General**, turn on **Developer mode**.
4. Open the **Developer** page, choose **Install Plugin from ZIP File**, and pick the zip.
5. A flask icon called **ShrinkRay Probe** appears in Decky.

## The buttons

- **Game:** choose the game to test.
- **Move aside** / **Put back:** move its big files out, or back.
- **Update only on launch:** changes that game's Steam update setting. Under it you see **on**, **off** or **unknown**. If it says unknown, or the panel says it could not change or restore it, check the setting yourself in the game's **Properties → Updates**.
- **Block launch:** stops Play on games whose files are moved aside.
- **Moved aside now** (top): every game that has, or may have, files moved aside. "NOT VISIBLE" means the probe can't see that game right now, for example because the microSD card is out. If it warns that the game list could not be read, don't assume your games are complete.
- **Copy report** / **Save report to a file:** the information to send back.

## If a game starts while its files are moved aside

**Block launch** might not work. That is one of the things being tested. If the game starts anyway:

1. **Close the game.**
2. If Steam shows a **cloud save** question or conflict, **don't choose either side**. Close the window or cancel.
3. **Stop the test.** Don't play, move or put back anything else.
4. Save a report and send it to us, then wait for our answer.

## The checks

Do them in this order, with one game, until check 7. After each check, write one or two lines about what you saw. A photo of anything unexpected helps a lot.

### Check 5: which tools your Deck has

1. Choose your game and press **Save report to a file**.

Nothing else to do. The answer is in the report.

### Check 6: can saves be told apart from game files?

Do this for **every game** you test, including Steam Cloud games, **before** you press **Move aside** on it.

1. Play the game for a few minutes and make sure it saves. Change a setting too.
2. **Close the game.**
3. Choose it and press **Save report to a file**.
4. **Make a real copy of the saves.** In Desktop Mode, open the file manager, press **Ctrl+H** to show hidden files, and make a new folder in Home called `save-backups`. **Copy** (don't move) these into it, if they exist. The game's number (app id) is in the report.
   - the game's own folder: `/home/deck/.local/share/Steam/steamapps/common/<the game>`
   - its Windows data: `/home/deck/.local/share/Steam/steamapps/compatdata/<app id>`
   - its Steam save data: `/home/deck/.local/share/Steam/userdata/<a number>/<app id>`
   - for a game on the microSD card, the first two are under the card's `steamapps` folder instead
   - if you know the game saves somewhere else, copy that too

   If you play the game again later in these tests, make a fresh copy before the next **Move aside**, in a new folder. Keep the older copy too.

   If progress ever looks lost, don't copy anything back yourself. Contact us first.

The report lists files changed since Steam installed the game, and the files that would be moved. Tell us if you know where the game keeps its saves.

### Check 2: can Play be stopped?

1. Choose the game. Turn on **Update only on launch** and **Block launch**.
2. Press **Move aside**. It should say how many files were moved. If it says 0, pick another game.
3. Go to the game in your library and press **Play**.
4. Write down exactly what happens. We hope for: nothing starts, a "Launch blocked" message appears, and Steam shows no error. If the game starts, follow **If a game starts while its files are moved aside**, above.

**Don't press "Verify integrity of game files" while files are moved aside.** Steam would download them again.

### Check 1: does Steam leave the game alone?

With the files still moved aside:

1. Restart the Deck. Look at the game and at **Downloads**: is it downloading or updating anything for this game?
2. Put the Deck to sleep for a few minutes, wake it, and look again.
3. Leave it on and online for several hours, then look again.
4. Each time, check that **Block launch** is still on, and save a report.

### Check 4: does the game work again without downloading?

1. Open **Downloads**. If anything is downloading for this game, pause it or let it finish. Then press **Put back**. It should end with **Everything is back**.
2. Press **Play**.
3. Did it start straight away? Did Steam download or "verify" anything?

### Check 7: is your progress still there?

1. In the game, compare with your notes or screenshot.
2. Repeat checks 6, 2 and 4 with your second game (one saves inside its folder, one uses Steam Cloud), then compare its progress too. Do check 6, with its save copy, first. Again: only a game whose progress you would not mind losing.
3. For the Steam Cloud game, also tell us if Steam showed any cloud sync warning.

### Check 3: what if an update is waiting? (do this last)

This is the check most likely to make Steam download things. Use a game you don't mind downloading again.

The probe refuses to move a game that already needs an update, so the update has to arrive **after** you move the files aside:

1. Copy the saves again if you have played since your last copy (check 6, step 4). Turn on **Update only on launch** and **Block launch**, then press **Move aside**.
2. Make an update appear. Either wait for the developer to release one, or, if the game has versions under **Properties → Betas** (or **Game Versions & Betas**), switch to another one.
3. Watch **Downloads** for a few minutes. Then press **Play** once and write down what happens.
4. Save a report. In **Downloads**, pause the download for this game or let it finish: a file that appears at the exact moment you put back could be replaced. Then press **Put back**. If some files already exist, "Put back" keeps both copies and says so. **Don't delete anything.** Send us that message and the report.
5. **Turn Block launch off first**: a game with copies still set aside stays on the list, so its launch would be blocked. Then run **Properties → Installed Files → Verify integrity of game files**, and start the game to check it.

If you can't make an update appear, say so. That's a useful answer too.

## What to send back

1. Your notes for each check, and any photos.
2. The report files. In Desktop Mode they are in your Home folder, named `shrinkray-probe-report-….txt`. Each one holds only the most recent 2000 lines of the event log, so send all of them.
3. Your Deck model, its storage size, and whether each game was on the Deck or on the microSD card.

The report lists your Steam library folders, the names of your installed games, what you launched and downloaded while the probe was running, and names of some files in the tested games' folders. Read it before sending if you want to check.

## Putting everything back

1. Pause or finish any download for the games you tested.
2. For every game under **Moved aside now**, press **Put back**. When all is well it says **Nothing. All games are in place.**
   - If a game is "NOT VISIBLE", put its microSD card back in and open the panel again.
3. If "Put back" says some files **already exist**, the game has new copies, and yours are still in `.shrinkray-probe` (see below). **Keep them. Don't delete them.** Contact us with a report. If you want to play that game meanwhile, **turn Block launch off first**, then start it, unless it started earlier while its files were moved aside (then wait for us).
4. Turn **Update only on launch** off for each game you turned it on for.
5. Turn **Block launch** off.
6. Only then uninstall the probe (Decky settings → Plugins). If any game is still listed, ask us before uninstalling.

**Don't uninstall the probe while files are moved aside.** Uninstalling does not put them back.

## If the plugin stops working

First try reinstalling the zip. The moved files are not stored inside the plugin, so reinstalling is safe and **Put back** should still work.

If it doesn't, move the files back by hand:

1. Switch to **Desktop Mode** and open the file manager (Dolphin).
2. Show hidden files: press **Ctrl+H**, or use the menu.
3. Go to the drive the game is on:
   - on the Deck: `/home/deck/.local/share/Steam/steamapps`
   - on the microSD card: the card under `/run/media`, then `steamapps`
4. Open `.shrinkray-probe`. There is one numbered folder per game. The file `record.json` inside it names the game and its folder (`installdir`).
5. Pause any download for the game. Open the `files` folder, select everything, and **Cut**.
6. Go to `steamapps/common/<the game's folder>` and **Paste**.
   - If asked about a **folder** that exists, choose **Write Into**.
   - If asked about a **file** that exists, choose **Skip**. Never overwrite. Keep the skipped files where they are, don't delete them, and contact us.
7. Start the game to check it.

If something is still wrong, in Steam choose the game → **Properties → Installed Files → Verify integrity of game files**. Steam downloads whatever is missing. This restores game files, not saves, which is why you copied them.
