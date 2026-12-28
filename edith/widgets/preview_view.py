# SPDX-FileCopyrightText: 2025 Kreuder <mk@singular.de>
# SPDX-License-Identifier: GPL-3.0-or-later

"""Rendered view of a text file, shown in place of its source.

The content comes off a server and is not trusted, so this WebView shares
nothing with the editor's: JavaScript is off, the session is ephemeral, a
content security policy allows only images and inline styles, and it never
navigates away. Clicked links open in the system browser.
"""

import base64
import html
import logging
import re

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("WebKit", "6.0")

from gi.repository import Adw, Gdk, GLib, Gtk, WebKit

from edith.i18n import _
from edith.services.async_worker import run_async
from edith.services.markdown_render import render_markdown

log = logging.getLogger(__name__)

# Extension → preview kind.
_PREVIEW_KINDS = {
    "svg": "svg",
    "md": "markdown",
    "mkd": "markdown",
    "markdown": "markdown",
}

_BASE_URI = "about:blank"

_CSP = (
    "default-src 'none'; img-src data: https: http:; "
    "style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'"
)

_PAGE = """<!DOCTYPE html>
<html class="{scheme}">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{csp}">
<style>{css}</style>
</head>
<body>{body}</body>
</html>
"""

_SVG_CSS = """
html { --a: #ffffff; --b: #e6e6e6; }
html.dark { --a: #3a3a3a; --b: #2e2e2e; }
html, body { margin: 0; height: 100%; overflow: hidden; }
body {
  box-sizing: border-box; padding: 48px 24px 24px;
  background: repeating-conic-gradient(var(--b) 0% 25%, var(--a) 0% 50%) 0 0 / 20px 20px;
}
img { display: block; width: 100%; height: 100%; object-fit: contain; }
"""

_MARKDOWN_CSS = """
html {
  color-scheme: light;
  --bg: #ffffff; --fg: #242424; --dim: #666666; --line: #d8d8d8;
  --code: #f3f3f3; --link: #1a5fb4;
}
html.dark {
  color-scheme: dark;
  --bg: #1e1e1e; --fg: #e0e0e0; --dim: #a0a0a0; --line: #444444;
  --code: #2b2b2b; --link: #78aeed;
}
body {
  max-width: 820px; margin: 0 auto; padding: 48px 32px 64px;
  background: var(--bg); color: var(--fg);
  font: 16px/1.6 system-ui, sans-serif; overflow-wrap: break-word;
}
h1, h2, h3, h4, h5, h6 { line-height: 1.25; margin: 1.5em 0 0.6em; }
h1, h2 { padding-bottom: 0.3em; border-bottom: 1px solid var(--line); }
body > :first-child { margin-top: 0; }
a { color: var(--link); }
img { max-width: 100%; }
iframe, object, embed { display: none; }  /* blocked by the policy */
code, pre { font-family: monospace; font-size: 0.9em; background: var(--code); border-radius: 6px; }
code { padding: 0.15em 0.35em; }
pre { padding: 12px 16px; overflow-x: auto; line-height: 1.45; }
pre code { padding: 0; font-size: inherit; background: none; }
blockquote { margin: 1em 0; padding: 0 1em; color: var(--dim); border-left: 4px solid var(--line); }
table { display: block; max-width: 100%; overflow-x: auto; border-collapse: collapse; }
th, td { padding: 6px 12px; border: 1px solid var(--line); }
th { background: var(--code); }
hr { border: 0; border-top: 1px solid var(--line); margin: 2em 0; }
li:has(> input[type=checkbox]) { list-style: none; }
"""

# The text is handed over as UTF-8 whatever the file on disk uses, so an
# encoding named in the XML declaration would be wrong.
_XML_DECLARATION = re.compile(r"\A\ufeff?\s*<\?xml\b.*?\?>\s*", re.DOTALL)


def preview_kind(filename: str) -> str | None:
    """Return how `filename` can be previewed, or None if it can't."""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return _PREVIEW_KINDS.get(ext)


def _svg_body(text: str) -> str:
    # As an <img>, an SVG can neither run scripts nor load anything external.
    data = _XML_DECLARATION.sub("", text).encode("utf-8", "replace")
    encoded = base64.b64encode(data).decode("ascii")
    alt = html.escape(_("This image can't be displayed."), quote=True)
    return f'<img alt="{alt}" src="data:image/svg+xml;base64,{encoded}">'


class PreviewView(Gtk.Box):
    """Shows text of one preview kind, rendered."""

    def __init__(self, kind: str):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self._kind = kind
        self._body = None
        self._dark = None
        # Bumped per show_text(), so a slow render can't replace a newer one.
        self._serial = 0

        self._webview = WebKit.WebView(
            network_session=WebKit.NetworkSession.new_ephemeral(),
            vexpand=True,
            hexpand=True,
        )
        self._webview.get_settings().set_enable_javascript(False)
        self._webview.connect("decide-policy", self._on_decide_policy)
        # Nothing in WebKit's menu (back, reload, …) applies to this page.
        self._webview.connect("context-menu", self._on_context_menu)
        self.append(self._webview)

        # The style manager outlives every tab, so only listen while shown.
        self._style_handler = None
        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)

    def show_text(self, text: str):
        self._serial += 1
        serial = self._serial
        if self._kind == "svg":
            self._set_body(_svg_body(text))
            return

        def done(body):
            if serial == self._serial:
                self._set_body(body)

        def failed(error):
            log.warning("preview failed: %s", error)
            message = _("Preview failed: {error}").format(error=error)
            done(f"<p>{html.escape(message)}</p>")

        run_async(lambda: render_markdown(text), done, failed)

    def focus_content(self):
        self._webview.grab_focus()

    def _set_body(self, body: str):
        if body == self._body:
            return  # reloading would only lose the scroll position
        self._body = body
        self._load()

    def _load(self):
        self._dark = Adw.StyleManager.get_default().get_dark()
        # Painted until the page is; avoids a white flash in dark mode.
        colour = Gdk.RGBA()
        colour.parse("#1e1e1e" if self._dark else "#ffffff")
        self._webview.set_background_color(colour)
        self._webview.load_html(
            _PAGE.format(
                scheme="dark" if self._dark else "light",
                csp=_CSP,
                css=_SVG_CSS if self._kind == "svg" else _MARKDOWN_CSS,
                body=self._body,
            ),
            _BASE_URI,
        )

    # --- Light / dark ---

    def _on_map(self, _widget):
        manager = Adw.StyleManager.get_default()
        if self._style_handler is None:
            self._style_handler = manager.connect("notify::dark", self._on_dark)
        self._on_dark(manager, None)

    def _on_unmap(self, _widget):
        if self._style_handler is not None:
            Adw.StyleManager.get_default().disconnect(self._style_handler)
            self._style_handler = None

    def _on_dark(self, manager, _pspec):
        if self._body is not None and manager.get_dark() != self._dark:
            self._load()

    # --- Confinement ---

    def _on_context_menu(self, _webview, menu, _hit_test):
        for item in menu.get_items():
            if item.get_stock_action() not in (
                WebKit.ContextMenuAction.COPY,
                WebKit.ContextMenuAction.SELECT_ALL,
                WebKit.ContextMenuAction.COPY_LINK_TO_CLIPBOARD,
            ):
                menu.remove(item)
        return menu.get_n_items() == 0

    def _on_decide_policy(self, _webview, decision, decision_type):
        if decision_type == WebKit.PolicyDecisionType.RESPONSE:
            return False  # nothing gets this far but what was allowed below

        action = decision.get_navigation_action()
        uri = action.get_request().get_uri() or ""
        if (
            decision_type == WebKit.PolicyDecisionType.NAVIGATION_ACTION
            and uri.split("#", 1)[0] == _BASE_URI
        ):
            return False  # our own load_html(), or a jump within the page

        decision.ignore()
        if (
            action.get_navigation_type() == WebKit.NavigationType.LINK_CLICKED
            and GLib.uri_peek_scheme(uri) in ("http", "https", "mailto")
        ):
            root = self.get_root()
            Gtk.UriLauncher.new(uri).launch(root, None, self._on_launched)
        return True

    @staticmethod
    def _on_launched(launcher, result):
        try:
            launcher.launch_finish(result)
        except GLib.Error as e:
            log.warning("could not open %s: %s", launcher.get_uri(), e.message)
