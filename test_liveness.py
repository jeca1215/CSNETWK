"""Member 4 - Lennard: tests for liveness.py (no sockets; fake network + fake clock).

    python -m unittest test_liveness
"""

import unittest

from liveness import (DISCONNECT_REASONS, MALFORMED_MESSAGE, QUORUM_LOST, TIMEOUT, USER_QUIT,
                      Liveness, NullNet, make_disconnect, make_error, new_incident_id,
                      parse_disconnect, parse_error)


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class FakeNet(NullNet):
    def __init__(self):
        self.errors, self.disconnects, self.pings, self.dropped = [], [], [], []
        self.aborted = False
        self.missing = {}        # barrier -> (broadcast_missing, directed_missing)

    def broadcast_error(self, payload):
        self.errors.append(payload)

    def broadcast_disconnect(self, payload):
        self.disconnects.append(payload)

    def send_ping(self, seat):
        self.pings.append(seat)

    def barrier_missing(self, barrier):
        return self.missing.get(barrier, (frozenset(), frozenset()))

    def on_seat_dropped(self, seat):
        self.dropped.append(seat)

    def on_abort(self):
        self.aborted = True


def make(k=4, me=0):
    clock, net = Clock(), FakeNet()
    return Liveness(k, me, net=net, log=lambda *_: None, clock=clock), net, clock


class PayloadTests(unittest.TestCase):
    def test_incident_id_is_16_lower_hex(self):
        iid = new_incident_id()
        self.assertEqual(len(iid), 16)
        self.assertEqual(iid, iid.lower())
        int(iid, 16)

    def test_error_round_trip(self):
        p = make_error(TIMEOUT, 2, "x", "0123456789abcdef")
        self.assertEqual(parse_error(p, 4), p)

    def test_bad_errors_rejected(self):
        for bad in ({"code": "NOPE", "offending_peer": 1, "detail": ""},
                    {"code": TIMEOUT, "offending_peer": 9, "detail": ""},
                    {"code": TIMEOUT, "offending_peer": True, "detail": ""},
                    {"code": TIMEOUT, "offending_peer": 1},
                    {"code": TIMEOUT, "offending_peer": 1, "detail": "", "incident_id": "XYZ"},
                    "not a dict"):
            with self.assertRaises(ValueError):
                parse_error(bad, 4)

    def test_disconnect_payloads(self):
        for reason in DISCONNECT_REASONS:
            self.assertEqual(parse_disconnect(make_disconnect(reason, 1), 4)["peer"], 1)
        self.assertNotIn("peer", make_disconnect(USER_QUIT))
        with self.assertRaises(ValueError):
            parse_disconnect({"reason": "BORED"}, 4)
        with self.assertRaises(ValueError):
            make_error("BAD", 0, "")


class StrikeTests(unittest.TestCase):
    """Broadcast barriers: two T_TURN_TIMEOUT windows in a row -> dropped, no vote."""

    def test_two_windows_drop_the_seat(self):
        live, net, clock = make()
        net.missing["CARD_COMMIT"] = (frozenset({2}), frozenset())
        live.on_barrier_timeout(1, 3, "CARD_COMMIT", frozenset({2}))
        self.assertIn(2, live.live_seats())
        clock.now += 7.9
        live.tick()
        self.assertIn(2, live.live_seats())         # still inside the second window
        clock.now += 0.2
        live.tick()
        self.assertNotIn(2, live.live_seats())
        self.assertEqual(net.disconnects[-1], {"reason": TIMEOUT, "peer": 2})
        self.assertEqual(net.dropped, [2])

    def test_catching_up_clears_the_strike(self):
        live, net, clock = make()
        net.missing["CARD_REVEAL"] = (frozenset({1}), frozenset())
        live.on_barrier_timeout(1, 1, "CARD_REVEAL", frozenset({1}))
        net.missing["CARD_REVEAL"] = (frozenset(), frozenset())   # their reveal arrived
        live.tick()
        clock.now += 20
        live.tick()
        self.assertIn(1, live.live_seats())
        self.assertEqual(live.strikes, {})

    def test_missing_hand_pass_needs_a_vote_not_a_strike(self):
        live, net, clock = make()
        b = "HAND_PASS/ACTION_ANNOUNCE"
        net.missing[b] = (frozenset(), frozenset({3}))
        live.on_barrier_timeout(1, 1, b, frozenset({3}))
        clock.now += 8.1
        live.tick()
        self.assertIn(3, live.live_seats())         # NOT dropped by us alone
        self.assertEqual(net.errors[-1]["code"], TIMEOUT)
        self.assertEqual(net.errors[-1]["offending_peer"], 3)
        self.assertIn("incident_id", net.errors[-1])

    def test_score_report_single_miss(self):
        live, net, _ = make()
        live.on_barrier_timeout(3, 6, "SCORE_REPORT", frozenset({1}))
        self.assertNotIn(1, live.live_seats())

    def test_age_end_single_miss(self):
        live, net, _ = make()
        live.on_barrier_timeout(2, 6, "AGE_END", frozenset({2}))
        self.assertNotIn(2, live.live_seats())


class IncidentTests(unittest.TestCase):
    """Private exchanges: only dropped once EVERY other live peer agrees (RFC 7.9)."""

    def test_originator_needs_everyone(self):
        live, net, _ = make(k=4, me=0)
        live.on_resource_timeout(1, "no offer")
        iid = net.errors[-1]["incident_id"]
        self.assertIn(1, live.live_seats())
        live.on_error_received(2, make_error(TIMEOUT, 1, "corroborated", iid))
        self.assertIn(1, live.live_seats())         # seat 3 hasn't agreed yet
        live.on_error_received(3, make_error(TIMEOUT, 1, "corroborated", iid))
        self.assertNotIn(1, live.live_seats())

    def test_other_peer_pings_twice_then_corroborates(self):
        live, net, clock = make(k=4, me=2)
        iid = "00000000000000aa"
        live.on_error_received(0, make_error(TIMEOUT, 1, "no offer", iid))
        self.assertEqual(net.pings, [1])
        clock.now += 5.1
        live.tick()
        self.assertEqual(net.pings, [1, 1])          # retried once
        self.assertEqual(net.errors, [])
        clock.now += 5.1
        live.tick()
        self.assertEqual(net.errors[-1], make_error(TIMEOUT, 1, "corroborated: no PONG after 2 PINGs", iid))
        self.assertIn(1, live.live_seats())          # seat 3 still hasn't agreed
        live.on_error_received(3, make_error(TIMEOUT, 1, "corroborated", iid))
        self.assertNotIn(1, live.live_seats())

    def test_pong_means_no_corroboration(self):
        live, net, clock = make(k=4, me=2)
        iid = "00000000000000bb"
        live.on_error_received(0, make_error(TIMEOUT, 1, "no offer", iid))
        clock.now += 1
        live.on_pong(1)
        clock.now += 20
        live.tick()
        live.on_error_received(3, make_error(TIMEOUT, 1, "corroborated", iid))
        self.assertEqual(net.errors, [])             # we never echoed it
        self.assertIn(1, live.live_seats())          # our vote is missing -> no consensus

    def test_reports_about_a_different_incident_do_not_count(self):
        live, net, _ = make(k=4, me=0)
        live.on_resource_timeout(1, "no offer")
        live.on_error_received(2, make_error(TIMEOUT, 1, "x", "1111111111111111"))
        live.on_error_received(3, make_error(TIMEOUT, 1, "x", "2222222222222222"))
        self.assertIn(1, live.live_seats())

    def test_suspect_does_not_ping_itself(self):
        live, net, _ = make(k=4, me=1)
        live.on_error_received(0, make_error(TIMEOUT, 1, "no offer", "00000000000000cc"))
        self.assertEqual(net.pings, [])
        self.assertIn(1, live.live_seats())

    def test_channel_failure_starts_an_incident(self):
        live, net, _ = make()
        live.on_channel_failed(3)
        self.assertIn(3, live.live_seats())
        self.assertEqual(net.errors[-1]["code"], TIMEOUT)


class DisconnectTests(unittest.TestCase):
    def test_voluntary_leave_is_immediate_and_not_rebroadcast(self):
        live, net, _ = make()
        live.on_disconnect_received(2, make_disconnect(USER_QUIT, 2))
        self.assertNotIn(2, live.live_seats())
        self.assertEqual(net.disconnects, [])

    def test_report_about_someone_else_is_only_logged(self):
        live, net, _ = make()
        live.on_disconnect_received(2, make_disconnect(TIMEOUT, 3))
        self.assertIn(3, live.live_seats())

    def test_dropping_below_three_aborts(self):
        live, net, _ = make(k=3, me=0)
        live.on_disconnect_received(1, make_disconnect(USER_QUIT, 1))
        self.assertTrue(live.aborted)
        self.assertTrue(net.aborted)
        self.assertEqual(live.live_seats(), frozenset({0, 1, 2}))
        self.assertEqual(net.disconnects[-1], {"reason": QUORUM_LOST, "peer": 0})

    def test_everyone_dropping_me_aborts(self):
        live, net, _ = make(k=4, me=0)
        for seat in (1, 2, 3):
            live.on_disconnect_received(seat, make_disconnect(TIMEOUT, 0))
        self.assertTrue(live.aborted)

    def test_malformed_messages_do_not_crash(self):
        live, net, _ = make()
        live.on_error_received(1, {"code": "???"})
        live.on_error_received(1, "garbage")
        live.on_disconnect_received(1, {"reason": "BORED"})
        self.assertEqual([e["code"] for e in net.errors], [MALFORMED_MESSAGE] * 3)
        self.assertEqual(len(live.live_seats()), 4)

    def test_user_quit(self):
        live, net, _ = make(me=3)
        live.user_quit()
        self.assertEqual(net.disconnects, [{"reason": USER_QUIT, "peer": 3}])

    def test_violation_is_logged_but_seat_stays(self):
        live, net, _ = make()
        live.on_protocol_violation(2, "COMMITMENT_MISMATCH", "bad reveal")
        self.assertIn(2, live.live_seats())
        self.assertEqual(live.errors_sent[-1][0], "COMMITMENT_MISMATCH")


if __name__ == "__main__":
    unittest.main()
