import sys
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from ach import api as ach_api


ORIGINAL = "Original selection."
REWRITE = " Revised selection.\n"
CLIPBOARD_NOTICE = "We couldn't replace the selection, so the rewrite is on your clipboard."


class SublimeCommandTests(unittest.TestCase):
    def setUp(self):
        self.window = Mock()
        self.view = Mock()
        self.view.window.return_value = self.window
        self.region = Mock()
        self.region.empty.return_value = False
        self.region.begin.return_value = 0
        self.region.end.return_value = len(ORIGINAL)
        self.view.sel.return_value = [self.region]
        self.view.get_regions.return_value = [self.region]
        self.view.change_id.return_value = (0, 0)
        self.view.substr.return_value = ORIGINAL
        self.view.is_valid.return_value = True
        self.view.is_read_only.return_value = False
        self.view.clones.return_value = []

        self.editor = Mock()
        self.editor.Region.return_value = self.region
        self.editor.load_settings.return_value = {}
        self.editor.set_timeout.side_effect = lambda callback: callback()
        package = "ach_test_plugin"
        root = Path(__file__).resolve().parents[1]
        spec = spec_from_file_location(package + ".ach_plugin", root / "ach_plugin.py")
        self.plugin = module_from_spec(spec)
        # The package points at the repo root so the plugin's relative import of
        # ach.api goes through the real import system, as it does in Sublime Text.
        package_module = ModuleType(package)
        package_module.__path__ = [str(root)]
        with patch.dict(sys.modules, {
            package: package_module,
            "sublime": self.editor,
            "sublime_plugin": SimpleNamespace(TextCommand=object, WindowCommand=object),
        }):
            spec.loader.exec_module(self.plugin)

        self.command = self.plugin.AchHumanizeSelectionCommand()
        self.command.view = self.view
        self.replace = self.plugin.AchReplacePendingCommand()
        self.replace.view = self.view
        self.view.run_command.side_effect = lambda name, args: self.replace.run(None, **args)

    def show_result(
        self, task, *, valid=True, read_only=False, current_text=ORIGINAL, during_rewrite=None
    ):
        def dispatch(window, request, on_success, cleanup):
            self.view.is_valid.return_value = valid
            self.view.is_read_only.return_value = read_only
            self.view.substr.return_value = current_text
            try:
                on_success(request())
            finally:
                cleanup()

        def poll(_started_task):
            if during_rewrite is not None:
                during_rewrite()
            return task, 0

        with patch.object(self.plugin, "_client") as client, patch.object(
            self.plugin, "_dispatch", side_effect=dispatch
        ):
            client.return_value.pollHumanize.side_effect = poll
            self.command.run(None)
            return client.return_value

    def test_rewrite_shows_progress_and_replaces_the_original_text(self):
        self.show_result({"status": "completed", "output": REWRITE})
        self.view.set_status.assert_called_once_with(
            self.plugin.REWRITE_PENDING, "Humanizing… this can take a few minutes."
        )
        self.editor.status_message.assert_called_once_with("Humanizing… this can take a few minutes.")
        self.view.replace.assert_called_once_with(None, self.region, REWRITE)
        self.editor.set_clipboard.assert_not_called()
        self.editor.message_dialog.assert_called_once_with("Humanized.")

    def test_rewrite_replaces_the_tracked_selection_after_text_is_inserted_above_it(self):
        inserted = "New text above the selection.\n"
        shifted_region = Mock()
        shifted_region.begin.return_value = len(inserted)
        shifted_region.end.return_value = len(inserted) + len(ORIGINAL)
        self.editor.Region.return_value = shifted_region

        def insert_above_selection():
            document = inserted + ORIGINAL
            self.view.change_id.return_value = (0, 1)
            self.view.get_regions.return_value = [shifted_region]
            self.view.substr.side_effect = lambda region: document[region.begin():region.end()]

        self.show_result(
            {"status": "completed", "output": REWRITE}, during_rewrite=insert_above_selection
        )

        self.view.add_regions.assert_any_call(
            self.plugin.REWRITE_PENDING, [self.region], flags=self.editor.HIDDEN
        )
        self.editor.Region.assert_called_once_with(len(inserted), len(inserted) + len(ORIGINAL))
        self.view.replace.assert_called_once_with(None, shifted_region, REWRITE)
        self.editor.set_clipboard.assert_not_called()

    def test_rewrite_settings_accept_mixed_case_and_fall_back_for_invalid_values(self):
        for settings, mode, strength in [
            ({"mode": "Academic", "strength": "HEAVY"}, "academic", "heavy"),
            ({"mode": "unsupported", "strength": 5}, "standard", "medium"),
            ({}, "standard", "medium"),
        ]:
            with self.subTest(settings=settings):
                self.editor.load_settings.return_value = settings
                client = self.show_result({"status": "unchanged"})
                client.startHumanize.assert_called_once_with(ORIGINAL, mode, strength)

    def test_closed_read_only_and_changed_views_use_the_same_clipboard_notice(self):
        for view_state in ({"valid": False}, {"read_only": True}, {"current_text": "Edited."}):
            with self.subTest(view_state=view_state):
                self.view.is_valid.return_value = True
                self.view.substr.return_value = ORIGINAL
                self.editor.reset_mock()
                self.show_result({"status": "completed", "output": REWRITE}, **view_state)
                self.view.replace.assert_not_called()
                self.editor.set_clipboard.assert_called_once_with(REWRITE)
                self.editor.message_dialog.assert_called_once_with(CLIPBOARD_NOTICE + "\n\nHumanized.")

    def test_blank_result_never_replaces_or_copies_the_selection(self):
        self.show_result({"status": "partial", "output": " \n\t", "creditsCharged": 0})
        self.view.run_command.assert_not_called()
        self.view.replace.assert_not_called()
        self.editor.set_clipboard.assert_not_called()
        self.editor.message_dialog.assert_called_once_with(
            "The rewrite came back empty, so your text wasn't changed. No credits were used. Try again."
        )

    def test_zero_balance_offers_to_buy_credits(self):
        command = self.plugin.AchShowBalanceCommand()
        command.window = self.window
        self.editor.ok_cancel_dialog.return_value = True
        with patch.object(self.plugin, "_client") as client, patch.object(
            self.plugin, "_dispatch", side_effect=lambda window, request, show: show(request())
        ), patch.object(self.plugin.webbrowser, "open") as open_url:
            client.return_value.getBalance.return_value = {"creditsRemaining": 0}
            command.run()

        self.editor.ok_cancel_dialog.assert_called_once_with("You have 0 API credits.", "Buy credits")
        open_url.assert_called_once_with(ach_api.CREDITS_URL)
        self.editor.message_dialog.assert_not_called()

    def test_clearing_highlights_reports_when_there_are_none_in_any_clone(self):
        command = self.plugin.AchClearHighlightsCommand()
        command.view = self.view
        clone = Mock()
        self.view.clones.return_value = [clone]
        self.view.get_regions.return_value = []
        clone.get_regions.side_effect = lambda key: [self.region] if key == "ach_ai" else []

        command.run(None)
        clone.erase_regions.assert_any_call("ach_ai")
        self.editor.message_dialog.assert_not_called()

        clone.get_regions.side_effect = None
        clone.get_regions.return_value = []
        command.run(None)
        self.editor.message_dialog.assert_called_once_with("There are no AI highlights to clear.")


if __name__ == "__main__":
    unittest.main()
