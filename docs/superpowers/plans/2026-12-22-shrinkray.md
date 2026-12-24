# ShrinkRay Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Decky Loader plugin that compresses installed Steam games and restores them before play, without risking game files or progress.

**Architecture:** A pure-Python engine (no Decky imports) does scanning, compressing, verifying, restoring and recovery. `main.py` wraps it in a job queue and Decky events. A TypeScript frontend adds the panel, method screen, game menu entry and launch interception. A throwaway probe plugin runs first, to prove Steam tolerates a game whose files are missing.

**Tech Stack:** Python 3.10+ standard library, pytest, TypeScript, React, `@decky/ui`, `@decky/api`, pnpm 9, command-line `zstd`, `lz4`, `xz`.

**Spec:** `docs/superpowers/specs/2026-12-22-game-compressor-design.md`

## Global Constraints

- Name: `ShrinkRay` in the UI, `decky-shrinkray` for the repo and `package.json`. Licence: BSD-3-Clause, with the plugin template's original licence kept at the bottom of `LICENSE`.
- `plugin.json`: `"api_version": 1`, `"flags": []`. Never `root`.
- Engine code imports only the standard library and never `decky`.
- Only compress a regular file of at least 1 MB (1,048,576 bytes) that is in Steam's own list of the game's files, with the same size **and the same SHA-1**. Leave everything else untouched: files that are not listed or differ, files Steam marks as user settings, symlinks, files with more than one hard link, and all folders. (Until 2026-12-24 the rule was the modification time, which an old save of 1 MB or more could pass.)
- Never delete an original until its compressed copy is flushed, decompressed, hash-checked and journaled.
- Never overwrite an existing file on restore. Stop and ask.
- Chunks are 512 MB of original data. Restores keep a 1 GB free-space margin, except when they turn back a compression that never finished: that has to work with the room the compression began with.
- Data lives in `<library>/steamapps/.shrinkray/<appid>/`.
- The engine must survive `SIGKILL` at any moment.
- UI words: "Compress", "Decompress", "Balanced (recommended)". Every estimate is shown with "~".

## Review Focus

1. **A game updates or changes between scan and deletion:** an original whose size or mtime changed is kept and the job stops. (Task 4)
2. **microSD card removed mid-job or absent at startup:** the job shows as unavailable, and nothing is treated as lost or cleaned up. (Tasks 6, 8)
3. **Drive fills up mid-job because of another download:** the job pauses with a clear message, and all data stays recoverable. (Tasks 4, 5)
4. **Game or library paths with spaces, quotes, accents or leading dashes:** handled as ordinary names. (Tasks 2, 3)
5. **Steam reinstalls files over a compressed game:** restore reports a conflict and leaves both copies. (Task 5)

## Order and safety model (amended 2026-12-23)

Tasks 2, 4, 5 and 6 do not depend on how Steam behaves, so they were built first. Steam's own file list can be read (settled 2026-12-24), so Task 3 chooses the files, and callers pass that choice to `pack`.

These rules bind Tasks 4 to 6:

- **Both jobs are repeatable loops over the manifest.** `pack` makes every chunk present and verified, then deletes originals. `unpack` makes every original present, then deletes chunks. Running either again after an interruption continues it. Undoing an interrupted pack is `unpack`; undoing an interrupted restore is `pack` on the existing manifest.
- **A chunk counts as good** only if its file exists and its latest journal event is `verified`. Append `dropped {chunk}` *before* deleting or replacing a chunk, so an old `verified` can never vouch for a new file.
- **An original is deleted** only when every chunk holding a piece of it is good and its size and mtime still match the manifest. So a file that is missing from the game must be recoverable from good chunks; if it isn't, stop with an error and delete nothing.
- **Order for power loss:** data file `fsync`, folder `fsync`, journal `fsync`, and only then the deletion.
- **One worker per game:** a non-blocking `flock` on a lock file in the game's store, held for the whole job; a second worker gets `Busy`. It must work between the plugin and `restore.sh`.
- **Temporary files have unique names.** A killed parent can leave a compressor running for a moment. Leftover temporary files are removed at the start of a job.
- **The manifest holds the install folder's name, not a full path,** because a microSD card can be mounted elsewhere. Paths read from a manifest are checked: relative, no `..`, and no symlinked folder on the way.
- **The store is removed in one step:** rename it to a trash name, then delete it, so a half-deleted store is never mistaken for a real one. `clean_trash(library)` deletes leftover trash at startup.
- **Size and mtime are not proof.** Before either job gives up a good chunk or deletes an original, files that are there and have a piece in a good chunk are hashed.
- **Pausing and stopping** (`control.py`): `progress` is called on the job's own thread about every 1 MB. The caller pauses a job by blocking inside it. `should_stop` is asked at the same pace; the unfinished chunk or file is thrown away.
- **The restore kit** lives in `<store>/restore-kit/` (`RESTORE_KIT` in `store.py`). It is written after `started` and before the first deletion, and again by `continue_pack`. It never counts as game data.
- **Errors:** every public function raises only `EngineError`s for what goes wrong outside the code. `SourceChanged(path, reason)` with a `ChangeReason`; `NoSpace(needed, free)`, both `None` when unknown; `Damaged`, whose `__cause__` is the tool's error if there is one (`ToolFailed.killed`: try again); `ToolMissing` for a tool that can't be run; `DriveError` for other `OSError`s, with the original as `__cause__`. `LibraryMissing` and `NoSpace` come first.

## Files

| File | Responsibility |
|---|---|
| `probe/` | Throwaway test plugin. Deleted after Task 1's results are recorded. |
| `py_modules/shrinkray_engine/methods.py` | Method table, tool lookup, compress/decompress streams |
| `py_modules/shrinkray_engine/scan.py`, `depot.py`, `vdf.py` | Finding games and choosing their files; Steam's file lists; Steam's text format |
| `py_modules/shrinkray_engine/store.py` | Manifest and journal on disk |
| `py_modules/shrinkray_engine/manifest.py`, `paths.py` | Manifest checks; the game's folder and paths |
| `py_modules/shrinkray_engine/model.py` | `Game`, `FileEntry` and the shared errors |
| `py_modules/shrinkray_engine/control.py` | How a caller follows, pauses and stops a job |
| `py_modules/shrinkray_engine/space.py` | Free space a restore needs |
| `py_modules/shrinkray_engine/pack.py` | Compressing |
| `py_modules/shrinkray_engine/unpack.py` | Restoring |
| `py_modules/shrinkray_engine/recover.py` | State after interruption, undo, discarding an archive |
| `py_modules/shrinkray_engine/estimate.py` | Sampling and estimates |
| `py_modules/shrinkray_engine/kit.py`, `restore_cli.py` | The restore kit; the standalone restore it holds |
| `py_modules/shrinkray_service.py`, `shrinkray_messages.py`, `main.py` | Game list and job queue; what the user reads; Decky wrapper |
| `src/index.tsx`, `src/api.ts`, `src/Panel.tsx`, `src/MethodModal.tsx` | UI |
| `src/steam.ts`, `src/menuPatch.tsx` | Update setting, launch interception, menu entry |
| `tests/` | pytest suite with a fake Steam library |

---

### Task 1: Probe plugin and Deck test (gate)

**Files:** Create `probe/` from the Decky template, and `docs/probe-results.md`.

**Produces:** a pass/fail answer for each check. Tasks 2–10 do not start until these are recorded.

- [ ] **Step 1:** Backend methods in `probe/main.py`: `list_games() -> list[dict]` (appid, name, size, last_updated); `move_aside(appid: int) -> dict` renames eligible files (Global Constraints rule) into `.shrinkray-probe/<appid>/` in the same library; `put_back(appid: int) -> dict` reverses it and refuses to overwrite; `environment() -> dict` returns SteamOS version, `shutil.which` for `zstd`, `lz4`, `xz`, `python3`, and which moved or kept files were newer than `LastUpdated`. Only renames: nothing is compressed or deleted.
- [ ] **Step 2:** pytest for `move_aside` then `put_back` on a fake library: the tree is identical afterwards, a 2 MB file newer than `LastUpdated` never moves, and a conflicting file is not overwritten.
- [ ] **Step 3:** Panel: game picker, "Move aside", "Put back", "Update only on launch" toggle (`SteamClient.Apps.SetAppAutoUpdateBehavior(appid, 1)`), "Block launch" toggle (`RegisterForGameActionStart` then `CancelGameAction`), and a copyable log of game actions and download events with timestamps.
- [ ] **Step 4:** Build the zip and check that its layout matches the template README.
- [ ] **Step 5:** Write `docs/probe-guide.md` for the tester: back up saves first, install the zip, then run the spec's seven checks, with what to send back.
- [ ] **Step 6:** Tester runs it. Record results in `docs/probe-results.md`.
- [ ] **Step 7: Decision.** Steam leaves the game alone: continue. It doesn't: stop and bring the "appears uninstalled" fallback to the user. Tools missing: Task 2 also bundles static builds, with sources and checksums listed.

### Task 2: Compression methods

**Files:** Create `methods.py`, `tests/test_methods.py`, `pyproject.toml`.

**Produces:** `Method(id: str, label: str, tool: str, level: int, ext: str)`; `METHODS: dict[str, Method]` with ids `fast` (lz4 1), `balanced` (zstd 3), `strong` (zstd 19), `maximum` (xz 6); `find_tool(name: str, bin_dir: Path | None) -> Path` raising `ToolMissing`; `compress(method, pieces: Iterable[bytes], dest: Path, bin_dir, on_wait) -> int`, where `on_wait` is called a few times per second while the tool is busy and takes no input; `decompress(method, src: Path, bin_dir) -> Iterator[bytes]`; both raise `ToolFailed`.

- [ ] **Step 1: Failing tests:** for each method, 5 MB of mixed data round-trips exactly, including to a path named `-a "b" é.chunk`; a chunk with one byte flipped or truncated raises `ToolFailed` or yields different data; a missing tool raises `ToolMissing`.
- [ ] **Step 2:** Implement with `subprocess` pipes, list arguments (no shell), all threads, `nice` 10, and `LD_LIBRARY_PATH` removed from the child environment, because Decky is a PyInstaller build. Also remove `ZSTD_CLEVEL`, `ZSTD_NBTHREADS`, `XZ_OPT` and `XZ_DEFAULTS`, which would change the settings. `compress` flushes `dest` to disk and returns its size. Closing the `decompress` iterator early must not leave a process behind. Drain stderr so a full pipe cannot deadlock.
- [ ] **Step 3:** `pytest tests/test_methods.py -v` passes. Commit.

### Task 3: Scanning

**Files:** Create `vdf.py`, `depot.py`, `scan.py`, `tests/test_depot.py`, `tests/test_scan.py`. Modify `model.py`, `pack.py`, `estimate.py`.

**Produces:**
- `find_libraries(steam_root: Path) -> list[Path]`; `find_games(library: Path) -> list[Game]`. `Game` gains `state_flags: int` and `depots: tuple[tuple[int, int], ...]` (depot id, manifest id), with defaults so that existing callers keep working.
- `read_depot_list(path: Path) -> list[DepotFile]` in `depot.py`, with `DepotFile(path: str, size: int, sha1: str, flags: int)`, raising `DepotListUnreadable`.
- `candidate_files(game: Game, steam_root: Path) -> Candidates`, with `files: list[FileEntry]` sorted by path and `missing_lists: list[int]`, the depots whose list isn't there or can't be read. It only looks at names and sizes, so it is fast and is what `estimate` gets.
- `check_files(game, files, progress, should_stop) -> list[FileEntry] | None`: reads every candidate and returns those whose SHA-1 is the one Steam lists, `None` when stopped. Its result is what `pack` gets.
- `FileEntry` gains what is needed to carry the expected SHA-1s and to notice a file that was touched after the check, with defaults.

Steam's list: `<steam_root>/depotcache/<depot id>_<manifest id>.manifest`, also looked for in the library's own `depotcache`. The ids are in `InstalledDepots` of the game's `appmanifest_<appid>.acf`. The file is a row of blocks, each a little-endian uint32 magic, a uint32 length and that many bytes: 0x71F617D0 payload, 0x1F4812BE metadata, 0x1B81B817 signature, and 0x32C415AB, which ends the file and has no length. The first two are protobuf. Payload: repeated field 1, a file, with 1 path (backslashes), 2 size, 3 flags, 4 SHA-1 of the lowercase path, 5 SHA-1 of the whole content, 6 its chunks. Metadata: 1 depot id, 2 manifest id, 4 whether the names are encrypted. Flags: 1 and 2 user settings, 64 folder, 512 symlink.

Decisions:
- A file that doesn't match is left out, never an error. The rest of the game is still compressed.
- A file is chosen if any installed depot lists it with that size and SHA-1, and no installed depot marks that path as user settings.
- Paths are compared without regard to case, because Steam can put files of two depots in one folder with another spelling. If two files on the drive differ only by case, both are left out.
- A list that is missing, encrypted, damaged, or of another depot or manifest than its name says counts as missing. Its files are left alone, and the caller can say so.
- The SHA-1 is checked before `pack` begins, in a pass of its own. `pack` refuses a file that was touched since then, by size, mtime, ctime and inode. `estimate` adds the time of that pass.
- Everything read from Steam's files is untrusted: sizes, paths and counts are checked, and nothing outside the game's folder is ever opened.

- [ ] **Step 1: Failing tests:** `libraryfolders.vdf` and app manifests with quoted names and accents parse; Proton, Steam Linux Runtime and Steamworks Shared are excluded; an `installdir` that escapes `steamapps/common` is rejected; a made-up depot list with every field parses, and one cut off at any byte or with a wrong length, id or type is `DepotListUnreadable`, never another error; 1,048,575 bytes excluded and 1,048,576 included; an unlisted save of 5 MB, older than every game file, is left alone; a listed file that a save overwrote with the same size and mtime is left alone; user settings, symlinks and hard links are excluded; two depots, one of them without a list; the same path in two depots; another spelling of a folder; names outside UTF-8; stopping and pausing the check; a file touched between the check and `pack`; a library on exFAT or NTFS is refused with a clear message, because those keep file times too coarsely; a full round trip from Steam's files through `pack` and `unpack` leaves every byte as it was.
- [ ] **Step 2:** Implement.
- [ ] **Step 3:** Tests pass. Commit.

### Task 4: Compressing

**Files:** Create `model.py`, `store.py`, `pack.py`, `tests/conftest.py`, `tests/test_store.py`, `tests/test_pack.py`.

**Consumes:** Task 2.

**Produces:** in `model.py`, `Game(appid: int, name: str, library: Path, install_dir: Path, last_updated: int, size: int)`, `FileEntry(path: str, size: int, mode: int, mtime_ns: int)` and the errors, all under one base `EngineError`; `store_dir(game: Game) -> Path`; fixture `fake_game(files: dict[str, tuple[bytes, int]]) -> Game` with a helper that lists its files as `FileEntry`; `Store(game_dir: Path)` with `lock()` (a context manager raising `Busy`),  `write_manifest`, `read_manifest`, `append(event: dict)` (one JSON line, then `fsync`), `events() -> list[dict]` (ignores a torn last line); manifest `{"version": 1, "appid", "name", "install_dir", "method", "files": [{"path", "size", "mode", "mtime_ns", "pieces": [{"chunk", "offset", "length"}]}]}`, written atomically with all pieces planned; hashes are stored in the journal's `verified` events; `pack(game, files: list[FileEntry], method, bin_dir, progress: Callable[[int, int], None], should_stop: Callable[[], bool], chunk_size=512*1024*1024, expected_ratio: float = 1.0) -> PackResult(completed: bool, original_bytes: int, compressed_bytes: int)`; `continue_pack(game, bin_dir, progress, should_stop) -> PackResult`, the same loop over an existing manifest; errors `SourceChanged(path, reason)`, `NoSpace(needed, free)`, `AlreadyPacked` (a store exists), `Damaged(chunk: str)`, `Busy`, `DriveError`.

Before starting, `pack` raises `NoSpace` unless free space is at least the larger of one chunk and `expected_ratio` times the largest file.

Chunks hold the pieces' bytes back to back, so no tar is needed. Journal events in order: `started {job: "pack"}`, `verified {chunk, piece_hashes, compressed_size}`, `done {job: "pack"}`; plus `dropped {chunk}` as described above. Deleted and restored files are not journaled, because the drive shows them; an old journal with `deleted` or `restored` events is still read.

- [ ] **Step 1: Failing tests** with a 1 MB chunk size: after `pack`, eligible originals are gone and protected files are byte-identical; a 3.5 MB file spans several chunks and is deleted only after its last piece is `verified`; a decompressor returning wrong bytes leaves every original in place; a file modified after scanning raises `SourceChanged` and is kept; `ENOSPC` raises `NoSpace` with all data still present; `should_stop` stops within about 1 MB of work and leaves nothing of the unfinished chunk; folders remain; `continue_pack` finishes a stopped pack; a chunk with an old `verified` followed by `dropped` is not trusted; a second worker gets `Busy`; a torn last journal line is ignored and the next append is still readable; manifest paths that are absolute, contain `..`, or pass through a symlink are refused.
- [ ] **Step 2:** Implement: write chunk to a temporary name, `fsync` file and folder, rename, decompress and compare hashes, journal `verified`, recheck the file, delete.
- [ ] **Step 3:** Tests pass. Commit.

### Task 5: Restoring

**Files:** Create `unpack.py`, `tests/test_unpack.py`.

**Produces:** `space_needed(store: Store) -> int` (in `space.py`), which after a finished compression is original minus compressed size, plus the larger of 512 MB and the compressed size of the largest file, plus 1 GB, and otherwise what is in use at the fullest moment of turning back, last chunk first; `unpack(game, bin_dir, progress, should_stop, on_kept) -> bool`, false when stopped early; errors `Conflict(paths: list[str])`, `Damaged(chunk: str)`, `NoSpace`.

- [ ] **Step 1: Failing tests:** pack then unpack gives identical bytes, modes and mtimes for all four methods; a different file at a target path raises `Conflict`, and both copies survive; an identical file there is accepted; a damaged chunk raises `Damaged`, keeps every chunk, and names it; `ENOSPC` keeps every unrestored chunk; the `.shrinkray/<appid>` folder is gone after success; a stopped restore continues when run again; unpacking a half-finished pack gives back the original tree without touching originals that were never deleted; a file that is missing from the game and not covered by good chunks raises `Damaged` and deletes nothing; a parent folder replaced by a symlink raises `Conflict`.
- [ ] **Step 2:** Implement: write to `<name>.shrinkray-part`, verify hashes, set mode and mtime, `fsync`, publish with `os.link` then unlink the part file so an existing file can't be replaced (fall back to an exists check and rename where links are unsupported), and delete a chunk (after journaling `dropped`) only when every file using it is restored. Journal `started` and `done` with `job: "unpack"`, and `kept {path}` for a changed file whose original can no longer be given back.
- [ ] **Step 3:** Tests pass. Commit.

### Task 6: Recovery and undo

**Files:** Create `recover.py`, `tests/test_recover.py`.

**Produces:** `State` enum `NONE, PACKING, PACKED, RESTORING, UNAVAILABLE`; `inspect(game_dir: Path) -> State`; `resume(game, bin_dir, progress, should_stop) -> bool`; `undo(game, bin_dir, progress, should_stop) -> bool`, which returns an interrupted compression to normal and an interrupted restore to compressed; `discard_archive(game)`, which deletes the store whatever its state and can destroy the only copy, so only a confirmed user action may call it; `clean_trash(library)`.

- [ ] **Step 1: Failing tests:** run pack and unpack in a child process that sends itself `SIGKILL` before and after every journal append, rename and delete; after each kill, `resume` and `undo` both reach a correct end state with no byte lost. Do the killing by wrapping `os` calls and `Store.append` from the test, not with hooks in the engine. Also kill once *during* a resume and an undo, then recover again. A torn journal line is tolerated. A missing library gives `UNAVAILABLE` and touches nothing.
- [ ] **Step 2:** Implement by comparing the journal with what is on disk. Discard unverified chunks. Never delete an original without a `verified` event for all its pieces.
- [ ] **Step 3:** Tests pass. Commit.

### Task 7: Estimates and standalone restore

Two parts, built and reviewed one after the other.

#### Part A: Estimates

**Files:** Create `estimate.py`, `tests/test_estimate.py`.

**Produces:** `Estimate(method: str, saved_bytes: int, compress_seconds: int, restore_seconds: int)`; `estimate(game, files, bin_dir, progress, should_stop, sample_bytes=256*1024*1024, slow_sample_bytes=32*1024*1024) -> list[Estimate] | None`, in the order of `METHODS`, `None` when stopped; `worth_it(estimates, total) -> bool`, false when the best saving is under 5% of `total`.

Decisions:
- `files` is the list that `pack` would get, because choosing files is Task 3. Files that are not in it never count as saved. `total` is the size of the whole game.
- Samples are 4 MB blocks spread over the files by size, the same ones on every call for the same files. The slow methods (`strong`, `maximum`) get a smaller sample, also spread over the whole game.
- The time follows what the jobs really do: compressing reads, compresses and writes, then reads back, decompresses and compares. Restoring reads, decompresses and writes. Steps that run at the same time take as long as the slowest one; steps that follow each other add up.
- A small sample keeps fewer threads busy than a 512 MB chunk does (xz and zstd split their work into blocks). The estimate corrects for that.
- Drive speed is measured on the game's own drive, without being fooled by files that are still in memory. The write test uses a small temporary file that is always removed, also after a kill (at the next estimate or job), and never fills a nearly full drive: without room for it, the estimate goes on with a careful guess.
- An estimate changes nothing else: no store, no journal, and the game's files are only read. It may run while no job runs for that game; otherwise `Busy`.
- About 20 seconds on a Deck for all four methods.

- [ ] **Step 1: Failing tests:** random data gives under 5% savings and `worth_it` false; repetitive data gives over 50%; protected files count as unsaved; a game smaller than the sample works, and so does an empty list; compressible files are not hidden by one huge incompressible file, nor the other way round; stopping returns `None` and leaves nothing behind; a killed estimate leaves nothing that a later job trips over; a drive without room for the write test still gives estimates; a file that vanishes or changes meanwhile gives an `EngineError`.
- [ ] **Step 2:** Implement. Compare the estimates with real `pack` and `unpack` runs on at least 1 GB of mixed data on this computer, and write both down in the report. Aim: savings within 5 percentage points, times within a factor of 1.5.
- [ ] **Step 3:** Tests pass. Commit.

#### Part B: Restore kit

**Files:** Create `kit.py`, `restore_cli.py`, `tests/test_restore_kit.py`. Modify `pack.py`.

**Produces:** `install_restore_kit(store, bin_dir)` in `kit.py`, called by `pack` and `continue_pack` after `started` and before the first deletion, which writes `restore.sh`, the engine files, any bundled tools and `README.txt` into `<store>/restore-kit/`. A kit that is already complete and the same is left alone.

Decisions:
- `restore.sh` finds its game from its own place on the drive, so it works on a card mounted elsewhere, with the plugin and Decky gone. It uses the system's `python3`, runs with a clean environment, and writes nothing into the kit.
- The restore deletes the store, and with it the kit that is running. Everything it needs is loaded before the work begins, and the shell script does not read on from a deleted file.
- It restores whatever state the game is in: compressed, half compressed or half restored. It takes the same lock as the plugin.
- It first says which game it will restore, and how much free space it needs and has, then shows progress. Ctrl+C stops it safely, and running it again continues.
- Every `EngineError` ends in a plain sentence that says what to do next, without a traceback, and an exit status other than 0. Files that were kept are listed.
- The kit is flushed before any original is deleted. A kill at any moment, also while an old kit is replaced, leaves the game restorable by the plugin.
- The kit is written under a temporary name in the store and then renamed, so a kit with its real name is whole. `pack` asks for the kit's room on top of a chunk's.
- It holds only the tool that the game's method needs. On a drive mounted `noexec`, that tool is copied to a temporary folder on the system's drive for as long as the restore takes.
- Without a terminal, as after a double click, `restore.sh` opens itself in Konsole. In a terminal it waits for Enter before it starts. It refuses to run as root, which would own the restored files.
- `README.txt` says in plain words what the folder is, not to delete it, and how to run the script from Desktop Mode.

- [ ] **Step 1: Failing tests:** `restore.sh` restores a packed game byte for byte in an empty environment, with the repository's engine not importable, from a library that was moved to a path with spaces, quotes and accents; the same for a half compressed and a half restored game; a bundled tool is used when the system has none; a conflict, a damaged chunk, a full drive, a busy game and a missing `python3` each give their sentence; Ctrl+C then a second run finishes; `pack` killed at every step of writing the kit can be continued and undone; the kit is on the drive before the first original is deleted.
- [ ] **Step 2:** Implement.
- [ ] **Step 3:** Tests pass. Commit.

### Task 8: Backend service

**Files:** Create `py_modules/shrinkray_service.py` (the queue and the game list), `py_modules/shrinkray_messages.py` (what the user reads), `main.py`, `plugin.json`, `package.json`, `tests/test_service.py`, `tests/test_main.py`. The service never imports `decky`: `main.py` hands it the folders, a logger and a function that sends events.

**Produces**, callable from the frontend (every answer is `{ok: true, ...}` or `{ok: false, message}`, never an exception):

| Call | What it does |
|---|---|
| `list_games()` | Every game with `appid`, `name`, `size`, `state`, `saved_bytes`, `method`, `can_compress`, `can_restore`, `reason`, `restore_needs`, `free`; leftovers; the current job and the queue |
| `get_estimates(appid)`, `cancel_estimates()` | The estimates, `worth_it`, the free space now, what a restore will need, and how many depots had no list |
| `compress(appid, method)`, `decompress(appid)`, `resume(appid)`, `undo(appid)` | Put a job in the queue |
| `cancel(appid)` | Takes a job out of the queue, or stops it and turns it back |
| `delete_archive(appid, library)` | For a leftover, a `Conflict`, a `Damaged` or an updated game. `library` says which copy, as one app id can have several. The interface confirms first |
| `forget_game(appid)` | Removes the settings' memory of a game that isn't found, never anything on a drive. The interface confirms first |
| `set_running_games(appids)` | Which games run now |
| `get_update_mode(appid)`, `save_update_mode(appid, mode)`, `clear_update_mode(appid)` | The user's own update setting, kept until the game is restored |

Events: `job_progress {appid, name, kind, step, done, total, seconds_left, state, paused_by}`, at most 4 per second; `job_finished {appid, name, kind, ok, message}`; `library_changed {}`.

Game states: `normal`, `queued`, `working`, `paused`, `compressed`, `interrupted`, `leftover`, `damaged`, `blocked` (the archive is fine, but can't be used now), `unavailable`.

Decisions:
- **One worker thread, one job at a time.** A job is: check that it is allowed, `check_files`, `pack`; or `unpack`. `expected_ratio` comes from the last estimate for that game and method, with some room to spare.
- **Pausing** blocks inside `progress`, for as long as a game runs or an estimate is being made. A job for the game that is running is refused.
- **Cancelling** a compression restores the game, also when the check has only just begun; cancelling a restore compresses it again. A turn-back can't be cancelled, only paused.
- **When Decky stops the plugin,** the job stops where it is and is not turned back. `_unload` returns within 2 seconds. At the next start it is listed as `interrupted`, and nothing starts by itself. Leftover trash is cleaned.
- **Steam's state** is read again from the app manifest when a job starts, after the check, and about every 5 seconds during a job. Compressing needs `StateFlags` to be exactly 4. Restoring is only refused while Steam is working on the game: any of 0x100 (update running), 0x400 (started), 0x800 (uninstalling), 0x10000, 0x20000 (validating), 0x80000, 0x100000 (downloading), 0x200000 (staging), 0x400000 (committing). If that begins during a job, the job stops where it is, is listed as `interrupted`, and says why.
- **An update of a compressed game.** The depots and manifest ids are remembered when compressing begins, in the plugin's settings and not in the archive. If they are different later, the archive holds an older version. The game is then not restored by itself: the user chooses between restoring, followed by Steam's "Verify integrity of game files", and deleting the archive and letting Steam verify. The answer explains both.
- **A missing drive.** The settings keep the name and library of every compressed game, so a game on a card that is not there is listed as `unavailable`. Nothing is cleaned up for it. The settings are only a memory: what is on the drive always decides, and damaged or missing settings never block a restore.
- **A game that shares its install folder** with another installed game is refused.
- **Messages** are plain short English that says what happened, whether anything was lost, and what to do. Every `EngineError` has one. Do not promise that trying again helps when `Damaged` lists more than one chunk. Unexpected errors are logged with their traceback and shown as one general sentence.
- Settings are written to a temporary file, flushed and renamed.

- [ ] **Step 1: Failing tests,** on a made-up Steam folder with the real engine: two requests run one after the other; a running game pauses the job within about 1 MB of work and it goes on afterwards; cancelling at every step, from the queue to the last chunk; stopping the plugin during every step, then a new service lists the job as interrupted and can resume and undo it; every refusal with its reason; an update that begins during a job; a compressed game with other manifest ids; an uninstalled game becomes a leftover, and `delete_archive` is refused for a normal compressed game; a library that goes away and comes back; damaged settings; a shared install folder; every `EngineError` class has a message, checked by listing the subclasses; an unexpected error doesn't end the worker; events are limited and the last one always arrives.
- [ ] **Step 2:** Implement.
- [ ] **Step 3:** `tests/test_main.py` runs `main.py` with a stand-in `decky` module. Tests pass. Commit.

### Task 9: Interface and Steam integration

**Files:** Create `src/index.tsx`, `src/api.ts` (typed calls and events, matching Task 8 exactly), `src/state.ts` (what the interface knows, outside any component), `src/steam.ts` (everything that touches the Steam client), `src/Panel.tsx`, `src/MethodModal.tsx`, `src/dialogs.tsx`, `src/menuPatch.tsx`, `src/format.ts`, their tests in `src/tests/`, `rollup.config.js`, `tsconfig.json`, `pnpm-lock.yaml`. Extend `package.json`.

Decisions:
- **State lives outside the components.** Steam destroys and recreates the panel when a dropdown or dialog opens. `state.ts` holds the list, the job and the queue, reloads on `library_changed`, and components subscribe to it.
- **Panel,** from top to bottom: the current job (step, progress, time left, why it is paused, Cancel) and the queue; games that need a decision (`interrupted`, `damaged`, `blocked`, `updated`, leftovers) with their `reason` and only the buttons whose `can_*` is true; compressed games with the space saved; installed games by size; the total saved. A long list is shown in parts. While any game is compressed, a note says: restore your games before you remove ShrinkRay.
- **Method screen** as sketched in the spec: opens at once with a loading state, Balanced is chosen, shows what a restore will need, `worth_it` and `missing_lists`. Closing it calls `cancel_estimates`.
- **The updated choice** (`choice: "updated"`) is a dialog with both ways and Cancel. Deleting and forgetting always ask first, and say what is lost.
- **Launches.** The listener decides at once, from memory, and cancels before anything else, because asking the backend is slower than the launch. The app ids whose files are not all there are also kept in `localStorage`, for the seconds before the first list arrives. Stopped: `compressed`, `interrupted`, `damaged`, `blocked`, `working`, `paused`, and `queued` unless the game is still whole. Then a dialog offers what is possible. Nothing starts by itself afterwards.
- **Running games** are sent as a whole list, at the start and at every change. If Steam can't tell, that is logged and an empty list is sent, so that jobs don't wait for ever.
- **Update setting.** Before compressing: read it, `save_update_mode`, then set "only on launch" (1) and read it back. If it can't be read or saved, it isn't changed and the user is told. After a job that leaves the game `normal`: `get_update_mode`, set it, read it back, `clear_update_mode`. This is also done at the start for a game that became `normal` while the interface was away.
- **Downloads.** `RegisterForDownloadItems` really sends `[{remote_client_id, item_data: []}]`. Both that and the documented shape are read. If a game whose files are not all there is in the queue, it is removed once with a notification. If it comes back, it is left alone, so the plugin never fights with Steam or the user.
- **Menu entry** before "Properties…", following the approach in SteamGridDB's plugin but written fresh, because its licence differs from ours. If the menu can't be found, that is logged and the panel does everything.
- **Failure.** Every Steam call can be missing or throw. Each is wrapped, logged and never breaks the panel. Every patch and listener is removed in `onDismount`.
- **Names and reasons** are shown as text, never as HTML.

- [ ] **Step 1: Failing tests** for `state.ts`, `steam.ts` and `format.ts` with stand-ins for `SteamClient` and `@decky/api`: which states stop a launch, and that the cancel comes before any await; both download shapes; removal only once; the update setting in every order, with each call failing; running games; listeners all removed; a Steam call that is missing.
- [ ] **Step 2:** Implement those three and `api.ts`.
- [ ] **Step 3:** Panel, method screen, dialogs and menu entry. A development page, not in the package, shows them in a browser with made-up games in every state.
- [ ] **Step 4:** `tsc --noEmit`, the tests and the build pass. Check every state on the development page. Commit.

### Task 10: Package and test on the Deck

**Files:** Create `README.md`, `LICENSE`, `.github/workflows/ci.yml`, `docs/deck-checklist.md`. Delete `probe/`.

- [ ] **Step 1:** README: what it does, screenshots, manual install, how saves are protected, how to restore without the plugin, known risks, and that it was written with Claude.
- [ ] **Step 2:** CI runs pytest, type check and build, and attaches the plugin zip to tagged releases.
- [ ] **Step 3:** Deck checklist: full cycle on internal storage and microSD; force a power-off mid-compress and mid-restore; progress intact in one game with in-folder saves and one using Steam Cloud; launch interception; pause while playing; compare estimates with real times.
- [ ] **Step 4:** Tester completes the checklist. Fix what fails. Only then tag `v0.1.0`, marked as a pre-release.
