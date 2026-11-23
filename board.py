"""Player boards, resource payment and build validation (RFC 7WD-1 7.8-7.9).
Member 3

Everything here is a pure function of public information (the Public Log), so
every peer reaches the same answer. Used twice:
  * by the BUYER to pick the cheapest payment (choose_build_payment), and
  * by every RECEIVER to check an announced payment (check_build).
"""

import functools
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, Optional

STARTING_COINS = 3     # not in the RFC; physical-game value (assumption, documented)
DISCARD_COINS = 3      # RFC 7.8 / Section 3
BASE_PRICE = 2
INF = 10 ** 9


class Board:
    """One peer's tableau. `built` holds card names in build order."""

    def __init__(self, seat, wonder_name, side, catalog, coins=STARTING_COINS):
        self.seat = seat
        self.wonder = wonder_name
        self.side = side
        self.cat = catalog
        self.stages = catalog.stages(wonder_name, side)
        self.start_resource = catalog.start_resource(wonder_name, side)
        self.coins = coins
        self.built = []
        self.built_set = set()
        self.stages_built = 0

    # mutation
    def add_card(self, card_id):
        self.built.append(card_id)
        self.built_set.add(card_id)

    def add_stage(self):
        self.stages_built += 1

    # derived facts
    def next_stage(self):
        return self.stages[self.stages_built] if self.stages_built < len(self.stages) else None

    def effects(self):
        out = [self.cat.card(c).effect for c in self.built]
        out.extend(s.effect for s in self.stages[:self.stages_built])
        return out

    def slots(self, sellable_only=False):
        """Every producible unit: the Wonder's start resource, then cards and stages."""
        out = [(self.start_resource,)]
        for e in self.effects():
            if e.slots and (e.sellable or not sellable_only):
                out.extend(e.slots)
        return out

    def count_color(self, color):
        return sum(1 for c in self.built if self.cat.card(c).color == color)

    def shields(self):
        return sum(e.shields for e in self.effects())

    def has_free_build(self):
        return any(e.free_build for e in self.effects())

    def price(self, resource, direction):
        """Coins per unit this board pays when buying `resource` from `direction`
        ('L' or 'R'). Qualifying for several discounts still gives 1 (RFC 7.9)."""
        for e in self.effects():
            for dirs, resources in e.discounts:
                if direction in dirs and resource in resources:
                    return 1
        return BASE_PRICE

    def production_text(self):
        parts = []
        for opts in self.slots():
            parts.append("/".join(opts))
        return ", ".join(parts)


# Assignment solver

def _solve(units, slots):
    """Cheapest way to give every unit its own slot.
    slots: list of (tag, options, price_by_resource). Tag 'O' (own) costs 0.
    Returns (cost, assignment) with assignment[i] = slot index of unit i,
    or (INF, None) if impossible."""
    n = len(units)

    @functools.lru_cache(maxsize=None)
    def go(i, used):
        if i == n:
            return 0, ()
        best = (INF, None)
        seen = set()
        for j, (tag, opts, prices) in enumerate(slots):
            if (used >> j) & 1 or units[i] not in opts:
                continue
            p = 0 if tag == "O" else prices[units[i]]
            sig = (tag, opts, p)
            if sig in seen:
                continue
            seen.add(sig)
            cost, rest = go(i + 1, used | (1 << j))
            if rest is not None and cost + p < best[0]:
                best = (cost + p, (j,) + rest)
        return best

    return go(0, 0)


def can_cover(needed, slots):
    """True if every needed unit gets its own distinct slot (all free)."""
    units = sorted(Counter(needed).elements())
    cost, assign = _solve(units, [("O", tuple(s), None) for s in slots])
    return assign is not None


@dataclass
class Plan:
    trade_coins: int
    purchases: list = field(default_factory=list)   # [{"side": "L"|"R", "resource", "qty"}]
    card_coins: int = 0

    @property
    def total_coins(self):
        return self.trade_coins + self.card_coins


def plan_build(card, me, left, right, exclude=frozenset()):
    """Cheapest affordable payment for `card` ignoring chaining/free builds, or None.
    `exclude` is a set of sides ('L'/'R') whose neighbour must not be used."""
    needed = Counter(dict(card.cost_res))
    units = sorted(needed.elements())
    slots = [("O", opts, None) for opts in me.slots()]
    price_l = {r: me.price(r, "L") for r in needed}
    price_r = {r: me.price(r, "R") for r in needed}
    if "L" not in exclude:
        slots += [("L", opts, price_l) for opts in left.slots(sellable_only=True)]
    if "R" not in exclude:
        slots += [("R", opts, price_r) for opts in right.slots(sellable_only=True)]
    cost, assign = _solve(units, slots)
    if assign is None:
        return None
    bought = Counter()
    for unit, j in zip(units, assign):
        if slots[j][0] != "O":
            bought[(slots[j][0], unit)] += 1
    plan = Plan(cost, [{"side": s, "resource": r, "qty": q} for (s, r), q in sorted(bought.items())],
                card.cost_coins)
    return plan if plan.total_coins <= me.coins else None


def stage_affordable(stage, me):
    """RFC 7.8 step 4 only runs trading for BUILD, so a Wonder stage must be paid
    from the owner's own production (documented limitation)."""
    return (stage is not None and stage.cost_coins <= me.coins
            and can_cover(Counter(dict(stage.cost_res)), me.slots()))


def has_chain(card, me):
    return any(c in me.built_set for c in card.chain_from)


def own_covers_free(card, me):
    return card.cost_coins == 0 and can_cover(Counter(dict(card.cost_res)), me.slots())


@dataclass
class Payment:
    kind: str                       # CHAIN | OWN | FREE_BUILD | PAID
    cost_paid: dict                 # goes straight into ACTION_ANNOUNCE
    plan: Optional[Plan] = None


ZERO_COST = {"coins": 0, "resources_bought": []}


def choose_build_payment(card, me, left, right, free_ok, exclude=frozenset()):
    """What the BUYER announces. Order matters: receivers re-derive the reason
    for a zero-cost BUILD in the same order (see check_build)."""
    if card.card_id in me.built_set:
        return None
    if has_chain(card, me):
        return Payment("CHAIN", dict(ZERO_COST, resources_bought=[]))
    if own_covers_free(card, me):
        return Payment("OWN", dict(ZERO_COST, resources_bought=[]))
    plan = plan_build(card, me, left, right, exclude)
    if free_ok and (plan is None or plan.total_coins > 0):
        return Payment("FREE_BUILD", dict(ZERO_COST, resources_bought=[]))
    return Payment("PAID", None, plan) if plan is not None else None


@dataclass
class BuildCheck:
    ok: bool
    reason: str = ""
    kind: str = ""
    income: Dict[int, int] = field(default_factory=dict)   # seller seat -> coins received


def check_build(card, cost_paid, me, left, right, left_seat, right_seat, free_ok):
    """Receiver-side check of an announced BUILD (RFC 7.8 step 5 + 7.9).

    An all-zero cost_paid is accepted when ANY of these holds, in this order:
    chain_from satisfied, free card / own production covers it, or the Olympia
    free build is available. The RFC's literal "zero cost => must be a chain"
    would reject every card paid from own production (documented deviation)."""
    if card.card_id in me.built_set:
        return BuildCheck(False, "{} is already built".format(card.card_id))
    coins, bought = cost_paid["coins"], cost_paid["resources_bought"]
    if coins == 0 and not bought:
        if has_chain(card, me):
            return BuildCheck(True, kind="CHAIN")
        if own_covers_free(card, me):
            return BuildCheck(True, kind="OWN")
        if free_ok:
            return BuildCheck(True, kind="FREE_BUILD")
        return BuildCheck(False, "zero-cost BUILD of {} is not justified by chain_from {}, "
                                 "own production or a free build".format(card.card_id,
                                                                         list(card.chain_from)))
    units = {"L": Counter(), "R": Counter()}
    income = Counter()
    for item in bought:
        if item["from_seat"] == left_seat:
            side = "L"
        elif item["from_seat"] == right_seat:
            side = "R"
        else:
            return BuildCheck(False, "seat {} is not a neighbour".format(item["from_seat"]))
        units[side][item["resource"]] += item["qty"]
    trade = 0
    for side, board, seat in (("L", left, left_seat), ("R", right, right_seat)):
        if not units[side]:
            continue
        if not can_cover(units[side], board.slots(sellable_only=True)):
            return BuildCheck(False, "seat {} cannot supply {}".format(seat, dict(units[side])))
        for res, qty in units[side].items():
            price = me.price(res, side)
            trade += price * qty
            income[seat] += price * qty
    all_units = units["L"] + units["R"]
    needed = Counter(dict(card.cost_res))
    for res, qty in all_units.items():
        if qty > needed[res]:
            return BuildCheck(False, "bought {} {} but the card needs {}".format(qty, res, needed[res]))
    if not can_cover(needed - all_units, me.slots()):
        return BuildCheck(False, "own production plus purchases do not cover {}".format(dict(needed)))
    expected = card.cost_coins + trade
    if coins != expected:
        return BuildCheck(False, "cost_paid.coins is {} but the cost is {}".format(coins, expected))
    if expected > me.coins:
        return BuildCheck(False, "needs {} coins but only has {}".format(expected, me.coins))
    return BuildCheck(True, kind="PAID", income=dict(income))
