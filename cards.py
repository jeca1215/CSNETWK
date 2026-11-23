"""Reads the card database and turns each card's effect text into simple fields.
Member 3

The JSON only fills in 'simple_effects' for some effects (VP, shields, science).
Things like production and trading discounts are only written as text, so
parse_effect() reads the text. If it finds a sentence it does not know, it
raises an error so we notice instead of silently ignoring a card.
"""

import re
from dataclasses import dataclass

RESOURCE_WORDS = {"Wood": "WOOD", "Ore": "ORE", "Stone": "STONE", "Clay": "CLAY",
                  "Glass": "GLASS", "Papyrus": "PAPYRUS", "Textile": "TEXTILE"}

# Where a "for each card" effect looks
OWN = "OWN"
NEIGHBORS = "NEIGHBORS"
ALL = "ALL"


@dataclass(frozen=True)
class PerCard:
    """'Gain coins / VP for each <thing> on <scope>'."""
    what: tuple     # ("COLOR", ("GREY",)) or ("STAGE",) or ("DEFEAT",)
    scope: str      # OWN, NEIGHBORS or ALL
    coins: int = 0
    vp: int = 0


@dataclass(frozen=True)
class Effect:
    slots: tuple = ()        # one item per unit produced, e.g. ("ORE", "CLAY") = one of ore/clay
    sellable: bool = True    # False if "(cannot be sold to neighbors)"
    shields: int = 0
    vp: int = 0
    science: str = None      # TABLET, COMPASS, GEAR or WILD
    coins: int = 0           # coins gained when built
    discounts: tuple = ()    # ((directions, resources), ...) buy for 1 coin
    per_card: tuple = ()
    free_build: bool = False   # Olympia A stage 2
    guild_copy: bool = False   # Olympia B stage 3
    unsupported: tuple = ()    # abilities the RFC cannot express


class CardInfo:
    def __init__(self, card_id, age, color, cost_coins, cost_res, chain_from, chain_to, effect):
        self.card_id = card_id
        self.age = age
        self.color = color
        self.cost_coins = cost_coins
        self.cost_res = cost_res        # tuple of (resource, qty)
        self.chain_from = chain_from
        self.chain_to = chain_to
        self.effect = effect


class StageInfo:
    def __init__(self, index, cost_coins, cost_res, effect):
        self.index = index
        self.cost_coins = cost_coins
        self.cost_res = cost_res
        self.effect = effect


RE_VP = re.compile(r"^(\d+) Victory Points? \(fixed")
RE_SHIELD = re.compile(r"^(\d+) Military Shields?$")
RE_COINS = re.compile(r"^Gain (\d+) coins? immediately$")
RE_PRODUCES = re.compile(r"^Produces (\d+) (\w+)$")
RE_CHOICE = re.compile(r"^Produces 1 of: (.+?) \(choose freely")
RE_SCIENCE = re.compile(r"^Science symbol: (Compass|Tablet|Gear)$")
RE_BUY = re.compile(r"^Buy (.+?) from (.+?) for 1 coin each")
RE_COINS_AND_VP = re.compile(r"^Gain (\d+) coins? and (\d+) Victory Points? for each (.+?) on (.+)$")
RE_COINS_ONLY = re.compile(r"^Gain (\d+) coins? for each (.+?) on (.+)$")
RE_VP_ONLY = re.compile(r"^Gain (\d+) Victory Points? for each (.+?) on (.+)$")


def read_resources(text):
    """'Wood, Ore' -> ('WOOD', 'ORE')"""
    result = []
    for word in text.split(","):
        result.append(RESOURCE_WORDS[word.strip()])
    return tuple(result)


def make_per_card(coins, vp, what, tail):
    what = what.strip()
    if what.startswith("built "):
        what = what[len("built "):]

    if what.startswith("Wonder stage"):
        kind = ("STAGE",)
    elif what.startswith("Military Defeat token"):
        kind = ("DEFEAT",)
    else:
        what = re.sub(r" cards?$", "", what)
        colors = []
        for color in what.split(","):
            colors.append(color.strip().upper())
        kind = ("COLOR", tuple(colors))

    if "own board" in tail and "neighbor" in tail:
        scope = ALL
    elif "own board" in tail:
        scope = OWN
    else:
        scope = NEIGHBORS
    return PerCard(kind, scope, coins, vp)


def parse_effect(text):
    slots = []
    discounts = []
    per_card = []
    unsupported = []
    sellable = True
    shields = 0
    vp = 0
    science = None
    coins = 0
    free_build = False
    guild_copy = False

    # The text is a list of sentences separated by ";"
    for part in text.split(";"):
        part = part.strip()

        m = RE_VP.match(part)
        if m:
            vp += int(m.group(1))
            continue
        m = RE_SHIELD.match(part)
        if m:
            shields += int(m.group(1))
            continue
        m = RE_COINS.match(part)
        if m:
            coins += int(m.group(1))
            continue
        m = RE_CHOICE.match(part)
        if m:
            slots.append(read_resources(m.group(1)))
            continue
        m = RE_PRODUCES.match(part)
        if m:
            for i in range(int(m.group(1))):
                slots.append((RESOURCE_WORDS[m.group(2)],))
            continue
        if part.startswith("(cannot be sold"):
            sellable = False
            continue
        m = RE_SCIENCE.match(part)
        if m:
            science = m.group(1).upper()
            continue
        if part.startswith("Science symbol: player's choice"):
            science = "WILD"
            continue
        m = RE_BUY.match(part)
        if m:
            who = m.group(2).lower()
            if "either" in who or ("left" in who and "right" in who):
                directions = "LR"
            elif "right" in who:
                directions = "R"
            else:
                directions = "L"
            discounts.append((directions, read_resources(m.group(1))))
            continue
        m = RE_COINS_AND_VP.match(part)
        if m:
            per_card.append(make_per_card(int(m.group(1)), int(m.group(2)), m.group(3), m.group(4)))
            continue
        m = RE_COINS_ONLY.match(part)
        if m:
            per_card.append(make_per_card(int(m.group(1)), 0, m.group(2), m.group(3)))
            continue
        m = RE_VP_ONLY.match(part)
        if m:
            per_card.append(make_per_card(0, int(m.group(1)), m.group(2), m.group(3)))
            continue
        if part.startswith("Immediately take one card from the discard pile"):
            unsupported.append("DISCARD_PILE_BUILD")
            continue
        if part.startswith("Once per Age, build one card"):
            free_build = True
            continue
        if part.startswith("At the end of this Age, instead of discarding"):
            unsupported.append("LAST_CARD_FREE")
            continue
        if part.startswith("At the end of the game, choose one Guild"):
            guild_copy = True
            continue

        raise ValueError("Unrecognised effect text: " + repr(part))

    return Effect(slots=tuple(slots), sellable=sellable, shields=shields, vp=vp,
                  science=science, coins=coins, discounts=tuple(discounts),
                  per_card=tuple(per_card), free_build=free_build, guild_copy=guild_copy,
                  unsupported=tuple(unsupported))


def read_cost(record):
    """Returns (coins, ((resource, qty), ...))"""
    cost = record["cost"]
    return cost["coins"], tuple(sorted(cost["resources"].items()))


class Catalog:
    """All cards, looked up by name. Glassworks, Loom and Press are in both Age I
    and Age II with the same rules, so one entry per name is enough."""

    def __init__(self, db):
        self.cards = {}
        for age in ("1", "2", "3"):
            records = list(db["age_cards"][age])
            if age == "3":
                records = records + list(db["guilds"])
            for rec in records:
                coins, resources = read_cost(rec)
                card = CardInfo(rec["card_id"], rec["age"], rec["color"], coins, resources,
                                tuple(rec["chain_from"]), tuple(rec["chain_to"]),
                                parse_effect(rec["effect_text"]))
                old = self.cards.get(card.card_id)
                if old is None:
                    self.cards[card.card_id] = card
                elif (old.effect != card.effect or old.cost_res != card.cost_res
                      or old.cost_coins != card.cost_coins):
                    raise ValueError(card.card_id + " appears twice with different rules")

        self.wonders = {}
        for name in db["wonders"]:
            for side in ("A", "B"):
                data = db["wonders"][name][side]
                stages = []
                for s in data["stages"]:
                    coins, resources = read_cost(s)
                    stages.append(StageInfo(s["stage_index"], coins, resources,
                                            parse_effect(s["effect_text"])))
                self.wonders[(name, side)] = (data["starting_resource"], tuple(stages))

    def card(self, card_id):
        return self.cards[card_id]

    def __contains__(self, card_id):
        return card_id in self.cards

    def all_cards(self):
        return list(self.cards.values())

    def start_resource(self, wonder, side):
        return self.wonders[(wonder, side)][0]

    def stages(self, wonder, side):
        return self.wonders[(wonder, side)][1]