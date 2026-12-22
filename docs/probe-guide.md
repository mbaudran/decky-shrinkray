# Testing ShrinkRay Probe on your Steam Deck

ShrinkRay will compress games you aren't playing. Before building it, we need to know how Steam behaves when a game's big files are missing. This small test plugin answers that.

**What it does:** it moves a game's big files into another folder on the same drive, and moves them back. It does not compress or delete anything.

**What is untested:** this plugin has never run on a real Steam Deck. Its file handling was tested on a computer with a fake Steam library. The buttons, the Steam controls and everything Steam does in response are untested. That is what you are testing.

## Before you start

1. **Back up your saves** for every game you will test. Check that Steam Cloud shows them as up to date, and if a game saves only on the Deck, copy its save folder somewhere else.
2. **Choose small games you can download again.** Don't use a game you would be upset to lose.
3. For check 7 you need, if you have them:
   - one game that saves **inside its own folder**
   - one game that uses **Steam Cloud**
4. For each game, write down where you are (level, playtime) or take a screenshot.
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
- **Update only on launch:** changes that game's Steam update setting.
- **Block launch:** stops Play on games whose files are moved aside.
- **Moved aside now** (top): every game that still has files moved aside.
- **Copy report** / **Save report to a file:** the information to send back.

## The checks

Do them in this order, with one game, until check 7. After each check, write one or two lines about what you saw. A photo of anything unexpected helps a lot.

### Check 5: which tools your Deck has

1. Choose your game and press **Save report to a file**.

Nothing else to do. The answer is in the report.

### Check 6: can saves be told apart from game files?

1. Play the game for a few minutes and make sure it saves. Change a setting too.
2. **Close the game.**
3. Choose it and press **Save report to a file**.

The report lists files changed since Steam installed the game. Tell us if you know where the game keeps its saves.

### Check 2: can Play be stopped?

1. Choose the game. Turn on **Update only on launch** and **Block launch**.
2. Press **Move aside**. It should say how many files were moved. If it says 0, pick another game.
3. Go to the game in your library and press **Play**.
4. Write down exactly what happens. We hope for: nothing starts, a "Launch blocked" message appears, and Steam shows no error.

**Don't press "Verify integrity of game files" while files are moved aside.** Steam would download them again.

### Check 1: does Steam leave the game alone?

With the files still moved aside:

1. Restart the Deck. Look at the game and at **Downloads**: is it downloading or updating anything for this game?
2. Put the Deck to sleep for a few minutes, wake it, and look again.
3. Leave it on and online for several hours, then look again.
4. Each time, check that **Block launch** is still on, and save a report.

### Check 4: does the game work again without downloading?

1. Press **Put back**. It should end with **Everything is back**.
2. Press **Play**.
3. Did it start straight away? Did Steam download or "verify" anything?

### Check 7: is your progress still there?

1. In the game, compare with your notes or screenshot.
2. Repeat checks 2 and 4 with your second game (one saves inside its folder, one uses Steam Cloud), then compare its progress too.
3. For the Steam Cloud game, also tell us if Steam showed any cloud sync warning.

### Check 3: what if an update is waiting? (do this last)

This is the check most likely to make Steam download things. Use a game you don't mind downloading again.

The probe refuses to move a game that already needs an update, so the update has to arrive **after** you move the files aside:

1. Turn on **Update only on launch**, press **Move aside**, keep **Block launch** on.
2. Make an update appear. Either wait for the developer to release one, or, if the game has versions under **Properties → Betas** (or **Game Versions & Betas**), switch to another one.
3. Watch **Downloads** for a few minutes. Then press **Play** once and write down what happens.
4. Save a report, then press **Put back**. If Steam downloaded new versions of some files, "Put back" keeps both copies and says so. Send us that message.
5. Then run **Properties → Installed Files → Verify integrity of game files**, so the game is complete and current.

If you can't make an update appear, say so. That's a useful answer too.

## What to send back

1. Your notes for each check, and any photos.
2. The report files. In Desktop Mode they are in your Home folder, named `shrinkray-probe-report-….txt`. The last one holds the whole event log, but send all of them.
3. Your Deck model, its storage size, and whether each game was on the Deck or on the microSD card.

The report lists your Steam library folders, the names of your installed games, what you launched and downloaded while the probe was running, and names of some files in the tested games' folders. Read it before sending if you want to check.

## Putting everything back

1. For every game under **Moved aside now**, press **Put back**, until it says **Nothing. All games are in place.**
   - If a game stays listed because files "already exist", Steam has put new copies in the game. Yours are old spares in `.shrinkray-probe` (see below). Once the game starts and your progress is fine, you can delete that game's numbered folder there yourself.
   - If a game is on the microSD card, keep the card in. A missing card's games are not listed.
2. Turn **Update only on launch** off for each game you turned it on for.
3. Turn **Block launch** off.
4. Only then uninstall the probe (Decky settings → Plugins).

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
5. Open the `files` folder, select everything, and **Cut**.
6. Go to `steamapps/common/<the game's folder>` and **Paste**.
   - If asked about a **folder** that exists, choose **Write Into**.
   - If asked about a **file** that exists, choose **Skip**. Never overwrite.
7. Start the game to check it.

If something is still wrong, in Steam choose the game → **Properties → Installed Files → Verify integrity of game files**. Steam downloads whatever is missing. This restores game files, not saves, which is why you backed them up.
