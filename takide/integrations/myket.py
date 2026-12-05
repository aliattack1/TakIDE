"""Myket store integration for TakIDE (published on Myket).

Myket intents documented at myket.ir/docs/en/technical/intents/*:
  check-update  myket://check-update?id=<pkg>     (Myket >= 9.8.9)
  app page      myket://details?id=<pkg>
  download      myket://download/<pkg>
  rate/review   myket://comment?id=<pkg>           (fire only on user consent)
  developer     myket://developer/<pkg>
Web fallback: https://myket.ir/app/<pkg> (opens in browser, Android App
Links hop into the Myket app when installed).

Myket IAB (ir.myket:billing, package ir.myket.billingclient) is a Java/Kotlin
SDK bound through the Android billing service. A Flet app integrates it via
the manifest + a small platform channel, not pure Python — so this module
carries the *constants and URLs* (package ids, bind address, maven repo,
public-key docs) that the build config and a future billing hook need, and
the intent helpers which work today from Python via UrlLauncher.
"""
from __future__ import annotations

from typing import Any

# The app's package name on Myket (matches pyproject [tool.flet].org/name).
APP_PACKAGE = "com.takide.app"

# ---------------------------------------------------------------- intents
CHECK_UPDATE = f"myket://check-update?id={APP_PACKAGE}"
APP_DETAILS = f"myket://details?id={APP_PACKAGE}"
APP_DOWNLOAD = f"myket://download/{APP_PACKAGE}"
APP_COMMENT = f"myket://comment?id={APP_PACKAGE}"
DEVELOPER_APPS = f"myket://developer/{APP_PACKAGE}"

# web fallbacks
WEB_APP_URL = f"https://myket.ir/app/{APP_PACKAGE}"
WEB_DEVELOPER_URL = f"https://myket.ir/developer/{APP_PACKAGE.split('.')[0]}"

# ------------------------------------------------------------- IAB constants
IAB_MAVEN_REPO = "https://maven.myket.ir"
IAB_ARTIFACT = "ir.myket:billing:2.3"
IAB_PACKAGE = "ir.myket.billingclient"
IAB_BIND_ADDRESS = "ir.mservices.market.InAppBillingService.BIND"
IAB_MARKET_PACKAGE = "ir.mservices.market"
IAB_PERMISSION = "ir.mservices.market.permission.BILLING"
IAB_DOCS = "https://myket.ir/docs/en/technical/iab/android"
# RSA public key (Base64) comes from the Myket developer panel;
# stored in settings when in-app purchases get enabled.
IAB_SETTINGS_KEY = "myket.iab_public_key"


async def _launcher(page: Any):
    """Return a UrlLauncher service attached to the page (Flet 1.x API —
    page.launch_url() was removed; UrlLauncher is a service)."""
    cached = getattr(page, "_myket_launcher", None)
    if cached is not None:
        return cached
    import flet as ft
    launcher = ft.UrlLauncher()
    try:
        page.services.append(launcher)
        page.update()
    except Exception:
        pass
    try:
        page._myket_launcher = launcher  # type: ignore[attr-defined]
    except Exception:
        pass
    return launcher


async def can_launch(page: Any, url: str) -> bool:
    launcher = await _launcher(page)
    try:
        return await launcher.can_launch_url(url)
    except Exception:
        return False


async def launch(page: Any, url: str) -> None:
    launcher = await _launcher(page)
    await launcher.launch_url(url)


async def launch_myket_uri(page: Any, intent_uri: str,
                           web_url: str = WEB_APP_URL) -> bool:
    """Launch a myket:// intent, falling back to the web page.

    Returns True if anything was launched (intent or browser), False only
    when both attempts raised. `can_launch_url` needs the <queries> entries
    for the myket scheme, which pyproject [tool.flet.android.queries]
    already declares."""
    if await can_launch(page, intent_uri):
        try:
            await launch(page, intent_uri)
            return True
        except Exception:
            pass
    try:
        await launch(page, web_url)
        return True
    except Exception:
        return False


async def check_for_update(page: Any) -> bool:
    """Open Myket's update-check dialog (Myket >= 9.8.9)."""
    return await launch_myket_uri(page, CHECK_UPDATE, WEB_APP_URL)


async def open_app_page(page: Any) -> bool:
    return await launch_myket_uri(page, APP_DETAILS, WEB_APP_URL)


async def open_download_page(page: Any) -> bool:
    return await launch_myket_uri(page, APP_DOWNLOAD, WEB_APP_URL)


async def open_rating(page: Any) -> bool:
    """Open the Myket rating flow. Per Myket docs: fire only after the user
    agrees, and testing needs the app already approved on Myket."""
    return await launch_myket_uri(page, APP_COMMENT, WEB_APP_URL)


async def show_developer_apps(page: Any) -> bool:
    return await launch_myket_uri(page, DEVELOPER_APPS, WEB_DEVELOPER_URL)
