# Contributing to ShrinkRay

Thanks for helping. ShrinkRay is at an early stage, so ideas and testing are as useful as code.

## Ideas and bugs

[Open an issue](https://github.com/mbaudran/decky-shrinkray/issues/new/choose) and choose a form.

**Don't attach test reports to an issue.** They list your installed games and folders, and issues are public.

## Testing on a Steam Deck

Read the [tester guide](https://github.com/mbaudran/decky-shrinkray/blob/probe-v0.1.1/docs/probe-guide.md) first. Only use games whose progress you wouldn't mind losing.

## Code

Open an issue before starting anything large, because the design may still change after the first Deck test.

These rules protect people's games:

- Never delete an original file before its compressed copy has been verified.
- Never overwrite an existing file when restoring.
- Assume the plugin can be stopped at any moment.
- Don't request root access.
- Add tests for anything that touches files.

The interface is in `src/`. To work on it without a Deck:

```sh
npx pnpm@9 install
npx pnpm@9 dev        # shows it at http://127.0.0.1:5199 with made-up games
npx pnpm@9 test
npx pnpm@9 typecheck
npx pnpm@9 build
```

By contributing, you agree to release your work under the [BSD-3-Clause licence](LICENSE).
