# SPDX-FileCopyrightText: 2025 Kreuder <mk@singular.de>
# SPDX-License-Identifier: GPL-3.0-or-later

import gi
import json
import logging

gi.require_version("Gtk", "4.0")
gi.require_version("WebKit", "6.0")

from pathlib import Path

from gi.repository import GLib, Gtk, GObject, WebKit

from edith.models.open_file import OpenFile
from edith.monaco_languages import EXT_TO_MONACO, get_language_name
from edith.services.config import ConfigService
from edith.services.local_files import (
    UnencodableError, atomic_write_bytes, encode_text, read_text,
)
from edith.widgets.preview_view import PreviewView, preview_kind
from edith.i18n import _

log = logging.getLogger(__name__)

_ENCODING_NAMES = {"utf-8": "UTF-8", "utf-8-sig": "UTF-8", "latin-1": "Latin-1"}


class MonacoEditor(Gtk.Box):
    """Single editor tab backed by Monaco running in a WebKitGTK WebView."""

    __gsignals__ = {
        "modified-changed":    (GObject.SignalFlags.RUN_FIRST, None, (bool,)),
        "save-requested":      (GObject.SignalFlags.RUN_FIRST, None, ()),
        "line-ending-detected":(GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "cursor-changed":      (GObject.SignalFlags.RUN_FIRST, None, (int, int)),
        "wrap-changed":        (GObject.SignalFlags.RUN_FIRST, None, (bool,)),
    }

    def __init__(self, open_file: OpenFile):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)

        self.open_file = open_file
        self._ready = False
        self._pending_js = []
        self._language_id = None
        self._line_ending = "lf"
        self._word_wrap = True
        self._cursor_line = 1
        self._cursor_col = 1
        self._pending_save_callback = None
        # True while Monaco holds the file, i.e. its text can be asked for.
        self._loaded = False
        self._preview_kind = preview_kind(open_file.filename)
        self._preview = None  # created on first use
        # Most recent unsaved editor text, refreshed by the JS side every ~2s
        # while the buffer is dirty.  Used to rebuild the tab if the WebKit
        # render process dies (which otherwise loses both edits and history).
        self._content_snapshot = None
        # Bumped whenever the WebView is rebuilt: Monaco's version ids start
        # over with the new model, so a save token from before can't be
        # matched against the buffer after.
        self._generation = 0
        # Newest version written to the local file, and newest the server
        # confirmed. They differ while an upload is in flight or after one
        # failed — then the local file is ahead of the server.
        self._written_version = None
        self._uploaded_version = None

        self._build_ui()
        self._load_file_and_init()

    # ------------------------------------------------------------------ #
    #  UI                                                                  #
    # ------------------------------------------------------------------ #

    def _build_ui(self):
        self._webview = WebKit.WebView()
        self._webview.set_vexpand(True)
        self._webview.set_hexpand(True)

        settings = self._webview.get_settings()
        settings.set_allow_file_access_from_file_urls(True)
        settings.set_allow_universal_access_from_file_urls(True)
        settings.set_javascript_can_access_clipboard(True)
        # Some GPU driver / WebKit combinations trigger a Skia bug where
        # GrResourceCache corrupts texture state → SIGILL crash.  Default to
        # hardware-accelerated rendering (much faster); users who hit the crash
        # can set editor_hardware_acceleration to false in config.
        if not ConfigService.get_preference("editor_hardware_acceleration", True):
            settings.set_hardware_acceleration_policy(
                WebKit.HardwareAccelerationPolicy.NEVER
            )

        ucm = self._webview.get_user_content_manager()
        ucm.register_script_message_handler("edith")
        ucm.connect("script-message-received::edith", self._on_script_message)
        self._webview.connect("web-process-terminated", self._on_web_process_terminated)

        # Intercept dead-key events before GTK's IM can swallow them.
        # The grave/backtick key is mapped as dead_grave on many keyboard
        # layouts, so it never reaches the WebView normally.
        dead_key_ctrl = Gtk.EventControllerKey()
        dead_key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        dead_key_ctrl.connect("key-pressed", self._on_webview_key_capture)
        self._webview.add_controller(dead_key_ctrl)

        monaco_dir = Path(__file__).parent.parent / "data" / "monaco"
        self._webview.load_uri((monaco_dir / "editor.html").as_uri())

        if self._preview_kind:
            self._build_preview_ui()
        else:
            self.append(self._webview)

    def _build_preview_ui(self):
        """For previewable files: a Source / Preview switch over the editor.

        The editor stays alive behind the preview, so undo history, cursor
        and scroll position are untouched by switching.
        """
        self._stack = Gtk.Stack(vexpand=True, hexpand=True)
        self._stack.add_named(self._webview, "source")

        self._source_btn = Gtk.ToggleButton(label=_("Source"), active=True)
        self._preview_btn = Gtk.ToggleButton(
            label=_("Preview"), group=self._source_btn, sensitive=False
        )
        self._preview_btn.connect("toggled", self._on_preview_toggled)

        switch = Gtk.Box(
            css_classes=["linked", "preview-switch"],
            halign=Gtk.Align.END,
            valign=Gtk.Align.START,
            margin_top=6,
            margin_end=20,  # clear of the scrollbar
        )
        switch.append(self._source_btn)
        switch.append(self._preview_btn)

        overlay = Gtk.Overlay()
        overlay.set_child(self._stack)
        overlay.add_overlay(switch)
        self.append(overlay)

    # ------------------------------------------------------------------ #
    #  JS communication                                                    #
    # ------------------------------------------------------------------ #

    # Ctrl+<key> combos to forward straight to Monaco.  GTK's IM context
    # can intermittently swallow these before they reach the WebView, so
    # we intercept in the CAPTURE phase and inject via JS.
    # Mapping: Gdk keyval → (JS Monaco trigger action, needs_shift_variant)
    _CTRL_FORWARD = None  # built lazily to avoid import-time Gdk

    @classmethod
    def _ensure_ctrl_forward(cls):
        if cls._CTRL_FORWARD is not None:
            return
        from gi.repository import Gdk
        # Ctrl+Z / Ctrl+Shift+Z / Ctrl+Y are handled by window-level
        # win.undo / win.redo actions so they keep working even when the
        # WebView has lost keyboard focus.
        cls._CTRL_FORWARD = {
            Gdk.KEY_a: ("editor.action.selectAll", None),
            Gdk.KEY_d: ("editor.action.addSelectionToNextFindMatch", None),
            Gdk.KEY_l: ("expandLineSelection", None),
            Gdk.KEY_u: ("cursorUndo", None),
            Gdk.KEY_p: ("editor.action.quickCommand", None),
        }

    def _on_webview_key_capture(self, ctrl, keyval, keycode, state):
        from gi.repository import Gdk
        ctrl_held = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift_held = bool(state & Gdk.ModifierType.SHIFT_MASK)
        no_alt_super = not (state & (Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK))

        # Grave/dead_grave: commonly treated as a dead key by GTK's IM.
        # Intercept here and inject directly into Monaco so it isn't swallowed.
        if keyval in (Gdk.KEY_grave, Gdk.KEY_dead_grave):
            if not ctrl_held and no_alt_super:
                self._eval_js('EdithBridge.typeText("`")')
                return True

        # Ctrl+/ or Ctrl+Shift+7 (QWERTZ: Shift+7 = /) → toggle line comment.
        # GTK swallows this before it reaches the WebView, so intercept here.
        if keyval == Gdk.KEY_slash and ctrl_held and no_alt_super:
            self._eval_js("EdithBridge.toggleLineComment()")
            return True

        # Forward common Ctrl+<key> combos directly to Monaco so GTK's IM
        # context cannot swallow them.
        if ctrl_held and no_alt_super:
            self._ensure_ctrl_forward()
            entry = self._CTRL_FORWARD.get(keyval)
            if entry:
                action = entry[1] if (shift_held and entry[1]) else entry[0]
                self._eval_js(
                    f"EdithBridge.triggerAction({json.dumps(action)})"
                )
                return True

        return False

    def _eval_js(self, script):
        if not self._ready:
            self._pending_js.append(script)
            return
        self._webview.evaluate_javascript(script, -1, None, None, None, None, None)

    def _on_script_message(self, ucm, js_result):
        try:
            msg = json.loads(js_result.to_string())
        except Exception:
            return

        msg_type = msg.get("type")
        data = msg.get("data", {})

        if msg_type == "ready":
            self._ready = True
            for script in self._pending_js:
                self._webview.evaluate_javascript(
                    script, -1, None, None, None, None, None
                )
            self._pending_js = []

        elif msg_type == "init-complete":
            self._loaded = True
            if self._preview_kind:
                self._preview_btn.set_sensitive(True)
            self._line_ending = data.get("lineEnding", "lf")
            self._word_wrap = data.get("wordWrap", True)
            self.emit("line-ending-detected", self._line_ending)
            self.emit("wrap-changed", self._word_wrap)

        elif msg_type == "cursor-changed":
            self._cursor_line = data.get("line", 1)
            self._cursor_col = data.get("column", 1)
            self.emit("cursor-changed", self._cursor_line, self._cursor_col)

        elif msg_type == "wrap-changed":
            self._word_wrap = data.get("wordWrap", True)
            self.emit("wrap-changed", self._word_wrap)

        elif msg_type == "history-reset":
            # The undo stack was thrown away.  "init" is expected (fresh tab);
            # anything else means there is still a path that destroys history,
            # so log it loudly enough to be seen without EDITH_DEBUG.
            reason = data.get("reason", "unknown")
            log.log(
                logging.INFO if reason == "init" else logging.WARNING,
                "undo history reset (%s) for %s",
                reason,
                self.open_file.filename,
            )

        elif msg_type == "content-snapshot":
            self._content_snapshot = data.get("content", "")

        elif msg_type == "save-content":
            on_done, on_error = self._pending_save_callback or (None, None)
            self._pending_save_callback = None
            content = data.get("content", "")
            try:
                atomic_write_bytes(
                    self.open_file.local_path,
                    encode_text(content, self.open_file.encoding),
                )
            except (OSError, UnencodableError) as e:
                # Nothing was written, so nothing may be uploaded or marked
                # clean: the buffer is still the only copy of these edits.
                self._notify(self._save_error_message(e))
                if on_error:
                    on_error(e)
                return
            # The disk now holds this text, which is newer than any snapshot.
            self._content_snapshot = None
            version = data.get("versionId")
            self._written_version = version
            self._refresh_preview()  # format-on-save may have changed it
            if on_done:
                on_done((self._generation, version))

        elif msg_type == "modified-changed":
            modified = data.get("modified", False)
            self.open_file.is_modified = modified
            self.emit("modified-changed", modified)

        elif msg_type == "save-requested":
            self.emit("save-requested")

        elif msg_type == "close-requested":
            self.activate_action("win.close-tab", None)

    def _on_web_process_terminated(self, webview, reason):
        """WebKit renderer crashed — rebuild the editor.

        Undo history cannot survive this, but unsaved text can: the last
        snapshot from the JS side is restored instead of the stale file on
        disk.  Either way the user is told, rather than silently finding a
        dead Ctrl+Z later on.
        """
        log.warning(
            "WebKit render process terminated (%s) for %s",
            reason,
            self.open_file.filename,
        )
        self._ready = False
        self._loaded = False
        if self._preview_kind and not self.is_previewing():
            self._preview_btn.set_sensitive(False)  # until init-complete
        self._pending_js = []
        _on_success, on_error = self._pending_save_callback or (None, None)
        self._pending_save_callback = None
        if on_error:
            on_error(RuntimeError("editor crashed during save"))

        # Rebuilt from disk, the buffer matches the local file — but if that
        # was never confirmed on the server, the tab must stay dirty.
        unconfirmed = self._written_version != self._uploaded_version
        self._generation += 1
        self._written_version = self._uploaded_version = None

        recovered = self._content_snapshot
        # queues init JS into _pending_js, using the snapshot if we have one
        self._load_file_and_init(content_override=recovered)
        if recovered is None and unconfirmed:
            self._eval_js("EdithBridge.markDirty()")
        monaco_dir = Path(__file__).parent.parent / "data" / "monaco"
        self._webview.load_uri((monaco_dir / "editor.html").as_uri())

        if recovered is not None:
            msg = _(
                "The editor for “{filename}” crashed and was restored with "
                "your unsaved changes. Undo history was lost."
            ).format(filename=self.open_file.filename)
        else:
            msg = _(
                "The editor for “{filename}” crashed and was reloaded. "
                "Undo history was lost."
            ).format(filename=self.open_file.filename)
        self._notify(msg)

    def _notify(self, message, kind="error", timeout=8):
        root = self.get_root()
        if root is not None and hasattr(root, "show_toast"):
            root.show_toast(message, kind, timeout)

    # ------------------------------------------------------------------ #
    #  File loading & init                                                 #
    # ------------------------------------------------------------------ #

    def _load_file_and_init(self, content_override=None):
        if content_override is not None:
            content = content_override
        else:
            try:
                content, self.open_file.encoding = read_text(self.open_file.local_path)
            except Exception as e:
                content = f"Error loading file: {e}"

        lang_id = self._detect_language()
        self._language_id = lang_id

        theme_id = self._resolve_theme()
        font_family = ConfigService.get_preference("editor_font", "")
        font_size = ConfigService.get_preference("editor_font_size", 0)

        settings = {
            "insertSpaces": ConfigService.get_preference("editor_insert_spaces", True),
            "tabSize":      ConfigService.get_preference("editor_tab_size", 4),
            "minimap":      ConfigService.get_preference("editor_minimap", False),
            "renderWhitespace": ConfigService.get_preference(
                "editor_render_whitespace", "selection"
            ),
            "stickyScroll": ConfigService.get_preference("editor_sticky_scroll", False),
            "fontLigatures": ConfigService.get_preference("editor_font_ligatures", False),
            "lineNumbers":  ConfigService.get_preference("editor_line_numbers", "on"),
        }

        custom_options = ConfigService.get_preference("editor_overrides", {})

        self._eval_js(
            "EdithBridge.init({}, {}, {}, {}, {}, true, {}, {})".format(
                json.dumps(content),
                json.dumps(lang_id or "plaintext"),
                json.dumps(theme_id),
                json.dumps(font_family or ""),
                json.dumps(font_size or 14),
                json.dumps(settings),
                json.dumps(custom_options),
            )
        )

        # Restored crash content differs from what's on disk — keep the tab
        # flagged dirty so the user can still save it.
        if content_override is not None:
            self._eval_js("EdithBridge.markDirty()")

    def _detect_language(self):
        filename = self.open_file.filename
        ext = filename.rsplit(".", 1)[-1] if "." in filename else ""

        if ext:
            assoc = ConfigService.get_preference("syntax_associations", {})
            if ext in assoc:
                return assoc[ext]
            if ext in EXT_TO_MONACO:
                return EXT_TO_MONACO[ext]

        basename = filename.lower()
        if basename == "dockerfile":
            return "dockerfile"
        if basename in ("makefile", "gnumakefile"):
            return "shell"
        if basename in (".bashrc", ".bash_profile", ".zshrc", ".profile"):
            return "shell"

        return "plaintext"

    def _resolve_theme(self):
        from edith.monaco_languages import resolve_theme

        return resolve_theme(ConfigService.get_preference("syntax_scheme", ""))

    # ------------------------------------------------------------------ #
    #  Preview                                                             #
    # ------------------------------------------------------------------ #

    def is_previewing(self) -> bool:
        return self._preview_kind is not None and self._preview_btn.get_active()

    def toggle_preview(self):
        """Switch between source and preview, if this file has one."""
        if self.is_previewing():
            self.show_source()
        elif self._preview_kind and self._loaded:
            self._preview_btn.set_active(True)

    def show_source(self):
        if self.is_previewing():
            self._source_btn.set_active(True)

    def _on_preview_toggled(self, btn):
        if btn.get_active():
            if self._preview is None:
                self._preview = PreviewView(self._preview_kind)
                self._stack.add_named(self._preview, "preview")
            self._stack.set_visible_child_name("preview")
            self._refresh_preview()
            self._preview.focus_content()
        else:
            btn.set_sensitive(self._loaded)
            self._stack.set_visible_child_name("source")
            self._webview.grab_focus()

    def _refresh_preview(self):
        """Render the editor's current text, unsaved edits included."""
        if not self.is_previewing() or not self._loaded:
            return

        def received(webview, result):
            try:
                text = webview.evaluate_javascript_finish(result).to_string()
            except GLib.Error as e:
                log.warning("could not read the text to preview: %s", e.message)
                return
            self._preview.show_text(text)

        self._webview.evaluate_javascript(
            "EdithBridge.getContent()", -1, None, None, None, received
        )

    # ------------------------------------------------------------------ #
    #  Public API                                                          #
    # ------------------------------------------------------------------ #

    def show_find(self):
        self.show_source()
        self._eval_js("EdithBridge.showFind()")

    def show_replace(self):
        self.show_source()
        self._eval_js("EdithBridge.showReplace()")

    def hide_search(self):
        self._eval_js("EdithBridge.hideFind()")

    def find_next(self):
        self._eval_js(
            "editor.getAction('editor.action.nextMatchFindAction').run()"
        )

    def find_prev(self):
        self._eval_js(
            "editor.getAction('editor.action.previousMatchFindAction').run()"
        )

    def goto_line(self, line: int):
        self.show_source()
        self._eval_js(f"EdithBridge.gotoLine({line})")

    def toggle_wrap(self):
        self._eval_js("EdithBridge.toggleWrap()")

    def save_to_disk(self, on_done=None, on_error=None):
        """Async save: ask Monaco for content (formatting first if configured)
        and write it to the local file.

        Then on_done(token) — upload the file, and once the server has it,
        pass the token to mark_saved(). If the local write fails, on_error(exc)
        instead; the user has already been told.

        The tab is not marked clean here: until the server has the file, the
        edits aren't saved.
        """
        self._pending_save_callback = (on_done, on_error)
        format_on_save = ConfigService.get_preference("editor_format_on_save", False)
        flag = "true" if format_on_save else "false"
        self._eval_js(f"EdithBridge.savePrepare({flag})")

    def apply_scheme(self, scheme_id: str):
        self._eval_js(f"EdithBridge.setTheme({json.dumps(scheme_id)})")

    def apply_font(self, font_family: str, font_size: int):
        self._eval_js(
            f"EdithBridge.setFont({json.dumps(font_family)}, {json.dumps(font_size)})"
        )

    def set_language(self, lang_id):
        self._language_id = lang_id
        self._eval_js(
            f"EdithBridge.setLanguage({json.dumps(lang_id or 'plaintext')})"
        )

    def set_indent(self, insert_spaces: bool, tab_size: int):
        self._eval_js(
            f"EdithBridge.setIndent({'true' if insert_spaces else 'false'}, {tab_size})"
        )

    def set_line_ending(self, eol: str):
        self._line_ending = eol
        self._eval_js(f"EdithBridge.setLineEnding({json.dumps(eol)})")

    def set_minimap(self, enabled: bool):
        self._eval_js(f"EdithBridge.setMinimap({'true' if enabled else 'false'})")

    def set_render_whitespace(self, mode: str):
        self._eval_js(f"EdithBridge.setRenderWhitespace({json.dumps(mode)})")

    def set_sticky_scroll(self, enabled: bool):
        self._eval_js(
            f"EdithBridge.setStickyScroll({'true' if enabled else 'false'})"
        )

    def set_font_ligatures(self, enabled: bool):
        self._eval_js(
            f"EdithBridge.setFontLigatures({'true' if enabled else 'false'})"
        )

    def set_line_numbers(self, mode: str):
        self._eval_js(f"EdithBridge.setLineNumbers({json.dumps(mode)})")

    def apply_custom_options(self, opts: dict):
        self._eval_js(f"EdithBridge.setCustomOptions({json.dumps(opts)})")

    def undo(self):
        if self.is_previewing():
            return  # it would change text the user can't see
        self._eval_js("EdithBridge.undo()")

    def redo(self):
        if self.is_previewing():
            return  # it would change text the user can't see
        self._eval_js("EdithBridge.redo()")

    def trigger_action(self, action_id: str):
        self._eval_js(f"EdithBridge.triggerAction({json.dumps(action_id)})")

    def get_language_name(self) -> str:
        return get_language_name(self._language_id or "plaintext")

    def get_language_id(self):
        return self._language_id

    def get_line_ending(self) -> str:
        return self._line_ending

    def get_word_wrap(self) -> bool:
        return self._word_wrap

    def get_cursor_position(self) -> tuple[int, int]:
        return self._cursor_line, self._cursor_col

    def mark_saved(self, token):
        """The server has the text saved under `token` (from save_to_disk).

        Marks the buffer clean at that version, so anything typed while the
        upload ran stays dirty — and undoing back to it reads as clean.
        """
        generation, version = token
        if generation != self._generation or version is None:
            return  # the editor was rebuilt since; its versions mean nothing now
        self._uploaded_version = version
        self._eval_js(f"EdithBridge.markCleanAt({json.dumps(version)})")

    @staticmethod
    def _save_error_message(error):
        if isinstance(error, UnencodableError):
            # Translators: {encoding} is e.g. "latin-1"; {chars} the offending text
            return _(
                "Not saved: this file is {encoding}, which can't hold "
                "\u201c{chars}\u201d."
            ).format(encoding=_ENCODING_NAMES.get(error.encoding, error.encoding),
                     chars=error.chars)
        return _("Not saved: {error}").format(error=error)

    def reload_from_disk(self):
        """Re-read the local file and replace editor content."""
        try:
            content, self.open_file.encoding = read_text(self.open_file.local_path)
        except Exception:
            return
        self._eval_js(
            "EdithBridge.setContent({})".format(json.dumps(content))
        )
        self._refresh_preview()
