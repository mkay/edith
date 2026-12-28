# SPDX-FileCopyrightText: 2025 Kreuder <mk@singular.de>
# SPDX-License-Identifier: GPL-3.0-or-later

"""Render Markdown to HTML with marked.

marked is pure JavaScript, so like the minifiers it runs in a bare
JavaScriptCore context. That lets the preview WebView keep JavaScript off
altogether. The bundle is fetched by scripts/fetch-monaco.sh.

marked does not sanitise: raw HTML in the source comes out as is, so the
result must only ever be shown in widgets/preview_view.py's locked-down view.
"""

import json
import re
import threading
from pathlib import Path

import gi

gi.require_version("JavaScriptCore", "6.0")

from gi.repository import JavaScriptCore as JSC

_MARKED = Path(__file__).parent.parent / "data" / "monaco" / "marked.js"

# marked emits headings without ids; add GitHub-style ones so that a table of
# contents linking to "#some-heading" works.
_GLUE = r"""
var __edith_slugs = {};
marked.use({
    gfm: true,
    renderer: {
        heading: function (token) {
            var html = this.parser.parseInline(token.tokens);
            var slug = html.replace(/<[^>]*>/g, "").replace(/&[^;\s]+;/g, "")
                .trim().toLowerCase()
                .replace(/[^\p{L}\p{N}\p{M}_\- ]/gu, "").replace(/ /g, "-");
            var seen = __edith_slugs["$" + slug] || 0;
            __edith_slugs["$" + slug] = seen + 1;
            if (seen) slug += "-" + seen;
            return "<h" + token.depth + ' id="' + slug + '">' + html
                + "</h" + token.depth + ">\n";
        }
    }
});
function __edith_markdown(text) {
    __edith_slugs = {};
    return marked.parse(text);
}
"""

# YAML front matter would otherwise parse as a rule followed by a heading.
_FRONT_MATTER = re.compile(r"\A---[ \t]*\n(.*?\n)---[ \t]*(?:\n|\Z)", re.DOTALL)

_lock = threading.Lock()
_ctx = None


def _context():
    global _ctx
    if _ctx is None:
        ctx = JSC.Context()
        for source in (_MARKED.read_text(encoding="utf-8"), _GLUE):
            ctx.evaluate(source, -1)
            exc = ctx.get_exception()
            if exc:
                raise RuntimeError(f"marked: {exc.get_message()}")
        _ctx = ctx
    return _ctx


def render_markdown(text: str) -> str:
    """Return `text` as an HTML fragment. Blocking; call from a worker thread."""
    text = text.replace("\r\n", "\n")
    text = _FRONT_MATTER.sub(lambda m: f"~~~~yaml\n{m[1]}~~~~\n\n", text)
    with _lock:
        ctx = _context()
        ctx.clear_exception()
        result = ctx.evaluate(f"__edith_markdown({json.dumps(text)})", -1)
        exc = ctx.get_exception()
        if exc:
            raise ValueError(exc.get_message())
        return result.to_string()
