<p align="center"><img src="assets/banner.png" alt="ShrinkRay: shrink the games you're not playing, keep them on your Deck" width="100%"></p>

<p align="center">
<img src="https://img.shields.io/badge/status-early%20development-f0384f?style=flat-square" alt="Status: early development">
<img src="https://img.shields.io/badge/platform-Steam%20Deck-6a4be0?style=flat-square" alt="Platform: Steam Deck">
<img src="https://img.shields.io/badge/Decky%20Loader-plugin-6a4be0?style=flat-square" alt="Decky Loader plugin">
<a href="LICENSE"><img src="https://img.shields.io/badge/licence-BSD--3--Clause-1c1238?style=flat-square" alt="Licence: BSD-3-Clause"></a>
</p>

ShrinkRay is a [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader) plugin in development for the Steam Deck. It compresses installed games you aren't playing, then restores them when you want to play, without downloading them again.

> [!IMPORTANT]
> **ShrinkRay isn't ready for everyday use.** It works in our tests on computers, but it hasn't compressed a game on a real Steam Deck yet. If you want to help, use a game you can download again and follow the [test guide](https://github.com/mbaudran/decky-shrinkray/blob/engine/docs/test-guide.md).

<p align="center"><img src="assets/concept.png" alt="Concept image of the method picker on a Steam Deck" width="100%"><br><sub>Concept image with a made-up game, not a screenshot.</sub></p>

## What it will do

- **Work inside Steam:** compress or restore a game from its menu, or from the Decky panel.
- **Show the trade-off first:** test a sample of your game, then estimate space and time on your own Deck.
- **Check before deleting:** remove an original file only after its compressed copy has been verified.
- **Survive interruptions:** resume or undo a job after a crash or a dead battery.
- **Leave a way out:** keep a restore script beside your compressed games, in case the plugin is removed.

You'll need to restore a compressed game before playing it.

## Compression methods

Early estimates for a 50 GB game on an SSD. **They haven't been measured on a Deck.** Many games already ship compressed, so some will barely shrink.

| Method | Format | Space saved | Compress | Restore |
|---|---|---|---|---|
| Fast | LZ4 | 0–30% | 2–5 min | 1–3 min |
| **Balanced** (default) | Zstandard 3 | 0–45% | 3–6 min | 1–3 min |
| Strong | Zstandard 19 | 0–50% | 45–90 min | 1–3 min |
| Maximum | LZMA | 0–55% | 1–2 h | 3–8 min |

## How it will work

```mermaid
flowchart LR
  A[Pick a game] --> B[Test a sample]
  B --> C[Compress a chunk]
  C --> D{Copy verified?}
  D -- Yes --> E[Delete the originals]
  D -- No --> F[Keep the originals and stop]
  E --> G{More chunks?}
  G -- Yes --> C
  G -- No --> H[Game compressed]
```

## Will it touch my saves?

The aim is never to. Most games save outside their own folder, and ShrinkRay won't go there.

Some games save inside it. So ShrinkRay will only compress a file if Steam's own list says that it belongs to the game, and its contents are exactly what Steam installed. Saves, settings, mods and changed files don't match, and stay where they are.

This works in our tests on a computer. It still has to be tried on a real Deck with a game that saves in its own folder.

## Roadmap

- [x] Design and build plan
- [x] Test plugin
- [ ] **Test on a real Steam Deck (in progress)**
- [x] Compression engine (tested on computers only)
- [x] Decky panel and Steam menu (tested on computers only)
- [ ] Full test on internal storage and microSD
- [ ] First pre-release

The details are in the [design](docs/superpowers/specs/2026-12-22-game-compressor-design.md) and [build plan](docs/superpowers/plans/2026-12-22-shrinkray.md).

## Contributing

Ideas, bug reports and Deck testers are welcome. Start with [CONTRIBUTING.md](CONTRIBUTING.md).

## About this project

ShrinkRay is written with Claude, an AI model. The official Decky store doesn't accept plugins with LLM-based code, so ShrinkRay will be installed manually.

It isn't affiliated with Valve or the Decky Loader team. Steam and Steam Deck are trademarks of Valve Corporation.

Released under the [BSD-3-Clause licence](LICENSE).
