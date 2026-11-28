"""Sublime Text commands for AI Checker Humanizer."""

import threading
import webbrowser

import sublime
import sublime_plugin

from .ach_api import (
    ApiClient, ApiError, CREDITS_URL, KEY_URL, format_balance, format_detection,
    format_humanize, rewrite_output, should_replace, utf16_points,
)


SETTINGS = "AI Checker Humanizer.sublime-settings"
SETTINGS_ARGS = {"base_file": "${packages}/AI Checker Humanizer/" + SETTINGS}
CHECK_PENDING = "ach_check_pending"
REWRITE_PENDING = "ach_pending"
HIGHLIGHTS = {
    "ai": ("ach_ai", "region.redish"),
    "suspicious": ("ach_suspicious", "region.orangish"),
}

# These dictionaries are accessed only on Sublime's main thread.
running_checks = {}
running_rewrites = {}


def _open_settings(window):
    if not window or not window.is_valid():
        window = sublime.active_window()
    if window:
        window.run_command("edit_settings", SETTINGS_ARGS)


def _client(window):
    settings = sublime.load_settings(SETTINGS)
    key = settings.get("api_key", "")
    key = key.strip() if isinstance(key, str) else ""
    if not key:
        if sublime.ok_cancel_dialog(
            "Add your AI Checker Humanizer API key first.", "Open settings"
        ):
            _open_settings(window)
        elif sublime.ok_cancel_dialog("Create an API key on your account page.", "Get a key"):
            webbrowser.open(KEY_URL)
        return None
    return ApiClient(key)


def _show_error(window, error):
    if error.action == "settings":
        if sublime.ok_cancel_dialog(str(error), "Open settings"):
            _open_settings(window)
    elif error.action == "buy":
        _offer_credits(str(error))
    else:
        sublime.message_dialog(str(error))


def _offer_credits(message):
    if sublime.ok_cancel_dialog(message, "Buy credits"):
        webbrowser.open(CREDITS_URL)


def _dispatch(window, request, on_success, cleanup=lambda: None):
    def finish(result, error):
        try:
            if error is not None:
                _show_error(window, error)
            else:
                on_success(result)
        except (KeyError, TypeError, ValueError):
            sublime.message_dialog("Something went wrong. Try again in a minute.")
        finally:
            cleanup()

    def work():
        result, error = None, None
        try:
            result = request()
        except ApiError as failure:
            error = failure
        except Exception:
            error = ApiError("Something went wrong. Try again in a minute.")
        sublime.set_timeout(lambda: finish(result, error))

    # A rewrite can poll for minutes. Keep Sublime's async callback queue available
    # for other commands and plugins while each request runs.
    sublime.set_timeout_async(lambda: threading.Thread(target=work, daemon=True).start())


def _track_selection(view, pending_key, running, progress, already_running, empty):
    window = view.window()
    if not window:
        return None
    window_id = window.id()
    if window_id in running or view.id() in running.values():
        sublime.message_dialog(already_running)
        return None

    selections = view.sel()
    region = next((region for region in selections if not region.empty()), None)
    original = view.substr(region) if region is not None else ""
    if not original.strip():
        sublime.message_dialog(empty)
        return None

    client = _client(window)
    if client is None:
        return None

    if pending_key == CHECK_PENDING:
        for clone in view.clones():
            clone.erase_regions(CHECK_PENDING)
    running[window_id] = view.id()
    view.add_regions(pending_key, [region], flags=sublime.HIDDEN)
    view.set_status(pending_key, progress)
    if len(selections) > 1:
        progress += " Using the first non-empty selection."
    sublime.status_message(progress)

    def cleanup():
        running.pop(window_id, None)
        if view.is_valid():
            view.erase_regions(pending_key)
            view.erase_status(pending_key)

    return window, client, original, cleanup


def _set_highlights(view, groups):
    for color, (key, scope) in HIGHLIGHTS.items():
        regions = groups.get(color)
        if regions:
            view.add_regions(key, regions, scope, flags=sublime.DRAW_NO_OUTLINE)
        else:
            view.erase_regions(key)


def _detection_regions(result, original, selection_start):
    points = utf16_points(original)
    groups = {color: [] for color in HIGHLIGHTS}
    for sentence in result.get("sentences", []):
        color = sentence.get("color")
        if color not in groups:
            continue
        start = points.get(sentence.get("start"))
        end = points.get(sentence.get("end"))
        if start is not None and end is not None and start < end:
            groups[color].append(
                sublime.Region(selection_start + start, selection_start + end)
            )
    return groups


def _show_rewrite_on_clipboard(output, message):
    sublime.set_clipboard(output)
    sublime.message_dialog(
        "We couldn't replace the selection, so the rewrite is on your clipboard.\n\n" + message
    )


class AchCheckSelectionCommand(sublime_plugin.TextCommand):
    def run(self, edit):
        view = self.view
        selection = _track_selection(
            view, CHECK_PENDING, running_checks, "Checking for AI…",
            "A check is already running.", "Select the text you want to check first.",
        )
        if selection is None:
            return
        window, client, original, cleanup = selection

        def show_result(result):
            if view.is_valid():
                regions = view.get_regions(CHECK_PENDING)
                if regions:
                    region = regions[0]
                    groups = {}
                    if view.substr(region) == original:
                        groups = _detection_regions(result, original, region.begin())
                    for document_view in [view] + view.clones():
                        _set_highlights(document_view, groups)
            sublime.message_dialog(format_detection(result))

        _dispatch(window, lambda: client.detect(original), show_result, cleanup)


class AchHumanizeSelectionCommand(sublime_plugin.TextCommand):
    def run(self, edit):
        view = self.view
        selection = _track_selection(
            view, REWRITE_PENDING, running_rewrites,
            "Humanizing… this can take a few minutes.",
            "A rewrite is already running.", "Select the text you want to humanize first.",
        )
        if selection is None:
            return
        window, client, original, cleanup = selection

        settings = sublime.load_settings(SETTINGS)
        mode = settings.get("mode")
        mode = mode.lower() if isinstance(mode, str) else "standard"
        if mode not in ("standard", "academic", "casual", "concise"):
            mode = "standard"
        strength = settings.get("strength")
        strength = strength.lower() if isinstance(strength, str) else "medium"
        if strength not in ("light", "medium", "heavy"):
            strength = "medium"

        def request():
            task = client.startHumanize(original, mode, strength)
            return client.pollHumanize(task)

        def show_result(result):
            task, skipped_words = result
            output = rewrite_output(task)
            message = format_humanize(task, skipped_words)
            if output is None:
                sublime.message_dialog(message)
                return

            regions = view.get_regions(REWRITE_PENDING) if view.is_valid() else []
            if regions and not view.is_read_only():
                region = regions[0]
                view.run_command("ach_replace_pending", {
                    "begin": region.begin(), "end": region.end(),
                    "change_id": list(view.change_id()),
                    "original": original, "output": output, "message": message,
                })
            else:
                _show_rewrite_on_clipboard(output, message)

        _dispatch(window, request, show_result, cleanup)


class AchReplacePendingCommand(sublime_plugin.TextCommand):
    def run(self, edit, begin, end, change_id, original, output, message):
        view = self.view
        region = sublime.Region(begin, end)
        change_id = tuple(change_id)
        if view.change_id() != change_id:
            region = view.transform_region_from(region, change_id)
        if view.is_read_only() or not should_replace(original, view.substr(region)):
            _show_rewrite_on_clipboard(output, message)
            return

        for document_view in [view] + view.clones():
            remaining = {}
            for color, (key, _) in HIGHLIGHTS.items():
                remaining[color] = [
                    highlight for highlight in document_view.get_regions(key)
                    if highlight.end() <= region.begin() or highlight.begin() >= region.end()
                ]
            _set_highlights(document_view, remaining)
        view.replace(edit, region, output)
        sublime.set_timeout(lambda: sublime.message_dialog(message))


class AchShowBalanceCommand(sublime_plugin.WindowCommand):
    def run(self):
        def show_result(result):
            message = format_balance(result)
            if result["creditsRemaining"] == 0:
                _offer_credits(message)
            else:
                sublime.message_dialog(message)

        client = _client(self.window)
        if client is not None:
            sublime.status_message("Checking API credit balance…")
            _dispatch(self.window, client.getBalance, show_result)


class AchClearHighlightsCommand(sublime_plugin.TextCommand):
    def run(self, edit):
        had_highlights = False
        for document_view in [self.view] + self.view.clones():
            had_highlights = had_highlights or any(
                document_view.get_regions(key) for key, _ in HIGHLIGHTS.values()
            )
            _set_highlights(document_view, {})
            document_view.erase_regions(CHECK_PENDING)
        if not had_highlights:
            sublime.message_dialog("There are no AI highlights to clear.")
