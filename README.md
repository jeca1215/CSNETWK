# 7WD: Peer-to-Peer 7 Wonders over UDP

CSNETWK Machine Project, T1 AY 2026–2027. An implementation of RFC 7WD-1
("Seven Wonders Draft" Protocol, Version 1).

**Group members:** Erylle (Member 1) · Yessica (Member 2) · Andie (Member 3) · Lennard (Member 4)

Every player runs the same Python program. There is no server: peers find
each other on the LAN, agree on a shared random seed, draft cards, trade,
score and cross-check each other entirely over UDP, using the reliability
layer, commit-reveal fairness and consensus rules defined in the RFC.

---

## 1. Build and run instructions

### Requirements

- Python 3.9 or newer (tested on Windows 11 with Python 3.13 and on Linux)
- No third-party packages. Only the Python standard library is used.
- The professor's card database `7wd_card_database.json` must be in the project folder (it is included).

There is nothing to compile.

### Starting a game

Open one terminal per player (3–7 players) in the project folder and run the
same command in each, with a different `--name` and the **same** `--room`:

```
python member4_peer.py --name Alice --room cs-netwk-w3
python member4_peer.py --name Bob   --room cs-netwk-w3
python member4_peer.py --name Carol --room cs-netwk-w3
```

The peers find each other on LOBBY_PORT 7777, close the lobby, run the HELLO
handshake and the seed ceremony, then start the draft. On Windows, click
**Allow** if the firewall asks about Python.

`member4_peer.py` is the full game (Members 1–4 combined). `play.py` runs the
same game without Member 4's error handling and chat.

### Enabling verbose mode

Verbose mode prints every message sent and received (type, sequence number,
ACK number, flags and payload).

- **At startup:** add `--verbose`
  ```
  python member4_peer.py --name Alice --room cs-netwk-w3 --verbose
  ```
- **At runtime:** type `verbose on` or `verbose off` while the peer is running.

Example verbose lines:
```
[SENT DATA] to Bob (2) type=0x0a seq=6 ack=0 flags=0x00 payload={...}
[SENT RETRANSMIT] to Bob (2) type=0x0a seq=6 ack=0 flags=0x02 payload={...}
[RECEIVED] from Carol (peer 4) type=0x15 PING (unreliable: no ACK) payload={'sent_at_ms': 739147}
```

### Command-line options

| Option | Meaning |
|---|---|
| `--name NAME` | display name (required) |
| `--room CODE` | room code; all players must use the same one (required) |
| `--verbose` | print every message sent and received |
| `--auto` | play automatically (picks the first legal option); useful for testing |
| `--both-sides` | use seed-derived A/B Wonder sides (all peers must agree) |
| `--turn-timeout S` | seconds per barrier before a strike (RFC default 8). Use e.g. `60` when people play by hand. **All peers must use the same value.** |
| `--loss P` | testing: drop a fraction P of our outgoing game packets (e.g. `0.2`) |
| `--faults` | testing: enable the fault-injection commands below |
| `--cheat LIST` | testing: tamper with our own messages (`seed`, `ring`, `reveal`, `age`, `score`) |

### Commands while playing

| Command | What it does |
|---|---|
| `<n> <build\|wonder\|discard>` | choose card number *n*, e.g. `2 build` |
| `hand` | show your hand and the allowed actions |
| `gm <text>` | chat to everyone (GROUP_MESSAGE) |
| `dm <seat or name> <text>` | chat to one player (DIRECT_MESSAGE) |
| `who` | seats, names, and who is live or DISCONNECTED |
| `rtt` | measured round-trip time and RTO per channel |
| `errors` | ERRORs sent and received |
| `verbose on` / `verbose off` | turn verbose mode on or off |
| `help` | list commands |
| `quit` | leave the game (sends DISCONNECT USER_QUIT) |

With `--faults`: `silent` (act like a crashed peer), `mute-trade` (ignore
RESOURCE_QUERYs), `badpacket <seat>` (MALFORMED_MESSAGE), `phase <seat>`
(OUT_OF_PHASE), `cheat <seed|ring|reveal|age|score>`.

### Running the tests

```
python3 -m unittest -q \
  test_deck test_draft_protocol test_draft_engine \
  test_draft_peer test_member3_rules test_member3_units \
  test_liveness test_chat test_ring_confirm_abort \
  test_disconnected_channels
```
Expected: `Ran 173 tests ... OK`.

### Project structure

| Files | Owner | Contents |
|---|---|---|
| `packet.py`, `network.py`, `lobby.py`, `lobby_hello.py`, `lobby_seed.py`, `lobby_deal.py` | Erylle | packet format, reliable UDP channels, lobby, HELLO, seed ceremony, ring/Wonder/guild derivation |
| `deck.py`, `draft_protocol.py`, `draft_engine.py`, `draft_interfaces.py`, `draft_peer.py` | Yessica | deck generation, CARD_COMMIT/REVEAL, ACTION_ANNOUNCE, HAND_PASS, 18-turn draft |
| `member3_rules.py`, `rules_protocol.py`, `board.py`, `cards.py`, `scoring.py`, `play.py` | Andie | trading, card effects, Wonder stages, military, scoring, AGE_END/SCORE_REPORT/GAME_END |
| `liveness.py`, `chat.py`, `member4_peer.py` | Lennard | ERROR, PING/PONG, DISCONNECT consensus, chat, fault-injection tools |
| `test_*.py` | each member | unit and integration tests for their part |
| `MEMBER2_DRAFT.md`, `MEMBER4_LIVENESS.md` | Yessica, Lennard | detailed notes per part |

---

## 2. Work Distribution Matrix

| Task / Feature | Member 1 | Member 2 | Member 3 | Member 4 |
|---|---|---|---|---|
| UDP socket handling, message framing, and per-peer channel management | Erylle | | | |
| Lobby Phase: presence gossip, roster convergence, session formation | Erylle | | | |
| Randomness Ceremony & Ring/Wonder/Guild derivation (commit-reveal) | Erylle | | | |
| Draft Turn engine (commit-reveal, hand pass, all Ages and turns) | | Yessica | | |
| Resource Trading logic | | | Andie | |
| Military Resolution & End-of-Game scoring consensus | | | Andie | |
| Peer disconnection consensus & error handling | | | | Lennard |
| Message serialisation/deserialisation (all message types) | Erylle | Yessica | Andie | Lennard |
| Verbose mode (message logging, toggle on/off) | Erylle | | | Lennard |
| Testing & interoperability | Erylle | | | Lennard |
| README / documentation / AI disclosure | Erylle | Yessica | | Lennard |

---

## 3. AI Usage

The course allows AI tools if every use is disclosed, all AI-generated code
is reviewed and tested, and every member can explain all of it. Each member
lists the tools they used below.

### Member 1 (Erylle)

**Tool:** ChatGPT (OpenAI), used through chatgpt.com.

**How it was used:**

- Understanding and interpreting RFC 7WD-1 requirements, particularly UDP reliability, lobby coordination, HELLO/ACK handshakes, seed ceremonies, and peer recovery.
- Reviewing terminal logs and identifying possible causes of failed tests and multiplayer synchronization issues.
- Providing code suggestions and debugging assistance for reliable UDP communication, disconnected-channel cleanup, and integration with other members' components.
- Reviewing test results and checking implementation behavior against project requirements.

AI-assisted code and recommendations were reviewed, integrated, and tested as part of the development process.

### Member 2 (Yessica)
**Tool:** Claude (Anthropic), used through claude.ai.

**How it was used:**

- Reading and understanding the RFC, particularly specific requirements and potentially conflicting sections.
- Identifying ambiguities and inconsistencies in the RFC, such as the Babylon B and Halikarnassus conflicts.
- Reviewing the engine implementation against the RFC and identifying potential issues for manual verification.
- Debugging errors, reviewing logs, and identifying causes of failed tests.
- Suggesting test cases and edge cases, particularly for `HAND_PASS`.
- Drafting team updates and reviewing teammates’ requests against the RFC before making changes.

### Member 3 (Andie)

**Tool:** Claude (Anthropic), used through claude.ai.

**How it was used:**

- Reading the RFC and the rubric together to better understand the specifications.
- Writing the first version of `board.py`, `cards.py`, `member3_rules.py`, `rules_protocol.py`, `scoring.py`
- Made the tests for the Member 3 assigned parts and tasks under `test_member3_rules.py`, `test_member3_units.py`

### Member 4 (Lennard)

**Tool:** Claude (Anthropic), used through claude.ai.

**How it was used:**

- Reading the RFC and the rubric together to plan the Member 4 tasks and order of work.
- Writing the first version of `liveness.py`, `chat.py`, `member4_peer.py`,
  `test_liveness.py`, `test_chat.py` and `MEMBER4_LIVENESS.md`, and the small
  hook changes marked `# Member 4` in `lobby_hello.py`, `draft_peer.py`,
  `draft_interfaces.py` and `draft_engine.py`.
- Designing the fault-injection tests (`--loss`, `--faults`, `--cheat`) and
  running multi-peer test games, which found and fixed two bugs (a lost hand
  after a disconnect, and a false OUT_OF_PHASE after the game ended).
- Git help (branching, committing) and drafting this README.

**How it was checked:** all 119 unit tests and full 3-player games were run on
My Windows laptop; the game results matched on every peer.

I reviewed the Member 4 code and ran the tests through the terminal to check that
the output was correct. I also confirmed that the peers produced matching liveness,
disconnection, and final-game results.

***Final integrated verification:** The combined project passed 173 automated tests. Additional local real-UDP tests verified seed recovery, corrected SCORE_REPORT delivery, and duplicate packet handling. Cross-laptop LAN testing remains pending.

---

## 4. Known limitations and deviations from the RFC


### Networking, lobby and seed ceremony (Member 1)

- **LAN communication:** The game socket binds to `0.0.0.0`, allowing it to receive UDP packets through local network interfaces. The advertised IPv4 address is detected automatically, with `127.0.0.1` used as a fallback when detection fails. Local multiplayer has been tested successfully; cross-laptop LAN interoperability still requires final verification.
- **HELLO timeout and membership recovery:** `T_JOIN_TIMEOUT` is enforced at 10 seconds. When a peer fails to complete the HELLO handshake, the remaining peers initiate membership recovery. Successful continuation depends on membership agreement and maintaining the minimum player count.
- **Seed ceremony recovery:** Missing or invalid SEED_COMMIT/SEED_REVEAL participants can trigger membership recovery before the ring is finalized. The surviving peers must agree on the updated membership before resuming. Recovery has been verified through local real-UDP tests. RING_CONFIRM failures instead trigger session abort handling to avoid inconsistent finalized rings.
- **Bare ACK message type:** Transport-only ACKs reuse the message Type being acknowledged because RFC 7WD-1 does not specify a separate Type for bare ACK packets.


### Draft (Member 2)
- **Commitment format:** SHA-256 of card name (UTF-8) + action (UTF-8) + the raw
  32-byte nonce, with no separators. The RFC does not fix the encoding, so
  other groups must use the same one to interoperate.
- **Shuffle PRNG:** SHA-256 in counter mode (the RFC only requires that everyone uses the same one).
- **Hidden reveals are not verified:** WONDER_STAGE and DISCARD reveals omit the
  card (RFC 7.8 step 3), so they cannot be checked against the commitment.
- Messages are accepted for the current or the next turn; anything else is OUT_OF_PHASE.
- A turn waits for every ACTION_ANNOUNCE, not just the HAND_PASS, so everyone
  chooses from the same game state.
- **Commit barrier doesn't end at T_TURN_TIMEOUT** (RFC 7.8 step 2): after 8 s
  the missing seats are reported to Member 4's liveness code, but the peer
  keeps waiting until the commit arrives or that seat is dropped (RFC 11.3).
  Revealing without everyone's commit would let a late player see our card
  first, and peers could disagree on whether a late commit counts.

### Rules and scoring (Member 3)
- **Zero-cost BUILDs:** the RFC says an all-zero `cost_paid` must be a chain, but
  that would reject free-card effects and cards paid entirely by the builder's
  own production, so chain, free-card and own-production builds are accepted.
- **`cost_paid.coins` is the total number of coins spent**, including card cost
  and resource purchases, rather than only the printed card cost.
- **Wonder stages** must be paid from the builder's own production (the RFC only
  defines trading for BUILD, and the WONDER_STAGE announce has no `cost_paid`).
- **Unsupported Wonder abilities:** Babylon B stage 2 and the Halikarnassus
  abilities need messages the RFC cannot express and are not implemented; their VP and cost
  still count. Olympia A's free build is handled as a special case.
- **AGE_END shields are cumulative** totals through the reported Age.
- **Starting coins** are 3 (the real game's value; the RFC does not say).
- **AGE_END timeout:** the RFC gives none; 8 s is used.
- **Negative scores:** `military` and `total` can be negative (defeat tokens), so
  SCORE_REPORT uses plain JSON integers rather than the RFC's "unsigned" rule.
- **SCORE_REPORT has an optional `support` field** used when replying to a
  SCORE_MISMATCH; implementations following RFC 8.3 may ignore it.
- **A disputed player blocks GAME_END** until its score is corrected or the
  player is disconnected after the 10 s SCORE_REPORT barrier.

The instructor clarified that Babylon B and Halikarnassus special abilities may be omitted, while their completed Wonder stages still count. Olympia A's free-build ability is permitted. The interpretations regarding zero-cost BUILDs and the optional SCORE_REPORT support field remain documented deviations pending confirmation.

### Error handling, disconnection and chat (Member 4)
- **DISCONNECT has an extra `peer` field** (`{reason, peer}`). The RFC payload
  is only `{reason}`, which cannot say who was dropped. RFC 8.3 says unknown
  fields are ignored, so other implementations still accept it. A DISCONNECT
  about another peer is only logged; each peer still decides from its own evidence.
- **"Two consecutive barriers"** (RFC 11.3) is read as: still missing after two
  T_TURN_TIMEOUT windows in a row. A strike is cleared when the message arrives.
- **RETRY_MAX on one channel** starts an incident vote (ERROR TIMEOUT +
  PING corroboration), because one peer cannot see other peers' channels.
- **A missing HAND_PASS** also uses the incident vote, since it is a directed message.
- **Protocol violations** (e.g. COMMITMENT_MISMATCH) are broadcast and logged but
  do not drop the peer (RFC 11.2 only requires logging).
- **RTO** is seeded from PING/PONG round-trip time (SRTT + 4·RTTVAR) but never
  goes below 200 ms or above 3.2 s.
- **PING, PONG and DISCONNECT** use sequence number 0 and are never ACKed or retransmitted.
- **After a seat is dropped,** the hand we passed to it is re-sent to the next live
  seat after a 3 s delay, so the other peers have also dropped it first.
- **`--turn-timeout`** changes T_TURN_TIMEOUT (RFC 10 says timers SHOULD be configurable).
- **Accepted trade-off (RFC 12.4):** a peer that ignores RESOURCE_QUERYs but still answers PINGs is reported but never dropped, because nobody can corroborate it.

### General
- No message authentication, deck confidentiality or protection against
  broadcast equivocation (accepted limitations in RFC 12.1, 12.3, 12.7).
- No IP-multicast transport; broadcasts are sent as N−1 unicast copies.
