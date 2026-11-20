"""Tests for the commitment hash, message validation and passing directions.
Member 2 - Yessica
"""
import hashlib
import unittest

from deck import age_card_ids, load_database_strict
from draft_protocol import (BUILD, DISCARD, WONDER_STAGE, COMMITMENT_MISMATCH,
                            MALFORMED_MESSAGE, ProtocolError, commitment_preimage,
                            compute_commitment, expected_pass_size, is_zero_cost,
                            left_neighbor, make_build_announce, make_card_commit,
                            make_card_reveal, make_discard_announce, make_hand_pass,
                            make_wonder_announce, parse_action_announce,
                            parse_card_commit, parse_card_reveal, parse_hand_pass,
                            pass_source, pass_target, right_neighbor, slot_index,
                            verify_commitment)

DB = load_database_strict()
VALID = lambda age: age_card_ids(DB, age)  # noqa: E731
NONCE = bytes(range(32))


class CommitmentTests(unittest.TestCase):
    def test_preimage_encoding_is_utf8_utf8_raw_nonce(self):
        self.assertEqual(commitment_preimage("Clay Pit", BUILD, NONCE),
                         b"Clay Pit" + b"BUILD" + NONCE)

    def test_known_vector(self):
        expected = hashlib.sha256(b"Clay Pit" + b"BUILD" + NONCE).hexdigest()
        self.assertEqual(compute_commitment("Clay Pit", BUILD, NONCE), expected)
        self.assertEqual(len(expected), 64)
        self.assertEqual(expected, expected.lower())

    def test_verify_accepts_and_rejects(self):
        c = compute_commitment("Loom", DISCARD, NONCE)
        self.assertTrue(verify_commitment(c, "Loom", DISCARD, NONCE))
        self.assertFalse(verify_commitment(c, "Loom", BUILD, NONCE))
        self.assertFalse(verify_commitment(c, "Press", DISCARD, NONCE))
        self.assertFalse(verify_commitment(c, "Loom", DISCARD, bytes(32)))

    def test_rejects_bad_inputs(self):
        with self.assertRaises(ValueError):
            compute_commitment("Loom", "SELL", NONCE)
        with self.assertRaises(ValueError):
            compute_commitment("Loom", BUILD, NONCE.hex().encode())  # hex text, not raw
        with self.assertRaises(ValueError):
            compute_commitment("", BUILD, NONCE)


class PayloadTests(unittest.TestCase):
    def assertCode(self, code, fn, *args, **kw):
        with self.assertRaises(ProtocolError) as ctx:
            fn(*args, **kw)
        self.assertEqual(ctx.exception.code, code)

    def test_card_commit_roundtrip_and_errors(self):
        c = compute_commitment("Loom", BUILD, NONCE)
        self.assertEqual(parse_card_commit(make_card_commit(1, 1, c))["commitment"], c)
        self.assertCode(MALFORMED_MESSAGE, parse_card_commit, {"age": 1, "turn": 1, "commitment": c.upper()})
        self.assertCode(MALFORMED_MESSAGE, parse_card_commit, {"age": 4, "turn": 1, "commitment": c})
        self.assertCode(MALFORMED_MESSAGE, parse_card_commit, {"age": 1, "turn": 7, "commitment": c})
        self.assertCode(MALFORMED_MESSAGE, parse_card_commit, {"age": True, "turn": 1, "commitment": c})
        self.assertCode(MALFORMED_MESSAGE, parse_card_commit, {"age": 1, "turn": 1})
        # Unknown extra fields are ignored (RFC 8.3 forward compatibility).
        parse_card_commit({"age": 1, "turn": 1, "commitment": c, "future": 1})

    def test_reveal_card_id_only_for_build(self):
        build = make_card_reveal(1, 2, BUILD, NONCE, "Loom")
        self.assertEqual(build["card_id"], "Loom")
        hidden = make_card_reveal(1, 2, DISCARD, NONCE, "Loom")
        self.assertNotIn("card_id", hidden)
        wonder = make_card_reveal(1, 2, WONDER_STAGE, NONCE, "Loom")
        self.assertNotIn("card_id", wonder)
        parsed = parse_card_reveal(build, VALID)
        self.assertEqual(parsed["nonce"], NONCE)

    def test_reveal_validation(self):
        self.assertCode(MALFORMED_MESSAGE, parse_card_reveal,
                        {"age": 1, "turn": 1, "action": BUILD, "nonce": NONCE.hex()}, VALID)
        self.assertCode(MALFORMED_MESSAGE, parse_card_reveal,
                        {"age": 1, "turn": 1, "action": BUILD, "nonce": NONCE.hex(),
                         "card_id": "Arena"}, VALID)  # Age III card in Age I
        self.assertCode(MALFORMED_MESSAGE, parse_card_reveal,
                        {"age": 1, "turn": 1, "action": DISCARD, "nonce": "ab"}, VALID)
        extra = parse_card_reveal({"age": 1, "turn": 1, "action": DISCARD,
                                   "nonce": NONCE.hex(), "card_id": "Loom"}, VALID)
        self.assertIsNone(extra["card_id"])
        self.assertTrue(extra["ignored_card_id"])

    def test_announce_shapes(self):
        b = make_build_announce(1, 1, "Clay Pit", 1, [])
        self.assertEqual(parse_action_announce(b, VALID, 3)["cost_paid"]["coins"], 1)
        w = make_wonder_announce(2, 3, 2)
        self.assertNotIn("card_id", w)
        d = make_discard_announce(3, 6)
        self.assertEqual(set(d), {"action", "age", "turn"})
        bought = make_build_announce(1, 1, "Baths", 0, [{"from_seat": 2, "resource": "STONE", "qty": 1}])
        self.assertFalse(is_zero_cost(parse_action_announce(bought, VALID, 3)))
        self.assertTrue(is_zero_cost(parse_action_announce(make_build_announce(1, 1, "Baths", 0, []))))

    def test_announce_validation(self):
        bad_seat = {"action": BUILD, "age": 1, "turn": 1, "card_id": "Baths",
                    "cost_paid": {"coins": 0, "resources_bought": [
                        {"from_seat": 5, "resource": "STONE", "qty": 1}]}}
        self.assertCode(MALFORMED_MESSAGE, parse_action_announce, bad_seat, VALID, 3)
        self.assertCode(MALFORMED_MESSAGE, parse_action_announce,
                        {"action": WONDER_STAGE, "age": 1, "turn": 1}, VALID, 3)
        self.assertCode(MALFORMED_MESSAGE, parse_action_announce,
                        {"action": BUILD, "age": 1, "turn": 1, "card_id": "Baths",
                         "cost_paid": {"coins": -1, "resources_bought": []}}, VALID, 3)

    def test_hand_pass_sizes(self):
        self.assertEqual([expected_pass_size(t) for t in range(1, 7)], [6, 5, 4, 3, 2, 0])
        self.assertEqual(make_hand_pass(1, 6, [])["cards"], [])
        self.assertCode(MALFORMED_MESSAGE, parse_hand_pass, {"age": 1, "turn": 6, "cards": ["Loom"]})
        self.assertCode(MALFORMED_MESSAGE, parse_hand_pass, {"age": 1, "turn": 1, "cards": ["Loom"] * 5})
        self.assertCode(MALFORMED_MESSAGE, parse_hand_pass,
                        {"age": 2, "turn": 5, "cards": ["Loom", "Arena"]}, VALID)
        parse_hand_pass({"age": 2, "turn": 5, "cards": ["Loom", "Press"]}, VALID)

    def test_error_code_constant(self):
        self.assertEqual(COMMITMENT_MISMATCH, "COMMITMENT_MISMATCH")


class SeatingTests(unittest.TestCase):
    def test_neighbors_match_rfc_7_6(self):
        seats = range(4)
        self.assertEqual(left_neighbor(0, seats), 3)
        self.assertEqual(right_neighbor(0, seats), 1)
        self.assertEqual(left_neighbor(2, seats), 1)
        self.assertEqual(right_neighbor(3, seats), 0)

    def test_directions_per_age(self):
        seats = range(4)
        # Appendix B (Age I, A=0..D=3): A -> D, B -> A, C -> B, D -> C.
        self.assertEqual([pass_target(1, s, seats) for s in seats], [3, 0, 1, 2])
        self.assertEqual([pass_target(2, s, seats) for s in seats], [1, 2, 3, 0])
        self.assertEqual([pass_target(3, s, seats) for s in seats], [3, 0, 1, 2])
        for age in (1, 2, 3):
            for s in seats:
                self.assertEqual(pass_source(age, pass_target(age, s, seats), seats), s)

    def test_disconnected_seat_skipped(self):
        live = [0, 1, 3]  # seat 2 disconnected (RFC 11.3)
        self.assertEqual(right_neighbor(1, live), 3)
        self.assertEqual(left_neighbor(3, live), 1)
        self.assertEqual(pass_target(2, 1, live), 3)

    def test_passing_is_a_permutation(self):
        for k in range(3, 8):
            for age in (1, 2, 3):
                targets = [pass_target(age, s, range(k)) for s in range(k)]
                self.assertEqual(sorted(targets), list(range(k)))

    def test_slot_index(self):
        self.assertEqual(slot_index(1, 1), 0)
        self.assertEqual(slot_index(2, 1), 6)
        self.assertEqual(slot_index(3, 6), 17)


if __name__ == "__main__":
    unittest.main()
