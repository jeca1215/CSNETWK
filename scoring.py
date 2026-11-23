"""Military (RFC 7.10) and end-of-game scoring (RFC 7.11).
Member 3

These only use the boards, so every peer works out the same numbers and the
SCORE_REPORT cross-check passes.
"""

from cards import NEIGHBORS, OWN
from draft_protocol import left_neighbor, right_neighbor
from rules_protocol import SCORE_FIELDS

WIN_TOKEN = {1: 1, 2: 3, 3: 5}    # victory token value for each Age
LOSS_TOKEN = -1
SYMBOLS = ("TABLET", "COMPASS", "GEAR")


def resolve_military(age, shields, live_seats):
    """shields: seat -> total shields. Each seat is compared with BOTH neighbours.
    A win gives a token (+1/+3/+5), a loss gives -1, a tie gives nothing.
    Returns seat -> list of tokens won this Age."""
    live = sorted(live_seats)
    tokens = {}
    for seat in live:
        tokens[seat] = []
        for neighbor in (left_neighbor(seat, live), right_neighbor(seat, live)):
            if shields[seat] > shields[neighbor]:
                tokens[seat].append(WIN_TOKEN[age])
            elif shields[seat] < shields[neighbor]:
                tokens[seat].append(LOSS_TOKEN)
    return tokens


def science_points(tablet, compass, gear, wildcards):
    """t*t + c*c + g*g + 7*min(t, c, g), trying every way to use the wildcards."""
    best = 0
    for to_tablet in range(wildcards + 1):
        for to_compass in range(wildcards - to_tablet + 1):
            to_gear = wildcards - to_tablet - to_compass
            t = tablet + to_tablet
            c = compass + to_compass
            g = gear + to_gear
            points = t * t + c * c + g * g + 7 * min(t, c, g)
            if points > best:
                best = points
    return best


def boards_in_scope(scope, seat, boards, live):
    me = boards[seat]
    left = boards[left_neighbor(seat, live)]
    right = boards[right_neighbor(seat, live)]
    if scope == OWN:
        return [me]
    if scope == NEIGHBORS:
        return [left, right]
    return [left, me, right]


def count_for(per_card, seat, boards, tokens, live):
    """How many of the thing a 'for each ...' effect counts."""
    kind = per_card.what[0]
    total = 0
    for board in boards_in_scope(per_card.scope, seat, boards, live):
        if kind == "COLOR":
            for color in per_card.what[1]:
                total += board.count_color(color)
        elif kind == "STAGE":
            total += board.stages_built
        else:    # DEFEAT tokens
            for token in tokens.get(board.seat, []):
                if token < 0:
                    total += 1
    return total


def effects_of_color(board, color):
    result = []
    for name in board.built:
        card = board.cat.card(name)
        if card.color == color:
            result.append(card.effect)
    return result


def score_seat(seat, boards, tokens, live_seats):
    """The seven categories from RFC 7.11 for one seat, plus total and coins."""
    live = sorted(set(live_seats) | {seat})
    me = boards[seat]

    def vp_from(effects):
        total = 0
        for effect in effects:
            for per_card in effect.per_card:
                total += per_card.vp * count_for(per_card, seat, boards, tokens, live)
        return total

    # Count science symbols (wildcards are counted separately)
    symbols = {"TABLET": 0, "COMPASS": 0, "GEAR": 0}
    wild = 0
    for effect in me.effects():
        if effect.science == "WILD":
            wild += 1
        elif effect.science:
            symbols[effect.science] += 1

    guild_points = vp_from(effects_of_color(me, "PURPLE"))

    # Olympia B stage 3: copy the best guild one of our neighbours built
    copied_guild = None
    can_copy = False
    for effect in me.effects():
        if effect.guild_copy:
            can_copy = True
    if can_copy:
        left_board = boards[left_neighbor(seat, live)]
        right_board = boards[right_neighbor(seat, live)]
        options = set()
        for board in (left_board, right_board):
            for name in board.built:
                if me.cat.card(name).color == "PURPLE":
                    options.add(name)
        best_value = -1
        for name in sorted(options):
            effect = me.cat.card(name).effect
            extra_wild = 1 if effect.science == "WILD" else 0
            value = vp_from([effect]) + science_points(
                symbols["TABLET"], symbols["COMPASS"], symbols["GEAR"], wild + extra_wild)
            if value > best_value:
                best_value = value
                copied_guild = name
        if copied_guild is not None:
            effect = me.cat.card(copied_guild).effect
            guild_points += vp_from([effect])
            if effect.science == "WILD":
                wild += 1

    wonder_points = 0
    for stage in me.stages[:me.stages_built]:
        wonder_points += stage.effect.vp

    civilian_points = 0
    for effect in effects_of_color(me, "BLUE"):
        civilian_points += effect.vp

    scores = {
        "military": sum(tokens.get(seat, [])),
        "treasury": me.coins // 3,
        "wonder": wonder_points,
        "civilian": civilian_points,
        "scientific": science_points(symbols["TABLET"], symbols["COMPASS"], symbols["GEAR"], wild),
        "commercial": vp_from(effects_of_color(me, "YELLOW")),
        "guilds": guild_points,
    }
    total = 0
    for field in SCORE_FIELDS:
        total += scores[field]
    scores["total"] = total
    scores["coins"] = me.coins
    scores["copied_guild"] = copied_guild
    return scores


def winner_seat(scores):
    """Most points wins. Ties go to the most coins (RFC 7.11). If still tied we
    pick the lowest seat so every peer names the same winner."""
    best = None
    for seat in sorted(scores):
        if best is None:
            best = seat
        elif scores[seat]["total"] > scores[best]["total"]:
            best = seat
        elif (scores[seat]["total"] == scores[best]["total"]
              and scores[seat]["coins"] > scores[best]["coins"]):
            best = seat
    return best