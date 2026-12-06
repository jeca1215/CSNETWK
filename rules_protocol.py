"""Messages 0x0E-0x13 (RFC 7WD-1 Sections 7.9-7.11 and 8.3).
Member 3

RESOURCE_QUERY, RESOURCE_OFFER, RESOURCE_BUY, AGE_END, SCORE_REPORT, GAME_END:
payload builders and validators in the same style as draft_protocol.py.
Validators raise ProtocolError with an RFC 8.2 error code.
"""

from draft_protocol import (AGES, MALFORMED_MESSAGE, RESOURCES, ProtocolError,
                            _is_int, _require)

MIN_PLAYERS = 3     # RFC 1.3: a session needs at least 3 live players

# RFC 8.2 error codes used by Member 3's messages
AGE_MISMATCH = "AGE_MISMATCH"
SCORE_MISMATCH = "SCORE_MISMATCH"

RESOURCE_QUERY = 0x0E
RESOURCE_OFFER = 0x0F
RESOURCE_BUY = 0x10
AGE_END = 0x11
SCORE_REPORT = 0x12
GAME_END = 0x13
RULES_MESSAGE_TYPES = frozenset((RESOURCE_QUERY, RESOURCE_OFFER, RESOURCE_BUY,
                                 AGE_END, SCORE_REPORT, GAME_END))
RULES_MESSAGE_NAMES = {RESOURCE_QUERY: "RESOURCE_QUERY", RESOURCE_OFFER: "RESOURCE_OFFER",
                       RESOURCE_BUY: "RESOURCE_BUY", AGE_END: "AGE_END",
                       SCORE_REPORT: "SCORE_REPORT", GAME_END: "GAME_END"}

# RFC Section 10 timers owned by this module. The RFC gives no timer for the
# AGE_END barrier, so we reuse the 8 s turn timeout (it is only used to warn).
T_RESOURCE_TIMEOUT = 5.0
T_SCORE_TIMEOUT = 10.0
T_AGE_END_TIMEOUT = 8.0

SCORE_FIELDS = ("military", "treasury", "wonder", "civilian",
                "scientific", "commercial", "guilds")


def _int_field(payload, field, minimum=None):
    value = _require(payload, field)
    if not _is_int(value) or (minimum is not None and value < minimum):
        raise ProtocolError(MALFORMED_MESSAGE, "{} must be an int{} (got {!r})".format(
            field, "" if minimum is None else " >= {}".format(minimum), value))
    return value


def _resource_field(payload):
    resource = _require(payload, "resource")
    if resource not in RESOURCES:
        raise ProtocolError(MALFORMED_MESSAGE, "bad resource {!r}".format(resource))
    return resource


# 0x0E RESOURCE_QUERY

def make_resource_query(resource, qty):
    payload = {"resource": resource, "qty": qty}
    parse_resource_query(payload)
    return payload


def parse_resource_query(payload):
    return {"resource": _resource_field(payload), "qty": _int_field(payload, "qty", 1)}


# 0x0F RESOURCE_OFFER

def make_resource_offer(resource, qty_available, price_per_unit):
    payload = {"resource": resource, "qty_available": qty_available,
               "price_per_unit": price_per_unit}
    parse_resource_offer(payload)
    return payload


def parse_resource_offer(payload):
    return {"resource": _resource_field(payload),
            "qty_available": _int_field(payload, "qty_available", 0),
            "price_per_unit": _int_field(payload, "price_per_unit", 1)}


# 0x10 RESOURCE_BUY

def make_resource_buy(resource, qty, coins):
    payload = {"resource": resource, "qty": qty, "coins": coins}
    parse_resource_buy(payload)
    return payload


def parse_resource_buy(payload):
    return {"resource": _resource_field(payload), "qty": _int_field(payload, "qty", 1),
            "coins": _int_field(payload, "coins", 0)}


# 0x11 AGE_END

def make_age_end(age, shields):
    payload = {"age": age, "shields": shields}
    parse_age_end(payload)
    return payload


def parse_age_end(payload):
    age = _int_field(payload, "age")
    if age not in AGES:
        raise ProtocolError(MALFORMED_MESSAGE, "age must be 1, 2 or 3 (got {!r})".format(age))
    return {"age": age, "shields": _int_field(payload, "shields", 0)}


# 0x12 SCORE_REPORT

def make_score_report(scores, support=None):
    """`support` is the optional supporting detail RFC 7.11 asks for in a dispute:
    the sender's built cards, stages, coins and military tokens. It is an extra field,
    which RFC 8.3 says receivers that do not know it must ignore, so it is safe to send."""
    payload = {f: scores[f] for f in SCORE_FIELDS}
    payload["total"] = sum(payload[f] for f in SCORE_FIELDS)
    if support is not None:
        payload["support"] = support
    parse_score_report(payload)
    return payload


def parse_support(value):
    """Returns the supporting detail, or None if it is missing or not usable. A bad
    optional field never makes the report itself invalid."""
    if not isinstance(value, dict):
        return None
    built, stages = value.get("built"), value.get("stages")
    coins, tokens = value.get("coins"), value.get("tokens")
    if not isinstance(built, list) or not isinstance(tokens, list):
        return None
    for card in built:
        if not isinstance(card, str):
            return None
    for token in tokens:
        if not _is_int(token):
            return None
    if not _is_int(stages) or not _is_int(coins):
        return None
    return {"built": list(built), "stages": stages, "coins": coins, "tokens": list(tokens)}


def parse_score_report(payload):
    """military and total may be negative (defeat tokens are -1 each); the RFC's
    "unsigned" integer rule can't encode that, so we send a plain JSON int."""
    out = {}
    for f in SCORE_FIELDS:
        out[f] = _int_field(payload, f, None if f == "military" else 0)
    out["total"] = _int_field(payload, "total")
    if out["total"] != sum(out[f] for f in SCORE_FIELDS):
        # RFC 7.11: a wrong sum is treated like any other cross-check disagreement
        raise ProtocolError(SCORE_MISMATCH, "total does not equal the sum of the 7 categories")
    out["support"] = parse_support(payload.get("support"))
    return out


# 0x13 GAME_END

def make_game_end(winner_seat, final_scores):
    payload = {"winner_seat": winner_seat,
               "final_scores": [{"seat": s["seat"], "total": s["total"], "coins": s["coins"]}
                                for s in final_scores]}
    parse_game_end(payload)
    return payload


def parse_game_end(payload):
    winner = _int_field(payload, "winner_seat", 0)
    rows = _require(payload, "final_scores")
    if not isinstance(rows, list) or not rows:
        raise ProtocolError(MALFORMED_MESSAGE, "final_scores must be a non-empty list")
    clean = []
    for row in rows:
        clean.append({"seat": _int_field(row, "seat", 0), "total": _int_field(row, "total"),
                      "coins": _int_field(row, "coins", 0)})
    return {"winner_seat": winner, "final_scores": clean}