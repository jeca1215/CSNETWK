# Member 4 - Lennard: Error Handling, Disconnection Consensus & Chat

Covers RFC 7WD-1 Sections 6.3, 7.9 (consensus part), 7.12, 10 and 11, and the
messages ERROR (0x14), PING (0x15), PONG (0x16), DISCONNECT (0x17),
DIRECT_MESSAGE (0x18) and GROUP_MESSAGE (0x19).

## How to run

```
python member4_peer.py --name Alice --room cs-netwk-w3 --verbose
python member4_peer.py --name Bot1  --room cs-netwk-w3 --auto
python -m unittest test_liveness test_chat
```

Playing by hand? Add `--turn-timeout 60` to EVERY peer. The RFC default is 8 s,
so a person who takes more than 16 s to pick a card gets dropped (that is the
disconnection rule working, but too fast for humans).

`member4_peer.py` is the full game: Member 1's networking + Member 2's draft +
Member 3's rules + this part. Run 3-7 copies with the same `--room`.

Commands while playing (on top of Member 2's `2 discard`, `hand`):

| Command | What it does |
|---|---|
| `gm <text>` | chat to everyone (GROUP_MESSAGE) |
| `dm <seat or name> <text>` | chat to one player (DIRECT_MESSAGE) |
| `who` | seats, names, live / DISCONNECTED, current strikes |
| `rtt` | measured round-trip time and RTO per channel |
| `errors` | every ERROR we sent and received |
| `verbose on` / `verbose off` | turn packet logging on/off while running |
| `quit` | leave; sends DISCONNECT USER_QUIT |

Commands work in `--auto` mode too, so you can chat while bots play.

### Testing options

| Option / command | Use it to show |
|---|---|
| `--loss 0.2` | 20% of our outgoing packets are dropped -> retransmissions and dedup still finish the game |
| `--faults`, then `silent` | this peer "crashes" (drops everything) -> the others drop it and keep playing |
| `--faults`, then `mute-trade` | ignore RESOURCE_QUERYs -> resource-timeout incident (and why nobody corroborates it) |
| `--faults`, then `badpacket <seat>` | MALFORMED_MESSAGE |
| `--faults`, then `phase <seat>` | OUT_OF_PHASE |
| `--cheat reveal` | COMMITMENT_MISMATCH (on our next BUILD reveal) |
| `--cheat seed` / `--cheat ring` | COMMITMENT_MISMATCH / RING_MISMATCH during the seed ceremony |
| `--cheat age` | AGE_MISMATCH |
| `--cheat score` | SCORE_MISMATCH |

Type `mute-trade` while still in the lobby: auto-play games finish in seconds.

## Files

- `liveness.py` - all the decisions: who is live, strikes, incidents, consensus,
  DISCONNECT, abort. No sockets, so it is fully unit-tested with a fake clock.
- `chat.py` - chat payload checks, the 1000-byte limit, command parsing.
- `member4_peer.py` - plugs everything into the real UDP peer: PING/PONG,
  RTT -> RTO, receiving ERROR/DISCONNECT, MALFORMED packets, chat, test tools.
- `test_liveness.py`, `test_chat.py` - 26 tests.

## Small edits in other members' files (all marked `# Member 4`)

| File | Change | Why |
|---|---|---|
| `lobby_hello.py` (Member 1) | bad packets call `on_invalid_packet()` instead of just printing | so we can send ERROR MALFORMED_MESSAGE |
| `draft_peer.py` (Member 2) | `make_liveness()` method; command loop split into `handle_command()` | plug in liveness.py; add chat commands without lowercasing the chat text |
| `draft_interfaces.py` (Member 2) | `DraftContext.liveness` field | Member 3's rules look for `ctx.liveness` to report AGE_END/SCORE/trade timeouts |
| `draft_engine.py` (Member 2) | passes `liveness` into the context | same |

Behaviour for everyone else is unchanged; all of their tests still pass.

## How disconnection works (RFC 11.3)

1. **Broadcast barriers** (CARD_COMMIT, CARD_REVEAL, ACTION_ANNOUNCE, AGE_END):
   every peer sees the same thing, so no vote. A seat gets a strike for each
   T_TURN_TIMEOUT (8 s) window it is still missing; 2 strikes in a row -> DISCONNECTED.
   If its message arrives, the strike is cleared.
2. **SCORE_REPORT**: happens once, so one miss -> DISCONNECTED.
3. **Private exchanges** (RESOURCE_QUERY without an offer, a missing HAND_PASS,
   a channel that hit RETRY_MAX): only one peer sees it, so it may NOT drop the
   seat alone. It broadcasts `ERROR {TIMEOUT, offending_peer, incident_id}`.
   Every other peer PINGs the suspect, waits T_RESOURCE_TIMEOUT (5 s), PINGs
   again, and only if there is still no PONG echoes the same ERROR with the same
   incident_id. The seat is dropped only when every live peer except the suspect
   has reported that incident_id.
4. **Leaving on purpose**: DISCONNECT about itself -> dropped straight away.

After a drop: it is broadcast as DISCONNECT, hand passing skips the seat, it
is left out of military and scoring (Member 3 uses `live_seats()`), and if
our last HAND_PASS went to the dropped seat we re-send it to the next live
seat. Fewer than 3 seats left -> DISCONNECT QUORUM_LOST and the session stops.

PING/PONG run every 5 s on every channel. The RTT feeds the TCP formula
`RTO = SRTT + 4 x RTTVAR`, kept between RTO_INIT (200 ms) and RTO_MAX (3.2 s).

## Decisions where the RFC is unclear (list these in the README deviations)

- **DISCONNECT has a `peer` field.** The RFC payload is only `{reason}`, which
  can't say who was dropped. RFC 8.3 says unknown fields are ignored, so other
  groups' peers still accept it. A DISCONNECT about someone else is only
  logged; every peer still waits for its own evidence.
- **"Two consecutive barriers"** = still missing after two 8 s windows in a row.
- **RETRY_MAX on one channel** starts an incident (the others test their own
  channel), because one peer can't see the others' channels.
- **Missing HAND_PASS** also uses the incident vote, because it is a directed message.
- **A protocol violation (e.g. COMMITMENT_MISMATCH on a card) is logged but does
  not drop the seat** (RFC 11.2 says log it; it doesn't say drop it).
- **RTO never goes below 200 ms**, so LAN RTTs of ~1 ms don't cause retransmit storms.
- **DISCONNECT, PING, PONG** use sequence number 0 and are never ACKed.
- `--turn-timeout` (default 8 s, the RFC value) changes T_TURN_TIMEOUT for
  playing by hand; RFC 10 says timers SHOULD be configurable.
- The re-sent HAND_PASS waits 3 s so the other peers have also dropped the seat.

## Test results (localhost, 4 peers, --auto)

| Scenario | Result |
|---|---|
| Normal game | GAME_END on all 4 with identical scores |
| One peer at 10% loss | Retransmissions visible in verbose; identical GAME_END |
| Peer goes `silent` in Age II | Others drop it after 2 windows (and by incident vote); hand re-sent; 3-player GAME_END identical on all |
| Peer quits mid-game | Others drop it at once (USER_QUIT) |
| Down to 2 players | DISCONNECT QUORUM_LOST, session aborted on every peer |
| `mute-trade` on two peers | Incidents started, others PING, PONG answered -> nobody corroborates, nobody dropped (RFC 12.4), game finishes |
| `badpacket`, `phase` | MALFORMED_MESSAGE and OUT_OF_PHASE broadcast, no crash |
| `--cheat reveal/age/score` | COMMITMENT_MISMATCH / AGE_MISMATCH / SCORE_MISMATCH broadcast by every honest peer |
| Chat `gm` / `dm` mid-game | Delivered, never counted as a game message |

## Things for teammates

- **Member 1 (Erylle):** the seed ceremony still stops on any timeout or ERROR.
  RFC 7.6 says drop that peer and continue if 3+ remain (rubric: "SEED_REVEAL
  verification failure ... single-miss disconnection"). T_JOIN_TIMEOUT (HELLO,
  RFC 7.5/11.1) also isn't enforced yet. The game socket is bound to
  127.0.0.1, so play across laptops needs that changed.
- **Member 3 (Andie):** after a SCORE_MISMATCH, GAME_END is never sent, even if
  the flagged seat is later disconnected (`score_flagged` still blocks it).
- **Everyone:** `member4_peer.py` is a superset of `play.py`; we should agree
  which one is the final entry point for the demo.
