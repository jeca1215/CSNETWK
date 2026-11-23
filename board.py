"""Player boards, paying for cards, and checking builds (RFC 7WD-1 7.8-7.9).
Member 3

Everything here only uses public information (the Public Log), so every peer
gets the same answer. It is used in two places:
  * the BUYER uses choose_build_payment() to find the cheapest way to pay
  * every RECEIVER uses check_build() to check what the buyer announced
"""

STARTING_COINS = 3     # the RFC does not say; this is the real game's value
DISCARD_COINS = 3
BASE_PRICE = 2
TOO_BIG = 10 ** 9      # "impossible" cost


class Board:
    """One player's board. 'built' is a list of card names in build order."""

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

    def add_card(self, card_id):
        self.built.append(card_id)
        self.built_set.add(card_id)

    def add_stage(self):
        self.stages_built += 1

    def next_stage(self):
        if self.stages_built < len(self.stages):
            return self.stages[self.stages_built]
        return None

    def effects(self):
        """Effects of every built card and every built Wonder stage."""
        result = []
        for name in self.built:
            result.append(self.cat.card(name).effect)
        for stage in self.stages[:self.stages_built]:
            result.append(stage.effect)
        return result

    def slots(self, sellable_only=False):
        """Every unit this board can produce. Each unit is a tuple of the
        resources it can be (a normal unit has one, a 'choose' unit has several)."""
        result = [(self.start_resource,)]
        for effect in self.effects():
            if sellable_only and not effect.sellable:
                continue
            for slot in effect.slots:
                result.append(slot)
        return result

    def count_color(self, color):
        count = 0
        for name in self.built:
            if self.cat.card(name).color == color:
                count += 1
        return count

    def shields(self):
        total = 0
        for effect in self.effects():
            total += effect.shields
        return total

    def has_free_build(self):
        for effect in self.effects():
            if effect.free_build:
                return True
        return False

    def price(self, resource, direction):
        """Coins this board pays per unit of `resource` bought from `direction`
        ('L' or 'R'). It is 1 if any discount applies, otherwise 2."""
        for effect in self.effects():
            for directions, resources in effect.discounts:
                if direction in directions and resource in resources:
                    return 1
        return BASE_PRICE

    def production_text(self):
        parts = []
        for slot in self.slots():
            parts.append("/".join(slot))
        return ", ".join(parts)


def count_units(resources):
    """['ORE', 'ORE', 'CLAY'] -> {'ORE': 2, 'CLAY': 1}"""
    counts = {}
    for r in resources:
        counts[r] = counts.get(r, 0) + 1
    return counts


def expand(needed):
    """{'ORE': 2, 'CLAY': 1} -> ['CLAY', 'ORE', 'ORE'] (sorted so it is predictable)"""
    units = []
    for resource in sorted(needed):
        for i in range(needed[resource]):
            units.append(resource)
    return units


def solve(units, slots):
    """Give every unit its own slot at the lowest price.

    slots is a list of (owner, options, prices). owner 'O' means our own
    production (free); 'L' / 'R' means a neighbour (costs prices[resource]).
    Returns (cost, list of slot numbers) or (TOO_BIG, None) if impossible."""
    saved = {}

    def try_from(i, used):
        if i == len(units):
            return 0, []
        key = (i, used)
        if key in saved:
            return saved[key]

        best_cost = TOO_BIG
        best_choice = None
        tried = []          # skip slots that are identical to one we already tried
        for j in range(len(slots)):
            owner, options, prices = slots[j]
            if j in used or units[i] not in options:
                continue
            price = 0
            if owner != "O":
                price = prices[units[i]]
            look = (owner, options, price)
            if look in tried:
                continue
            tried.append(look)

            cost, rest = try_from(i + 1, used | frozenset([j]))
            if rest is not None and cost + price < best_cost:
                best_cost = cost + price
                best_choice = [j] + rest

        saved[key] = (best_cost, best_choice)
        return saved[key]

    return try_from(0, frozenset())


def can_cover(needed, slots):
    """True if every needed unit can get its own slot (everything free)."""
    units = expand(needed)
    all_slots = []
    for s in slots:
        all_slots.append(("O", tuple(s), None))
    cost, choice = solve(units, all_slots)
    return choice is not None


class Plan:
    def __init__(self, trade_coins, purchases, card_coins):
        self.trade_coins = trade_coins   # coins paid to neighbours
        self.purchases = purchases       # [{"side": "L"/"R", "resource": ..., "qty": ...}]
        self.card_coins = card_coins     # coins printed on the card

    @property
    def total_coins(self):
        return self.trade_coins + self.card_coins


def plan_build(card, me, left, right, exclude=()):
    """Cheapest way to pay for `card` by buying resources, or None if we
    can't afford it. `exclude` lists sides ('L'/'R') we must not buy from."""
    needed = dict(card.cost_res)
    units = expand(needed)
    slots = []
    for s in me.slots():
        slots.append(("O", s, None))

    price_left = {}
    price_right = {}
    for r in needed:
        price_left[r] = me.price(r, "L")
        price_right[r] = me.price(r, "R")

    if "L" not in exclude:
        for s in left.slots(sellable_only=True):
            slots.append(("L", s, price_left))
    if "R" not in exclude:
        for s in right.slots(sellable_only=True):
            slots.append(("R", s, price_right))

    cost, choice = solve(units, slots)
    if choice is None:
        return None

    # Count how many units we buy from each side
    bought = {}
    for i in range(len(units)):
        owner = slots[choice[i]][0]
        if owner != "O":
            key = (owner, units[i])
            bought[key] = bought.get(key, 0) + 1

    purchases = []
    for key in sorted(bought):
        purchases.append({"side": key[0], "resource": key[1], "qty": bought[key]})

    plan = Plan(cost, purchases, card.cost_coins)
    if plan.total_coins > me.coins:
        return None
    return plan


def stage_affordable(stage, me):
    """A Wonder stage must be paid with our OWN production: the RFC only runs
    trading for BUILD, and the WONDER_STAGE announce has no cost_paid."""
    if stage is None or stage.cost_coins > me.coins:
        return False
    return can_cover(dict(stage.cost_res), me.slots())


def has_chain(card, me):
    for name in card.chain_from:
        if name in me.built_set:
            return True
    return False


def own_covers_free(card, me):
    """Card has no coin cost and our own production covers its resources."""
    return card.cost_coins == 0 and can_cover(dict(card.cost_res), me.slots())


class Payment:
    """What the buyer decided. kind is CHAIN, OWN, FREE_BUILD or PAID."""

    def __init__(self, kind, cost_paid=None, plan=None):
        self.kind = kind
        self.cost_paid = cost_paid
        self.plan = plan


def zero_cost():
    return {"coins": 0, "resources_bought": []}


def choose_build_payment(card, me, left, right, free_ok, exclude=()):
    """Decide how the buyer pays. check_build() looks for the same reasons
    in the same order, so buyer and receivers agree."""
    if card.card_id in me.built_set:
        return None
    if has_chain(card, me):
        return Payment("CHAIN", zero_cost())
    if own_covers_free(card, me):
        return Payment("OWN", zero_cost())

    plan = plan_build(card, me, left, right, exclude)
    if free_ok and (plan is None or plan.total_coins > 0):
        return Payment("FREE_BUILD", zero_cost())
    if plan is not None:
        return Payment("PAID", None, plan)
    return None


class BuildCheck:
    def __init__(self, ok, reason="", kind="", income=None):
        self.ok = ok
        self.reason = reason
        self.kind = kind
        self.income = income or {}    # seller seat -> coins they receive


def check_build(card, cost_paid, me, left, right, left_seat, right_seat, free_ok):
    """Check an announced BUILD (RFC 7.8 step 5 and 7.9).

    An all-zero cost_paid is OK if the card is chained, free / covered by our own
    production, or the Olympia free build is available. (The RFC says zero cost
    must mean a chain, but that would reject every card paid by own production.)"""
    if card.card_id in me.built_set:
        return BuildCheck(False, card.card_id + " is already built")

    coins = cost_paid["coins"]
    bought = cost_paid["resources_bought"]

    if coins == 0 and len(bought) == 0:
        if has_chain(card, me):
            return BuildCheck(True, kind="CHAIN")
        if own_covers_free(card, me):
            return BuildCheck(True, kind="OWN")
        if free_ok:
            return BuildCheck(True, kind="FREE_BUILD")
        return BuildCheck(False, "zero-cost BUILD of " + card.card_id +
                          " is not explained by a chain, own production or a free build")

    # A paid build: work out how many units come from each side
    from_left = {}
    from_right = {}
    for item in bought:
        if item["from_seat"] == left_seat:
            units = from_left
        elif item["from_seat"] == right_seat:
            units = from_right
        else:
            return BuildCheck(False, "seat " + str(item["from_seat"]) + " is not a neighbour")
        units[item["resource"]] = units.get(item["resource"], 0) + item["qty"]

    trade_cost = 0
    income = {}
    for side, board, seat, units in (("L", left, left_seat, from_left),
                                     ("R", right, right_seat, from_right)):
        if len(units) == 0:
            continue
        if not can_cover(units, board.slots(sellable_only=True)):
            return BuildCheck(False, "seat " + str(seat) + " cannot supply " + str(units))
        for resource in units:
            money = me.price(resource, side) * units[resource]
            trade_cost += money
            income[seat] = income.get(seat, 0) + money

    needed = dict(card.cost_res)
    still_needed = {}
    for resource in needed:
        got = from_left.get(resource, 0) + from_right.get(resource, 0)
        if got > needed[resource]:
            return BuildCheck(False, "bought more " + resource + " than the card needs")
        if got < needed[resource]:
            still_needed[resource] = needed[resource] - got
    for resource in list(from_left) + list(from_right):
        if resource not in needed:
            return BuildCheck(False, "bought " + resource + " which the card does not need")

    if not can_cover(still_needed, me.slots()):
        return BuildCheck(False, "own production plus purchases do not cover the cost")

    expected = card.cost_coins + trade_cost
    if coins != expected:
        return BuildCheck(False, "cost_paid.coins is " + str(coins) + " but the cost is " + str(expected))
    if expected > me.coins:
        return BuildCheck(False, "needs " + str(expected) + " coins but only has " + str(me.coins))
    return BuildCheck(True, kind="PAID", income=income)