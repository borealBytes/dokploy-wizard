"""First-class TUI front-end for the wizard (ADR 0035).

`tui.plan` and `tui.hints` are framework-free (no Textual import): they are
the env-builder model + the where-to-get-it copy that both the app and its
parity tests consume. `tui.app` is the Textual layer and imports textual at
module scope — the `tui` CLI subcommand imports it lazily so a wheel without
the extra fails with an install hint, not a traceback.
"""
