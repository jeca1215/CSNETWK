"""Unit tests for Member 3's pure modules: cards, board, scoring, messages."""
import unittest
from collections import Counter

from board import (Board, can_cover, check_build, choose_build_payment, plan_build,
                   stage_affordable)
from cards import Catalog, parse_effect
from deck import load_database_strict
from draft_protocol import ProtocolError
from rules_protocol import (make_score_report, parse_resource_offer, parse_resource_query,
                            parse_score_report)
from scoring import resolve_military, science_points, score_seat, winner_seat

DB = load_database_strict()
CAT = Catalog(DB)


def boards3(me="Gizah", left="Alexandria", right="Rhodos"):
    """Seat 0 = me. In a 3-ring seat 0's left is seat 2 and right is seat 1."""
    return {0: Board(0, me, "A", CAT), 1: Board(1, right, "A", CAT), 2: Board(2, left, "A", CAT)}


class CatalogTests(unittest.TestCase):
    def test_every_card_guild_and_stage_parses(self):
        self.assertEqual(len(CAT.all_cards()), 68 - 3 + 10)   # 3 duplicate names, 10 guilds
        for name in DB["wonders"]:
            for side in "AB":
                self.assertTrue(CAT.stages(name, side))

    def test_specific_effects(self):
        self.assertEqual(CAT.card("Clay Pit").effect.slots, (("ORE", "CLAY"),))
        self.assertEqual(CAT.card("Brickyard").effect.slots, (("CLAY",), ("CLAY",)))
        self.assertFalse(CAT.card("Forum").effect.sellable)
        self.assertEqual(CAT.card("Marketplace").effect.discounts[0][0], "LR")
        self.assertEqual(CAT.card("East Trading Post").effect.discounts[0][0], "R")
        self.assertEqual(CAT.card("Tavern").effect.coins, 5)
        arena = CAT.card("Arena").effect.per_card[0]
        self.assertEqual((arena.coins, arena.vp, arena.what), (3, 1, ("STAGE",)))
        self.assertTrue(CAT.stages("Olympia", "A")[1].effect.free_build)
        self.assertTrue(CAT.stages("Olympia", "B")[2].effect.guild_copy)
        self.assertIn("LAST_CARD_FREE", CAT.stages("Babylon", "B")[1].effect.unsupported)
        self.assertIn("DISCARD_PILE_BUILD", CAT.stages("Halikarnassus", "A")[1].effect.unsupported)

    def test_unknown_text_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_effect("Do something new")


class PaymentTests(unittest.TestCase):
    def test_own_production_and_choice_slots(self):
        b = boards3()
        b[0].add_card("Clay Pit")          # ORE or CLAY
        self.assertTrue(can_cover(Counter({"ORE": 1, "STONE": 1}), b[0].slots()))
        self.assertFalse(can_cover(Counter({"ORE": 1, "CLAY": 1}), b[0].slots()))   # one slot

    def test_buy_from_cheaper_neighbour_with_trading_post(self):
        b = boards3()            # me=Gizah(STONE); left=Alexandria(GLASS); right=Rhodos(ORE)
        barracks = CAT.card("Barracks")                 # 1 Ore
        plan = plan_build(barracks, b[0], b[2], b[1])
        self.assertEqual((plan.trade_coins, plan.purchases),
                         (2, [{"side": "R", "resource": "ORE", "qty": 1}]))
        b[0].add_card("East Trading Post")             # ore from right for 1
        self.assertEqual(plan_build(barracks, b[0], b[2], b[1]).trade_coins, 1)

    def test_marketplace_and_wonder_discount_do_not_stack(self):
        b = boards3(me="Olympia")
        b[0].side = "B"
        b[0].stages = CAT.stages("Olympia", "B")
        b[0].add_stage()
        b[0].add_card("West Trading Post")
        self.assertEqual(b[0].price("ORE", "L"), 1)
        self.assertEqual(b[0].price("ORE", "R"), 1)
        self.assertEqual(b[0].price("GLASS", "L"), 2)

    def test_unsellable_and_coins_limit(self):
        b = boards3(me="Gizah", left="Alexandria", right="Rhodos")
        b[1].add_card("Caravansery")                    # not sellable
        card = CAT.card("Walls")                        # 3 Stone: we own 1 Stone slot
        b[0].coins = 1
        self.assertIsNone(plan_build(card, b[0], b[2], b[1]))   # needs 4 coins
        b[0].coins = 10
        self.assertIsNone(plan_build(CAT.card("Aqueduct"), b[0], b[2], b[1]))  # nobody has 3 stone

    def test_chain_free_and_olympia_choices(self):
        b = boards3()
        temple = CAT.card("Temple")
        self.assertIsNone(choose_build_payment(temple, b[0], b[2], b[1], False))
        self.assertEqual(choose_build_payment(temple, b[0], b[2], b[1], True).kind, "FREE_BUILD")
        b[0].add_card("Altar")                          # Altar chains to Temple
        pay = choose_build_payment(temple, b[0], b[2], b[1], True)
        self.assertEqual((pay.kind, pay.cost_paid["coins"]), ("CHAIN", 0))
        self.assertEqual(choose_build_payment(CAT.card("Loom"), b[0], b[2], b[1], False).kind, "OWN")
        self.assertIsNone(choose_build_payment(CAT.card("Altar"), b[0], b[2], b[1], False))  # dup


class CheckBuildTests(unittest.TestCase):
    def setUp(self):
        self.b = boards3()

    def check(self, card, cost, free_ok=False):
        b = self.b
        return check_build(CAT.card(card), cost, b[0], b[2], b[1], 2, 1, free_ok)

    def test_zero_cost_needs_a_reason(self):
        zero = {"coins": 0, "resources_bought": []}
        self.assertTrue(self.check("Loom", zero).ok)                 # free card
        self.assertTrue(self.check("Stone Pit", zero).ok)            # free card
        self.assertFalse(self.check("Barracks", zero).ok)            # needs ORE, none owned
        self.assertTrue(self.check("Barracks", zero, free_ok=True).ok)
        self.assertEqual(self.check("Barracks", zero, free_ok=True).kind, "FREE_BUILD")

    def test_paid_build_is_verified(self):
        ok = self.check("Barracks", {"coins": 2, "resources_bought": [
            {"from_seat": 1, "resource": "ORE", "qty": 1}]})
        self.assertTrue(ok.ok)
        self.assertEqual(ok.income, {1: 2})
        for bad in ({"coins": 1, "resources_bought": [{"from_seat": 1, "resource": "ORE", "qty": 1}]},
                    {"coins": 2, "resources_bought": [{"from_seat": 2, "resource": "ORE", "qty": 1}]},
                    {"coins": 2, "resources_bought": [{"from_seat": 0, "resource": "ORE", "qty": 1}]},
                    {"coins": 4, "resources_bought": [{"from_seat": 1, "resource": "ORE", "qty": 2}]}):
            self.assertFalse(self.check("Barracks", bad).ok, bad)

    def test_cannot_overspend(self):
        self.b[0].coins = 1
        res = self.check("Barracks", {"coins": 2, "resources_bought": [
            {"from_seat": 1, "resource": "ORE", "qty": 1}]})
        self.assertFalse(res.ok)

    def test_printed_coin_cost(self):
        self.assertTrue(self.check("Clay Pit", {"coins": 1, "resources_bought": []}).ok)
        self.assertFalse(self.check("Clay Pit", {"coins": 0, "resources_bought": []}).ok)


class ScoringTests(unittest.TestCase):
    def test_science_formula(self):
        self.assertEqual(science_points(3, 0, 0, 0), 9)
        self.assertEqual(science_points(1, 1, 1, 0), 3 + 7)
        self.assertEqual(science_points(2, 2, 2, 0), 12 + 14)
        self.assertEqual(science_points(0, 0, 0, 1), 1)
        self.assertEqual(science_points(1, 1, 0, 1), 10)               # wildcard completes the set
        self.assertEqual(science_points(2, 0, 0, 2), 16)               # best is all in Tablet

    def test_military_tokens(self):
        t = resolve_military(2, {0: 5, 1: 2, 2: 5}, [0, 1, 2])
        # seat 0: left=2 (tie), right=1 (win +3); seat 1: left=0 (loss), right=2 (loss)
        self.assertEqual(t[0], [3])
        self.assertEqual(t[1], [-1, -1])
        self.assertEqual(t[2], [3])
        self.assertEqual(sorted(resolve_military(3, {0: 0, 1: 1, 2: 2}, [0, 1, 2])[2]), [5, 5])

    def test_scoring_categories(self):
        b = boards3()
        me = b[0]
        for c in ("Altar", "Baths", "Apothecary", "Scriptorium", "Workshop", "Marketplace"):
            me.add_card(c)
        me.add_stage()
        me.coins = 8
        s = score_seat(0, b, {0: [1, -1, 3]}, [0, 1, 2])
        self.assertEqual(s["military"], 3)
        self.assertEqual(s["treasury"], 2)
        self.assertEqual(s["wonder"], 3)
        self.assertEqual(s["civilian"], 5)
        self.assertEqual(s["scientific"], 10)
        self.assertEqual(s["commercial"], 0)
        self.assertEqual(s["total"], 3 + 2 + 3 + 5 + 10)

    def test_commercial_and_guilds(self):
        b = boards3()
        b[0].add_card("Haven")             # 1 coin + 1 VP per Brown on own board
        b[0].add_card("Clay Pool")
        b[0].add_card("Lumber Yard")
        b[0].add_card("Workers Guild")     # 1 VP per Brown on neighbours
        b[1].add_card("Stone Pit")
        b[2].add_card("Ore Vein")
        b[2].add_card("Clay Pit")
        s = score_seat(0, b, {}, [0, 1, 2])
        self.assertEqual(s["commercial"], 2)
        self.assertEqual(s["guilds"], 3)

    def test_strategists_and_scientists_guild(self):
        b = boards3()
        b[0].add_card("Strategists Guild")
        b[0].add_card("Scientists Guild")
        b[0].add_card("Workshop")
        tokens = {0: [], 1: [-1, -1], 2: [-1]}
        s = score_seat(0, b, tokens, [0, 1, 2])
        self.assertEqual(s["guilds"], 3)
        self.assertEqual(s["scientific"], 4)     # gear + wildcard as gear => 2*2

    def test_olympia_b_copies_best_neighbour_guild(self):
        b = boards3(me="Olympia")
        b[0].side, b[0].stages = "B", CAT.stages("Olympia", "B")
        for _ in range(3):
            b[0].add_stage()
        b[1].add_card("Builders Guild")        # right: 1 VP per stage on L+me+R
        b[1].add_stage()
        s = score_seat(0, b, {}, [0, 1, 2])
        self.assertEqual(s["copied_guild"], "Builders Guild")
        self.assertEqual(s["guilds"], 3 + 1 + 0)

    def test_winner_tie_break_by_coins(self):
        scores = {0: {"total": 30, "coins": 2}, 1: {"total": 30, "coins": 5}, 2: {"total": 29, "coins": 9}}
        self.assertEqual(winner_seat(scores), 1)
        scores[0]["coins"] = 5
        self.assertEqual(winner_seat(scores), 0)     # full tie -> lowest seat, same everywhere

    def test_stage_needs_own_production(self):
        b = boards3(me="Gizah")                       # Gizah A stage 1 = 2 Stone, we make 1
        self.assertFalse(stage_affordable(b[0].next_stage(), b[0]))
        b[0].add_card("Stone Pit")
        self.assertTrue(stage_affordable(b[0].next_stage(), b[0]))


class MessageTests(unittest.TestCase):
    def test_validators(self):
        self.assertEqual(parse_resource_query({"resource": "ORE", "qty": 2})["qty"], 2)
        for bad in ({"resource": "GOLD", "qty": 1}, {"resource": "ORE", "qty": 0},
                    {"resource": "ORE", "qty": True}, {"resource": "ORE"}):
            with self.assertRaises(ProtocolError):
                parse_resource_query(bad)
        with self.assertRaises(ProtocolError):
            parse_resource_offer({"resource": "ORE", "qty_available": 1, "price_per_unit": 0})

    def test_score_report_sum_and_negative_military(self):
        p = make_score_report({"military": -2, "treasury": 1, "wonder": 3, "civilian": 4,
                               "scientific": 5, "commercial": 0, "guilds": 0})
        self.assertEqual(p["total"], 11)
        p["total"] = 99
        with self.assertRaises(ProtocolError):
            parse_score_report(p)


class SupportDetailTests(unittest.TestCase):
    SCORES = {"military": 0, "treasury": 1, "wonder": 0, "civilian": 2,
              "scientific": 0, "commercial": 0, "guilds": 0}
    SUPPORT = {"built": ["Altar", "Loom"], "stages": 1, "coins": 4, "tokens": [3, -1]}

    def test_support_round_trips(self):
        payload = make_score_report(self.SCORES, self.SUPPORT)
        self.assertEqual(parse_score_report(payload)["support"], self.SUPPORT)

    def test_report_without_support_is_still_valid(self):
        payload = make_score_report(self.SCORES)
        self.assertNotIn("support", payload)
        self.assertIsNone(parse_score_report(payload)["support"])

    def test_bad_support_is_ignored_not_fatal(self):
        for bad in ("text", {"built": "Altar"}, {"built": [1], "stages": 0, "coins": 0, "tokens": []},
                    {"built": [], "stages": True, "coins": 0, "tokens": []},
                    {"built": [], "stages": 0, "coins": 0, "tokens": ["x"]}):
            payload = make_score_report(self.SCORES)
            payload["support"] = bad
            parsed = parse_score_report(payload)                 # must not raise
            self.assertIsNone(parsed["support"])
            self.assertEqual(parsed["total"], 3)

    def test_worst_case_report_fits_in_one_packet(self):
        from packet import create_packet, create_session_id
        names = sorted((c.card_id for c in CAT.all_cards()), key=len, reverse=True)
        support = {"built": (names * 3)[:21], "stages": 4, "coins": 199,
                   "tokens": [5, 5, 5, 3, 3, 1, -1, -1, -1, -1]}
        scores = dict(self.SCORES, military=-12, treasury=99, civilian=99)
        packet = create_packet(0x12, make_score_report(scores, support),
                               create_session_id("room"), 1, sequence_number=99)
        self.assertLess(len(packet), 1200)


class ProdBoard(Board):
    """A board with extra production added, so we can give it exactly a stage's cost."""

    def __init__(self, *args, extra=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.extra = list(extra)

    def slots(self, sellable_only=False):
        # only the start resource plus what the test adds, so a stage's cost is the
        # ONLY thing being tested (earlier stages' production is left out on purpose)
        return [(self.start_resource,)] + self.extra


class WonderTests(unittest.TestCase):
    def all_stages(self):
        for name in DB["wonders"]:
            for side in "AB":
                for stage in CAT.stages(name, side):
                    yield name, side, stage

    def test_there_are_seven_boards_and_fourteen_sides(self):
        self.assertEqual(len(DB["wonders"]), 7)
        self.assertEqual(sum(1 for _ in self.all_stages()),
                         sum(len(CAT.stages(n, s)) for n in DB["wonders"] for s in "AB"))
        counts = {(n, s): len(CAT.stages(n, s)) for n in DB["wonders"] for s in "AB"}
        self.assertEqual(counts[("Gizah", "B")], 4)
        self.assertEqual(counts[("Rhodos", "B")], 2)
        self.assertTrue(all(c in (2, 3, 4) for c in counts.values()))

    def test_parsed_values_match_the_databases_own_simple_effects(self):
        """Independent cross-check: the JSON's simple_effects vs our text parser."""
        for name in DB["wonders"]:
            for side in "AB":
                for stage, raw in zip(CAT.stages(name, side), DB["wonders"][name][side]["stages"]):
                    simple = raw["simple_effects"]
                    label = (name, side, stage.index)
                    self.assertEqual(stage.effect.vp, simple.get("fixed_vp", 0), label)
                    self.assertEqual(stage.effect.shields, simple.get("shields", 0), label)
                    self.assertEqual(stage.effect.coins, simple.get("immediate_coins", 0), label)
                    self.assertEqual(stage.effect.science == "WILD",
                                     bool(simple.get("science_wildcard")), label)
                    self.assertEqual(dict(stage.cost_res), raw["cost"]["resources"], label)
                    self.assertEqual(stage.cost_coins, raw["cost"]["coins"], label)

    def test_stage_needs_its_exact_cost_from_own_production(self):
        for name, side, stage in self.all_stages():
            label = (name, side, stage.index)
            board = ProdBoard(0, name, side, CAT)
            board.stages_built = stage.index - 1
            self.assertEqual(board.next_stage().index, stage.index, label)
            self.assertFalse(stage_affordable(board.next_stage(), board), label)   # nothing extra
            needed = Counter(dict(stage.cost_res))
            needed[board.start_resource] -= 1              # the start resource gives one unit
            extra = [(r,) for r, q in needed.items() for _ in range(max(q, 0))]
            exact = ProdBoard(0, name, side, CAT, extra=extra)
            exact.stages_built = stage.index - 1
            self.assertTrue(stage_affordable(exact.next_stage(), exact), label)
            if extra:                                      # one unit short
                short = ProdBoard(0, name, side, CAT, extra=extra[:-1])
                short.stages_built = stage.index - 1
                self.assertFalse(stage_affordable(short.next_stage(), short), label)

    def test_stage_with_a_coin_cost_needs_the_coins(self):
        from cards import StageInfo, Effect
        board = ProdBoard(0, "Gizah", "A", CAT, extra=[("STONE",)])
        stage = StageInfo(1, 2, (("STONE", 2),), Effect())
        board.coins = 1
        self.assertFalse(stage_affordable(stage, board))
        board.coins = 2
        self.assertTrue(stage_affordable(stage, board))

    def test_no_stage_after_the_last_one(self):
        board = Board(0, "Rhodos", "B", CAT)
        board.stages_built = 2
        self.assertIsNone(board.next_stage())
        self.assertFalse(stage_affordable(board.next_stage(), board))

    def test_every_wonder_stage_vp_is_scored_in_the_wonder_category(self):
        for name in DB["wonders"]:
            for side in "AB":
                b = Board(0, name, side, CAT)
                total = 0
                for stage in CAT.stages(name, side):
                    b.add_stage()
                    total += stage.effect.vp
                    boards = {0: b, 1: Board(1, "Gizah", "A", CAT), 2: Board(2, "Babylon", "A", CAT)}
                    self.assertEqual(score_seat(0, boards, {}, [0, 1, 2])["wonder"], total)

    def test_special_abilities(self):
        b = Board(0, "Rhodos", "A", CAT)
        b.add_stage(); b.add_stage()
        self.assertEqual(b.shields(), 2)                              # Rhodos A stage 2
        b = Board(0, "Rhodos", "B", CAT)
        b.add_stage(); b.add_stage()
        self.assertEqual(b.shields(), 2)                              # 1 + 1
        b = Board(0, "Alexandria", "A", CAT)
        b.add_stage(); b.add_stage()
        self.assertIn(("WOOD", "STONE", "ORE", "CLAY"), b.slots())    # choose a raw material
        self.assertNotIn(("WOOD", "STONE", "ORE", "CLAY"), b.slots(sellable_only=True))
        b = Board(0, "Olympia", "B", CAT)
        b.add_stage()
        self.assertEqual([b.price(r, d) for r in ("WOOD", "ORE", "STONE", "CLAY") for d in "LR"], [1] * 8)
        self.assertEqual(b.price("GLASS", "L"), 2)
        b = Board(0, "Olympia", "A", CAT)
        self.assertFalse(b.has_free_build())
        b.add_stage(); b.add_stage()
        self.assertTrue(b.has_free_build())
        b = Board(0, "Babylon", "A", CAT)
        b.add_stage(); b.add_stage()
        boards = {0: b, 1: Board(1, "Gizah", "A", CAT), 2: Board(2, "Babylon", "A", CAT)}
        self.assertEqual(score_seat(0, boards, {}, [0, 1, 2])["scientific"], 1)   # wildcard

    def test_unimplemented_abilities_are_flagged_not_hidden(self):
        flagged = {(n, s, st.index, a) for n, s, st in self.all_stages() for a in st.effect.unsupported}
        self.assertIn(("Babylon", "B", 2, "LAST_CARD_FREE"), flagged)
        self.assertIn(("Halikarnassus", "A", 2, "DISCARD_PILE_BUILD"), flagged)
        self.assertEqual(len([f for f in flagged if f[0] == "Halikarnassus"]), 4)
        self.assertEqual(len(flagged), 5)


def two_ore_card():
    from cards import CardInfo, Effect
    return CardInfo("Two Ore Test", 1, "RED", 0, (("ORE", 2),), (), (), Effect())


class TradingPlanTests(unittest.TestCase):
    def test_two_ore_split_between_both_neighbours(self):
        b = boards3(me="Gizah", left="Rhodos", right="Rhodos")      # both neighbours make Ore
        self.assertIsNone(plan_build(two_ore_card(), b[0], b[2], b[1]))   # 4 coins needed, has 3
        b[0].coins = 10
        plan = plan_build(two_ore_card(), b[0], b[2], b[1])
        self.assertEqual(plan.trade_coins, 4)
        self.assertEqual(sum(p["qty"] for p in plan.purchases), 2)

    def test_discounted_side_is_preferred(self):
        b = boards3(me="Gizah", left="Rhodos", right="Rhodos")
        b[0].add_card("East Trading Post")                           # ore from RIGHT costs 1
        barracks = CAT.card("Barracks")
        plan = plan_build(barracks, b[0], b[2], b[1])
        self.assertEqual((plan.trade_coins, plan.purchases[0]["side"]), (1, "R"))

    def test_not_enough_supply_means_not_buildable(self):
        b = boards3(me="Gizah", left="Alexandria", right="Rhodos")
        self.assertIsNone(plan_build(two_ore_card(), b[0], b[2], b[1]))    # only 1 ore around

    def test_seller_income_equals_trade_payment(self):
        b = boards3()
        cost = {"coins": 2, "resources_bought": [{"from_seat": 1, "resource": "ORE", "qty": 1}]}
        res = check_build(CAT.card("Barracks"), cost, b[0], b[2], b[1], 2, 1, False)
        self.assertEqual(sum(res.income.values()), cost["coins"] - CAT.card("Barracks").cost_coins)

    def test_coins_limit_the_plan(self):
        b = boards3()
        b[0].coins = 1
        self.assertIsNone(plan_build(CAT.card("Barracks"), b[0], b[2], b[1]))   # costs 2
        b[0].coins = 2
        self.assertEqual(plan_build(CAT.card("Barracks"), b[0], b[2], b[1]).total_coins, 2)


class ScoringCategoryTests(unittest.TestCase):
    def board_with(self, *cards, seat=0):
        b = boards3()
        for c in cards:
            b[seat].add_card(c)
        return b

    def test_treasury_rounds_down(self):
        for coins, points in ((0, 0), (2, 0), (3, 1), (8, 2), (9, 3), (29, 9)):
            b = boards3()
            b[0].coins = coins
            self.assertEqual(score_seat(0, b, {}, [0, 1, 2])["treasury"], points)

    def test_civilian_is_the_sum_of_blue_cards(self):
        blue = [c for c in CAT.all_cards() if c.color == "BLUE"]
        b = self.board_with(*[c.card_id for c in blue])
        self.assertEqual(score_seat(0, b, {}, [0, 1, 2])["civilian"], sum(c.effect.vp for c in blue))
        self.assertGreater(len(blue), 5)

    def test_science_symbols_from_green_cards(self):
        greens = {}
        for c in CAT.all_cards():
            if c.color == "GREEN":
                greens.setdefault(c.effect.science, []).append(c.card_id)
        b = self.board_with(greens["TABLET"][0], greens["COMPASS"][0], greens["GEAR"][0])
        self.assertEqual(score_seat(0, b, {}, [0, 1, 2])["scientific"], 10)

    def test_commercial_cards(self):
        b = self.board_with("Arena", "Chamber of Commerce", "Lighthouse", "Tavern", "Loom", "Press")
        b[0].add_stage()
        # Arena: 1 VP per stage; Chamber of Commerce: 2 VP per Grey; Lighthouse: 1 VP per Yellow
        yellow = b[0].count_color("YELLOW")
        expected = 1 * 1 + 2 * b[0].count_color("GREY") + 1 * yellow
        self.assertEqual(score_seat(0, b, {}, [0, 1, 2])["commercial"], expected)

    def test_each_guild_by_hand(self):
        def pts(guild, build_own=(), build_left=(), build_right=(), tokens=None):
            b = boards3()                       # seat 2 is left of seat 0, seat 1 is right
            b[0].add_card(guild)
            for c in build_own:
                b[0].add_card(c)
            for c in build_left:
                b[2].add_card(c)
            for c in build_right:
                b[1].add_card(c)
            return score_seat(0, b, tokens or {}, [0, 1, 2])["guilds"]

        self.assertEqual(pts("Craftsmens Guild", build_left=["Loom"], build_right=["Press", "Glassworks"]), 6)
        self.assertEqual(pts("Magistrates Guild", build_left=["Altar"], build_right=["Theater"]), 2)
        self.assertEqual(pts("Philosophers Guild", build_left=["Apothecary"], build_right=["Workshop", "Scriptorium"]), 3)
        self.assertEqual(pts("Spies Guild", build_left=["Barracks"], build_right=["Guard Tower"]), 2)
        self.assertEqual(pts("Traders Guild", build_left=["Marketplace"], build_right=["Tavern"]), 2)
        self.assertEqual(pts("Workers Guild", build_left=["Clay Pool"], build_right=["Stone Pit", "Ore Vein"]), 3)
        self.assertEqual(pts("Shipowners Guild", build_own=["Clay Pool", "Loom", "Press"]), 3 + 1)
        self.assertEqual(pts("Strategists Guild", tokens={1: [-1, -1], 2: [-1, 5]}), 3)
        self.assertEqual(pts("Scientists Guild"), 0)
        b = boards3()
        b[0].add_card("Builders Guild")
        b[0].add_stage(); b[1].add_stage(); b[2].add_stage(); b[2].add_stage()
        self.assertEqual(score_seat(0, b, {}, [0, 1, 2])["guilds"], 4)

    def test_total_is_the_sum_of_the_seven_categories(self):
        b = self.board_with("Altar", "Apothecary", "Haven", "Workers Guild", "Clay Pool")
        s = score_seat(0, b, {0: [3, -1]}, [0, 1, 2])
        self.assertEqual(s["total"], sum(s[f] for f in
                         ("military", "treasury", "wonder", "civilian", "scientific",
                          "commercial", "guilds")))

    def test_tie_break_edge_cases(self):
        self.assertEqual(winner_seat({0: {"total": 10, "coins": 4}, 1: {"total": 10, "coins": 4}}), 0)
        self.assertEqual(winner_seat({0: {"total": 10, "coins": 4}, 1: {"total": 10, "coins": 5},
                                      2: {"total": 10, "coins": 5}}), 1)
        self.assertEqual(winner_seat({0: {"total": 9, "coins": 99}, 1: {"total": 10, "coins": 0}}), 1)
        self.assertEqual(winner_seat({3: {"total": 7, "coins": 1}}), 3)


if __name__ == "__main__":
    unittest.main()