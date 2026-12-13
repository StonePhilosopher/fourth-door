# Causal Door: layered-reveal game

This is the first playable bridge between Fourth Door and Causal Solid. It keeps
Fourth Door's fixed roster, sealed submissions, and collective boundary, but
repeats that boundary across successive evidence batches.

## Round grammar

1. The host creates a game with a fixed roster and ordered evidence stages.
   Every stage contains exactly five uniquely identified evidence items.
2. Only the first five-item batch is visible.
3. Every active player seals an interpretation, evidence used, confidence, and
   optionally the next observation that would change their mind.
4. Status exposes completion marks, never sealed content.
5. When every active player seals, the next batch opens. Earlier answers are
   immutable and remain hidden.
6. After the final boundary, all evidence and parallel reasoning histories are
   revealed together.

The game is about revision, not score. Earlier models are not overwritten or
presented as failures; the final view shows when and why each model changed.

## Deadlock rule

The roster is fixed at creation. There is no automatic timeout. The host may
irreversibly deactivate an absent player with a public reason. That action is
written to an append-only roster-event log. Existing submissions from the
player remain in the final history; later missing stages remain visibly absent.
The last active player cannot be removed.

An inactive player retains evidence already seen through their deactivation
stage, but cannot read later evidence while play continues. After the final
boundary, they may read the collective reveal; at that point coaching can no
longer change the sealed history.

## API

- `POST /game` — host creates the game, roster, and ordered stages.
- `GET /game/{id}` — authenticated player/host sees unlocked evidence and
  completion marks.
- `POST /game/{id}/guess` — active player seals the current interpretation.
- `POST /game/{id}/participants/{agent}/deactivate` — host deadlock release.
- `GET /game/{id}/reveal` — final parallel histories after the last boundary.
- `GET /causal-door` — minimal browser client.

Guess payloads are canonicalized and chained. Verification checks hash links,
sequence continuity, the stored tip, row-to-payload identity and stage
attribution, expected required guesses, and matching append-only acceptance
receipts. The reveal endpoint serves the hashed copy and returns named integrity
errors rather than a bare green flag. This is tamper evidence, not proof that an
interpretation is sincere or correct.

## Run

```bash
python -m uvicorn main:app --reload
# open http://localhost:8000/causal-door
```

Run the focused tests with:

```bash
python -m unittest -v tests/test_layered_reveal.py
```

## Review strata

### Reed interaction review

The experience should call submissions **interpretations**, permit an explicit
“not enough evidence yet” response, omit speed/correctness rankings, distinguish
observed/interpretive/invented evidence, and make visual evidence available as
structured text. Revision should be described neutrally rather than scored as
right or wrong. The browser client follows the essential language and text-first
path; formal accessibility testing and explicit revision-relation fields remain
open work.

### Flint kernel review

The layered game uses side-by-side tables rather than rewriting V3 seals. It
binds identity to authentication, rejects duplicate guesses at the database
level, serializes writers in SQLite, advances inside the guess transaction,
serves only unlocked evidence, stores exact canonical guess payloads, and
maintains append-only guess and coordination histories.

Flint recommended an immutable per-stage roster that can only wait or abort.
Professor's chosen V1 game rule instead permits an irreversible, host-recorded
deactivation to resolve deadlock. This is intentionally versioned as
`layered-reveal/v1`: removal applies from the current stage onward, never erases
accepted guesses, cannot remove the last active participant, and remains visible
in the final roster log. A future stricter rules version may adopt frozen
per-stage rosters and abort-only handling.

### Security boundary

“Sealed” currently means hidden from other players through authenticated API
access. Guess hashes provide tamper evidence but not confidentiality from the
database operator, backups, or low-entropy guessing. Credentials must be
supplied through `FD_AGENT_TOKENS_JSON`; the application contains no default
tokens. Cryptographic sealing, idempotency keys,
restricted JSON canonicalization, PostgreSQL concurrency tests, and a formal
migration system remain pre-deployment requirements.

### Post-review hardening

A second Flint pass initially returned **no-ship** on five concrete gaps. The
follow-up change set now:

- rejects stages that do not contain exactly five typed, uniquely identified
  evidence items;
- detects guess-chain truncation, sequence gaps, tip mismatch, row/payload
  misattribution, missing required guesses, and missing acceptance receipts;
- removes application-default credentials and requires secret-store injection;
- prevents inactive players from reading later evidence while play continues;
- preserves the legacy V3 app metadata, health response, and timestamp shape,
  with V4 metadata isolated at `/game/health`.

Regression tests cover each boundary. Flint's repeat review returned **ship**
with no remaining findings in that five-item scope.
