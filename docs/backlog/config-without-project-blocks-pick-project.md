---
worth: yes
where: plugins/dotrush/bin/lsp-proxy.py:981
added: 2026-12-23
---
# A dotrush.config.json that names no project blocks pick-project

With a `dotrush.config.json` in the workspace, `startup_config_inject` returns before the search for a single
solution or project, whatever the file holds. When it has a `dotrush.roslyn` section without
`projectOrSolutionFiles` and the workspace has several projects, DotRush loads nothing and says nothing, so nobody
writes `load-completed`.

Reproduced on DotRush `596fbd1` with four projects and `{"dotrush":{"roslyn":{"dotnetSdkDirectory":null}}}`:

- `workspace/symbol` is held for 45 s, then answers `[]` instead of the "no C# project loaded" error;
- `dotrush-pick-project.sh apply` sends the configuration but not the reload, and exits 3 after 90 s with
  `still loading`. The project is not loaded, and `wait` cannot help. The choice is saved, so by the code a restart of
  Claude Code loads it (not run).

With `{}` in the file only the first symptom shows: DotRush is still waiting for a `roslyn` section, and the pick
supplies it. Without the file both work.

Likely fix: when the config names no `projectOrSolutionFiles`, inject nothing but still run
`complete_load_if_nothing_found`. The config can also sit next to the server binary, and DotRush reads it itself, so
check how it resolves relative paths and which of the two files wins. Surfaced reviewing PR #34.
