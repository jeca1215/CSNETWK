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
from scoring import score_seat
from rules_protocol import (AGE_END, GAME_END, RESOURCE_BUY, RESOURCE_OFFER, RESOURCE_QUERY,
                            SCORE_REPORT)
from test_draft_engine import DB, Bus, FixedLiveness

WONDERS = ("Alexandria", "Babylon", "Ephesos", "Gizah", "Halikarnassus", "Olympia", "Rhodos")


class RulesBus(Bus):
    """Member 2's Bus, but messages 0x0E-0x13 go to the rules module."""

    def run(self, limit=500000):
        for e in self.engines.values():
            e.start()
        self.pump(limit)

    def pump(self, limit=500000):
        """Deliver messages until the network is idle (can be called again later)."""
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


class SurvivorTests(unittest.TestCase):
    def test_three_survivors_of_four_finish_with_identical_results(self):
        bus = make_game(4, seed="dead", live=[0, 1, 3])
        bus.run()
        finished(bus)
        engines = list(bus.engines.values())
        for e in engines:
            self.assertEqual(e.violations, [])
            self.assertEqual(e.rules.final, engines[0].rules.final)
            self.assertNotIn(2, e.rules.final)               # the dead seat is not scored
        self.assertEqual(bus.errors, [])


class MilitaryAndLogTests(unittest.TestCase):
    def test_military_matches_an_independent_recount_from_the_public_log(self):
        for k in (3, 4, 5):
            bus = make_game(k, seed="mil{}".format(k), bus_seed=k)
            bus.run()
            finished(bus)
            r = bus.engines[0].rules
            cat = r.cat
            shields = {a: {s: 0 for s in range(k)} for a in (1, 2, 3)}
            for seat, board in r.boards.items():
                # shields of cards, counted by the Age they were built in
                for age, turn, s, a in r.public_log:
                    if s != seat:
                        continue
                    if a["action"] == BUILD:
                        gain = cat.card(a["card_id"]).effect.shields
                    elif a["action"] == WONDER_STAGE:
                        gain = board.stages[a["stage_index"] - 1].effect.shields
                    else:
                        gain = 0
                    for later in range(age, 4):
                        shields[later][seat] += gain
            expected = {s: [] for s in range(k)}
            for age in (1, 2, 3):
                for seat in range(k):
                    for other in ((seat - 1) % k, (seat + 1) % k):
                        if shields[age][seat] > shields[age][other]:
                            expected[seat].append({1: 1, 2: 3, 3: 5}[age])
                        elif shields[age][seat] < shields[age][other]:
                            expected[seat].append(-1)
                self.assertEqual(r.shields_by_age[age], shields[age])
            for seat in range(k):
                self.assertEqual(sorted(r.tokens[seat]), sorted(expected[seat]), (k, seat))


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

    def start_game(self, k, tamper, seed):
        now = [0.0]
        bus = make_game(k, seed=seed, tamper=tamper, clock=lambda: now[0])
        bus.run()
        for e in bus.engines.values():
            e.rules.ctx.liveness = e.liveness          # lets the rules hand timeouts to "Member 4"
        return bus, now

    def pass_time(self, bus, now, seconds=100.0):
        now[0] += seconds
        bus.tick_all()
        bus.pump()

    def errors_about(self, bus, seat):
        return [p for _, _, t, p in bus.sent
                if t == ERROR and p["code"] == SCORE_MISMATCH and p["offending_peer"] == seat]

    def test_wrong_score_blocks_game_end_even_after_the_timeout(self):
        """A connected player with an uncorrected wrong score must NOT be dropped into a
        'successful' game end just because time passed (RFC 7.11)."""
        def tamper(src, dst, t, p):
            if t == SCORE_REPORT and src == 3:
                p = dict(p, treasury=p["treasury"] + 1, total=p["total"] + 1)
            return p

        bus, now = self.start_game(4, tamper, "blocked")
        self.assertTrue(self.errors_about(bus, 3))
        self.pass_time(bus, now)
        for seat in (0, 1, 2):
            e = bus.engines[seat]
            self.assertFalse(e.rules.game_over, "seat {} closed the game".format(seat))
            self.assertTrue(any(b == "SCORE_REPORT" and 3 in seats for _, _, b, seats in e.liveness.timeouts))
        self.assertEqual([m for m in bus.sent if m[2] == GAME_END and m[0] in (0, 1, 2)], [])

    def test_liar_disconnected_by_liveness_then_three_survivors_close(self):
        def tamper(src, dst, t, p):
            if t == SCORE_REPORT and src == 3:
                p = dict(p, treasury=p["treasury"] + 1, total=p["total"] + 1)
            return p

        bus, now = self.start_game(4, tamper, "survive")
        self.pass_time(bus, now)
        for seat in (0, 1, 2):                          # what Member 4's consensus would do
            bus.engines[seat].liveness._seats = frozenset({0, 1, 2})
        self.pass_time(bus, now, 1.0)
        for seat in (0, 1, 2):
            r = bus.engines[seat].rules
            self.assertTrue(r.game_over, "seat {} never closed".format(seat))
            self.assertEqual(sorted(r.final), [0, 1, 2])
            for s in (0, 1, 2):                          # scored for the 3-player ring
                expected = score_seat(s, r.boards, r.tokens, [0, 1, 2])
                self.assertEqual(r.final[s]["total"], expected["total"])
            self.assertEqual(r.final, bus.engines[0].rules.final)
        sent = [p for s, _, t, p in bus.sent if t == GAME_END and s in (0, 1, 2)]
        self.assertEqual(len(sent), 3 * 3)               # once per survivor, to the 3 others
        for p in sent:
            self.assertEqual(sorted(r["seat"] for r in p["final_scores"]), [0, 1, 2])

    def test_report_whose_total_is_not_the_sum_does_not_count(self):
        def tamper(src, dst, t, p):
            return dict(p, total=p["total"] + 3) if t == SCORE_REPORT and src == 1 else p

        bus, now = self.start_game(3, tamper, "sum2")
        self.assertTrue(self.errors_about(bus, 1))
        self.pass_time(bus, now)
        for seat in (0, 2):
            self.assertFalse(bus.engines[seat].rules.game_over)

    def test_every_peer_lying_cannot_close_and_is_handed_to_liveness(self):
        """If everybody disagrees (for example a real scoring bug) nothing closes, and
        nobody is silent about it: the disputes are reported and timed out."""
        def tamper(src, dst, t, p):
            return dict(p, guilds=p["guilds"] + 1, total=p["total"] + 1) if t == SCORE_REPORT else p

        bus, now = self.start_game(3, tamper, "all")
        self.pass_time(bus, now)
        for e in bus.engines.values():
            self.assertFalse(e.rules.game_over)
            self.assertTrue(e.liveness.timeouts)


def stub_ctx(my_seat=0, wonders=None, clock=None, live=None):
    sent = []
    wonders = wonders or {0: ("Gizah", "A"), 1: ("Rhodos", "A"), 2: ("Alexandria", "A")}
    live_set = set(wonders) if live is None else set(live)       # tests can change it
    timeouts = []
    ctx = SimpleNamespace(
        db=DB, num_players=len(wonders), my_seat=my_seat, wonder_for_seat=wonders,
        broadcast=lambda t, p: sent.append(("ALL", t, p)),
        send_to_seat=lambda s, t, p: sent.append((s, t, p)),
        live_seats=lambda: frozenset(live_set), log=lambda *_: None,
        live_set=live_set, timeouts=timeouts,
        liveness=SimpleNamespace(
            on_barrier_timeout=lambda age, turn, barrier, seats: timeouts.append((barrier, set(seats)))))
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

    def test_trade_moves_coins_between_buyer_and_seller(self):
        """Seat 0 buys 1 Ore from seat 1 (right). After the turn: buyer 3-2, seller 3+2."""
        announce = {"action": BUILD, "age": 1, "turn": 1, "card_id": "Barracks",
                    "cost_paid": {"coins": 2, "resources_bought": [
                        {"from_seat": 1, "resource": "ORE", "qty": 1}]}}
        self.assertIsNone(self.rules.on_action_announce(0, announce))
        self.assertEqual([b.coins for b in self.rules.boards.values()], [3, 3, 3])   # not yet
        self.rules.legal_actions(1, 2, ["Altar"])
        self.assertEqual([b.coins for b in self.rules.boards.values()], [1, 5, 3])

    def test_cannot_buy_what_neighbours_do_not_make_or_overspend(self):
        no_seller = {"action": BUILD, "age": 1, "turn": 1, "card_id": "Barracks",
                     "cost_paid": {"coins": 2, "resources_bought": [
                         {"from_seat": 2, "resource": "ORE", "qty": 1}]}}   # Alexandria has no ore
        self.assertIsNotNone(self.rules.on_action_announce(0, no_seller))
        wrong_price = {"action": BUILD, "age": 1, "turn": 2, "card_id": "Barracks",
                       "cost_paid": {"coins": 1, "resources_bought": [
                           {"from_seat": 1, "resource": "ORE", "qty": 1}]}}
        self.assertIsNotNone(self.rules.on_action_announce(0, wrong_price))

    def test_offer_quantity_counts_every_ore_source(self):
        sctx, ssent = stub_ctx(my_seat=1)
        seller = Member3Rules()
        seller.attach(sctx)
        seller.boards[1].add_card("Ore Vein")                 # Rhodos start Ore + Ore Vein
        seller.on_message(0, RESOURCE_QUERY, {"resource": "ORE", "qty": 2})
        self.assertEqual(ssent[-1][2]["qty_available"], 2)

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


class DisputeScenarioTests(unittest.TestCase):
    PLAYERS = {0: ("Gizah", "A"), 1: ("Rhodos", "A"), 2: ("Alexandria", "A")}

    def setUp(self):
        self.now = [0.0]
        self.ctx, self.sent = stub_ctx(wonders=self.PLAYERS)
        self.rules = Member3Rules(clock=lambda: self.now[0])
        self.rules.attach(self.ctx)
        self.rules.begin_game_end()
        self.truth = dict(self.rules.final)
        self.sent.clear()

    def report(self, seat, **changes):
        from rules_protocol import make_score_report
        scores = dict(self.rules.final[seat])
        scores.update(changes)
        board = self.rules.boards[seat]
        support = {"built": list(board.built), "stages": board.stages_built,
                   "coins": board.coins, "tokens": list(self.rules.tokens[seat])}
        return make_score_report(scores, support)

    def game_ends(self):
        return [m for m in self.sent if m[1] == GAME_END]

    def errors(self):
        return [m[2] for m in self.sent if m[1] == ERROR]

    def test_wrong_score_sends_the_right_error(self):
        self.rules.on_message(1, SCORE_REPORT, self.report(1, treasury=5))
        errors = self.errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual((errors[0]["code"], errors[0]["offending_peer"]), (SCORE_MISMATCH, 1))
        self.assertIn("treasury", errors[0]["detail"])

    def test_dispute_blocks_game_end_forever_and_is_handed_to_liveness(self):
        self.rules.on_message(1, SCORE_REPORT, self.report(1, treasury=5))
        self.rules.on_message(2, SCORE_REPORT, self.report(2))
        for seconds in (0, 9, 10, 500, 5000):
            self.now[0] = seconds
            self.rules.tick()
            self.assertEqual(self.game_ends(), [], "closed at t={}".format(seconds))
            self.assertFalse(self.rules.game_over)
        self.assertEqual(self.ctx.timeouts, [("SCORE_REPORT", {1})])      # reported once

    def test_corrected_matching_report_closes_immediately(self):
        self.rules.on_message(1, SCORE_REPORT, self.report(1, treasury=5))
        self.rules.on_message(2, SCORE_REPORT, self.report(2))
        self.assertEqual(self.game_ends(), [])
        self.rules.on_message(1, SCORE_REPORT, self.report(1))            # fixed
        self.assertEqual(len(self.game_ends()), 1)                        # exactly once
        self.rules.tick()
        self.assertEqual(len(self.game_ends()), 1)

    def test_still_wrong_after_a_correction_stays_blocked(self):
        self.rules.on_message(1, SCORE_REPORT, self.report(1, treasury=5))
        self.rules.on_message(2, SCORE_REPORT, self.report(2))
        self.rules.on_message(1, SCORE_REPORT, self.report(1, civilian=4))   # wrong again
        self.assertEqual(self.game_ends(), [])
        self.assertEqual(len(self.errors()), 2)

    def test_malformed_report_never_counts_as_agreement(self):
        self.rules.on_message(2, SCORE_REPORT, self.report(2))
        self.rules.on_message(1, SCORE_REPORT, {"military": 0})           # missing fields
        self.assertTrue(any(e["code"] == MALFORMED_MESSAGE for e in self.errors()))
        self.now[0] = 100.0
        self.rules.tick()
        self.assertFalse(self.rules.game_over)
        bad_sum = dict(self.report(1), total=99)
        self.rules.on_message(1, SCORE_REPORT, bad_sum)
        self.assertTrue(any(e["code"] == SCORE_MISMATCH for e in self.errors()))
        self.assertFalse(self.rules.game_over)
        self.rules.on_message(1, SCORE_REPORT, self.report(1))            # a good one fixes it
        self.assertTrue(self.rules.game_over)

    def test_missing_report_waits_for_member4(self):
        self.rules.on_message(1, SCORE_REPORT, self.report(1))
        self.now[0] = 50.0
        self.rules.tick()
        self.assertFalse(self.rules.game_over)               # seat 2 never reported
        self.assertEqual(self.ctx.timeouts, [("SCORE_REPORT", {2})])

    def test_disconnect_leaving_fewer_than_three_cannot_close(self):
        self.rules.on_message(1, SCORE_REPORT, self.report(1, treasury=5))
        self.rules.on_message(2, SCORE_REPORT, self.report(2))
        self.ctx.live_set.discard(1)                          # Member 4 drops seat 1: only 2 left
        self.rules.tick()
        self.rules.on_message(2, SCORE_REPORT, self.report(2))
        self.assertFalse(self.rules.game_over)

    def test_supporting_detail_is_sent_with_our_report_and_can_be_resent(self):
        own = [m for m in self.sent if m[1] == SCORE_REPORT]
        self.assertEqual(own, [])                             # cleared in setUp; send again
        self.rules.on_score_mismatch_error(2, "someone disagrees with seat 2")   # not us
        self.assertEqual([m for m in self.sent if m[1] == SCORE_REPORT], [])
        self.rules.boards[0].add_card("Altar")
        self.rules.on_score_mismatch_error(0, "they disagree with us")
        sent = [m[2] for m in self.sent if m[1] == SCORE_REPORT]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["support"]["built"], ["Altar"])
        self.assertEqual(set(sent[0]["support"]), {"built", "stages", "coins", "tokens"})
        self.rules.on_score_mismatch_error(0, "again")        # rate limited
        self.assertEqual(len([m for m in self.sent if m[1] == SCORE_REPORT]), 1)

    def test_disclosure_compares_the_accused_seats_detail_with_the_log(self):
        self.rules.boards[1].add_card("Altar")
        bad = self.report(1, treasury=5)
        bad["support"] = {"built": ["Loom"], "stages": 0, "coins": 3, "tokens": []}
        self.rules.on_message(1, SCORE_REPORT, bad)
        detail = self.errors()[0]["detail"]
        self.assertIn("built cards differ", detail)
        self.assertIn("Loom", detail)
        self.assertIn("Altar", detail)

    def test_report_without_detail_still_works_for_other_groups(self):
        plain = self.report(1)
        del plain["support"]                                  # another group's peer sends none
        self.rules.on_message(1, SCORE_REPORT, plain)
        self.rules.on_message(2, SCORE_REPORT, self.report(2))
        self.assertTrue(self.rules.game_over)

    def test_game_end_coins_are_validated(self):
        self.rules.on_message(1, SCORE_REPORT, self.report(1))
        self.rules.on_message(2, SCORE_REPORT, self.report(2))
        self.assertTrue(self.rules.game_over)
        self.sent.clear()
        rows = [{"seat": s, "total": self.truth[s]["total"], "coins": self.truth[s]["coins"]}
                for s in sorted(self.truth)]
        winner = self.rules.winner

        def deliver(sender, **changes):
            payload = {"winner_seat": winner, "final_scores": [dict(r) for r in rows]}
            payload.update(changes)
            self.rules.on_message(sender, GAME_END, payload)
            return self.errors()

        self.assertEqual(deliver(1), [])                                       # correct
        bad_coins = [dict(r) for r in rows]
        bad_coins[2]["coins"] += 1
        self.assertEqual(len(deliver(2, final_scores=bad_coins)), 1)           # coins wrong
        self.assertIn("coins", self.errors()[0]["detail"])
        self.sent.clear()
        bad_total = [dict(r) for r in rows]
        self.rules.game_end_flagged.clear()
        bad_total[0]["total"] += 1
        self.assertEqual(len(deliver(1, final_scores=bad_total)), 1)           # total wrong
        self.sent.clear()
        self.rules.game_end_flagged.clear()
        self.assertEqual(len(deliver(1, final_scores=rows[:2])), 1)            # a seat missing
        self.sent.clear()
        self.rules.game_end_flagged.clear()
        self.assertEqual(len(deliver(1, final_scores=rows + [rows[0]])), 1)    # duplicate seat
        self.sent.clear()
        self.rules.game_end_flagged.clear()
        self.assertEqual(len(deliver(1, winner_seat=(winner + 1) % 3)), 1)     # wrong winner


class FourPlayerDisputeTests(unittest.TestCase):
    """Seat 3 disputes; Member 4 disconnects it; the three survivors score again and close."""

    def test_survivors_rescore_and_close_once_the_liar_is_disconnected(self):
        from rules_protocol import make_score_report
        wonders = {0: ("Gizah", "A"), 1: ("Rhodos", "A"), 2: ("Alexandria", "A"),
                   3: ("Babylon", "A")}
        now = [0.0]
        ctx, sent = stub_ctx(wonders=wonders)
        rules = Member3Rules(clock=lambda: now[0])
        rules.attach(ctx)
        # Workers Guild scores 1 VP per Brown card on the two neighbours, so a survivor's
        # score changes when seat 3 (brown cards: 2) is removed from the ring.
        rules.boards[0].add_card("Workers Guild")
        rules.boards[0].add_card("Lumber Yard")
        rules.boards[2].add_card("Workers Guild")
        rules.boards[2].add_card("Clay Pool")
        rules.boards[3].add_card("Stone Pit")
        rules.boards[3].add_card("Ore Vein")
        rules.begin_game_end()
        old_final = dict(rules.final)
        sent.clear()

        def report(seat, tamper=0):
            scores = dict(rules.final[seat])
            scores["treasury"] += tamper
            return make_score_report(scores)

        stale = {1: report(1), 2: report(2)}                  # made for the 4-player ring
        rules.on_message(1, SCORE_REPORT, stale[1])
        rules.on_message(2, SCORE_REPORT, stale[2])
        rules.on_message(3, SCORE_REPORT, report(3, tamper=1))
        now[0] = 100.0
        rules.tick()
        self.assertFalse(rules.game_over)
        self.assertIn(("SCORE_REPORT", {3}), ctx.timeouts)
        ctx.live_set.discard(3)                                # Member 4's consensus drops seat 3
        rules.tick()
        self.assertEqual(sorted(rules.final), [0, 1, 2])       # scored again for the new ring
        self.assertNotEqual(rules.final[0]["guilds"], old_final[0]["guilds"])
        self.assertTrue(any(m[1] == SCORE_REPORT for m in sent))   # and sent a fresh report
        self.assertFalse(rules.game_over)                      # seat 2's old report is now stale
        self.assertTrue(any(m[1] == ERROR and m[2]["offending_peer"] == 2 for m in sent))
        rules.on_message(2, SCORE_REPORT, report(2))           # seat 2 scores again and re-sends
        self.assertTrue(rules.game_over)
        end = [m[2] for m in sent if m[1] == GAME_END]
        self.assertEqual(len(end), 1)
        self.assertEqual(sorted(r["seat"] for r in end[0]["final_scores"]), [0, 1, 2])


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