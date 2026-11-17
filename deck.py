"""RFC 7WD-1 Age deck composition, deterministic shuffling, and seven-card deals.

Python 3.9+. Every peer must use the same file and exact DB to ensure
identical card lists and shuffled deck order from the same shared seed.

Documented PRNG: SHA-256 counter mode. For each Age (1..3), derive the
PRNG key as SHA256(b'7WD1-DECK-v1|' || seed32 || age_byte). Stream blocks
are SHA256(key || counter_uint64_be), counter starting at zero.
Fisher-Yates swaps use rejection-sampled random integers (no modulo bias).
This is a documented deterministic PRNG choice allowed by RFC 7WD-1 7.6;
other implementations must agree on this exact choice to interoperate.
"""

import hashlib
import json
from collections import Counter
from pathlib import Path

DATABASE_PATH = Path(__file__).with_name("7wd_card_database.json")


def load_database(path=DATABASE_PATH):
    """Read the professor's companion database that was converted to JSON."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            db = json.load(handle)
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            "Missing 7wd_card_database.json. Place it beside deck.py."
        ) from exc
    if (not all(str(a) in db.get("age_cards", {}) for a in (1, 2, 3))
            or len(db.get("guilds", [])) != 10
            or len(db.get("wonders", {})) != 7):
        raise ValueError("Incomplete or invalid 7WD card database")
    return db


class SHA256CounterRNG:
    """Portable deterministic bytes and unbiased integers for deck shuffling."""

    def __init__(self, seed, age):
        if not isinstance(seed, bytes) or len(seed) != 32:
            raise ValueError("Shared seed must be 32 bytes")
        if age not in (1, 2, 3):
            raise ValueError("Age must be 1, 2, or 3")
        self.key = hashlib.sha256(b"7WD1-DECK-v1|" + seed + bytes([age])).digest()
        self.counter = 0
        self.buffer = b""

    def take(self, size):
        while len(self.buffer) < size:
            block = hashlib.sha256(
                self.key + self.counter.to_bytes(8, "big")
            ).digest()
            self.buffer += block
            self.counter += 1
        result, self.buffer = self.buffer[:size], self.buffer[size:]
        return result

    def randbelow(self, limit):
        if limit <= 0:
            raise ValueError("limit must be positive")
        byte_count = max(1, (limit.bit_length() + 7) // 8)
        space = 1 << (8 * byte_count)
        threshold = space - (space % limit)
        while True:
            candidate = int.from_bytes(self.take(byte_count), "big")
            if candidate < threshold:
                return candidate % limit


def build_age_deck(db, age, player_count, seed):
    """Build and shuffle exactly player_count * 7 cards in a stable order."""
    if age not in (1, 2, 3) or not 3 <= player_count <= 7:
        raise ValueError("Expected an Age 1-3 and 3-7 players")

    cards = []
    for card in db["age_cards"][str(age)]:
        copies = card["copies_by_players"][str(player_count)]
        cards.extend([card["card_id"]] * copies)

    if age == 3:
        selected = sorted(
            db["guilds"],
            key=lambda card: hashlib.sha256(
                seed + card["card_id"].encode("utf-8")
            ).digest()
        )[:player_count + 2]
        cards.extend(card["card_id"] for card in selected)

    if len(cards) != player_count * 7:
        raise ValueError("Wrong deck size for Age {}: {} cards".format(age, len(cards)))

    original_counts = Counter(cards)
    rng = SHA256CounterRNG(seed, age)
    for i in range(len(cards) - 1, 0, -1):
        j = rng.randbelow(i + 1)
        cards[i], cards[j] = cards[j], cards[i]
    assert Counter(cards) == original_counts  # Shuffle cannot lose cards.
    return cards


def deal_age(db, age, player_count, seed):
    """Return (full shuffled deck, ordered seat hands, deck hash)."""
    deck = build_age_deck(db, age, player_count, seed)
    hands = [deck[seat * 7:(seat + 1) * 7] for seat in range(player_count)]
    wire_text = json.dumps(deck, ensure_ascii=False, separators=(",", ":"))
    fingerprint = hashlib.sha256(wire_text.encode("utf-8")).hexdigest()
    assert all(len(hand) == 7 for hand in hands)
    return deck, hands, fingerprint


if __name__ == "__main__":
    database = load_database()
    sample_seed = bytes(32)  # Testing only. Real game uses commit/reveal seed.
    for count in range(3, 8):
        for age in (1, 2, 3):
            deck, hands, fingerprint = deal_age(database, age, count, sample_seed)
            assert len(deck) == 7 * count
            assert deck == build_age_deck(database, age, count, sample_seed)
            assert deck != build_age_deck(database, age, count, bytes.fromhex("01" * 32))
            print("{} players | Age {} | {} cards | SHA256 {}...".format(
                count, age, len(deck), fingerprint[:16]))
    print("DECK TEST PASSED!")
