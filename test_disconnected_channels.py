"""Regression tests for reliable UDP sends after a player disconnects."""

import unittest
from collections import deque
from types import SimpleNamespace
from unittest.mock import Mock

from member4_peer import Member4Peer
from rules_protocol import SCORE_REPORT


class DisconnectedChannelTests(unittest.TestCase):

    def setUp(self):
        # Create a peer without opening sockets or starting the game.
        self.peer = Member4Peer.__new__(Member4Peer)

        self.peer.my_id = 10
        self.peer.name = "Alice"
        self.peer.ring = [10, 20, 30]
        self.peer.seat_of = {10: 0, 20: 1, 30: 2}

        # Bob (seat 1) has been officially disconnected.
        self.peer.liveness = SimpleNamespace(live={0, 2})
        self.peer.disconnected_peers = set()

        self.peer.channels = {
            20: {
                "name": "Bob",
                "failed": False,
                "pending": {"seq": 5},
                "queue": deque([(SCORE_REPORT, {"old": True})]),
            },
            30: {
                "name": "Charlie",
                "failed": False,
                "pending": None,
                "queue": deque(),
            },
        }

        self.peer.pending_resends = []
        self.peer.log = Mock()
        self.peer.send_next = Mock()

    def test_drop_clears_pending_and_queued_messages(self):
        self.peer.on_seat_dropped(1)

        self.assertIsNone(self.peer.channels[20]["pending"])
        self.assertEqual(len(self.peer.channels[20]["queue"]), 0)

        # Remaining channels are not affected.
        self.assertIsNone(self.peer.channels[30]["pending"])
        self.assertTrue(self.peer.channels_idle())

        # The existing hand-pass recovery is preserved.
        self.assertEqual(len(self.peer.pending_resends), 1)

    def test_direct_send_to_disconnected_peer_is_skipped(self):
        self.peer.send_reliable_to(20, SCORE_REPORT, {"total": 42})

        self.assertEqual(len(self.peer.channels[20]["queue"]), 1)
        self.peer.send_next.assert_not_called()

    def test_direct_send_to_missing_channel_does_not_crash(self):
        self.peer.send_reliable_to(99, SCORE_REPORT, {"total": 42})
        self.peer.send_next.assert_not_called()

    def test_direct_send_to_failed_channel_is_skipped(self):
        self.peer.channels[30]["failed"] = True

        self.peer.send_reliable_to(30, SCORE_REPORT, {"total": 42})
        self.assertEqual(len(self.peer.channels[30]["queue"]), 0)
        self.peer.send_next.assert_not_called()

    def test_direct_send_to_active_peer_still_works(self):
        payload = {"total": 42}

        self.peer.send_reliable_to(30, SCORE_REPORT, payload)

        self.assertEqual(
            list(self.peer.channels[30]["queue"]),
            [(SCORE_REPORT, payload)]
        )
        self.peer.send_next.assert_called_once_with(30)


if __name__ == "__main__":
    unittest.main()
