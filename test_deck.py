"""Tests for the card database checks, deck building, shuffle and dealing.
Member 2 - Yessica
"""
import copy
import hashlib
import unittest
from collections import Counter

from deck import (AGES, PLAYER_COUNTS, HAND_SIZE, age_card_ids, build_age_deck,
                  card_index, deal_age, load_database, load_database_strict,
                  seat_hand, validate_database_strict)

DB = load_database_strict()
SEED = hashlib.sha256(b"member2-test-seed").digest()


class DatabaseValidationTests(unittest.TestCase):
    def test_official_database_is_valid(self):
        self.assertEqual(validate_database_strict(DB), [])

    def test_detects_wrong_copy_table(self):
        bad = copy.deepcopy(DB)
        bad["age_cards"]["1"][0]["copies_by_players"]["3"] += 1
        self.assertTrue(any("Age 1" in p for p in validate_database_strict(bad)))

    def test_detects_missing_player_count(self):
        bad = copy.deepcopy(DB)
        del bad["age_cards"]["2"][0]["copies_by_players"]["7"]
        self.assertTrue(validate_database_strict(bad))

    def test_detects_duplicate_within_age(self):
        bad = copy.deepcopy(DB)
        bad["age_cards"]["3"].append(copy.deepcopy(bad["age_cards"]["3"][0]))
        self.assertTrue(any("duplicate" in p for p in validate_database_strict(bad)))

    def test_detects_bad_guild(self):
        bad = copy.deepcopy(DB)
        bad["guilds"][0]["color"] = "BLUE"
        self.assertTrue(validate_database_strict(bad))

    def test_card_id_needs_age_for_lookup(self):
        index = card_index(DB)
        for name in ("Glassworks", "Loom", "Press"):
            self.assertIn((1, name), index)
            self.assertIn((2, name), index)
        self.assertEqual(len(index), 78)


class DeckCompositionTests(unittest.TestCase):
    def test_deck_sizes_and_contents(self):
        for k in PLAYER_COUNTS:
            for age in AGES:
                deck = build_age_deck(DB, age, k, SEED)
                self.assertEqual(len(deck), HAND_SIZE * k)
                self.assertTrue(set(deck) <= age_card_ids(DB, age))
                expected = Counter()
                for card in DB["age_cards"][str(age)]:
                    expected[card["card_id"]] += card["copies_by_players"][str(k)]
                guilds = {g["card_id"] for g in DB["guilds"]}
                got = Counter(c for c in deck if c not in guilds or age != 3)
                self.assertEqual(+expected, got, "k={} age={}".format(k, age))

    def test_age3_has_k_plus_2_distinct_guilds_matching_rfc_rule(self):
        guild_names = [g["card_id"] for g in DB["guilds"]]
        for k in PLAYER_COUNTS:
            deck = build_age_deck(DB, 3, k, SEED)
            in_deck = [c for c in deck if c in guild_names]
            self.assertEqual(len(in_deck), k + 2)
            self.assertEqual(len(set(in_deck)), k + 2)
            # RFC 7.6: sort by SHA256(seed || card_name), take first k+2.
            rfc = sorted(guild_names,
                         key=lambda n: hashlib.sha256(SEED + n.encode("utf-8")).digest())[:k + 2]
            self.assertEqual(set(in_deck), set(rfc))


class ShuffleAndDealTests(unittest.TestCase):
    def test_same_seed_same_deck_every_peer(self):
        # Simulates k independent peers each loading the DB and dealing.
        for k in PLAYER_COUNTS:
            for age in AGES:
                runs = [deal_age(load_database(), age, k, SEED) for _ in range(3)]
                self.assertTrue(all(r == runs[0] for r in runs))

    def test_different_seed_changes_order(self):
        other = hashlib.sha256(b"other").digest()
        for age in AGES:
            self.assertNotEqual(build_age_deck(DB, age, 5, SEED),
                                build_age_deck(DB, age, 5, other))

    def test_ages_shuffled_independently(self):
        # Ages I and II share card names (Loom...), but PRNG keys differ per Age.
        self.assertNotEqual(build_age_deck(DB, 1, 3, SEED)[:7],
                            build_age_deck(DB, 2, 3, SEED)[:7])

    def test_known_fingerprint_regression(self):
        # Pins the documented PRNG + DB order. If this fails, deck.py or the DB
        # changed and peers running the old version will deal different hands.
        pinned = {
            1: "add49dbf10cd81c48ee3d219d6f053f80ebcbcfd312658ce8f459063b1ca1182",
            2: "89083e8644982e80f57aad22f7f17f75781cb5d7a38dc621ebf750fe59d64a93",
            3: "a15054619558f0ad53761ab68de23d6e332e3cd67fd1753ea5c0cdc89bd4c30f",
        }
        for age, expected in pinned.items():
            self.assertEqual(deal_age(DB, age, 3, bytes(32))[2], expected)

    def test_seat_hands_partition_the_deck(self):
        for k in PLAYER_COUNTS:
            for age in AGES:
                deck, hands, _ = deal_age(DB, age, k, SEED)
                self.assertEqual(len(hands), k)
                for seat in range(k):
                    self.assertEqual(seat_hand(deck, seat), hands[seat])
                    self.assertEqual(len(hands[seat]), HAND_SIZE)
                self.assertEqual(sum(hands, []), deck)

    def test_seat_hand_rejects_bad_seat(self):
        deck = build_age_deck(DB, 1, 3, SEED)
        with self.assertRaises(ValueError):
            seat_hand(deck, 3)


if __name__ == "__main__":
    unittest.main()
