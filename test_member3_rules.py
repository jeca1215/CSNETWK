"""Integration tests: Member 3's rules inside Member 2's engine on a fake network.
Complete games (3-7 peers, 3 Ages) plus trading, timeout and cheating scenarios."""
import hashlib
import unittest
from collections import Counter
from types import SimpleNamespace

from deck import deal_age
from draft_engine import COMPLETE, DraftEngine
from draft_protocol import (ACTION_ANNOUNCE, BUILD, DISCARD, DRAFT_MESSAGE_TYPES, ERROR,
                            MALFORMED_MESSAGE, WONDER_STAGE)
from member3_rules import AGE_MISMATCH, SCORE_MISMATCH, Member3Rules
from rules_protocol import (AGE_END, GAME_END, RESOURCE_BUY, RESOURCE_OFFER, RESOURCE_QUERY,
                            SCORE_REPORT, make_score_report)
from test_draft_engine import DB, Bus, FixedLiveness

WONDERS = ("Alexandria", "Babylon", "Ephesos", "Gizah", "Halikarnassus", "Olympia", "Rhodos")


class RulesBus(Bus):
    """Member 2's Bus, but messages 0x0E-0x13 go to the rules module."""

    def run(self, limit=500000):
        for e in self.engines.values():
            e.start()
        for _ in range(limit):
            ready = [k for k, q in self.channels.items() if q]
            if not ready:
                self.tick_all()
                if not any(q for q in self.channels.values()):
                    return
                continue
            src, dst = self.rng.choice(ready)
            t, p = self.channels[(src, dst)].popleft()
            engine = self.engines[dst]
            if t in DRAFT_MESSAGE_TYPES:
                engine.on_message(src, t, p)
            else:
                engine.rules.on_message(src, t, p)
            self.tick_all()
        raise AssertionError("network never went idle")

    def tick_all(self):
        for e in self.engines.values():
            e.tick()
            e.rules.tick()


def make_game(k, seed="m3", bus_seed=0, tamper=None, both_sides=False, clock=None, live=None):
    shared = hashlib.sha256(seed.encode()).digest()
    decks = {a: deal_age(DB, a, k, shared)[0] for a in (1, 2, 3)}
    order = sorted(WONDERS, key=lambda n: hashlib.sha256(shared + n.encode()).digest())[:k]
    side = lambda n: "B" if both_sides and hashlib.sha256(shared + n.encode()).digest()[-1] & 1 else "A"
    wonders = {s: (n, side(n)) for s, n in enumerate(order)}
    bus = RulesBus(bus_seed, tamper)
    live = frozenset(range(k)) if live is None else frozenset(live)
    for seat in sorted(live):
        kw = {"clock": clock} if clock else {}
        bus.engines[seat] = DraftEngine(
            DB, k, seat, decks, Member3Rules(**kw), bus.transport(seat),
            liveness=FixedLiveness(live), wonder_for_seat=wonders, auto=True,
            log=lambda *_: None, **kw)
    return bus


def finished(bus):
    for e in bus.engines.values():
        assert e.state == COMPLETE, "seat {} stuck in {}".format(e.seat, e.state)
        assert e.rules.game_over, "seat {} never sent GAME_END".format(e.seat)


class FullGameTests(unittest.TestCase):
    def run_game(self, k, **kw):
        bus = make_game(k, **kw)
        bus.run()
        finished(bus)
        return bus

    def assert_consistent(self, bus):
        engines = list(bus.engines.values())
        ref = engines[0].rules
        for e in engines:
            r = e.rules
            self.assertEqual(e.violations, [], "seat {}".format(e.seat))
            for s, b in r.boards.items():            # identical boards on every peer
                self.assertEqual((b.coins, b.built, b.stages_built),
                                 (ref.boards[s].coins, ref.boards[s].built, ref.boards[s].stages_built))
                self.assertGreaterEqual(b.coins, 0)
            self.assertEqual(r.final, ref.final)
            self.assertEqual(r.winner, ref.winner)
            self.assertEqual(r.tokens, ref.tokens)
        self.assertEqual(bus.errors, [])

    def test_all_player_counts_agree(self):
        for k in range(3, 8):
            bus = self.run_game(k, seed="count{}".format(k), bus_seed=k)
            self.assert_consistent(bus)
            counts = Counter(t for _, _, t, _ in bus.sent)
            self.assertEqual(counts[GAME_END], k * (k - 1))        # exactly one per peer
            self.assertEqual(counts[SCORE_REPORT], k * (k - 1))
            self.assertEqual(counts[AGE_END], 3 * k * (k - 1))
            self.assertEqual(counts[RESOURCE_QUERY], counts[RESOURCE_OFFER])

    def test_trading_chaining_and_stages_actually_happen(self):
        queries = buys = builds = stages = 0
        for i in range(8):
            bus = self.run_game(4, seed="trade{}".format(i), bus_seed=i, both_sides=(i % 2 == 1))
            self.assert_consistent(bus)
            counts = Counter(t for _, _, t, _ in bus.sent)
            queries += counts[RESOURCE_QUERY]
            buys += counts[RESOURCE_BUY]
            for _, _, t, p in bus.sent:
                if t == ACTION_ANNOUNCE:
                    builds += p["action"] == BUILD
                    stages += p["action"] == WONDER_STAGE
        self.assertGreater(queries, 0)
        self.assertEqual(queries, buys)            # every query led to a purchase in healthy runs
        self.assertGreater(builds, 0)

    def test_many_interleavings_same_result(self):
        results = set()
        for bus_seed in range(6):
            bus = self.run_game(5, seed="same", bus_seed=bus_seed)
            self.assert_consistent(bus)
            results.add(repr(sorted(bus.engines[0].rules.final.items())))
        self.assertEqual(len(results), 1)           # delivery order never changes the outcome

    def test_total_equals_sum_and_winner_has_max(self):
        bus = self.run_game(3, seed="sum")
        r = bus.engines[0].rules
        for s in r.final.values():
            self.assertEqual(s["total"], sum(s[f] for f in
                             ("military", "treasury", "wonder", "civilian", "scientific",
                              "commercial", "guilds")))
        self.assertEqual(r.final[r.winner]["total"], max(s["total"] for s in r.final.values()))


class CheatingTests(unittest.TestCase):
    def test_free_ride_announce_is_detected(self):
        """A peer that announces a paid BUILD as zero-cost is flagged by the others."""
        seen = {"n": 0}

        def tamper(src, dst, t, p):
            if (t == ACTION_ANNOUNCE and src == 0 and p["action"] == BUILD
                    and (p["cost_paid"]["coins"] or p["cost_paid"]["resources_bought"])):
                seen["n"] += 1
                p = dict(p, cost_paid={"coins": 0, "resources_bought": []})
            return p

        flagged = False
        for i in range(10):
            seen["n"] = 0
            bus = make_game(4, seed="cheat{}".format(i), tamper=tamper, bus_seed=i)
            bus.run()
            if seen["n"]:
                codes = {(off, code) for _, off, code in bus.errors}
                self.assertIn((0, MALFORMED_MESSAGE), codes)
                flagged = True
                break
        self.assertTrue(flagged, "no paid build happened in 10 games")

    def test_lying_age_end_is_flagged(self):
        def tamper(src, dst, t, p):
            return dict(p, shields=p["shields"] + 5) if t == AGE_END and src == 1 else p

        bus = make_game(3, seed="shield", tamper=tamper)
        bus.run()
        errors = [p for _, _, t, p in bus.sent if t == ERROR]
        self.assertTrue(any(p["code"] == AGE_MISMATCH and p["offending_peer"] == 1 for p in errors))

    def test_lying_score_report_is_flagged_and_blocks_game_end(self):
        def tamper(src, dst, t, p):
            if t == SCORE_REPORT and src == 2:
                p = dict(p, treasury=p["treasury"] + 1, total=p["total"] + 1)
            return p

        bus = make_game(3, seed="score", tamper=tamper)
        bus.run()
        errors = [p for _, _, t, p in bus.sent if t == ERROR]
        self.assertTrue(any(p["code"] == SCORE_MISMATCH and p["offending_peer"] == 2 for p in errors))
        for seat in (0, 1):        # honest peers refuse to close the session
            self.assertFalse(bus.engines[seat].rules.game_over)

    def test_disputed_score_times_out_as_score_report_barrier(self):
        ctx, _ = stub_ctx()
        now = [0.0]
        calls = []
        ctx.liveness = SimpleNamespace(
            on_barrier_timeout=lambda age, turn, barrier, missing:
                calls.append((age, turn, barrier, missing)))
        rules = Member3Rules(clock=lambda: now[0])
        rules.attach(ctx)
        rules.score_started = 0.0
        rules.score_rx = {0: {}, 1: {}, 2: {}}
        rules.score_flagged.add(2)
        now[0] = 10.1
        rules.tick()
        self.assertEqual(calls, [(3, 6, "SCORE_REPORT", frozenset({2}))])

    def test_disconnected_disputed_seat_no_longer_blocks_game_end(self):
        live = {0, 1, 2}
        ctx, sent = stub_ctx()
        ctx.live_seats = lambda: frozenset(live)
        rules = Member3Rules()
        rules.attach(ctx)
        scores = {seat: {"military": 0, "treasury": 1, "wonder": 0,
                         "civilian": seat, "scientific": 0, "commercial": 0,
                         "guilds": 0, "total": seat + 1, "coins": 3}
                  for seat in live}
        rules.final = scores
        rules.score_rx = {seat: make_score_report(scores[seat]) for seat in live}
        rules.score_flagged.add(2)
        rules._check_scores()
        self.assertFalse(rules.game_end_sent)
        live.remove(2)
        rules._check_scores()
        self.assertTrue(rules.game_end_sent)
        self.assertEqual(sent[-1][1], GAME_END)


def stub_ctx(my_seat=0, wonders=None, clock=None):
    sent = []
    wonders = wonders or {0: ("Gizah", "A"), 1: ("Rhodos", "A"), 2: ("Alexandria", "A")}
    ctx = SimpleNamespace(
        db=DB, num_players=3, my_seat=my_seat, wonder_for_seat=wonders,
        broadcast=lambda t, p: sent.append(("ALL", t, p)),
        send_to_seat=lambda s, t, p: sent.append((s, t, p)),
        live_seats=lambda: frozenset({0, 1, 2}), log=lambda *_: None)
    return ctx, sent


class TradingScenarioTests(unittest.TestCase):
    """Seat 0 = Gizah (Stone). Right neighbour (seat 1) = Rhodos (Ore); left (seat 2) = Alexandria."""

    def setUp(self):
        self.now = [0.0]
        self.ctx, self.sent = stub_ctx()
        self.timeouts = []
        self.rules = Member3Rules(clock=lambda: self.now[0],
                                  on_resource_timeout=lambda s, d: self.timeouts.append(s))
        self.rules.attach(self.ctx)
        self.me = self.rules.boards[0]

    def test_legal_actions_hide_unaffordable_builds(self):
        acts = self.rules.legal_actions(1, 1, ["Barracks", "Altar", "Aqueduct"])
        self.assertIn(("Barracks", BUILD), acts)       # buy 1 ore from seat 1
        self.assertIn(("Altar", BUILD), acts)          # free
        self.assertNotIn(("Aqueduct", BUILD), acts)    # not an Age I card to afford: 3 stone
        self.assertEqual([a for c, a in acts if c == "Barracks"][-1], DISCARD)
        self.assertNotIn(WONDER_STAGE, [a for _, a in acts])   # needs 2 stone

    def test_full_purchase_flow(self):
        self.rules.begin_resolve(1, 1, "Barracks", BUILD)
        self.assertEqual(self.sent, [(1, RESOURCE_QUERY, {"resource": "ORE", "qty": 1})])
        self.assertIsNone(self.rules.poll_resolve())
        self.rules.on_message(1, RESOURCE_OFFER, {"resource": "ORE", "qty_available": 1,
                                                  "price_per_unit": 2})
        result = self.rules.poll_resolve()
        self.assertEqual(result.action, BUILD)
        self.assertEqual(result.cost_paid, {"coins": 2, "resources_bought": [
            {"from_seat": 1, "resource": "ORE", "qty": 1}]})
        self.assertEqual(self.sent[-1], (1, RESOURCE_BUY, {"resource": "ORE", "qty": 1, "coins": 2}))

    def test_seller_replies_with_buyer_specific_price(self):
        sctx, ssent = stub_ctx(my_seat=1)
        seller = Member3Rules()
        seller.attach(sctx)
        seller.boards[0].add_card("East Trading Post")      # buyer (seat 0) buys ore from RIGHT for 1
        seller.on_message(0, RESOURCE_QUERY, {"resource": "ORE", "qty": 1})
        self.assertEqual(ssent[-1], (0, RESOURCE_OFFER, {"resource": "ORE", "qty_available": 1,
                                                         "price_per_unit": 1}))
        seller.on_message(0, RESOURCE_QUERY, {"resource": "CLAY", "qty": 1})   # none: still replies
        self.assertEqual(ssent[-1][2]["qty_available"], 0)

    def test_timeout_retries_once_then_discards_and_reports(self):
        self.rules.begin_resolve(1, 1, "Barracks", BUILD)
        self.now[0] = 5.0
        self.assertIsNone(self.rules.poll_resolve())
        self.assertEqual(len([m for m in self.sent if m[1] == RESOURCE_QUERY]), 2)   # re-sent once
        self.now[0] = 10.0
        result = self.rules.poll_resolve()
        self.assertEqual(result.action, DISCARD)           # BUILD -> DISCARD (RFC 7.9)
        self.assertEqual(self.timeouts, [1])               # handed to Member 4's hook
        self.assertEqual(len([m for m in self.sent if m[1] == RESOURCE_QUERY]), 2)

    def test_falls_back_to_other_neighbour(self):
        self.rules.boards[2].add_card("Lumber Yard")       # left neighbour makes wood
        self.rules.boards[1].add_card("Ore Vein")
        self.rules.boards[0].coins = 5
        self.rules.begin_resolve(1, 1, "Stockade", BUILD)  # needs 1 wood; only seat 2 has it
        self.assertEqual(self.sent[0][0], 2)
        self.now[0], silent_rounds = 5.0, 0
        self.rules.poll_resolve()
        self.now[0] = 10.0
        self.assertEqual(self.rules.poll_resolve().action, DISCARD)   # seat 2 is the only source

    def test_bad_offer_price_is_flagged_and_not_used(self):
        self.rules.begin_resolve(1, 1, "Barracks", BUILD)
        self.rules.on_message(1, RESOURCE_OFFER, {"resource": "ORE", "qty_available": 1,
                                                  "price_per_unit": 1})   # we have no discount
        self.assertTrue(any(m[1] == ERROR and m[2]["code"] == MALFORMED_MESSAGE for m in self.sent))
        self.assertEqual(self.rules.poll_resolve().action, DISCARD)

    def test_olympia_free_build_inferred_once_per_age(self):
        wonders = {0: ("Olympia", "A"), 1: ("Rhodos", "A"), 2: ("Alexandria", "A")}
        ctx, sent = stub_ctx(wonders=wonders)
        r = Member3Rules()
        r.attach(ctx)
        me = r.boards[0]
        me.add_stage()
        me.add_stage()                                     # stage 2 = free build
        zero = lambda card, turn: {"action": BUILD, "age": 1, "turn": turn, "card_id": card,
                                   "cost_paid": {"coins": 0, "resources_bought": []}}
        self.assertIsNone(r.on_action_announce(0, zero("Aqueduct", 1)))     # unjustified otherwise
        r.legal_actions(1, 2, ["Walls"])                                    # flush turn 1
        self.assertIn(1, r.olympia_used[0])
        self.assertIsNotNone(r.on_action_announce(0, zero("Walls", 2)))     # spent for Age I
        r.legal_actions(2, 1, ["Walls"])
        self.assertTrue(r.free_ok(0, 2))                                   # refreshed in Age II


class BeforeAttachTests(unittest.TestCase):
    def test_safe_to_ask_game_over_and_tick_during_lobby(self):
        rules = Member3Rules()          # play.py does this before the draft starts
        self.assertFalse(rules.game_over)
        rules.tick()


class CoinEffectTests(unittest.TestCase):
    def test_stage_and_card_coin_gains_applied_once_at_turn_end(self):
        wonders = {0: ("Ephesos", "A"), 1: ("Rhodos", "A"), 2: ("Alexandria", "A")}
        ctx, _ = stub_ctx(wonders=wonders)
        r = Member3Rules()
        r.attach(ctx)
        me = r.boards[0]
        me.add_stage()
        me.add_card("Sawmill")                             # 2 Wood pays Ephesos stage 2
        stage = {"action": WONDER_STAGE, "age": 1, "turn": 1, "stage_index": 2}
        self.assertIsNone(r.on_action_announce(0, stage))
        self.assertEqual(me.coins, 3)                      # nothing changes mid-turn
        r.legal_actions(1, 2, ["Altar"])
        self.assertEqual((me.coins, me.stages_built), (3 + 9, 2))
        bad = {"action": WONDER_STAGE, "age": 1, "turn": 2, "stage_index": 2}   # replayed stage
        self.assertIsNotNone(r.on_action_announce(0, bad))
        r.legal_actions(1, 3, ["Altar"])
        self.assertEqual((me.coins, me.stages_built), (12, 2))   # no second payout
        tavern = {"action": BUILD, "age": 1, "turn": 3, "card_id": "Tavern",
                  "cost_paid": {"coins": 0, "resources_bought": []}}
        r.on_action_announce(0, tavern)
        r.legal_actions(1, 4, ["Altar"])
        self.assertEqual(me.coins, 17)                     # Tavern: +5 once


if __name__ == "__main__":
    unittest.main()
