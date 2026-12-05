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

Note: `draft_peer.py` on its own uses a temporary rules class
(`PendingMember3Rules`), so you can only DISCARD and there are no coins, trading,
effects or scoring. It prints a warning about this when it starts. The full game
with Member 3's rules is `member4_peer.py` (or `play.py`), see the README.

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
3. Wait for everyone's commit. After 8 seconds the missing seats are reported to
   Member 4, but we keep waiting (see "Commit wait" below).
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

`member4_peer.py` plugs this in by overriding `DraftPeer.make_liveness()`.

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

### Commit wait (differs from RFC 7.8 step 2)

The RFC says the commit barrier ends when everyone has committed *or* when
T_TURN_TIMEOUT (8 s) runs out. We don't move on at 8 s. We report the missing
seats to Member 4 and keep waiting until the commit arrives or Member 4 drops
that seat (RFC 11.3), and then the barrier only needs the remaining seats.

Why:
- If we revealed while someone's commit was still missing, that player could
  see our card before picking theirs. To prevent that we'd have to reject their
  late commit.
- A slow commit (e.g. a retransmit) could reach some peers before their 8 s
  ran out and others after. Some would accept it and some would reject it, and
  the peers would no longer agree on the game.
- Moving on early doesn't save time anyway: we still need that player's
  HAND_PASS before the next turn (step 6), so the turn waits for Member 4 either way.

## Limitations

- WONDER_STAGE and DISCARD reveals can't be checked, because the RFC hides the
  card. We don't try to guess it.
- Wonder abilities that clash with the draft rules:
  - **Olympia A stage 2** (free build once per Age): the card database says to
    announce it as a BUILD with all-zero `cost_paid`, which the RFC's free-build
    chain check (step 5) would reject. The card text makes this an exception,
    and Member 3's rules allow it. Nothing extra is needed in the draft.
  - **Babylon B stage 2** (build your last card instead of discarding it): the
    card text points at Section 7.8 Turn 6 on purpose, so it reads as an
    exception too. But the RFC says that card is never committed, revealed or
    announced, and gives no message for building it, so it is **not
    supported**. The engine always drops the card silently. Also unclear: if
    stage 2 is built on turn 6 itself, does it already count for that Age?
  - **Halikarnassus A stage 2, B stages 1-3** (build a card from the discard
    pile): the RFC keeps discarded cards hidden (DISCARD reveals and announces
    have no card name, and turn 6 leftovers are never sent), so nobody knows
    what's in the pile. **Not supported**, and there's no clean fix without a
    new message. Turn 6 leftovers shouldn't count as part of a public pile
    either, since no one else can check them.
  - For both unsupported abilities, the stage's VP and cost still count
    (Member 3).
- If these are ever added, most of the work is Member 3's: `cards.py` marks them
  unsupported, and `member3_rules.on_action_announce` ignores a second announce
  from the same seat in a turn. The draft side would need one optional hook in
  `draft_interfaces.py` to allow one extra announce (default: not allowed).
  Nothing like this is built now.
