# LUXUPT-128: unknown CLI mode exits 2 (181bbf6)

- **Heads-up for the release notes.** `python -m app.main <mode>` now exits 2 for a mode it does not
  know (it exited 0). There is no `validate` mode: a script calling it now fails visibly.
