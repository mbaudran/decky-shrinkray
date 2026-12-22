# ShrinkRay

**Early development: there is nothing to install yet.**

ShrinkRay is a planned [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader) plugin for the Steam Deck. It will compress installed games you aren't playing, then restore them when you want to play, without downloading them again.

## What is planned

- "Compress…" and "Decompress…" in each game's menu, plus a Decky panel
- Four methods, from fast (LZ4) to maximum (LZMA), with savings and times estimated on your own Deck
- Originals deleted only after their compressed copy has been checked
- Files that look like saves or settings left where they are
- A way to restore games even if the plugin is removed

A compressed game has to be restored before you can play it.

## Status

The first step is testing how Steam reacts when a game's files are missing. The rest depends on that result.

- [Design](docs/superpowers/specs/2026-12-22-game-compressor-design.md)
- [Build plan](docs/superpowers/plans/2026-12-22-shrinkray.md)

## Good to know

This project is written with Claude, an AI model. The official Decky store doesn't accept plugins with LLM-based code, so ShrinkRay will be installed manually. It is not affiliated with Valve or the Decky Loader team.

## Licence

[BSD-3-Clause](LICENSE)
