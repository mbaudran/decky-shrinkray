# ShrinkRay: design

Date: 2026-12-22. Status: approved 2026-12-22. Nothing is built.

Items marked **[call]** are my decisions, open to correction. Items marked **[unproven]** need a real Steam Deck to confirm.

## Intent

A Decky Loader plugin that shrinks installed Steam games the user isn't playing and restores them later without a new download. It is for a friend with a Steam Deck. The assumed reason is limited storage or slow internet.

## Goals

- Compress and restore a game from Steam's own interface.
- Offer four methods, with savings and times estimated on that Deck for that game.
- Never lose game progress or game files, even if the Deck loses power mid-job.
- Work when the drive is nearly full, which is when people will use it.

## Non-goals

- Playing a game while it is compressed.
- Non-Steam games, Proton itself, Steam runtimes, shader caches, saves and Proton prefixes.
- Reformatting drives or changing SteamOS.
- The official Decky store, for now. Its rules reject "any LLM based code", so distribution is a zip for manual install.

## What would make it a failure

- A game is left half compressed with no way back.
- Steam silently redownloads a compressed game.
- Removing the plugin strands compressed games.

## Approaches considered

| Approach | Trade-off | Result |
|---|---|---|
| Archive, restore before playing | Simple, no root. Needs a wait and the full space back to play. | **Chosen by the friend, 2026-12-22** |
| Compressed image mounted in place | Playable while compressed. Needs root, a writable layer that has had problems on SteamOS, and special handling for updates. | Rejected |
| File system with built-in compression (Btrfs) | Playable and transparent. Needs the drive converted or reformatted. | Rejected |

## What the user sees

**Game menu:** "Compress…" on an installed game, "Decompress…" on a compressed one.

**Method screen:** samples the game, then lists the methods.

    Compress Sample Game (50 GB)
      Fast       saves ~12 GB    ~3 min
      Balanced   saves ~18 GB    ~4 min   (recommended)
      Strong     saves ~20 GB    ~60 min
      Maximum    saves ~21 GB    ~90 min
      [Compress]  [Cancel]

If the best estimate is under 5%, it says the game isn't worth compressing but still allows it **[call]**.

**Decky panel:** current job with progress, time left and Cancel; compressed games with space saved; installed games by size; total saved. It does everything the game menu does, because Steam updates can break the menu entry.

**Pressing Play on a compressed game:** the launch is stopped and a dialog offers "Decompress", with the time and space needed. When it finishes, a notification says the game is ready. It does not start by itself **[call]**.

**Rules**
- One job at a time; others queue **[call]**.
- Jobs pause while any game runs and continue afterwards.
- Jobs stop during sleep and continue on wake.
- Cancelling a compression restores the game. Cancelling a restore returns it to compressed.
- A compress or restore is refused, with the reason, if Steam is updating, moving or verifying that game.

## Methods

| Name | Format | Expected savings |
|---|---|---|
| Fast | LZ4 | 0–30% |
| Balanced (default) | Zstandard 3 | 0–45% |
| Strong | Zstandard 19 | 0–50% |
| Maximum | LZMA (xz) | 0–55% |

These ranges are rough estimates, not measurements. The plugin reads about 256 MB spread across the game's files, weighted by file size, runs each method on it, and measures drive speed **[call]**. The slow methods use a smaller sample so the screen appears within about 20 seconds.

## How it works

**Parts**
- **Frontend** (TypeScript, `@decky/ui`, `@decky/api`): menu entry, panel, dialogs, launch interception.
- **Backend** (Python, runs as the normal user, no `root` flag): finds games, owns the queue, reports progress through Decky events.
- **Engine** (Python package with no Decky imports): sampling, compressing, verifying, restoring, recovery. It is separate so it can be fully tested on a computer.

**Compression tools:** Decky's Python is packaged with only the modules Decky needs, so the engine calls command-line tools. Use SteamOS's own `lz4`, `zstd` and `xz` if present, otherwise bundle static builds **[unproven]**.

**Where data goes:** `steamapps/.shrinkray/<appid>/` in the same library as the game, so a microSD game stays on its card. It holds the chunks, a manifest and a journal.

**Compressing**
1. Record the path, size, permissions and modification time of every file that will be compressed. Symlinks, hard-linked files and files protected by the rules below are left untouched.
2. Group files into chunks of about 512 MB **[call]**. Split larger files into 512 MB pieces.
3. For each chunk: hash the originals while compressing, flush to disk, decompress it and compare hashes, record it in the journal, and only then delete the originals. A split file is deleted once all of its pieces are verified.
4. Leave folders in place, which preserves their attributes.

Extra space needed at the peak is roughly one chunk, or the compressed size of the largest file if that is bigger. This is checked before starting.

**Restoring** reverses this: write to temporary names, verify hashes, rename, record, then delete the chunk. Free space is checked first, with a 1 GB margin **[call]**. Cancelling an unfinished compression skips the margin, so that it also works on a nearly full drive.

**Recovery:** the plugin reads the journal at startup and shows any interrupted job as paused, with Resume and Undo. Decky force-stops a plugin about 5 seconds after asking it to stop, so the engine must be safe to kill at any moment.

**Removing the plugin:** 5 seconds is not enough to restore games, so archives stay on disk with a standalone `restore.sh` and a short README beside them. The panel warns about this while any game is compressed.

**Uninstalling a compressed game in Steam:** the panel lists the leftover archive with a Delete button. It is never deleted automatically.

## Protecting game progress

Most saves live outside the game's folder (Proton prefix, home folder, Steam's `userdata`). The plugin never touches those places. Some games save inside their own folder, so there it only compresses a file that is 1 MB or larger and that Steam itself lists as part of the game, with exactly the same content (size and SHA-1).

Steam keeps such lists on the drive, though only one game's has been looked at so far. A save is not on it, and a listed file that a game or a mod has changed no longer matches. All of those stay in place, uncompressed. It also avoids Steam Cloud seeing a save as deleted and syncing that deletion. If Steam's list can't be read, the files it would name are left alone.

(Amended 2026-12-24. The first version relied on modification times, which a large save from before the latest update could pass.)

If anything slipped past this, it would still be restored byte for byte, like any other file. Restoring never overwrites a file that already exists with different content; it stops and asks.

## Working with Steam

This is the largest risk **[unproven]**. Before compressing, the plugin sets the game to update only on launch, and puts the user's setting back after restoring. If Steam starts an update for a compressed game anyway, the plugin removes it from the download queue and notifies the user. Launches are detected with Steam's game action events and cancelled there.

These calls exist in Decky's type definitions, but they are undocumented by Valve and may change.

**First step, before building the rest:** a throwaway test on a real Deck, using a small game that can be redownloaded. Move its files aside, then check:
1. whether Steam leaves it alone after a restart, after sleep, and after several hours online
2. whether a launch can be stopped before Steam reports an error
3. what happens when the game has an update waiting
4. whether the files, once put back, launch without a redownload
5. which compression tools SteamOS includes
6. whether file modification times reliably separate Steam's files from saves
7. whether progress is intact afterwards, in one game that saves inside its folder and one that uses Steam Cloud

**If Steam does not leave it alone:** set the game's Steam manifest aside too, so Steam shows it as not installed, and put it back on restore. That loses the Play button prompt and may need a Steam restart. I would bring that choice back before building it.

## Testing

- **On a computer:** round trips compared byte for byte, for all methods, including empty files, symlinks, unusual names and files larger than a chunk; killing the engine at every journal step and recovering; full disk; damaged chunk; cancelling in both directions.
- **On the Deck:** the checks above, then a full cycle with a small game on internal storage and on microSD.

## Left to the builder

Visual details, manifest and journal format, thread counts, event names and file layout.

## Still needed from the friend

Agreement to test, Deck model and storage size, internal or microSD, SteamOS version, and a small game to test with.
