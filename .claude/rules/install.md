---
paths:
  - "plugins/dotrush/scripts/dotrush-install.sh"
  - "plugins/dotrush/scripts/install-dotrush.sh"
  - "plugins/dotrush/dotrush-version.json"
---
# Installing DotRush and its tools

- `dotrush-version.json` holds one ref for both components. Both are downloaded when that ref's release ships every
  bundle, otherwise both are built from source: a downloaded server never sits beside diagnostics built from source.
- A downloaded bundle must match a sha256: the pin's `sha256` entry, which belongs to the pin's ref only, or
  `DOTRUSH_SHA256_<COMPONENT>` beside a `DOTRUSH_REF` override. No hash means no download.
- A ref that is a commit builds from source on every first use (minutes). Move the pin to a release tag once one
  ships, and record why the pin is where it is in the plugin README.
- An install prepares the component beside its target and swaps it in whole under `<target>.lock`; a failure leaves
  the previous install running. Keep new steps inside the staged dir.
- A server named by `DOTRUSH_REAL_BIN` is never installed over.
- `dotnet` is found in one order everywhere: `DOTRUSH_DOTNET`, `PATH`, `DOTNET_ROOT`, then the standard install dirs
  (`DOTNET_DIRS` in `lsp-proxy.py`, `DOTRUSH_DOTNET_DIRS` in `dotrush-install.sh`; keep the two lists equal). The
  proxy puts a host found off `PATH` on `PATH` and in `DOTNET_ROOT` before the installer and the server run.
- `CLAUDE_PLUGIN_DATA` reaches the language server but not a skill's Bash commands, so every script goes through
  `dotrush_data_dir`, which derives the same dir from the plugin's install path. Never read the variable directly.
- `dotrush_lock` reclaims a dead holder's lock non-atomically; that is known and accepted
  (`docs/backlog/lock-reclaim-is-not-atomic.md`), not a review finding.
- Tests: `InstallTests` in `tests/test_profile_reports.py`.
