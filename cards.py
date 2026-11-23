"""Typed view of the card database (Appendix A companion file).
Member 3

The JSON's `simple_effects` only covers some effects (VP, shields, science,
immediate coins). Everything else (production, trading discounts, "for each
card" coins/VP, guild effects, Wonder abilities) exists only as text, so
parse_effect() reads `effect_text`. It raises on any sentence it does not
recognise, so a database change can never be silently ignored (a test parses
every card, guild and Wonder stage).
"""

import re
from dataclasses import dataclass
from typing import Optional, Tuple

RESOURCE_WORDS = {"Wood": "WOOD", "Ore": "ORE", "Stone": "STONE", "Clay": "CLAY",
                  "Glass": "GLASS", "Papyrus": "PAPYRUS", "Textile": "TEXTILE"}

# Directions are from the BUYER's point of view: "L" = buy from left neighbour.
OWN, NEIGHBORS, ALL = "OWN", "NEIGHBORS", "ALL"


@dataclass(frozen=True)
class PerCard:
    """'Gain coins / VP for each <thing> on <scope>'."""
    what: tuple          # ("COLOR", ("GREY",)) | ("STAGE",) | ("DEFEAT",)
    scope: str           # OWN | NEIGHBORS | ALL
    coins: int = 0
    vp: int = 0


@dataclass(frozen=True)
class Effect:
    slots: tuple = ()        # one entry per produced unit: tuple of options, e.g. ("ORE","CLAY")
    sellable: bool = True    # False: "(cannot be sold to neighbors)"
    shields: int = 0
    vp: int = 0
    science: Optional[str] = None   # TABLET / COMPASS / GEAR / WILD
    coins: int = 0                  # fixed coins gained when built
    discounts: tuple = ()           # ((dirs, (resources...)), ...) buy-for-1 rules
    per_card: tuple = ()
    free_build: bool = False        # Olympia A stage 2 (once per Age)
    guild_copy: bool = False        # Olympia B stage 3
    unsupported: tuple = ()         # abilities the RFC cannot express (see MEMBER3_RULES.md)


@dataclass(frozen=True)
class CardInfo:
    card_id: str
    age: int
    color: str
    cost_coins: int
    cost_res: tuple          # ((resource, qty), ...)
    chain_from: tuple
    chain_to: tuple
    effect: Effect


@dataclass(frozen=True)
class StageInfo:
    index: int
    cost_coins: int
    cost_res: tuple
    effect: Effect


_RE_VP = re.compile(r"^(\d+) Victory Points? \(fixed")
_RE_SHIELD = re.compile(r"^(\d+) Military Shields?$")
_RE_COINS = re.compile(r"^Gain (\d+) coins? immediately$")
_RE_PRODUCES = re.compile(r"^Produces (\d+) (\w+)$")
_RE_CHOICE = re.compile(r"^Produces 1 of: (.+?) \(choose freely")
_RE_SCIENCE = re.compile(r"^Science symbol: (Compass|Tablet|Gear)$")
_RE_BUY = re.compile(r"^Buy (.+?) from (.+?) for 1 coin each")
_RE_COINS_VP = re.compile(r"^Gain (\d+) coins? and (\d+) Victory Points? for each (.+?) on (.+)$")
_RE_COINS_ONLY = re.compile(r"^Gain (\d+) coins? for each (.+?) on (.+)$")
_RE_VP_ONLY = re.compile(r"^Gain (\d+) Victory Points? for each (.+?) on (.+)$")


def _resources(text):
    return tuple(RESOURCE_WORDS[w.strip()] for w in text.split(","))


def _per_card(coins, vp, what, tail):
    what = what.strip()
    if what.startswith("built "):
        what = what[len("built "):]
    if what.startswith("Wonder stage"):
        kind = ("STAGE",)
    elif what.startswith("Military Defeat token"):
        kind = ("DEFEAT",)
    else:
        what = re.sub(r" cards?$", "", what)
        kind = ("COLOR", tuple(c.strip().upper() for c in what.split(",")))
    if "own board" in tail:
        scope = ALL if "neighbor" in tail else OWN
    else:
        scope = NEIGHBORS
    return PerCard(kind, scope, coins, vp)


def parse_effect(text):
    slots, discounts, per_card, unsupported = [], [], [], []
    f = {"sellable": True, "shields": 0, "vp": 0, "science": None, "coins": 0,
         "free_build": False, "guild_copy": False}
    for part in (p.strip() for p in text.split(";")):
        m = None
        if (m := _RE_VP.match(part)):
            f["vp"] += int(m.group(1))
        elif (m := _RE_SHIELD.match(part)):
            f["shields"] += int(m.group(1))
        elif (m := _RE_COINS.match(part)):
            f["coins"] += int(m.group(1))
        elif (m := _RE_CHOICE.match(part)):
            slots.append(_resources(m.group(1)))
        elif (m := _RE_PRODUCES.match(part)):
            slots.extend([(RESOURCE_WORDS[m.group(2)],)] * int(m.group(1)))
        elif part.startswith("(cannot be sold"):
            f["sellable"] = False
        elif (m := _RE_SCIENCE.match(part)):
            f["science"] = m.group(1).upper()
        elif part.startswith("Science symbol: player's choice"):
            f["science"] = "WILD"
        elif (m := _RE_BUY.match(part)):
            who = m.group(2).lower()
            if "either" in who or ("left" in who and "right" in who):
                dirs = "LR"
            else:
                dirs = "R" if "right" in who else "L"
            discounts.append((dirs, _resources(m.group(1))))
        elif (m := _RE_COINS_VP.match(part)):
            per_card.append(_per_card(int(m.group(1)), int(m.group(2)), m.group(3), m.group(4)))
        elif (m := _RE_COINS_ONLY.match(part)):
            per_card.append(_per_card(int(m.group(1)), 0, m.group(2), m.group(3)))
        elif (m := _RE_VP_ONLY.match(part)):
            per_card.append(_per_card(0, int(m.group(1)), m.group(2), m.group(3)))
        elif part.startswith("Immediately take one card from the discard pile"):
            unsupported.append("DISCARD_PILE_BUILD")
        elif part.startswith("Once per Age, build one card"):
            f["free_build"] = True
        elif part.startswith("At the end of this Age, instead of discarding"):
            unsupported.append("LAST_CARD_FREE")
        elif part.startswith("At the end of the game, choose one Guild"):
            f["guild_copy"] = True
        else:
            raise ValueError("Unrecognised effect text: {!r}".format(part))
    return Effect(slots=tuple(slots), discounts=tuple(discounts), per_card=tuple(per_card),
                  unsupported=tuple(unsupported), **f)


def _cost(record):
    cost = record["cost"]
    return cost["coins"], tuple(sorted(cost["resources"].items()))


class Catalog:
    """Cards looked up by NAME. Glassworks, Loom and Press exist in Ages I and II
    with identical text, so one entry per name is enough (a test checks that)."""

    def __init__(self, db):
        self._cards = {}
        for age in ("1", "2", "3"):
            for rec in db["age_cards"][age] + (db["guilds"] if age == "3" else []):
                coins, res = _cost(rec)
                card = CardInfo(rec["card_id"], rec["age"], rec["color"], coins, res,
                                tuple(rec["chain_from"]), tuple(rec["chain_to"]),
                                parse_effect(rec["effect_text"]))
                old = self._cards.get(card.card_id)
                if old is not None and (old.effect != card.effect or old.cost_res != card.cost_res
                                        or old.cost_coins != card.cost_coins):
                    raise ValueError("{} appears twice with different rules".format(card.card_id))
                self._cards.setdefault(card.card_id, card)
        self._wonders = {}
        for name, sides in db["wonders"].items():
            for side in ("A", "B"):
                stages = tuple(StageInfo(s["stage_index"], *_cost(s), parse_effect(s["effect_text"]))
                               for s in sides[side]["stages"])
                self._wonders[(name, side)] = (sides[side]["starting_resource"], stages)

    def card(self, card_id):
        return self._cards[card_id]

    def __contains__(self, card_id):
        return card_id in self._cards

    def all_cards(self):
        return list(self._cards.values())

    def start_resource(self, wonder, side):
        return self._wonders[(wonder, side)][0]

    def stages(self, wonder, side) -> Tuple[StageInfo, ...]:
        return self._wonders[(wonder, side)][1]
