---
paths:
  - "plugins/dotrush/bin/**"
  - "plugins/dotrush/hooks/**"
  - "plugins/dotrush/.lsp.json"
  - "plugins/dotrush/scripts/dotrush-diagnostics.sh"
  - "plugins/dotrush/scripts/dotrush-pick-project.sh"
  - "plugins/dotrush/scripts/summarize-diagnostics.py"
  - "plugins/dotrush/skills/dotrush-diagnostics/**"
  - "plugins/dotrush/skills/dotrush-pick-project/**"
---
# Proxy, injection and the diagnostics mirror

- `lsp-proxy.py` is stdlib-only Python 3.
- The proxy's stdout is the LSP stream to Claude Code. Nothing but frames may reach it; installer and tool output is
  captured and logged. More than one thread writes frames: go through `write_to_client`.
- Never send DotRush `dotrush/reloadWorkspace` before `load-completed` exists in the session dir: it races the first
  project load (analysis never starts, or every diagnostic appears twice).
  Inject `workspace/didChangeConfiguration` first; it replaces the whole `roslyn` section.
- The proxy's startup injection (`startup_config_inject`) is what lets DotRush load anything: its first load
  waits for a `dotrush.roslyn` section, and Claude Code sends only the `.lsp.json` `settings`, which carry none.
  It goes right after the client's `initialize`, never before: DotRush drops a notification that precedes it, and
  handles `initialize` alone before the next message.
  Put a default roslyn section in `.lsp.json` instead and it arrives after the persisted target and replaces it.
- `load-completed` does not mean a project loaded. With no project chosen and no single solution or project in the
  workspace, DotRush's first load returns before it starts and sends nothing at all (issue #20), so the proxy writes
  `load-completed` at startup itself (`loads_nothing_unchosen` mirrors DotRush's search; keep it in step with
  `WorkspaceService.GetProjectOrSolutionFiles`). Without that, `dotrush-pick-project.sh` never sends its reload.
  That search runs in its own thread, never on the client pump: under a folder of large worktrees it can take most
  of a minute, and on the pump it held `initialized` and every request until it ended. DotRush then repeats the same
  walk inside `initialized` before it reads the next message, in full, so a request sent to it meanwhile times out:
  `RequestGate` answers requests itself while `no_project` is set, until `target.json` exists or a load starts.
  `projects-loaded` (`0` at proxy start) says whether anything loaded; readers treat a missing file as an older proxy.
- `load-completed` comes once per server, so it says nothing about a reload. The per-load signal is the end of
  DotRush's `$/progress` (it reports progress for workspace loads only): `workspace-loads` counts those, and
  `dotrush-pick-project.sh` waits on it. `projects-loaded` adds up across reloads; `last-load-projects`, written at
  that end, is what the last load loaded, so "is anything loaded" reads it first and falls back to `projects-loaded`.
- DotRush sends that progress only after its `window/workDoneProgress/create` succeeds, and Claude Code 2.1.319
  answers create with an error, so the proxy answers it itself (`answer_progress_create`) and does not forward the
  progress of a token it answered. Never forward that request to Claude Code again.
- `RequestGate` holds Claude Code's requests while a load runs and must never hold `initialize`, or a notification
  while nothing is held: DotRush may wait for one before it loads, and the request would then wait the full
  `HOLD_SECONDS`. Keep `HOLD_SECONDS` below Claude Code's 60 s request timeout.
- The injector holds its own write end of `inject.fifo` (`open_fifo_for_reading`) so it never reaches EOF between
  writers. Keep it: a reader that closes and reopens silently drops what a writer sends in between (no EPIPE for
  lines written before the close).
- A bad injected line is logged and skipped, never allowed to end the injector thread (every later injection would
  be lost silently).
- `responses/` in the session dir is the request channel's capability marker (created at proxy start, never
  recreated later), and `edits/` (the saved rename plans) is cleared on every proxy start.
- A request-channel id becomes a file name: only a lowercase uuid after `dotrush-cc:` is written; anything else is
  dropped and logged.
- A proxy that predates a session-dir file is still running for users until they restart Claude Code. A reader of
  a new file names that case (`older proxy`) instead of failing.
- Claude Code is shown only the errors and warnings of a publish (`FORWARDED_SEVERITIES`); `diagnostics.json`
  keeps every severity. A publish with nothing to drop is forwarded byte for byte. Claude Code filters no severity
  itself (2.1.286: every severity, 10 per file, 30 per turn), so dropping the filter brings back IDE-style noise.
- DotRush signals no end of analysis. `dotrush-diagnostics.sh solution` waits for the publish count to move, then
  for quiet, and exit 3 means nothing arrived, which includes a clean solution.
- Every FIFO writer checks the proxy's pid and opens with `O_NONBLOCK` and no `O_CREAT`: a plain `> "$FIFO"`
  blocks on a dead proxy, and before the injector starts it creates a regular file there.
- `bin/lsp-first.py` (the PreToolUse hook) must never block on its own failure: any error prints nothing, and a
  search it cannot record is let through, since a denied search with no record could never get through.
  It finds the session dir only through `dotrush-cli.sh session --dir` with `DOTRUSH_CLI_NO_BUILD` (a build would
  outlast the hook's 10 s). It reads `oldName` from a rename plan, so keep that key and the plan-id format in step
  with `WorkspaceEditApplier`; and when DotRush loaded nothing with nothing chosen it denies nothing and hints once.
- Tests: `InjectorTests`, `DiagnosticsTests`, `RequestGateTests` and `LspFirstHookTests` in `tests/test_profile_reports.py`; the channel end to end in
  `tests/DotRushCli.Tests/E2E`.
