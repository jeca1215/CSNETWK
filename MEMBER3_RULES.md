# Member 3 RFC readings to confirm

Please ask the instructor to confirm these interpretations before the final demo:

1. A zero-cost `BUILD` is valid when it comes from a chain, a free-card ability,
   or resources produced by the builder; an all-zero `cost_paid` is not limited
   to chains.
2. `SCORE_REPORT` may include an optional `support` field when responding to a
   `SCORE_MISMATCH`. Receivers may ignore it under the RFC unknown-field rule.
3. Babylon B stage 2 cannot be implemented faithfully because the protocol has
   no message for playing the final set-aside card.
4. Halikarnassus abilities cannot be implemented faithfully because the
   protocol has no shared discard-pile selection/build exchange.

Current implementation behavior: Wonder stages use only the builder's own
production; `cost_paid.coins` is total coins spent; AGE_END shield totals are
cumulative; and a disputed score blocks GAME_END until corrected or disconnected.
