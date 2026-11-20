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


# Added by Member 2 - Yessica: stricter database checks and card lookups.

AGES = (1, 2, 3)
PLAYER_COUNTS = (3, 4, 5, 6, 7)
HAND_SIZE = 7
RESOURCES = ("WOOD", "ORE", "STONE", "CLAY", "GLASS", "PAPYRUS", "TEXTILE")
CARD_COLORS = ("BROWN", "GREY", "BLUE", "YELLOW", "GREEN", "RED", "PURPLE")


def _is_count(value):
    return type(value) is int and value >= 0


def validate_database_strict(db):
    """Check every property the deck builder and draft engine rely on.

    Returns a list of problem strings (empty list == valid). Kept separate from
    load_database() so the original loader's behaviour is unchanged.
    """
    problems = []
    if sorted(db.get("resource_names", [])) != sorted(RESOURCES):
        problems.append("resource_names must be exactly {}".format(RESOURCES))

    age_cards = db.get("age_cards", {})
    for age in AGES:
        cards = age_cards.get(str(age))
        if not isinstance(cards, list) or not cards:
            problems.append("age_cards[{}] missing or empty".format(age))
            continue
        seen = set()
        for card in cards:
            cid = card.get("card_id")
            where = "Age {} card {!r}".format(age, cid)
            if not isinstance(cid, str) or not cid or cid != cid.strip():
                problems.append(where + ": bad card_id")
                continue
            if cid in seen:
                problems.append(where + ": duplicate card_id within the Age")
            seen.add(cid)
            if card.get("age") != age:
                problems.append(where + ": 'age' field disagrees with section")
            if card.get("color") not in CARD_COLORS or card.get("color") == "PURPLE":
                problems.append(where + ": invalid color for an Age card")
            copies = card.get("copies_by_players", {})
            for n in PLAYER_COUNTS:
                if not _is_count(copies.get(str(n))):
                    problems.append(where + ": copies_by_players[{}] missing/invalid".format(n))
            cost = card.get("cost", {})
            if not _is_count(cost.get("coins")):
                problems.append(where + ": cost.coins missing/invalid")
            for res, qty in cost.get("resources", {}).items():
                if res not in RESOURCES or not _is_count(qty):
                    problems.append(where + ": bad cost resource {}={}".format(res, qty))
            for key in ("chain_from", "chain_to"):
                if not isinstance(card.get(key), list):
                    problems.append(where + ": {} must be a list".format(key))

    guilds = db.get("guilds", [])
    guild_ids = [g.get("card_id") for g in guilds]
    if len(guilds) != 10 or len(set(guild_ids)) != 10:
        problems.append("guilds must contain 10 distinct cards")
    age3_ids = {c.get("card_id") for c in age_cards.get("3", [])}
    for guild in guilds:
        cid = guild.get("card_id")
        if guild.get("color") != "PURPLE" or guild.get("age") != 3:
            problems.append("Guild {!r}: must be PURPLE and age 3".format(cid))
        if "copies_by_players" in guild:
            problems.append("Guild {!r}: guilds are selected by seed, not copy tables".format(cid))
        if cid in age3_ids:
            problems.append("Guild {!r}: collides with an Age III card_id".format(cid))

    # Deck sizes: Ages I/II are exactly 7k; Age III is 7k minus the k+2 Guilds.
    for n in PLAYER_COUNTS:
        for age in AGES:
            total = sum(c.get("copies_by_players", {}).get(str(n), 0)
                        for c in age_cards.get(str(age), []))
            expected = HAND_SIZE * n - (n + 2 if age == 3 else 0)
            if total != expected:
                problems.append("{} players Age {}: {} non-guild cards, expected {}".format(
                    n, age, total, expected))

    wonders = db.get("wonders", {})
    if len(wonders) != 7:
        problems.append("wonders must contain 7 boards")
    for name, sides in wonders.items():
        for side in ("A", "B"):
            stages = sides.get(side, {}).get("stages")
            if not isinstance(stages, list) or not stages:
                problems.append("Wonder {} side {}: no stages".format(name, side))
                continue
            indices = [s.get("stage_index") for s in stages]
            if indices != list(range(1, len(stages) + 1)):
                problems.append("Wonder {} side {}: stage_index must be 1..n".format(name, side))
    return problems


def load_database_strict(path=DATABASE_PATH):
    """load_database() plus validate_database_strict(); raises on any problem."""
    db = load_database(path)
    problems = validate_database_strict(db)
    if problems:
        raise ValueError("Invalid 7WD card database:\n  " + "\n  ".join(problems))
    return db


def card_index(db):
    """Map (age, card_id) -> card record.

    card_id alone is NOT unique across Ages (Glassworks, Loom and Press appear
    in both Age I and Age II), so lookups must always include the Age.
    """
    index = {}
    for age in AGES:
        for card in db["age_cards"][str(age)]:
            index[(age, card["card_id"])] = card
    for guild in db["guilds"]:
        index[(3, guild["card_id"])] = guild
    return index


def age_card_ids(db, age):
    """Every card_id that may legally appear in an Age's deck (any player count)."""
    ids = {card["card_id"] for card in db["age_cards"][str(age)]}
    if age == 3:
        ids.update(guild["card_id"] for guild in db["guilds"])
    return frozenset(ids)


def seat_hand(deck, seat):
    """RFC 7.7: seat i receives the i-th consecutive 7-card slice of the deck."""
    if not 0 <= seat < len(deck) // HAND_SIZE:
        raise ValueError("Seat {} out of range".format(seat))
    return list(deck[seat * HAND_SIZE:(seat + 1) * HAND_SIZE])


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
