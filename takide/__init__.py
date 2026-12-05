"""TakIDE - a Flet-based IDE for Android.

Package layout:
    takide/            core logic (testable without a GUI)
      core/           settings, i18n, events, platform, httpserver
      workspace/      local + remote SSH filesystem, documents
      runtimes/       language registry + on-demand interpreter install
      integrations/   termux, git, github, remote, vsix (Open VSX)
      ui/             Flet UI shell (activity bar, sidebar, tabs, terminal)
    assets/vendor/    Monaco, marked, DOMPurify, highlight.js (served by the
                      embedded HTTP server, never from the network)
    main.py           entry point (ft.run)
"""
__version__ = "0.1.0"
