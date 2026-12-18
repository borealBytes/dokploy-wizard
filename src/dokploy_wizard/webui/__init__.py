"""The web installer (ADR 0039): the TUI's options, in a browser.

``SCREEN_SPECS`` in ``tui/plan.py`` is the single option surface; this package
renders it (``render``), collects it (``form``), serves it with worker lanes
(``server``), and publishes it through the vendored cf-pin gateway (``service``).
Page generation stays stdlib-only; the one runtime-dependency carve-out is the
ADR 0040 bundle lane (``core/bundle.py`` → pyzipper), reached from the server,
never from the renderer.
"""

from dokploy_wizard.webui.service import WebInstallerError, build_plan, run_web_installer

__all__ = ["WebInstallerError", "build_plan", "run_web_installer"]
