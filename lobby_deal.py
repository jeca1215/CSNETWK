"""Step 22: Lobby -> full mesh -> seed ceremony -> deterministic Age I deal.

Python 3.9+. Run 3-7 copies with the same --room on one Mac for testing.
After the seed ceremony, print the same deck fingerprints but display only
this player's own hand for Age I. Age II/III decks are computed ahead of time,
then dealt later when the gameplay state machine reaches each new Age.
"""

import argparse

from deck import deal_age, load_database
from lobby_seed import SeedLobbyPeer


class DealLobbyPeer(SeedLobbyPeer):
    def __init__(self, name, room, verbose, both_sides=False):
        super().__init__(name, room, verbose, both_sides)
        self.database = load_database()
        self.age_decks = {}
        self.deck_fingerprints = {}
        self.my_age_one_hand = None
        self.deal_ready = False

    def print_final_setup(self):
        # Inherited call happens once all RING_CONFIRMs agree.
        super().print_final_setup()

        num_players = len(self.ring)
        my_seat = self.seat_of[self.my_id]
        for age in (1, 2, 3):
            deck, hands, fingerprint = deal_age(
                self.database, age, num_players, self.seed_bytes
            )
            self.age_decks[age] = deck
            self.deck_fingerprints[age] = fingerprint
            if age == 1:
                self.my_age_one_hand = hands[my_seat]

        print("\n" + "=" * 57, flush=True)
        print("DECK GENERATION COMPLETE!", flush=True)
        print("Players: {} | 7 cards per player | My seat: {}".format(
            num_players, my_seat), flush=True)
        for age in (1, 2, 3):
            print("Age {}: {} cards | Deck SHA256: {}".format(
                age, len(self.age_decks[age]), self.deck_fingerprints[age]),
                flush=True)

        print("\nAGE I: MY PRIVATE STARTING HAND ({}):".format(self.name), flush=True)
        for index, card_name in enumerate(self.my_age_one_hand, 1):
            print("  {}. {}".format(index, card_name), flush=True)
        print("=" * 57, flush=True)
        print("Next: card choice, commit/reveal, actions, and hand passing.", flush=True)
        self.deal_ready = True


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--room", required=True)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--both-sides", action="store_true")
    args = parser.parse_args()
    DealLobbyPeer(args.name, args.room, args.verbose, args.both_sides).start()
