---
worth: later
where: .github/workflows/test.yml
added: 2026-12-06
---
# E2E tests do not run in CI

The `test` workflow has no DotRush server, so the six E2E tests (rename preview and apply, the request channel, the
real wrapper) are skipped and only run when someone sets `DOTRUSH_E2E=1` locally. Running them needs a separate
workflow (scheduled or `workflow_dispatch`) that installs the pinned server first; while the pin is a commit, that is
a build from source, several minutes per run, unless the built server is cached keyed by the ref. Unknown that settles
it: whether a regression ever slips past the unit tests and is caught only by E2E. A CI runner is also the slower
machine `e2e-tests-run-several-servers-in-parallel.md` waits for.
