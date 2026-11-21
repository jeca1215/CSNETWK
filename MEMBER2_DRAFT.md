# Member 2 - Yessica: Deck Generation & Draft Turns

Covers RFC 7WD-1 Sections 7.6 (decks), 7.7, 7.8 and messages 0x0A-0x0D.

## How to run

```
python draft_peer.py --name Alice --room cs-netwk-w3            # you pick cards
python draft_peer.py --name Bot1  --room cs-netwk-w3 --auto     # picks automatically
python -m unittest test_deck test_draft_protocol test_draft_engine test_draft_peer
```

Commands while playing: `2 discard` (card number + build/wonder/discard), `hand`, `help`, `quit`.
`--verbose` shows every packet sent and received.

Note: Member 3's part isn't done yet, so the game uses a temporary rules class
(`PendingMember3Rules`). Right now you can only DISCARD, and coins, trading,
card effects, military and scoring don't exist yet. The program prints a warning
about this when it starts.

## Files

- `deck.py` - original deck code is unchanged; I added stricter database checks
  and helpers for looking up cards (`validate_database_strict`, `card_index`,
  `age_card_ids`, `seat_hand`).
- `draft_protocol.py` - commitment hash, building/checking the 4 message types,
  and which neighbour to pass to.
- `draft_engine.py` - runs the 3 Ages x 6 turns.
- `draft_interfaces.py` - the hooks Member 3 and Member 4 need to fill in, plus
  the temporary rules class.
- `draft_peer.py` - connects the engine to Member 1's networking, plus the
  command line.
- `test_*.py` - tests.

None of Member 1's files were changed.

## One turn, step by step

1. Pick a card and action from the options Member 3's rules allow.
2. Broadcast CARD_COMMIT.
3. Wait for everyone's commit (8 second timeout, which just gets logged for now).
4. Broadcast CARD_REVEAL. The card name is only included for BUILD.
5. Wait for everyone's reveal. BUILD reveals are checked against the commitment.
6. Remove the card from the hand and let Member 3 resolve it (trading etc.).
   If a BUILD can't be paid for, it turns into a DISCARD (RFC 7.9).
7. Broadcast ACTION_ANNOUNCE.
8. Send HAND_PASS: left in Ages I and III, right in Age II.
9. Wait for our new hand and everyone's announce, then start the next turn.

On turn 6 the leftover card is just dropped without sending anything about it,
and the HAND_PASS is empty. After turn 6, Member 3 handles the end of the Age,
then the next Age is dealt.

If a message is bad, the peer broadcasts ERROR:
- `MALFORMED_MESSAGE` - wrong fields, card not in this Age, wrong number of cards
- `OUT_OF_PHASE` - wrong turn, wrong order (e.g. reveal before commit), hand from
  the wrong neighbour, or a repeated message
- `COMMITMENT_MISMATCH` - BUILD reveal doesn't match its commit, two different
  commits for one turn, announce doesn't match reveal, or passed cards that
  aren't in the deck

## What Member 3 needs to do

Make a subclass of `GameRulesInterface` and pass it in with `DraftPeer(rules=...)`:

- `attach(ctx)` - setup before Age I (`ctx` has broadcast, send_to_seat, etc.)
- `message_types()` / `on_message()` - list your message types (0x0E-0x13) and
  DraftPeer will pass them to you, already ACKed and in order
- `legal_actions(age, turn, hand)` - which card/action pairs can be afforded
- `on_turn6_set_aside(age, card)` - tells you which card got dropped on turn 6
- `on_reveal(...)` - called for every reveal; return `(code, detail)` if it breaks a rule
- `begin_resolve()` / `poll_resolve()` - trading for our own card; shouldn't block
- `on_action_announce(seat, announce)` - public log, coins, and the free-build
  chain check (RFC 7.8 step 5)
- `begin_age_end()` / `age_end_complete()` - military and AGE_END
- `begin_game_end()` - scoring

## What Member 4 needs to do

Make a subclass of `LivenessInterface`:

- `live_seats()` - which seats are still in the game (disconnected seats get
  skipped when passing)
- `on_barrier_timeout(...)` - called when someone takes too long
- `on_protocol_violation(...)` - called when someone breaks the protocol

Right now this is created in `DraftPeer.print_final_setup()`, so that line has to
be changed to use the new class.

## Decisions we made where the RFC wasn't clear

- Commitment hash = SHA-256 of the card name (UTF-8) + action (UTF-8) + the raw
  32-byte nonce, with nothing in between. This is only in
  `commitment_preimage()` so it's easy to change.
- Shuffling uses the existing `deck.py` generator (SHA-256 counter mode). The RFC
  only says everyone must use the same one, so other groups would have to use
  the same method to play with us. A test checks the shuffle hasn't changed.
- A new random 32-byte nonce is made every turn.
- We accept messages for the current turn or the next one; anything else is an error.
- We wait for everyone's announce before the next turn, not just the hand pass,
  so everyone sees the same game state when choosing.
- We also wait for all reveals before resolving. The RFC doesn't give a timeout
  for that, so we reuse the 8 seconds (only for logging).
- If someone sends a card name on a hidden reveal, we ignore it.

## Limitations

- WONDER_STAGE and DISCARD reveals can't be checked, because the RFC hides the
  card. We don't try to guess it.
- Some of Member 1's receive code is repeated in `draft_peer.py` so we didn't
  have to edit their file. It can be removed if Member 1 adds a hook for new
  message types.
- Some Wonder powers don't fit the RFC: Olympia A's free build would fail the
  free-build check, and Babylon B and Halikarnassus need messages the RFC
  doesn't have. That's for Member 3 to sort out.
- Timeouts only print a warning for now; Member 4 decides what happens.
- Until Member 3's code is added, only DISCARD works.
