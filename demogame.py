"""Plays one 4-player game on the fake network and prints the scores.
Run it with:  python demo_game.py
"""
from test_member3_rules import make_game

bus = make_game(4, seed="demo")
bus.run()
rules = bus.engines[0].rules
for seat in rules.final:
    score = rules.final[seat]
    print("seat", seat, rules.boards[seat].wonder, "total", score["total"], "coins", score["coins"])
print("winner seat", rules.winner)

#for testing!