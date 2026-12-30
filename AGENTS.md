# Agent instructions

## Commit messages

- Follow `commitlint.config.ts`. The subject is `type(scope?): description`. Use lowercase and the imperative, with no period.
- Keep the subject line, every body line and every footer line at 100 characters or fewer. CI fails `header-max-length`, `body-max-line-length` and `footer-max-line-length` on longer lines.
- Lint before the first push: `npx commitlint --from origin/main --to HEAD`.
- CI lints every commit on the PR. A bad message cannot be fixed without a force-push, and force-pushes are blocked. Get the message right before pushing.
- Never rewrite pushed history.

## Voice

- **Public copy follows [`voice.md`](voice.md).** Read it before you write or edit the README, docs, release announcements or a post,
  and run its checklist before you hand the text over.
  It decides how copy sounds,
  also where a personal style guide says otherwise.

## Dependencies

- This repo installs with vlt 1.10.1, not npm. `vlt-lock.json` is the lockfile.
- Install: `vlt ci && vlt build`. `vlt build` also sets up the husky hooks.
- Without a global vlt, write `npx -y vlt@1.10.1` for `vlt`.
- Add a package: `vlt install <name>` (`-D` for a dev dependency), then `vlt build`. Commit
  `package.json` and `vlt-lock.json`.
- `vlt.json` lists the workspaces, installs from registry.npmjs.org and turns vlt telemetry off.
  Keep all three.
- Do not add `workspaces` to the root `package.json`. The release job runs `npm version` in
  `packages/node`, and in an npm workspace that fails on a vlt `node_modules`.
- Never run `npm install`. It ignores `vlt-lock.json` and writes `package-lock.json`.
- The `modifiers` in `vlt.json` pin `typescript` to `^5.9.0` because `rollup-plugin-dts` crashes
  on TS7. Keep the workspace `typescript` ranges at `^5.9.0`.
- The `typecheck` scripts run TypeScript 7 through the alias `typescript7`. tsup and its `.d.ts`
  output stay on `typescript`.
- `vlt-lock.json` gets no Dependabot PRs.
