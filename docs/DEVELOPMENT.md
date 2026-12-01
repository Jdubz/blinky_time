# Development Guide - Blinky Time (tooling)

This guide covers the tooling in this repo: blinky-server, blinky-console and the test box scripts. Firmware development (platform code, `SETTINGS_VERSION`, config safety, the firmware review checklist) is in [blinky-firmware's DEVELOPMENT.md](https://github.com/Jdubz/blinky-firmware/blob/master/docs/DEVELOPMENT.md). Setup and tests for each part: [CONTRIBUTING.md](../CONTRIBUTING.md).

## First-time setup

Clone, then check out the one submodule, `corpus` (`git submodule update --init corpus`): blinky-server imports its scorers. There is no firmware submodule; blinky-server's release client and UF2 flash tool are its own (`blinky-server/hosttools/`). Then install the git hooks, once per clone:

```bash
./scripts/install-hooks.sh
```

It points `core.hooksPath` at `hooks/` and installs ruff at CI's pinned version (Astral's standalone binary, sha256-checked, in `~/.cache/blinky-tools/`; no venv). The hooks run `scripts/fast_checks.sh`, which mirrors CI's fast checks exactly, on just the changed files, so a lint or format failure never costs a CI round trip:

- **pre-commit**, on the staged files as staged (a snapshot of the index, so a partly staged file is checked as it will be committed), in well under a second:
  - ruff check and format for `blinky-server/` and `scripts/testbox/`, ruff check for `build-service/`;
  - shellcheck for `deploy/build-host/`;
  - the topology check;
  - blinky-console's lint-staged (eslint, prettier).
- **pre-push**, on everything each pushed branch changes, as pushed (a snapshot of the pushed commit's tree, so pushing a branch that isn't checked out checks that branch; a remote tip this clone lacks is diffed from the merge-base with `origin/master`), which also catches a commit made with `--no-verify`: the same checks, then mypy (where `blinky-server/venv` has it; the test box keeps no venvs, so CI runs it there) and the console's format, lint, typecheck and build. It also warns when the `.git` pack passes 500 MB. The snapshots live in a temporary directory, never `git stash` (shared by every worktree and session).

**One pin:** ruff's version lives only in `blinky-server/pyproject.toml` (`ruff==X`). CI installs that pin, and `scripts/fast_checks.sh --ruff-version` prints it for the hooks and the build-service job. To move to a new ruff, change the pin, rerun `install-hooks.sh`, and run `scripts/fast_checks.sh --all` to see whether the new version formats anything differently.

A missing tool is said on every run, never skipped silently: ruff is required, the others are noted. Bypass once with `--no-verify` (sparingly: every CI failure the hook would have caught is a wasted round trip). `cd blinky-console && npm install` also sets `core.hooksPath` (the console's old husky hooks are folded into `hooks/`).

## Flashing

Fleet devices get firmware only through `./scripts/deploy.sh --devices=<id|all|list>` (the latest stable release; CLAUDE.md, "Upload Safety"). A device on your own USB goes through blinky-firmware's `tools/deploy_local.py`.

---

## 🌐 Console + Server Development

The `blinky-console` (React/Vite SPA) and `blinky-server` (FastAPI fleet
manager) can run independently or together.

### Standalone console (WebSerial only)

```bash
cd blinky-console && npm run dev
```

Opens at `http://localhost:3000`. Talks WebSerial directly to plugged-in
devices. No server needed.

### Console + server together

```bash
# Terminal 1: server (port 8420)
cd blinky-server && ./venv/bin/python -m blinky_server

# Terminal 2: console (port 3000, proxies /api and /ws to :8420)
cd blinky-console && npm run dev
```

Console at `:3000` keeps HMR + WebSerial; `/api/*` and `/ws/*` requests
proxy through to the server. Edit either side without rebuilding. To proxy to
a blinky-server on another machine, set `BLINKY_DEV_PROXY_TARGET` in
`blinky-console/.env.local` (gitignored; template `.env.example`). Never commit
a real host: the repo is public.

### Production-style: server serves the SPA

```bash
cd blinky-console && npm run build       # outputs to ../blinky-server/web/
cd blinky-server && ./venv/bin/python -m blinky_server
```

Server at `http://localhost:8420` serves both the API and the SPA from
the same origin. Override the static dir location with the
`BLINKY_STATIC_DIR` env var if needed.
