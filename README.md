# TakIDE

A VSCode-like IDE for Android built with **Python + Flet**. Edit with the real
Monaco editor (the engine behind VSCode), install standard VSCode extensions
from Open VSX, run Python / Node (web3) / C / C++ / C# / Java / PHP / Rust /
Go / Ruby / Lua / Perl / R — with interpreters downloaded **only when you
actually run code of that type** — plus Markdown preview, git + GitHub, remote
SSH development, an embedded terminal that drives Termux sessions
(`python manage.py runserver`, `migrate`, npm…), **native data tools**
(databases, CSV/Excel, REST client, TODO tree), a **remote server control
console**, and **Myket store integration** (this app is published on Myket).

```
┌────────────────────────────────────────────────────┐
│ activity bar │ sidebar (files/git/remote/extensions)│
│              │──────────────────────────────────────│
│              │ editor tabs                          │
│              │ Monaco full-screen view or native     │
│              │ fallback editor + symbol keybar        │
│──────────────┼──────────────────────────────────────│
│ bottom panel: terminal (Termux) / output / run      │
│ status bar: branch · data · server · myket · termux │
└────────────────────────────────────────────────────┘
```

## Feature map

| Area | How it works |
| --- | --- |
| **Editor** | The actual Monaco editor (vendored, offline) served from a loopback HTTP server and opened in the in-app WebView. Multi-cursor, minimap, IntelliSense, bracket guides, sticky scroll, command palette (F1), find/replace, mouse-wheel zoom. A Flet-native editor with a symbol keyboard bar is the fallback for large files / low-end devices. |
| **VSCode extensions** | Search Open VSX (the open marketplace with standard VSIX packages) in-app, download, unzip and parse `package.json` contributions. Themes → Monaco colors, grammars → tokenizer rules, snippets → completion provider. |
| **Run & interpreters** | A registry of 13 toolchains. Nothing downloads at startup. Hitting ▶ Run on a `.php` file with no PHP installed prompts "PHP is not installed. Install now?" — approval installs it via Termux `pkg` on Android (or apt/brew on desktop). |
| **Terminal** | Embedded terminal panel; on Android it executes through a Python bridge agent installed into Termux and started via `RUN_COMMAND` intents (requires Termux + Termux:Tasker with "allow external apps" enabled). Works when only local execution is available, and degrades gracefully when Termux is absent. |
| **Databases** (native, replaces SQLTools / Database Client) | SQLite works out of the box (fully offline — open any `.db`/`.sqlite` in the workspace). MySQL / Postgres / MongoDB / Redis connect when their pip driver is installed (on-demand, like runtimes). Browse tables, page rows, edit cells, delete rows, run SQL in the console. |
| **CSV & Excel** (native, replaces Rainbow CSV / Edit csv / Excel Viewer) | Sniffed-delimiter CSV/TSV table view with tap-to-edit cells, append/delete rows, and save-back to the file preserving quoting. Excel via openpyxl (on-demand dependency): sheet list, paginated read, cell edit, save-back. |
| **REST client** (native, replaces REST Client / Thunder Client) | Method + URL + headers + body with JSON pretty-print, status/size/elapsed, and `.http` file parsing. |
| **TODO tree** (native, replaces Todo Tree / TODO Highlight) | Workspace-wide TODO/FIXME/BUG/XXX/HACK/NOTE scanner with tag stats; tap to jump to the file. |
| **Server control** (native, replaces server dashboards) | Over the same SSH session as remote development: system snapshot (uptime/load/mem/disk/top), systemctl service start/stop/restart, docker ps/images/logs, listening ports, remote shell. |
| **Git & GitHub** | dulwich (pure Python, no git binary needed) with git CLI as fast-path: status/stage/commit/branch/checkout/clone/push/pull. GitHub via PAT: clone private repos, create repos, push. |
| **Remote SSH** | Host profiles with paramiko/SFTP: browse and edit files on the server, run commands there, upload/download. |
| **Markdown** | Live preview in the editor page (marked + DOMPurify + highlight.js + github-markdown.css, all vendored offline), relative images resolved through the API. |
| **Myket** | Store intents (check-update, app page, comment/rate, developer apps) per myket.ir docs, with web fallbacks; IAB constants for the Myket Billing SDK. See "Publishing on Myket" below. |
| **i18n** | UI language English / Farsi / Both, with RTL layout. |

## Project layout

```
TakIDE/
├── main.py                     entry point (ft.run)
├── pyproject.toml              deps + [tool.flet] APK build config
├── takide/
│   ├── core/                   settings · i18n · event bus · platform · HTTP server
│   ├── workspace/              local/remote FS · documents · language registry
│   ├── runtimes/               toolchain registry + on-demand install
│   ├── integrations/           termux · git/github · vsix · markdown · remote
│   ├── ui/                     Flet shell (activity bar, panels, dialogs)
│   └── app_context.py          composition root (owns the HTTP API)
├── assets/
│   ├── pages/editor.html       Monaco host page (tab strip, keybar, preview)
│   └── vendor/                 monaco · marked · dompurify · highlight.js
└── tests/                      22 headless tests (pytest)
```

## Run on desktop (dev)

```bash
cd TakIDE
pip install -e .        # or: pip install flet dulwich markdown pygments paramiko requests
python main.py
```

The Flet window opens with the full shell. The Monaco surface opens through
the status bar / placeholder button ("Open Monaco Editor"); it is served from
`http://127.0.0.1:<port>/pages/editor.html` by the embedded server.

## Build the Android APK

Requirements: a machine with `flet build` tooling (Flet CLI + Android SDK —
see the Flet packaging docs).

```bash
pip install flet[all]
cd TakIDE
flet build apk          # debug APK        → build/
flet build apk --release
```

`pyproject.toml` already declares everything the APK needs:

- `INTERNET`, `ACCESS_NETWORK_STATE`, `FOREGROUND_SERVICE` permissions
  (and nothing else: **no storage permissions** — projects live in the
  app's private storage, which every Android version grants by default)
- `<queries>` entries for `com.termux`, `com.termux.tasker`, `com.termux.api`
  so the app can detect and launch Termux components on Android 11+
- `min_sdk_version = 24` (Termux requires Android 7+)

## Projects (app storage — the only workspace model)

The app is project-based: everything the user works on lives in the app's
own private storage under `<app-home>/projects/<project-name>/`. There is
no workspace picker and no shared-storage option, so no storage
permissions are ever requested (no "All files access" — the toggle that
never showed up on device is gone entirely). The first launch
auto-creates a `Default` project; "Projects" (appbar folder icon or the
project name in the appbar) opens the switcher to create, open and
delete projects. Git clone lands in a new project too. Note the standard
Android trade-off: uninstalling the app removes the projects (that is
what app-scoped storage means); use git remotes for anything precious.

Copy `build/app/outputs/apk/debug/app-debug.apk` (or the release APK) to the
phone and install it ("install from unknown sources" must be allowed).

## Termux wiring on the phone (one-time, optional but recommended)

1. Install **Termux**, **Termux:Tasker** and (optionally) **Termux:API** from F-Droid.
2. In Termux: `echo "allow-external-apps=true" >> ~/.termux/termux.properties`
3. Install Python inside Termux: `pkg install python`
4. In TakIDE press the terminal icon (▶ launch Termux bridge) — the IDE
   installs `~/.takide/agent.py` and starts it via a RUN_COMMAND intent. From
   then on the terminal panel executes commands **inside Termux** with real
   `pkg`, `pip`, `npm`, `python manage.py …` available.

Without Termux the IDE still works: the terminal executes locally with the
app's own Python, and runtime installs fall back to platform defaults.

## Runtime install matrix (all on-demand)

| Language | Termux package | Desktop |
| --- | --- | --- |
| Python 3 | `python` | `python3` |
| Node.js / web3 / TS / JS | `nodejs` | `nodejs` |
| C & C++ | `clang` | `clang` |
| C# / .NET | `dotnet-sdk` | `dotnet-sdk-8.0` |
| Java | `openjdk-21` | `openjdk-21-jdk` |
| PHP | `php` | `php-cli` |
| Rust | `rust` | `rustc` |
| Go | `golang` | `golang-go` |
| Ruby / Lua / Perl / R | `ruby` / `lua54` / `perl` / `r-base` | same via apt |

Compiled languages run through one-step templates (`clang file.c -o file &&
./file`, `rustc … && …`, `javac … && java …`, `dotnet run`, `go run`).

## Tests

```bash
python -m pytest tests/ -q      # 43 tests, all headless
```

Covers: settings/i18n/bus, HTTP API incl. token auth + path traversal,
document autosave, language mapping, git lifecycle (dulwich + CLI), the
Termux agent JSON-line protocol (real socket round-trip), runtimes registry,
VSIX install/bundle building, markdown XSS safety, remote path guarding,
end-to-end file execution through `AppContext.run_file`, the SQLite browser
flow (tables/pages/cell-edit/delete/console), CSV/TSV edit+append+delete,
TODO scanner, REST client (live + `.http` parsing), server-control parsing,
Myket intent URI formats, and the new data/database HTTP endpoints.

## CI: GitHub Actions

`.github/workflows/` (mirrors the proven TAKVPS recipes):

- **tests.yml** — pytest matrix (Python 3.11/3.12) + syntax check on every
  push/PR.
- **android-apk.yml** — signed release APK: JDK 17 + Python 3.11 + flet CLI,
  keystore decoded from the `KEYSTORE_BASE64` secret, `--build-number
  ${{ github.run_number }}` so every upload's versionCode beats the last
  (Myket requirement), `--flutter-build-args=
  --android-skip-build-dependency-validation`, apksigner verification,
  artifact upload, failure diagnostics dump. Secrets needed:
  `KEYSTORE_BASE64`, `KEYSTORE_PASSWORD`, `KEY_PASSWORD`, `KEY_ALIAS`.
- **android-apk-unsigned.yml** — no-secrets fallback build for forks/PRs.

## Publishing on Myket

The APK is built for [Myket](https://myket.ir) (package
`com.takide.app`):

- Store intents are wired natively (`takide/integrations/myket.py`):
  `myket://check-update?id=…` (Myket ≥ 9.8.9), `myket://details?id=…`,
  `myket://comment?id=…` (rate — fired only after user consent, per docs),
  `myket://developer/…`; each falls back to the `myket.ir` web page when the
  store isn't installed. `can_launch_url` works because the manifest
  `<queries>` includes `ir.mservices.market`.
- versionCode = `github.run_number` (the signed workflow) so Myket never
  rejects an upload as "version not higher than before".
- In-app purchases: Myket Billing SDK (`ir.myket:billing:2.3` from
  `maven.myket.ir`, binding `ir.mservices.market.InAppBillingService.BIND`)
  is a Java/Kotlin SDK — a Flet app integrates it through the Android build
  + a platform channel, so the module ships the constants and docs hooks;
  no purchases are implemented yet.

## Notes & limits (honest ones)

- The Monaco surface runs in the in-app WebView (loopback only, token-gated
  API); Flet 1.1 has no in-layout WebView control yet — when one lands, the
  same page embeds inline without code changes.
- Full VSCode extension *runtime* APIs (language servers, debug adapters)
  are out of scope of VSIX parsing: themes, grammars and snippets apply
  directly; anything else installs but stays inert — the same trade-off
  VSCode web / code-server alternatives make. The most-used *features* of
  popular extensions (SQLTools, Rainbow CSV, Excel Viewer, REST Client,
  Todo Tree, server dashboards, Remote-SSH) are implemented natively instead.
- Termux cooperation requires the one-time setup above; every path degrades
  gracefully when it is missing.
- Excel editing needs openpyxl (offered on first open); MySQL/Postgres/
  Mongo/Redis need their pip driver — all installed on demand only.
