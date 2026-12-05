"""Tests for the draft engine, playing full games over a fake in-memory network.
Member 2 - Yessica

The fake bus keeps message order per sender/receiver pair (like Member 1's
reliable layer) but mixes up the order between different pairs.
"""
import hashlib
import random
import unittest
from collections import Counter, deque

from deck import deal_age, load_database_strict
from draft_engine import COMPLETE, DraftEngine
from draft_interfaces import (GameRulesInterface, LivenessInterface,
                              PendingMember3Rules, ResolveResult)
from draft_protocol import (ACTION_ANNOUNCE, ACTIONS, BUILD, CARD_COMMIT, CARD_REVEAL, ERROR,
                            COMMITMENT_MISMATCH, DISCARD, HAND_PASS, OUT_OF_PHASE,
                            WONDER_STAGE, make_card_commit, pass_target)

DB = load_database_strict()


class FakeRules(GameRulesInterface):
    """Fake rules for testing only: every action is allowed and free."""
    implemented = True

    def __init__(self, fallback_builds=False):
        self.fallback_builds = fallback_builds
        self.reveals, self.announces, self.age_ends, self.set_aside = [], [], [], []
        self.game_ended = False
        self._result = None
        self._stage = 0

    def attach(self, ctx):
        self.ctx = ctx

    def message_types(self):
        return frozenset()

    def on_message(self, *a):
        pass

    def legal_actions(self, age, turn, hand):
        pref = ACTIONS[(age + turn + self.ctx.my_seat) % 3]
        return [(hand[0], pref)] + [(c, a) for c in hand for a in ACTIONS if (c, a) != (hand[0], pref)]

    def on_turn6_set_aside(self, age, card_id):
        self.set_aside.append((age, card_id))

    def on_reveal(self, seat, age, turn, action, card_id):
        self.reveals.append((seat, age, turn, action, card_id))

    def begin_resolve(self, age, turn, card_id, action):
        if action == BUILD:
            self._result = (ResolveResult(DISCARD) if self.fallback_builds else
                            ResolveResult(BUILD, {"coins": 0, "resources_bought": []}))
        elif action == WONDER_STAGE:
            self._stage += 1
            self._result = ResolveResult(WONDER_STAGE, stage_index=self._stage)
        else:
            self._result = ResolveResult(DISCARD)

    def poll_resolve(self):
        r, self._result = self._result, None
        return r

    def on_action_announce(self, seat, announce):
        self.announces.append((seat, announce))

    def begin_age_end(self, age):
        self.age_ends.append(age)

    def age_end_complete(self, age):
        return True

    def begin_game_end(self):
        self.game_ended = True


class FixedLiveness(LivenessInterface):
    def __init__(self, live, log=lambda *_: None):
        super().__init__(0, log)
        self._seats = frozenset(live)
        self.timeouts = []

    def on_barrier_timeout(self, age, turn, barrier, missing):
        self.timeouts.append((age, turn, barrier, missing))


class Bus:
    def __init__(self, seed=0, tamper=None):
        self.channels = {}
        self.engines = {}
        self.rng = random.Random(seed)
        self.sent = []          # (src, dst, type, payload)
        self.errors = []        # (reporter, seat, code)
        self.tamper = tamper

    def transport(self, seat):
        bus = self

        class T:
            def broadcast(self, t, p):
                for dst in bus.engines:
                    if dst != seat:
                        bus.enqueue(seat, dst, t, p)

            def send_to_seat(self, dst, t, p):
                bus.enqueue(seat, dst, t, p)

            def report_violation(self, off, code, detail):
                bus.errors.append((seat, off, code))
                # Like DraftPeer: the real transport broadcasts ERROR (RFC 11.2).
                for dst in bus.engines:
                    if dst != seat:
                        bus.sent.append((seat, dst, ERROR, {"code": code, "offending_peer": off,
                                                            "detail": detail}))
        return T()

    def enqueue(self, src, dst, t, p):
        p = dict(p)
        if self.tamper:
            p = self.tamper(src, dst, t, p)
        self.sent.append((src, dst, t, p))
        if dst in self.engines:
            self.channels.setdefault((src, dst), deque()).append((t, p))

    def run(self, limit=100000):
        for e in self.engines.values():
            e.start()
        for _ in range(limit):
            ready = [k for k, q in self.channels.items() if q]
            if not ready:
                for e in self.engines.values():
                    e.tick()
                if not any(q for q in self.channels.values()):
                    return
                continue
            src, dst = self.rng.choice(ready)
            t, p = self.channels[(src, dst)].popleft()
            self.engines[dst].on_message(src, t, p)
            for e in self.engines.values():
                e.tick()


def make_game(k, seed=b"s", rules_factory=FakeRules, live=None, bus_seed=0, tamper=None,
              clock=None):
    shared = hashlib.sha256(seed).digest()
    decks = {a: deal_age(DB, a, k, shared)[0] for a in (1, 2, 3)}
    bus = Bus(bus_seed, tamper)
    live = frozenset(range(k)) if live is None else frozenset(live)
    for seat in sorted(live):
        kw = {"clock": clock} if clock else {}
        bus.engines[seat] = DraftEngine(
            DB, k, seat, decks, rules_factory(), bus.transport(seat),
            liveness=FixedLiveness(live), auto=True, log=lambda *_: None, **kw)
    return bus, decks


class FullDraftTests(unittest.TestCase):
    def run_full(self, k, bus_seed=0, **kw):
        bus, decks = make_game(k, bus_seed=bus_seed, **kw)
        bus.run()
        for e in bus.engines.values():
            self.assertEqual(e.state, COMPLETE, "seat {} stuck in {} {}".format(e.seat, e.state, e.slot))
            self.assertEqual(len(e.history), 18)
            self.assertEqual(e.violations, [])
        self.assertEqual(bus.errors, [])
        return bus, decks

    def test_all_player_counts_complete_three_ages(self):
        for k in range(3, 8):
            bus, _ = self.run_full(k, bus_seed=k)
            for e in bus.engines.values():
                self.assertEqual(e.rules.age_ends, [1, 2, 3])
                self.assertTrue(e.rules.game_ended)

    def test_many_interleavings(self):
        for seed in range(15):
            self.run_full(4, bus_seed=seed)

    def test_every_card_accounted_for_each_age(self):
        bus, decks = self.run_full(5)
        for age in (1, 2, 3):
            used = Counter()
            for e in bus.engines.values():
                used.update(h["card_id"] for h in e.history if h["age"] == age)
                used[e.set_aside[age]] += 1
            self.assertEqual(used, Counter(decks[age]), "Age {}".format(age))

    def test_hand_pass_directions_and_sizes(self):
        k = 4
        bus, _ = self.run_full(k)
        passes = [(s, d, p) for s, d, t, p in bus.sent if t == HAND_PASS]
        self.assertEqual(len(passes), 18 * k)
        for src, dst, p in passes:
            self.assertEqual(dst, pass_target(p["age"], src, range(k)))
            self.assertEqual(len(p["cards"]), 0 if p["turn"] == 6 else 7 - p["turn"])
        # Age I left: seat 0 -> 3 ; Age II right: seat 0 -> 1
        self.assertTrue(any(s == 0 and d == 3 and p["age"] == 1 for s, d, p in passes))
        self.assertTrue(any(s == 0 and d == 1 and p["age"] == 2 for s, d, p in passes))

    def test_received_hand_is_exactly_what_neighbor_passed(self):
        bus, _ = self.run_full(3)
        for e in bus.engines.values():
            for h in e.history:
                src_engine = bus.engines[h["received_from"]]
                src_hist = next(x for x in src_engine.history
                                if x["age"] == h["age"] and x["turn"] == h["turn"])
                self.assertEqual(src_hist["passed_to"], e.seat)

    def test_hidden_cards_never_on_wire(self):
        bus, _ = self.run_full(4)
        for src, dst, t, p in bus.sent:
            if t == CARD_REVEAL:
                self.assertEqual("card_id" in p, p["action"] == BUILD)
            if t == ACTION_ANNOUNCE and p["action"] != BUILD:
                self.assertNotIn("card_id", p)
        # Each wire message type count: commit/reveal/announce broadcast per turn.
        counts = Counter(t for _, _, t, _ in bus.sent)
        self.assertEqual(counts[CARD_COMMIT], 18 * 4 * 3)
        self.assertEqual(counts[CARD_REVEAL], 18 * 4 * 3)
        self.assertEqual(counts[ACTION_ANNOUNCE], 18 * 4 * 3)

    def test_turn6_second_card_has_no_wire_message(self):
        bus, _ = self.run_full(3)
        for e in bus.engines.values():
            for age in (1, 2, 3):
                h6 = next(h for h in e.history if h["age"] == age and h["turn"] == 6)
                self.assertEqual(h6["passed_cards"], [])
                self.assertEqual(len(e.rules.set_aside), 3)

    def test_all_three_actions_exercised_and_reported_to_rules(self):
        bus, _ = self.run_full(3)
        e = bus.engines[0]
        self.assertEqual({h["announced"] for h in e.history}, set(ACTIONS))
        self.assertEqual(len(e.rules.announces), 18 * 3)   # own + others
        self.assertEqual(len(e.rules.reveals), 18 * 3)

    def test_build_fallback_to_discard_is_accepted(self):
        bus, _ = self.run_full(3, rules_factory=lambda: FakeRules(fallback_builds=True))
        e = bus.engines[0]
        self.assertTrue(any(h["committed"] == BUILD and h["announced"] == DISCARD for h in e.history))

    def test_disconnected_seat_is_skipped(self):
        bus, _ = make_game(4, live=[0, 1, 3])
        bus.run()
        for e in bus.engines.values():
            self.assertEqual(e.state, COMPLETE)
        passes = {(s, d, p["age"]) for s, d, t, p in bus.sent if t == HAND_PASS}
        self.assertIn((3, 1, 1), passes)   # Age I left of 3 skips 2
        self.assertIn((1, 3, 2), passes)   # Age II right of 1 skips 2


class PlaceholderTests(unittest.TestCase):
    def test_placeholder_runs_discard_only_and_says_so(self):
        logs = []
        bus, _ = make_game(3, rules_factory=PendingMember3Rules)
        for e in bus.engines.values():
            e.log = logs.append
        bus.run()
        for e in bus.engines.values():
            self.assertEqual(e.state, COMPLETE)
            self.assertEqual({h["announced"] for h in e.history}, {DISCARD})
            self.assertFalse(e.rules.implemented)
        text = "\n".join(logs)
        self.assertIn("PLACEHOLDER GAME RULES ACTIVE", text)
        self.assertIn("[MEMBER 3 PENDING]", text)
        self.assertIn("NOT computed", text)


class ViolationTests(unittest.TestCase):
    def test_tampered_build_reveal_detected_and_barrier_stalls(self):
        def tamper(src, dst, t, p):
            if t == CARD_REVEAL and src == 0 and p["action"] == BUILD:
                p["card_id"] = "Loom" if p["card_id"] != "Loom" else "Press"
            return p
        now = [0.0]
        bus, _ = make_game(3, tamper=tamper, clock=lambda: now[0])
        bus.run()
        codes = {(off, code) for _, off, code in bus.errors}
        self.assertIn((0, COMMITMENT_MISMATCH), codes)
        e = bus.engines[1]
        self.assertNotEqual(e.state, COMPLETE)
        now[0] = 100.0
        e.tick()
        self.assertTrue(e.liveness.timeouts)   # handed to Member 4 hook
        self.assertEqual(e.liveness.timeouts[0][2], "CARD_REVEAL")

    def test_announce_must_match_reveal(self):
        def tamper(src, dst, t, p):
            if t == ACTION_ANNOUNCE and src == 1 and p["action"] == DISCARD:
                p = {"action": WONDER_STAGE, "age": p["age"], "turn": p["turn"], "stage_index": 1}
            return p
        bus, _ = make_game(3, tamper=tamper)
        bus.run()
        self.assertIn((1, COMMITMENT_MISMATCH), {(o, c) for _, o, c in bus.errors})

    def test_hand_pass_from_wrong_neighbor(self):
        bus, _ = make_game(3)
        e = bus.engines[0]
        e.start()
        # Seat 0 receives Age I hands from its right neighbour (seat 1), not seat 2.
        e.on_message(2, HAND_PASS, {"age": 1, "turn": 1, "cards": ["Loom"] * 6})
        self.assertEqual(e.violations[-1][1], OUT_OF_PHASE)

    def test_out_of_window_commit(self):
        bus, _ = make_game(3)
        e = bus.engines[0]
        e.start()
        e.on_message(1, CARD_COMMIT, make_card_commit(3, 1, "a" * 64))
        self.assertEqual(e.violations[-1][1], OUT_OF_PHASE)
        e.on_message(1, CARD_COMMIT, make_card_commit(1, 2, "b" * 64))   # next turn: buffered
        self.assertEqual(len(e.violations), 1)

    def test_conflicting_commit(self):
        bus, _ = make_game(3)
        e = bus.engines[0]
        e.start()
        e.on_message(1, CARD_COMMIT, make_card_commit(1, 1, "a" * 64))
        e.on_message(1, CARD_COMMIT, make_card_commit(1, 1, "c" * 64))
        self.assertEqual(e.violations[-1][1], COMMITMENT_MISMATCH)

    def test_reveal_without_commit_and_malformed(self):
        bus, _ = make_game(3)
        e = bus.engines[0]
        e.start()
        e.on_message(1, CARD_REVEAL, {"age": 1, "turn": 1, "action": DISCARD, "nonce": "00" * 32})
        self.assertEqual(e.violations[-1][1], OUT_OF_PHASE)
        e.on_message(2, CARD_COMMIT, {"age": 1, "turn": 1})
        self.assertEqual(e.violations[-1][1], "MALFORMED_MESSAGE")

    def test_commit_timeout_goes_to_member4_hook(self):
        now = [0.0]
        bus, _ = make_game(3, clock=lambda: now[0])
        e = bus.engines[0]
        e.start()          # commits own card; nobody else runs
        now[0] = 9.0
        e.tick()
        self.assertEqual(e.liveness.timeouts[0][2], "CARD_COMMIT")
        self.assertEqual(e.liveness.timeouts[0][3], frozenset({1, 2}))

    def test_rules_can_report_violation_through_engine(self):
        bus, _ = make_game(3)
        e = bus.engines[0]
        seen = []
        e.liveness.on_protocol_violation = lambda seat, code, detail: seen.append((seat, code))
        e.start()
        e.rules.ctx.report_violation(2, "SCORE_MISMATCH", "total does not match")
        self.assertEqual(e.violations[-1][:2], (2, "SCORE_MISMATCH"))
        self.assertIn((0, 2, "SCORE_MISMATCH"), bus.errors)   # ERROR broadcast
        self.assertEqual(seen, [(2, "SCORE_MISMATCH")])        # reached Member 4

    def test_rules_get_engine_clock(self):
        now = [5.0]
        bus, _ = make_game(3, clock=lambda: now[0])
        e = bus.engines[0]
        e.start()
        self.assertEqual(e.rules.ctx.clock(), 5.0)


class InteractiveChoiceTests(unittest.TestCase):
    def test_invalid_then_valid_choice(self):
        bus, _ = make_game(3, rules_factory=PendingMember3Rules)
        e = bus.engines[0]
        e.auto = False
        e.start()
        self.assertTrue(e.awaiting_choice)
        e.submit_choice(1, BUILD)       # not offered by placeholder
        e.tick()
        self.assertTrue(e.awaiting_choice)
        e.submit_choice(99, DISCARD)    # bad index
        e.tick()
        self.assertTrue(e.awaiting_choice)
        e.submit_choice(2, DISCARD)
        e.tick()
        self.assertFalse(e.awaiting_choice)
        self.assertEqual(e.my_choice["action"], DISCARD)


if __name__ == "__main__":
    unittest.main()
