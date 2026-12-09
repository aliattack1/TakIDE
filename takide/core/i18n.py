"""i18n with English and Farsi strings. 'both' shows EN primary + FA hint."""
from __future__ import annotations

from typing import Dict

Strings = Dict[str, Dict[str, str]]

S: Strings = {
    # ------------------------------------------------------------------ app
    "app_name": {"en": "TakIDE", "fa": "اوربیت آی‌دی‌ای"},
    "activity_explorer": {"en": "Explorer", "fa": "پرونده‌ها"},
    "activity_search": {"en": "Search", "fa": "جستجو"},
    "activity_git": {"en": "Source Control", "fa": "کنترل نسخه"},
    "activity_remote": {"en": "Remote SSH", "fa": "سرور ریموت"},
    "activity_extensions": {"en": "Extensions", "fa": "افزونه‌ها"},
    "activity_run": {"en": "Runtimes", "fa": "مفسرها"},
    "activity_settings": {"en": "Settings", "fa": "تنظیمات"},
    # --------------------------------------------------------------- editor
    "open_editor_full": {
        "en": "Open Monaco Editor (full screen)",
        "fa": "باز کردن ویرایشگر موناکو (تمام‌صفحه)",
    },
    "native_editor": {"en": "Fallback editor", "fa": "ویرایشگر جایگزین"},
    "save": {"en": "Save", "fa": "ذخیره"},
    "save_all": {"en": "Save All", "fa": "ذخیره همه"},
    "format_doc": {"en": "Format Document", "fa": "قالب‌بندی سند"},
    "find_replace": {"en": "Find & Replace", "fa": "یافتن و جایگزینی"},
    "keybar_desc": {"en": "Symbol keyboard bar", "fa": "نوار نمادها"},
    "run_file": {"en": "Run File", "fa": "اجرای فایل"},
    "preview_md": {"en": "Preview Markdown", "fa": "پیش‌نمایش مارک‌داون"},
    # ------------------------------------------------------------- terminal
    "terminal": {"en": "Terminal", "fa": "ترمینال"},
    "output": {"en": "Output", "fa": "خروجی"},
    "problems": {"en": "Problems", "fa": "مشکلات"},
    "termux_not_found": {
        "en": "Termux not detected — terminal features disabled",
        "fa": "ترمکس یافت نشد — امکانات ترمینال غیرفعال است",
    },
    "termux_detected": {
        "en": "Termux detected — terminal bridge active",
        "fa": "ترمکس شناسایی شد — پل ترمینال فعال است",
    },
    # -------------------------------------------------------------- runtimes
    "runtime_install_prompt": {
        "en": "{name} is not installed. Install now?",
        "fa": "{name} نصب نیست. الان نصب شود؟",
    },
    "runtime_installing": {"en": "Installing {name}…", "fa": "در حال نصب {name}…"},
    "runtime_ready": {"en": "{name} ready ({version})", "fa": "{name} آماده ({version})"},
    # ----------------------------------------------------------------- git
    "git_clone": {"en": "Clone Repository", "fa": "دریافت مخزن"},
    "git_commit": {"en": "Commit", "fa": "کامیت"},
    "git_push": {"en": "Push", "fa": "پوش"},
    "git_pull": {"en": "Pull", "fa": "پول"},
    "git_stage": {"en": "Stage", "fa": "اعمال تغییرات"},
    "git_unstage": {"en": "Unstage", "fa": "لغو اعمال"},
    "git_discard": {"en": "Discard changes", "fa": "دورریختن تغییرات"},
    "git_branch": {"en": "Branch", "fa": "شاخه"},
    # ---------------------------------------------------------------- misc
    "cmd_palette": {"en": "Command Palette", "fa": "پالت فرمان"},
    "quick_open": {"en": "Go to File", "fa": "رفتن به فایل"},
    "new_file": {"en": "New File", "fa": "پرونده جدید"},
    "new_folder": {"en": "New Folder", "fa": "پوشه جدید"},
    "delete": {"en": "Delete", "fa": "حذف"},
    "rename": {"en": "Rename", "fa": "تغییر نام"},
    "open_workspace": {"en": "Open Workspace", "fa": "باز کردن فضای کار"},
    "projects": {"en": "Projects", "fa": "پروژه‌ها"},
    "new_project": {"en": "New Project", "fa": "پروژه جدید"},
    "empty_side": {"en": "No project open", "fa": "پروژه‌ای باز نیست"},
    "markdown_preview": {"en": "Markdown Preview", "fa": "پیش‌نمایش مارک‌داون"},
    "refresh_preview": {"en": "Refresh preview", "fa": "به‌روزرسانی پیش‌نمایش"},
    "search_marketplace": {"en": "Search Open VSX", "fa": "جستجو در Open VSX"},
    "install": {"en": "Install", "fa": "نصب"},
    "uninstall": {"en": "Uninstall", "fa": "حذف نصب"},
    "installed": {"en": "Installed", "fa": "نصب شد"},
    "downloading": {"en": "Downloading {name}…", "fa": "دریافت {name}…"},
    "apply_theme": {"en": "Apply", "fa": "اعمال"},
    "connect": {"en": "Connect", "fa": "اتصال"},
    "disconnect": {"en": "Disconnect", "fa": "قطع اتصال"},
    "host": {"en": "Host", "fa": "میزبان"},
    "user": {"en": "User", "fa": "کاربر"},
    "password": {"en": "Password", "fa": "گذرواژه"},
    "remote_workspace": {"en": "Remote workspace", "fa": "فضای کار ریموت"},
    "local": {"en": "Local", "fa": "محلی"},
    "language": {"en": "Language", "fa": "زبان"},
    "theme": {"en": "Theme", "fa": "پوسته"},
    "font_size": {"en": "Font size", "fa": "اندازه قلم"},
    "settings_saved": {"en": "Settings saved", "fa": "تنظیمات ذخیره شد"},
    "close_tab": {"en": "Close", "fa": "بستن"},
    "unsaved": {"en": "Unsaved changes", "fa": "تغییرات ذخیره‌نشده"},
    "confirm": {"en": "Confirm", "fa": "تأیید"},
    "cancel": {"en": "Cancel", "fa": "انصراف"},
    "ok": {"en": "OK", "fa": "قبول"},
    "yes": {"en": "Yes", "fa": "بله"},
    "no": {"en": "No", "fa": "خیر"},
    "error": {"en": "Error", "fa": "خطا"},
    "canceled": {"en": "Canceled", "fa": "لغو شد"},
    "close": {"en": "Close", "fa": "بستن"},
    "collapse": {"en": "Collapse", "fa": "جمع کردن"},
    "warning": {"en": "Warning", "fa": "هشدار"},
    "info": {"en": "Info", "fa": "اطلاعات"},
    "auto_save_on": {"en": "Auto-save on", "fa": "ذخیره خودکار روشن"},
    # ------------------------------------------------------------- new panels
    "activity_data": {"en": "Data Tools", "fa": "ابزارهای داده"},
    "activity_server": {"en": "Server Control", "fa": "کنترل سرور"},
    "activity_myket": {"en": "Myket Store", "fa": "مایکت"},
    "open_csv": {"en": "Open CSV/TSV", "fa": "بازکردن CSV"},
    "open_excel": {"en": "Open Excel", "fa": "بازکردن اکسل"},
    "db_connections": {"en": "Databases", "fa": "پایگاه‌های داده"},
    "db_connect": {"en": "Connect…", "fa": "اتصال…"},
    "db_sql_console": {"en": "SQL console", "fa": "کنسول SQL"},
    "db_driver_missing": {"en": "Driver missing: install {cmd}", "fa": "درایور ندارد: {cmd}"},
    "rest_client": {"en": "REST Client", "fa": "کلاینت REST"},
    "send_request": {"en": "Send", "fa": "ارسال"},
    "todos_panel": {"en": "TODOs", "fa": "کارهای نشانه‌گذاری‌شده"},
    "scan_todos": {"en": "Scan workspace", "fa": "اسکن فضای کار"},
    "server_snapshot": {"en": "Refresh snapshot", "fa": "به‌روزرسانی وضعیت"},
    "service_ctl": {"en": "Services", "fa": "سرویس‌ها"},
    "docker_panel": {"en": "Docker", "fa": "داکر"},
    "remote_shell": {"en": "Remote shell", "fa": "شل ریموت"},
    "no_remote": {"en": "Connect a remote host first (Remote SSH panel)",
                  "fa": "ابتدا سرور ریموت را وصل کنید"},
    "myket_update": {"en": "Check for updates", "fa": "بررسی به‌روزرسانی"},
    "myket_rate": {"en": "Rate on Myket", "fa": "امتیاز در مایکت"},
    "myket_open": {"en": "App page", "fa": "صفحه برنامه"},
    "myket_dev": {"en": "More apps", "fa": "برنامه‌های دیگر"},
    "myket_iab_note": {
        "en": "In-app purchases use the Myket Billing SDK (ir.myket:billing) — see developer panel",
        "fa": "خرید درون‌برنامه‌ای با SDK مایکت — پنل توسعه‌دهنده",
    },
    "edit_cell": {"en": "Tap a cell to edit; changes save to the file",
                  "fa": "روی سلول بزنید تا ویرایش شود"},
}


def tr(key: str, lang: str = "en", **fmt) -> str:
    """Translate `key`. `lang` in {"en","fa","both"}."""
    entry = S.get(key)
    if not entry:
        return key
    if lang == "fa":
        text = entry.get("fa") or entry.get("en", key)
    else:
        text = entry.get("en") or key
    if lang == "both" and entry.get("fa") and key not in ("app_name",):
        text = f"{text} · {entry['fa']}"
    if fmt:
        try:
            text = text.format(**fmt)
        except Exception:
            pass
    return text
