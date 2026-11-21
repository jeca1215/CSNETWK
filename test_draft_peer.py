"""Tests for how DraftPeer receives draft messages (no real sockets).
Member 2 - Yessica
"""
import unittest
from collections import deque

from draft_interfaces import PendingMember3Rules
from draft_peer import DraftPeer, _PeerTransport
from draft_protocol import CARD_COMMIT, HAND_PASS
from packet import create_session_id

ADDR = ("127.0.0.1", 50001)


def make_peer(rules=None):
    peer = object.__new__(DraftPeer)          # skip socket setup in __init__
    peer.verbose = False
    peer.lobby_id = create_session_id("unit-room")
    peer.my_id = 1
    peer.channels = {2: {"address": ADDR, "name": "B", "next_seq": 1, "expected_seq": 1,
                         "pending": None, "queue": deque(), "failed": False}}
    peer.ring = [1, 2]
    peer.seat_of = {1: 0, 2: 1}
    peer.rules = rules or PendingMember3Rules()
    peer.engine = None
    peer.early_messages = []
    # Initialize the shared message-handler registry
    peer.message_handlers = {}

    # Register Member 2 and Member 3 message types
    for msg_type in peer.owned_types():
        peer.register_handler(
            msg_type,
            lambda peer_id, payload, t=msg_type:
                peer.dispatch(peer_id, t, payload)
        )
    peer.sent = []
    peer.transmit = lambda pid, t, p, seq, flags=0, ack=0: peer.sent.append((pid, t, p, seq, flags, ack))
    return peer


def msg(t, seq, payload, sender=2, flags=0, session=None):
    return {"message_type": t, "flags": flags, "sequence_number": seq, "ack_number": 0,
            "sender_id": sender, "payload": payload,
            "session_id": (session or create_session_id("unit-room")).hex()}


class RecordingEngine:
    def __init__(self):
        self.got = []

    def on_message(self, seat, t, p):
        self.got.append((seat, t, p))


class ReceivePathTests(unittest.TestCase):
    def test_in_order_delivered_once_and_acked(self):
        peer = make_peer()
        peer.engine = RecordingEngine()
        peer.handle_message(msg(CARD_COMMIT, 1, {"x": 1}), ADDR)
        self.assertEqual(peer.engine.got, [(1, CARD_COMMIT, {"x": 1})])   # seat, not peer id
        self.assertEqual(peer.sent[-1][3:], (0, 0x01, 1))                  # bare ACK for seq 1
        # Retransmitted duplicate: re-ACKed, NOT delivered again (RFC 6.4).
        peer.handle_message(msg(CARD_COMMIT, 1, {"x": 1}, flags=0x02), ADDR)
        self.assertEqual(len(peer.engine.got), 1)
        self.assertEqual(peer.sent[-1][5], 1)

    def test_out_of_order_not_delivered(self):
        peer = make_peer()
        peer.engine = RecordingEngine()
        peer.handle_message(msg(HAND_PASS, 3, {}), ADDR)
        self.assertEqual(peer.engine.got, [])
        self.assertEqual(peer.sent[-1][5], 0)        # acks highest consumed (0)

    def test_wrong_address_or_session_ignored(self):
        peer = make_peer()
        peer.engine = RecordingEngine()
        peer.handle_message(msg(CARD_COMMIT, 1, {}), ("127.0.0.1", 9))
        peer.handle_message(msg(CARD_COMMIT, 1, {}, session=create_session_id("other")), ADDR)
        self.assertEqual(peer.engine.got, [])
        self.assertEqual(peer.sent, [])

    def test_early_messages_buffered_until_engine_exists(self):
        peer = make_peer()
        peer.handle_message(msg(CARD_COMMIT, 1, {"early": True}), ADDR)
        self.assertEqual(len(peer.early_messages), 1)
        self.assertEqual(peer.sent[-1][5], 1)          # still ACKed immediately

    def test_member3_types_routed_only_when_registered(self):
        class Rules(PendingMember3Rules):
            def __init__(self):
                super().__init__()
                self.got = []

            def message_types(self):
                return frozenset({0x0E})

            def on_message(self, seat, t, p):
                self.got.append((seat, t, p))
        rules = Rules()
        peer = make_peer(rules)
        peer.engine = RecordingEngine()
        peer.handle_message(msg(0x0E, 1, {"resource": "ORE", "qty": 1}), ADDR)
        self.assertEqual(rules.got, [(1, 0x0E, {"resource": "ORE", "qty": 1})])
        self.assertEqual(peer.engine.got, [])

    def test_directed_send_uses_member1_queue_and_respects_failed_channel(self):
        peer = make_peer()
        calls = []
        peer.send_next = calls.append
        t = _PeerTransport(peer)
        t.send_to_seat(1, HAND_PASS, {"age": 1, "turn": 1, "cards": []})
        self.assertEqual(calls, [2])
        self.assertEqual(peer.channels[2]["queue"][0][0], HAND_PASS)
        peer.channels[2]["failed"] = True
        t.send_to_seat(1, HAND_PASS, {"age": 1, "turn": 2, "cards": []})
        self.assertEqual(calls, [2])                   # not retried on failed channel


if __name__ == "__main__":
    unittest.main()
