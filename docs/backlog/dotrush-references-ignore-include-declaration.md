---
worth: yes
added: 2026-10-04
---
# DotRush: references ignore includeDeclaration

`textDocument/references` with `context.includeDeclaration: true` leaves the declaration out: an event with two
uses gives 2 locations where roslyn-language-server gives 3; `IsBusy` in ExpenseTracker gives 81 against 82.
Claude Code's findReferences then never shows where the symbol is declared. Seen at the `6cbf7c0` and `8a84077`
pins and on DotRush `main` at `5ecb8cf` (rechecked 2026-12-06). Cause: `ReferenceHandler.Handle` in
`src/DotRush.Roslyn.Server/Handlers/TextDocument/ReferenceHandler.cs` never reads `request.Context` and returns
only `FindReferencesAsync`'s uses. Reported as
[DotRush#231](https://github.com/JaneySprings/DotRush/issues/231). Recheck on every pin move; when fixed, add a
line to the plugin README's pin note.
