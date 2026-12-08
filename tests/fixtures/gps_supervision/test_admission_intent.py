"""Protocol checks for guest automatic admission; never contacts a manager."""

from contextlib import contextmanager
import json
import sys
import unittest
from unittest.mock import Mock, patch

import control


FIRST = {"pid": 11, "group": "/first", "invocation": "1" * 32, "started": 10}
NEXT = {"pid": 12, "group": "/next", "invocation": "2" * 32, "started": 20}


class AdmissionIntentTests(unittest.TestCase):
    def setUp(self):
        self.state = None
        self.owner = FIRST
        self.manager = Mock()
        self.manager.drained.return_value = True
        self.mock_origin = self.enterContext(patch.object(
            control, "cgroup", side_effect=lambda: self.owner["group"]))
        self.mock_owner = self.enterContext(patch.object(
            control, "compositor", side_effect=lambda _: self.owner))
        self.enterContext(patch.object(control, "Manager", return_value=self.manager))
        self.enterContext(patch.object(control, "endpoints", return_value={"fixture": True}))
        self.mock_slot = self.enterContext(patch.object(control, "Slot", side_effect=self.slot))

    @contextmanager
    def slot(self, *, create=False):
        @contextmanager
        def transaction():
            yield

        def save(state):
            self.state = state

        yield Mock(load=lambda: self.state, save=save, transaction=transaction)

    def request(self, action, ticket=None, argument=None):
        with patch.object(sys, "argv", ["control.py", json.dumps([action, ticket, argument])]):
            return control.main()

    def test_one_automatic_offer_does_not_start_or_rotate_jobs(self):
        offered = self.request("auto-prepare", argument=FIRST["invocation"])
        self.assertEqual(offered["result"], "prepared")
        saved = self.state
        self.assertEqual(self.request("auto-prepare", argument=FIRST["invocation"]),
                         {"result": "auto-suppressed"})
        self.assertIs(self.state, saved)
        self.manager.call.assert_not_called()

    def test_delayed_pre_prepare_after_stop_never_mints_an_offer(self):
        queued = ("auto-prepare", None, FIRST["invocation"])
        old = self.request("prepare")["ticket"]
        self.assertEqual(self.request("stop", old), {"result": "stopped"})
        self.manager.call.assert_called_once_with("--job-mode=replace-irreversibly", "stop",
                                                  control.session_unit(old))
        stopped = self.state
        self.assertEqual(self.request(*queued), {"result": "auto-suppressed"})
        self.assertIs(self.state, stopped)
        new = self.request("prepare")["ticket"]
        self.assertNotEqual(new, old)
        self.assertEqual(self.request(*queued), {"result": "auto-suppressed"})
        self.assertEqual(self.request("start", old), {"result": "stale"})
        self.assertEqual(self.request("start", new), {"result": "submitted"})

    def test_old_offer_never_changes_a_newer_owners_slot(self):
        self.request("prepare")
        self.owner = NEXT
        self.assertEqual(self.request("auto-prepare", argument=NEXT["invocation"]),
                         {"result": "auto-suppressed"})
        new = self.request("prepare")["ticket"]
        saved = self.state
        self.assertEqual(self.request("auto-prepare", argument=FIRST["invocation"]),
                         {"result": "stale"})
        self.assertEqual(self.state["ticket"], new)
        self.assertIs(self.state, saved)
        self.manager.call.assert_not_called()

    def test_copied_invocation_from_outside_owner_cgroup_is_rejected_before_slot(self):
        self.mock_origin.side_effect = None
        self.mock_origin.return_value = "/competitor"
        self.assertEqual(self.request("auto-prepare", argument=FIRST["invocation"]),
                         {"result": "wrong-owner"})
        self.mock_slot.assert_not_called()
        self.manager.call.assert_not_called()

    def test_stop_without_confirmed_drain_still_suppresses_auto_offer(self):
        ticket = self.request("prepare")["ticket"]
        self.manager.drained.return_value = False
        self.assertEqual(self.request("stop", ticket), {"result": "unknown"})
        self.assertEqual(self.state["phase"], "closing")
        self.assertEqual(self.request("auto-prepare", argument=FIRST["invocation"]),
                         {"result": "auto-suppressed"})
        self.assertEqual(self.request("prepare"), {"result": "busy"})

    def test_owner_change_during_validation_cannot_publish_offer(self):
        self.mock_owner.side_effect = [FIRST, FIRST, NEXT]
        self.assertEqual(self.request("auto-prepare", argument=FIRST["invocation"]),
                         {"result": "unknown"})
        self.assertIsNone(self.state)
        self.manager.call.assert_not_called()

    def test_malformed_auto_request_is_rejected_before_probing_owner(self):
        for ticket, argument in ((None, None), (None, 123), (None, "bad"),
                                 ("f" * 32, FIRST["invocation"])):
            self.assertEqual(self.request("auto-prepare", ticket, argument),
                             {"result": "invalid"})
        self.mock_owner.assert_not_called()
        self.mock_slot.assert_not_called()
        self.manager.call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
