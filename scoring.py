"""Military resolution (RFC 7.10) and end-game scoring (RFC 7.11).
Member 3

Pure functions of the boards, so every peer computes identical results and the
SCORE_REPORT cross-check can pass.
"""

from cards import ALL, NEIGHBORS, OWN
from draft_protocol import left_neighbor, right_neighbor
from rules_protocol import SCORE_FIELDS

VICTORY_TOKEN = {1: 1, 2: 3, 3: 5}   # +1 / +3 / +5 per Age
DEFEAT_TOKEN = -1
SYMBOLS = ("TABLET", "COMPASS", "GEAR")


def resolve_military(age, shields, live_seats):
    """shields: seat -> cumulative shield total. Returns seat -> list of tokens won
    this Age (+1/+3/+5 per win, -1 per loss, nothing for a tie) against BOTH neighbours."""
    live = sorted(live_seats)
    tokens = {s: [] for s in live}
    for seat in live:
        for neighbor in (left_neighbor(seat, live), right_neighbor(seat, live)):
            if shields[seat] > shields[neighbor]:
                tokens[seat].append(VICTORY_TOKEN[age])
            elif shields[seat] < shields[neighbor]:
                tokens[seat].append(DEFEAT_TOKEN)
    return tokens


def science_points(tablet, compass, gear, wildcards):
    """(t*t) + (c*c) + (g*g) + 7*min(t,c,g), choosing the best use of each wildcard."""
    best = 0
    for i in range(wildcards + 1):
        for j in range(wildcards - i + 1):
            t, c, g = tablet + i, compass + j, gear + (wildcards - i - j)
            best = max(best, t * t + c * c + g * g + 7 * min(t, c, g))
    return best


def _scope_boards(scope, seat, boards, live):
    me = boards[seat]
    left, right = boards[left_neighbor(seat, live)], boards[right_neighbor(seat, live)]
    if scope == OWN:
        return [me]
    if scope == NEIGHBORS:
        return [left, right]
    return [left, me, right]


def count_for(per_card, seat, boards, tokens, live):
    kind = per_card.what[0]
    total = 0
    for b in _scope_boards(per_card.scope, seat, boards, live):
        if kind == "COLOR":
            total += sum(b.count_color(c) for c in per_card.what[1])
        elif kind == "STAGE":
            total += b.stages_built
        else:
            total += sum(1 for t in tokens.get(b.seat, []) if t < 0)
    return total


def _card_effects(board, color=None):
    return [board.cat.card(c).effect for c in board.built
            if color is None or board.cat.card(c).color == color]


def score_seat(seat, boards, tokens, live_seats, coins_override=None):
    """The seven categories of RFC 7.11 for one seat, plus total and coins."""
    live = sorted(set(live_seats) | {seat})
    me = boards[seat]
    cat = me.cat

    def vp_of(effects):
        return sum(pc.vp * count_for(pc, seat, boards, tokens, live)
                   for e in effects for pc in e.per_card)

    symbols = {s: 0 for s in SYMBOLS}
    wild = 0
    for e in me.effects():
        if e.science == "WILD":
            wild += 1
        elif e.science:
            symbols[e.science] += 1
    guild_effects = _card_effects(me, "PURPLE")
    guild_vp = vp_of(guild_effects)
    best_copy = None
    if any(e.guild_copy for e in me.effects()):
        # Olympia B stage 3: copy the best Guild built by a neighbour (public info).
        neighbours = [boards[left_neighbor(seat, live)], boards[right_neighbor(seat, live)]]
        options = {c for b in neighbours for c in b.built if cat.card(c).color == "PURPLE"}
        best_value = -1
        for name in sorted(options):
            eff = cat.card(name).effect
            value = vp_of([eff]) + science_points(symbols["TABLET"], symbols["COMPASS"],
                                                  symbols["GEAR"], wild + (eff.science == "WILD"))
            if value > best_value:
                best_value, best_copy = value, name
        if best_copy is not None:
            eff = cat.card(best_copy).effect
            guild_vp += vp_of([eff])
            wild += 1 if eff.science == "WILD" else 0

    scores = {
        "military": sum(tokens.get(seat, [])),
        "treasury": (coins_override if coins_override is not None else me.coins) // 3,
        "wonder": sum(s.effect.vp for s in me.stages[:me.stages_built]),
        "civilian": sum(e.vp for e in _card_effects(me, "BLUE")),
        "scientific": science_points(symbols["TABLET"], symbols["COMPASS"], symbols["GEAR"], wild),
        "commercial": vp_of(_card_effects(me, "YELLOW")),
        "guilds": guild_vp,
    }
    scores["total"] = sum(scores[f] for f in SCORE_FIELDS)
    scores["coins"] = me.coins
    scores["copied_guild"] = best_copy
    return scores


def winner_seat(scores):
    """Highest total; ties broken by remaining coins (RFC 7.11); any remaining tie goes
    to the lowest seat so every peer announces the same winner."""
    return min(scores, key=lambda s: (-scores[s]["total"], -scores[s]["coins"], s))
