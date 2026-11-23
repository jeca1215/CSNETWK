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


if __name__ == "__main__":
    unittest.main()