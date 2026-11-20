"""Draft turn messages 0x0A-0x0D (RFC 7WD-1 Sections 7.8 and 8.3).
Member 2 - Yessica

Commitment hashing, payload building/validation, and neighbour/pass
direction helpers. Validators raise ProtocolError with an RFC 8.2 error code.
"""

import hashlib
import hmac

CARD_COMMIT = 0x0A
CARD_REVEAL = 0x0B
ACTION_ANNOUNCE = 0x0C
HAND_PASS = 0x0D
ERROR = 0x14
DRAFT_MESSAGE_TYPES = frozenset((CARD_COMMIT, CARD_REVEAL, ACTION_ANNOUNCE, HAND_PASS))
MESSAGE_NAMES = {CARD_COMMIT: "CARD_COMMIT", CARD_REVEAL: "CARD_REVEAL",
                 ACTION_ANNOUNCE: "ACTION_ANNOUNCE", HAND_PASS: "HAND_PASS"}

BUILD = "BUILD"
WONDER_STAGE = "WONDER_STAGE"
DISCARD = "DISCARD"
ACTIONS = (BUILD, WONDER_STAGE, DISCARD)
RESOURCES = ("WOOD", "ORE", "CLAY", "STONE", "GLASS", "PAPYRUS", "TEXTILE")

AGES = (1, 2, 3)
TURNS_PER_AGE = 6
HAND_SIZE = 7
NONCE_BYTES = 32

LEFT = "LEFT"
RIGHT = "RIGHT"
# Section 3 / 7.8 step 6: left in Age I, right in Age II, left in Age III.
PASS_DIRECTION = {1: LEFT, 2: RIGHT, 3: LEFT}

# RFC 8.2 error codes used by the draft layer.
COMMITMENT_MISMATCH = "COMMITMENT_MISMATCH"
MALFORMED_MESSAGE = "MALFORMED_MESSAGE"
OUT_OF_PHASE = "OUT_OF_PHASE"


class ProtocolError(Exception):
    def __init__(self, code, detail):
        super().__init__("{}: {}".format(code, detail))
        self.code = code
        self.detail = detail


# Commitment

def commitment_preimage(card_id, action, nonce):
    """Bytes hashed for CARD_COMMIT: utf8(card_id) + utf8(action) + raw nonce.

    The RFC doesn't say how to encode SHA256(card_id || action || nonce), so we
    picked this (same idea as the seed commit, which hashes raw nonce bytes).
    If the encoding changes, change it here.
    """
    if not isinstance(card_id, str) or not card_id:
        raise ValueError("card_id must be a non-empty string")
    if action not in ACTIONS:
        raise ValueError("invalid action {!r}".format(action))
    if not isinstance(nonce, bytes) or len(nonce) != NONCE_BYTES:
        raise ValueError("nonce must be exactly 32 raw bytes")
    return card_id.encode("utf-8") + action.encode("utf-8") + nonce


def compute_commitment(card_id, action, nonce):
    """Lowercase 64-char hex SHA-256 commitment for CARD_COMMIT."""
    return hashlib.sha256(commitment_preimage(card_id, action, nonce)).hexdigest()


def verify_commitment(commitment_hex, card_id, action, nonce):
    """True iff (card_id, action, nonce) opens commitment_hex."""
    return hmac.compare_digest(compute_commitment(card_id, action, nonce), commitment_hex)


# Field helpers

def _is_int(value):
    return type(value) is int  # rejects bool, float, str


def is_lower_hex(value, length):
    return (isinstance(value, str) and len(value) == length
            and all(c in "0123456789abcdef" for c in value))


def _require(payload, field):
    if not isinstance(payload, dict):
        raise ProtocolError(MALFORMED_MESSAGE, "payload is not a JSON object")
    if field not in payload:
        raise ProtocolError(MALFORMED_MESSAGE, "missing field '{}'".format(field))
    return payload[field]


def _age_turn(payload):
    age = _require(payload, "age")
    turn = _require(payload, "turn")
    if not _is_int(age) or age not in AGES:
        raise ProtocolError(MALFORMED_MESSAGE, "age must be 1, 2 or 3 (got {!r})".format(age))
    if not _is_int(turn) or not 1 <= turn <= TURNS_PER_AGE:
        raise ProtocolError(MALFORMED_MESSAGE, "turn must be 1..6 (got {!r})".format(turn))
    return age, turn


def _card_id(value, age, valid_card_ids):
    if not isinstance(value, str) or not value:
        raise ProtocolError(MALFORMED_MESSAGE, "card_id must be a non-empty string")
    if valid_card_ids is not None and value not in valid_card_ids(age):
        raise ProtocolError(MALFORMED_MESSAGE,
                            "card_id {!r} is not an Age {} card".format(value, age))
    return value


# 0x0A CARD_COMMIT

def make_card_commit(age, turn, commitment):
    payload = {"age": age, "turn": turn, "commitment": commitment}
    parse_card_commit(payload)
    return payload


def parse_card_commit(payload):
    age, turn = _age_turn(payload)
    commitment = _require(payload, "commitment")
    if not is_lower_hex(commitment, 64):
        raise ProtocolError(MALFORMED_MESSAGE, "commitment must be 64 lowercase hex chars")
    return {"age": age, "turn": turn, "commitment": commitment}


# 0x0B CARD_REVEAL

def make_card_reveal(age, turn, action, nonce, card_id=None):
    """card_id is only sent for BUILD (RFC 7.8 step 3)."""
    payload = {"age": age, "turn": turn, "action": action, "nonce": nonce.hex()}
    if action == BUILD:
        payload["card_id"] = card_id
    parse_card_reveal(payload)
    return payload


def parse_card_reveal(payload, valid_card_ids=None):
    """Returns the reveal with nonce as bytes. card_id is None for hidden actions.
    If someone sends card_id on a WONDER_STAGE/DISCARD reveal we just ignore it.
    """
    age, turn = _age_turn(payload)
    action = _require(payload, "action")
    if action not in ACTIONS:
        raise ProtocolError(MALFORMED_MESSAGE, "invalid action {!r}".format(action))
    nonce_hex = _require(payload, "nonce")
    if not is_lower_hex(nonce_hex, 2 * NONCE_BYTES):
        raise ProtocolError(MALFORMED_MESSAGE, "nonce must be 64 lowercase hex chars")
    result = {"age": age, "turn": turn, "action": action,
              "nonce": bytes.fromhex(nonce_hex), "card_id": None,
              "ignored_card_id": False}
    if action == BUILD:
        result["card_id"] = _card_id(_require(payload, "card_id"), age, valid_card_ids)
    elif "card_id" in payload:
        result["ignored_card_id"] = True
    return result


# 0x0C ACTION_ANNOUNCE

def make_build_announce(age, turn, card_id, coins, resources_bought):
    payload = {"action": BUILD, "age": age, "turn": turn, "card_id": card_id,
               "cost_paid": {"coins": coins,
                             "resources_bought": [dict(r) for r in resources_bought]}}
    parse_action_announce(payload)
    return payload


def make_wonder_announce(age, turn, stage_index):
    payload = {"action": WONDER_STAGE, "age": age, "turn": turn, "stage_index": stage_index}
    parse_action_announce(payload)
    return payload


def make_discard_announce(age, turn):
    payload = {"action": DISCARD, "age": age, "turn": turn}
    parse_action_announce(payload)
    return payload


def parse_action_announce(payload, valid_card_ids=None, num_seats=None):
    """Only checks the message format. Cost/chain/stage rules are checked by
    Member 3's on_action_announce."""
    age, turn = _age_turn(payload)
    action = _require(payload, "action")
    if action not in ACTIONS:
        raise ProtocolError(MALFORMED_MESSAGE, "invalid action {!r}".format(action))
    result = {"action": action, "age": age, "turn": turn}
    if action == BUILD:
        result["card_id"] = _card_id(_require(payload, "card_id"), age, valid_card_ids)
        cost = _require(payload, "cost_paid")
        coins = _require(cost, "coins")
        bought = _require(cost, "resources_bought")
        if not _is_int(coins) or coins < 0:
            raise ProtocolError(MALFORMED_MESSAGE, "cost_paid.coins must be an int >= 0")
        if not isinstance(bought, list):
            raise ProtocolError(MALFORMED_MESSAGE, "resources_bought must be a list")
        clean = []
        for item in bought:
            seat = _require(item, "from_seat")
            res = _require(item, "resource")
            qty = _require(item, "qty")
            if not _is_int(seat) or seat < 0 or (num_seats is not None and seat >= num_seats):
                raise ProtocolError(MALFORMED_MESSAGE, "bad from_seat {!r}".format(seat))
            if res not in RESOURCES:
                raise ProtocolError(MALFORMED_MESSAGE, "bad resource {!r}".format(res))
            if not _is_int(qty) or qty < 1:
                raise ProtocolError(MALFORMED_MESSAGE, "qty must be an int >= 1")
            clean.append({"from_seat": seat, "resource": res, "qty": qty})
        result["cost_paid"] = {"coins": coins, "resources_bought": clean}
    elif action == WONDER_STAGE:
        stage = _require(payload, "stage_index")
        if not _is_int(stage) or stage < 1:
            raise ProtocolError(MALFORMED_MESSAGE, "stage_index must be an int >= 1")
        result["stage_index"] = stage
    return result


def is_zero_cost(announce):
    """RFC 7.8 step 5 trigger: BUILD with no coins and no resources bought."""
    cost = announce.get("cost_paid") or {}
    return (announce.get("action") == BUILD and cost.get("coins") == 0
            and not cost.get("resources_bought"))


# 0x0D HAND_PASS

def expected_pass_size(turn):
    """Cards in the HAND_PASS of a turn: 6,5,4,3,2 then [] on turn 6."""
    return 0 if turn == TURNS_PER_AGE else HAND_SIZE - turn


def make_hand_pass(age, turn, cards):
    payload = {"age": age, "turn": turn, "cards": list(cards)}
    parse_hand_pass(payload)
    return payload


def parse_hand_pass(payload, valid_card_ids=None):
    age, turn = _age_turn(payload)
    cards = _require(payload, "cards")
    if not isinstance(cards, list):
        raise ProtocolError(MALFORMED_MESSAGE, "cards must be a list")
    if len(cards) != expected_pass_size(turn):
        raise ProtocolError(MALFORMED_MESSAGE, "turn {} HAND_PASS must carry {} cards, got {}".format(
            turn, expected_pass_size(turn), len(cards)))
    return {"age": age, "turn": turn,
            "cards": [_card_id(c, age, valid_card_ids) for c in cards]}


# Seating / passing

def _ring(live_seats):
    seats = sorted(set(live_seats))
    if len(seats) < 2:
        raise ValueError("need at least two live seats")
    return seats


def left_neighbor(seat, live_seats):
    """Left of seat i is seat (i-1 mod k) (RFC 7.6). Seats not in live_seats
    are skipped (RFC 11.3)."""
    seats = _ring(live_seats)
    return seats[(seats.index(seat) - 1) % len(seats)]


def right_neighbor(seat, live_seats):
    seats = _ring(live_seats)
    return seats[(seats.index(seat) + 1) % len(seats)]


def pass_target(age, seat, live_seats):
    """Seat this peer sends its HAND_PASS to in the given Age."""
    if PASS_DIRECTION[age] == LEFT:
        return left_neighbor(seat, live_seats)
    return right_neighbor(seat, live_seats)


def pass_source(age, seat, live_seats):
    """Seat this peer receives its HAND_PASS from (the opposite neighbour)."""
    if PASS_DIRECTION[age] == LEFT:
        return right_neighbor(seat, live_seats)
    return left_neighbor(seat, live_seats)


def slot_index(age, turn):
    """Linear position of (age, turn): 0 .. 17."""
    return (age - 1) * TURNS_PER_AGE + (turn - 1)
