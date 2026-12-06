---
worth: later
where: .claude-plugin/marketplace.json
added: 2026-12-06
---
# Users install the plugin from the floating `main`

The marketplace points at `./plugins/dotrush` on `main`, and no release is tagged, so every push to `main` reaches
every user on their next update, and nobody can pin a known-good version. The `protect-main` ruleset (no force-push,
signed commits) narrows who can push but not what a bad push ships. A tag per `plugin.json` version, covered by a tag
ruleset, would give users something to pin. Unknown that settles it: whether Claude Code's marketplace can install a
plugin at a tag or commit; if it cannot, tags only help a manual checkout and this is a `no`.
