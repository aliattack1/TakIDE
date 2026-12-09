"""main entry point: ft.run main with headless-safe wiring."""
from __future__ import annotations

import asyncio
from pathlib import Path

import flet as ft

from takide import __version__
from takide.app_context import AppContext
from takide.core.events import EV_TERMUX_STATE, bus
from takide.core.platform import is_android
from takide.integrations.termux import TermuxBridge
from takide.integrations.vsix import ExtensionManager
from takide.ui.shell import TakUI

ROOT = Path(__file__).parent


async def app_main(page: ft.Page):
    ctx = AppContext(ROOT / "app_docs", ROOT / "assets")
    ctx.page = page
    page.title = f"TakIDE {__version__}"

    # services: URL launcher (opens the Monaco editor page in-app) and
    # storage paths (real app documents dir on Android)
    ctx.url_launcher = ft.UrlLauncher()
    page.services.append(ctx.url_launcher)
    storage = ft.StoragePaths()
    page.services.append(storage)
    try:
        docs_dir = await storage.get_application_documents_directory()
        if docs_dir:
            ctx.docs_dir = Path(docs_dir)
            # pin project storage to the app documents dir — the one
            # app-scoped anchor flet actually resolves on device (HOME
            # is /data in the app process; deriving from it EPERMs)
            from takide.core.platform import set_workspace_root
            set_workspace_root(ctx.docs_dir / "projects")
            from takide.core.settings import Settings
            ctx.settings = Settings(ctx.docs_dir / "takide_settings.json")
            ctx.termux = TermuxBridge(
                port=int(ctx.settings.get("termux.bridge_port", 9099)),
                on_log=ctx.log)
            ctx.extensions = ExtensionManager(
                ctx.docs_dir / "takide" / "extensions", on_log=ctx.log)
    except Exception:
        pass

    # start loopback HTTP server (editor page + JSON API)
    port = ctx.start_server(0)
    ctx.status(f"http://127.0.0.1:{port} ready")

    ui = TakUI(ctx)
    page.add(ui.build())
    ui.on_mount(page)
    page.on_close = lambda e: ctx.shutdown()
    bus.publish(EV_TERMUX_STATE, available=ctx.termux.available)


def main() -> None:
    ft.run(app_main, assets_dir=str(ROOT.parent / "assets"))


if __name__ == "__main__":
    main()
