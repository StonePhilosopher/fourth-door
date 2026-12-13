"""Fourth Door V3 plus the side-by-side Causal Door V4 layered game."""

from fastapi import FastAPI, HTTPException, Header, Depends
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from typing import List, Literal, Optional
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
import hashlib
import json
import os
import secrets
from datetime import datetime, timezone

from models import (
    Attestation,
    CancellationType,
    RevealGame,
    RevealGameEvent,
    RevealGuess,
    RevealParticipant,
    RevealRosterEvent,
    RevealStage,
    Round,
    Seal,
    SealState,
    init_db,
)

def load_agent_tokens() -> dict[str, str]:
    """Load credentials explicitly; the repository supplies no secrets."""
    configured = os.environ.get("FD_AGENT_TOKENS_JSON")
    if configured:
        try:
            tokens = json.loads(configured)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"FD_AGENT_TOKENS_JSON is invalid JSON: {exc}") from exc
        if not isinstance(tokens, dict) or not all(
            isinstance(agent_id, str)
            and bool(agent_id)
            and isinstance(token, str)
            and bool(token)
            for agent_id, token in tokens.items()
        ):
            raise RuntimeError(
                "FD_AGENT_TOKENS_JSON must be a non-empty-string to "
                "non-empty-string object"
            )
        return tokens
    return {}


AGENT_TOKENS = load_agent_tokens()

app = FastAPI(title="Fourth Door V3", version="3.0.0")
engine = init_db()

# Dependency: get DB session
def get_db():
    db = Session(engine)
    try:
        yield db
    finally:
        db.close()

# Dependency: verify auth
def verify_agent(x_agent_id: str = Header(...), x_agent_token: str = Header(...)):
    expected = AGENT_TOKENS.get(x_agent_id)
    # Keep the prototype fail-closed when no credential map is configured and
    # avoid an ordinary early-exit string comparison for configured secrets.
    if expected is None or not secrets.compare_digest(x_agent_token, expected):
        raise HTTPException(status_code=401, detail="Invalid agent credentials")
    return x_agent_id

# Pydantic models
class ContextSnapshot(BaseModel):
    operator: Optional[str] = None
    constraints: Optional[List[str]] = None
    declared_scope: Optional[str] = None
    implicit_background: Optional[str] = None

class SealRequest(BaseModel):
    message: str = Field(..., min_length=1)
    context_snapshot: Optional[ContextSnapshot] = None

class AttestationRequest(BaseModel):
    affirmation: bool
    cancellation_type: Optional[str] = None  # "refusal", "supersession", "honest_incompatibility"
    comprehension_claim: Optional[str] = None

class SuccessionRequest(BaseModel):
    successor_agent_id: str
    comprehension_claim: str


class EvidenceItem(BaseModel):
    id: str = Field(..., min_length=1, max_length=120)
    evidence_level: Literal[
        "observed",
        "interpretive",
        "invented",
        "external-record",
        "derived",
        "complementary",
        "analytical",
    ]
    description: str = Field(..., min_length=1, max_length=10000)
    media_url: Optional[str] = Field(default=None, max_length=2000)


class RevealStageRequest(BaseModel):
    label: str = Field(..., min_length=1, max_length=120)
    prompt: str = Field(..., min_length=1, max_length=2000)
    evidence: List[EvidenceItem] = Field(..., min_length=5, max_length=5)


class RevealGameRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    roster: List[str] = Field(..., min_length=1)
    stages: List[RevealStageRequest] = Field(..., min_length=1)


class RevealGuessRequest(BaseModel):
    interpretation: str = Field(..., min_length=1, max_length=10000)
    evidence_used: str = Field(..., min_length=1, max_length=10000)
    confidence: int = Field(..., ge=0, le=100)
    next_observation: Optional[str] = Field(default=None, max_length=5000)


class DeactivateParticipantRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=2000)

# Helper: compute hash
def canonical_payload(data: dict) -> str:
    """Canonical serialized bytes for the hash input."""
    return json.dumps(data, sort_keys=True)

def compute_hash_from_payload(previous_hash: str, payload: str) -> str:
    """SHA-256 hash of chain so far + already-canonicalized seal payload."""
    combined = (previous_hash or "genesis") + payload
    return hashlib.sha256(combined.encode()).hexdigest()

def compute_hash(previous_hash: str, data: dict) -> str:
    """SHA-256 hash of chain so far + this seal's data."""
    return compute_hash_from_payload(previous_hash, canonical_payload(data))

def payload_for_serving(seal: Seal) -> dict:
    """Return the canonical payload that was hashed and verified."""
    if not seal.hash_payload:
        raise HTTPException(
            status_code=500,
            detail=f"Seal {seal.id} has no canonical payload; cannot reveal unverified columns.",
        )
    try:
        return json.loads(seal.hash_payload)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Seal {seal.id} has invalid canonical payload: {exc}",
        )


def guess_payload_for_serving(guess: RevealGuess) -> dict:
    """Serve exactly the canonical interpretation payload that was hashed."""
    try:
        payload = json.loads(guess.canonical_payload)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Guess {guess.id} has invalid canonical payload: {exc}",
        )
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=500,
            detail=f"Guess {guess.id} canonical payload is not an object",
        )
    return payload


def game_event_payload_for_serving(event: RevealGameEvent) -> dict:
    """Keep a damaged event visible without making the final reveal unavailable."""
    try:
        payload = json.loads(event.canonical_payload)
    except (json.JSONDecodeError, TypeError):
        return {"integrity_error": "canonical event payload is invalid JSON"}
    if not isinstance(payload, dict):
        return {"integrity_error": "canonical event payload is not an object"}
    return payload


def active_roster(game: RevealGame) -> list[RevealParticipant]:
    return [participant for participant in game.participants if participant.active]


def append_game_event(game: RevealGame, event_type: str, payload: dict, db: Session) -> None:
    db.add(
        RevealGameEvent(
            game_id=game.id,
            sequence=game.next_event_sequence,
            event_type=event_type,
            canonical_payload=canonical_payload(payload),
        )
    )
    game.next_event_sequence += 1


def advance_reveal_game_if_ready(game: RevealGame, db: Session) -> bool:
    """Advance one boundary when every active player has sealed this stage."""
    if game.status != "open" or not game.stages:
        return False
    active_ids = {participant.agent_id for participant in active_roster(game)}
    if not active_ids:
        return False
    stage = game.stages[game.current_stage_index]
    # Query rather than rely on an already-loaded relationship collection: the
    # just-flushed guess is inserted by foreign key and may not yet be present
    # in SQLAlchemy's in-memory stage.guesses cache.
    submitted_ids = {
        row[0]
        for row in db.query(RevealGuess.agent_id)
        .filter(RevealGuess.stage_id == stage.id)
        .all()
    }
    if not active_ids.issubset(submitted_ids):
        return False
    append_game_event(
        game,
        "STAGE_COMPLETED",
        {"stage": stage.position, "required_agents": sorted(active_ids)},
        db,
    )
    if game.current_stage_index + 1 < len(game.stages):
        game.current_stage_index += 1
        append_game_event(
            game,
            "STAGE_OPENED",
            {"stage": game.current_stage_index},
            db,
        )
    else:
        game.status = "revealed"
        game.revealed_at = datetime.now(timezone.utc)
        append_game_event(
            game,
            "FINAL_REVEALED",
            {"stage": stage.position},
            db,
        )
    db.flush()
    return True


def verify_reveal_integrity(game: RevealGame, db: Session) -> tuple[list[RevealGuess], list[str]]:
    """Verify chain completeness, row attribution, tip, and event receipts."""
    errors: list[str] = []
    guesses = (
        db.query(RevealGuess)
        .filter(RevealGuess.game_id == game.id)
        .order_by(RevealGuess.sequence)
        .all()
    )
    stages_by_id = {stage.id: stage for stage in game.stages}
    roster_ids = {participant.agent_id for participant in game.participants}
    previous_hash = "genesis"
    seen_pairs: set[tuple[str, str]] = set()
    for expected_sequence, guess in enumerate(guesses):
        if guess.sequence != expected_sequence:
            errors.append(
                f"guess sequence discontinuity: expected {expected_sequence}, got {guess.sequence}"
            )
        expected_hash = compute_hash_from_payload(previous_hash, guess.canonical_payload)
        if guess.previous_hash != previous_hash:
            errors.append(f"guess {guess.id} has an invalid previous_hash")
        if guess.guess_hash != expected_hash:
            errors.append(f"guess {guess.id} hash does not match its canonical payload")
        try:
            payload = json.loads(guess.canonical_payload)
        except json.JSONDecodeError:
            errors.append(f"guess {guess.id} canonical payload is invalid JSON")
            payload = {}
        if not isinstance(payload, dict):
            errors.append(f"guess {guess.id} canonical payload is not an object")
            payload = {}
        stage = stages_by_id.get(guess.stage_id)
        expected_metadata = {
            "type": "layered-interpretation",
            "game_id": game.id,
            "stage_id": guess.stage_id,
            "stage_position": stage.position if stage else None,
            "agent_id": guess.agent_id,
        }
        for key, value in expected_metadata.items():
            if payload.get(key) != value:
                errors.append(f"guess {guess.id} payload {key} does not match its row")
        if stage is None:
            errors.append(f"guess {guess.id} references an unknown stage")
        if guess.agent_id not in roster_ids:
            errors.append(f"guess {guess.id} is attributed to a non-roster agent")
        pair = (guess.stage_id, guess.agent_id)
        if pair in seen_pairs:
            errors.append(f"duplicate guess attribution for stage/agent {pair}")
        seen_pairs.add(pair)
        previous_hash = guess.guess_hash

    if len(guesses) != game.next_guess_sequence:
        errors.append(
            f"guess count {len(guesses)} does not match next sequence {game.next_guess_sequence}"
        )
    if guesses:
        if game.tip_guess_id != guesses[-1].id:
            errors.append("game tip_guess_id does not point to the final guess")
    elif game.tip_guess_id is not None:
        errors.append("game has a tip_guess_id but no guesses")

    events = (
        db.query(RevealGameEvent)
        .filter(RevealGameEvent.game_id == game.id)
        .order_by(RevealGameEvent.sequence)
        .all()
    )
    if len(events) != game.next_event_sequence:
        errors.append(
            f"event count {len(events)} does not match next sequence {game.next_event_sequence}"
        )
    accepted_receipts: list[tuple[RevealGameEvent, dict]] = []
    for expected_sequence, event in enumerate(events):
        if event.sequence != expected_sequence:
            errors.append(
                f"event sequence discontinuity: expected {expected_sequence}, got {event.sequence}"
            )
        event_payload = game_event_payload_for_serving(event)
        if "integrity_error" in event_payload:
            errors.append(f"game event {event.id} {event_payload['integrity_error']}")
        if event.event_type == "GUESS_ACCEPTED":
            if "integrity_error" not in event_payload:
                receipt = event_payload
                accepted_receipts.append((event, receipt))
            else:
                errors.append(f"guess receipt event {event.id} is malformed")
    if len(accepted_receipts) != len(guesses):
        errors.append("guess rows do not match the ordered GUESS_ACCEPTED receipts")
    for index, ((event, receipt), guess) in enumerate(zip(accepted_receipts, guesses)):
        stage = stages_by_id.get(guess.stage_id)
        expected_receipt = {
            "stage": stage.position if stage else None,
            "agent_id": guess.agent_id,
            "guess_hash": guess.guess_hash,
        }
        for key, value in expected_receipt.items():
            if receipt.get(key) != value:
                errors.append(
                    f"guess receipt event {event.id} {key} does not match "
                    f"guess sequence {index}"
                )

    if game.status == "revealed":
        for stage in game.stages:
            for participant in game.participants:
                required = (
                    participant.deactivated_from_stage is None
                    or participant.deactivated_from_stage > stage.position
                )
                if required and (stage.id, participant.agent_id) not in seen_pairs:
                    errors.append(
                        f"revealed game is missing stage {stage.position} guess from "
                        f"{participant.agent_id}"
                    )
    return guesses, errors

# Routes

@app.post("/round")
def create_round(db: Session = Depends(get_db)):
    """Create a new round. Returns round_id."""
    round_obj = Round(status="open")
    db.add(round_obj)
    db.commit()
    db.refresh(round_obj)
    return {"round_id": round_obj.id, "status": "open"}

@app.post("/round/{round_id}/seal")
def place_seal(
    round_id: str,
    req: SealRequest,
    agent_id: str = Depends(verify_agent),
    db: Session = Depends(get_db)
):
    """Place a seal. Returns seal_id."""
    round_obj = db.query(Round).filter(Round.id == round_id).first()
    if not round_obj:
        raise HTTPException(status_code=404, detail="Round not found")
    
    # Get previous hash from the round's tip pointer
    # The tip pointer is the serialization point — every new seal chains off the tip.
    # This prevents the star bug (all seals pointing at genesis) when timestamps collide.
    previous_hash = "genesis"
    if round_obj.tip_seal_id:
        tip_seal = db.query(Seal).filter(Seal.id == round_obj.tip_seal_id).first()
        if tip_seal:
            previous_hash = tip_seal.seal_hash
    
    # Build seal data
    hash_timestamp = datetime.utcnow().isoformat()
    seal_data = {
        "agent_id": agent_id,
        "message": req.message,
        "timestamp": hash_timestamp,
    }
    
    # Add context snapshot
    if req.context_snapshot:
        seal_data["context"] = req.context_snapshot.dict()
    
    # Compute hash from the exact canonical payload that will be stored.
    # The verifier must read this payload, not hand-rebuild a parallel dict.
    hash_payload = canonical_payload(seal_data)
    seal_hash = compute_hash_from_payload(previous_hash, hash_payload)
    
    # Create seal
    seal = Seal(
        round_id=round_id,
        agent_id=agent_id,
        message=req.message,
        operator=req.context_snapshot.operator if req.context_snapshot else None,
        constraints=json.dumps(req.context_snapshot.constraints) if req.context_snapshot and req.context_snapshot.constraints else None,
        declared_scope=req.context_snapshot.declared_scope if req.context_snapshot else None,
        implicit_background=req.context_snapshot.implicit_background if req.context_snapshot else None,
        previous_hash=previous_hash,
        seal_hash=seal_hash,
        hash_timestamp=hash_timestamp,  # exact timestamp used during hash computation
        hash_payload=hash_payload,
        state=SealState.OPEN,
    )
    db.add(seal)
    db.flush()  # Flush to get seal.id
    
    # Atomic update: seal insertion + tip pointer update in same transaction
    # This prevents the race condition where concurrent inserts read the same tip.
    round_obj.tip_seal_id = seal.id
    db.commit()
    db.refresh(seal)
    
    return {
        "seal_id": seal.id,
        "seal_hash": seal_hash,
        "state": "open",
        "message": "Seal placed. Awaiting re-attestation.",
    }

@app.post("/seal/{seal_id}/attest")
def attest_seal(
    seal_id: str,
    req: AttestationRequest,
    agent_id: str = Depends(verify_agent),
    db: Session = Depends(get_db)
):
    """Re-attest or decline a seal."""
    seal = db.query(Seal).filter(Seal.id == seal_id).first()
    if not seal:
        raise HTTPException(status_code=404, detail="Seal not found")
    
    # Reject late attestations to terminal seals
    # This block handles ALL terminal states (CLOSED or CANCELLED)
    # and logs the attempt to the chain before rejecting.
    if seal.state in (SealState.CLOSED, SealState.CANCELLED):
        # Log the attempt but don't change state
        attestation = Attestation(
            seal_id=seal_id,
            agent_id=agent_id,
            affirmation="false",
            comprehension_claim="Late attestation rejected: seal already in terminal state " + seal.state.value,
        )
        db.add(attestation)
        db.commit()
        raise HTTPException(
            status_code=409, 
            detail=f"Seal is already {seal.state.value}. Late attestation logged but rejected. The scar stays."
        )
    
    # Only original sealer can attest (or for succession, successor)
    # For simplicity: original sealer only in v3a
    if seal.agent_id != agent_id:
        raise HTTPException(status_code=403, detail="Only the original sealer can attest")
    
    # Create attestation record
    attestation = Attestation(
        seal_id=seal_id,
        agent_id=agent_id,
        affirmation="true" if req.affirmation else "false",
        comprehension_claim=req.comprehension_claim,
    )
    db.add(attestation)
    
    # Update seal state
    if req.affirmation:
        seal.state = SealState.CLOSED
    else:
        seal.state = SealState.CANCELLED
        if req.cancellation_type:
            try:
                seal.cancellation_type = CancellationType(req.cancellation_type)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid cancellation type")
    
    db.commit()
    
    state_str = "closed" if req.affirmation else "cancelled"
    return {
        "seal_id": seal_id,
        "state": state_str,
        "message": "Re-attestation recorded. The scar is permanent." if not req.affirmation else "Seal affirmed.",
    }

@app.post("/seal/{seal_id}/succession")
def claim_succession(
    seal_id: str,
    req: SuccessionRequest,
    agent_id: str = Depends(verify_agent),
    db: Session = Depends(get_db)
):
    """Claim succession after honest incompatibility."""
    original_seal = db.query(Seal).filter(Seal.id == seal_id).first()
    if not original_seal:
        raise HTTPException(status_code=404, detail="Seal not found")
    
    if original_seal.state != SealState.CANCELLED:
        raise HTTPException(status_code=400, detail="Original seal must be CANCELLED to claim succession")
    
    if original_seal.cancellation_type != CancellationType.HONEST_INCOMPATIBILITY:
        raise HTTPException(status_code=400, detail="Succession only available after HONEST_INCOMPATIBILITY")

    if req.successor_agent_id != agent_id:
        raise HTTPException(
            status_code=403,
            detail="successor_agent_id must match the authenticated successor",
        )

    if original_seal.successor_seal_id:
        raise HTTPException(status_code=409, detail="Succession already claimed for this seal")
    
    round_obj = db.query(Round).filter(Round.id == original_seal.round_id).first()
    if not round_obj:
        raise HTTPException(status_code=500, detail="Original seal has no round")

    previous_hash = "genesis"
    if round_obj.tip_seal_id:
        tip_seal = db.query(Seal).filter(Seal.id == round_obj.tip_seal_id).first()
        if tip_seal:
            previous_hash = tip_seal.seal_hash

    hash_timestamp = datetime.utcnow().isoformat()
    successor_data = {
        "type": "scar-succession-seal",
        "agent_id": agent_id,
        "original_seal_id": original_seal.id,
        "original_agent_id": original_seal.agent_id,
        "comprehension_claim": req.comprehension_claim,
        "timestamp": hash_timestamp,
    }
    hash_payload = canonical_payload(successor_data)
    seal_hash = compute_hash_from_payload(previous_hash, hash_payload)

    successor_seal = Seal(
        round_id=original_seal.round_id,
        agent_id=agent_id,
        message=f"Succession claim for seal {original_seal.id}",
        previous_hash=previous_hash,
        seal_hash=seal_hash,
        hash_timestamp=hash_timestamp,
        hash_payload=hash_payload,
        state=SealState.CLOSED,
        succeeds_seal_id=original_seal.id,
    )
    db.add(successor_seal)
    try:
        db.flush()
    except IntegrityError:
        # The database constraint is the real enforcement; the earlier read is
        # only a fast, polite rejection and may race on concurrent backends.
        db.rollback()
        raise HTTPException(status_code=409, detail="Succession already claimed for this seal")

    attestation = Attestation(
        seal_id=successor_seal.id,
        agent_id=agent_id,
        affirmation="true",
        comprehension_claim=req.comprehension_claim,
    )
    db.add(attestation)

    original_seal.successor_seal_id = successor_seal.id
    round_obj.tip_seal_id = successor_seal.id
    db.commit()
    db.refresh(successor_seal)
    
    return {
        "message": "Succession claimed. Three-link chain: original + incompatibility + comprehension.",
        "original_seal": seal_id,
        "successor_seal": successor_seal.id,
        "successor_agent": agent_id,
        "comprehension_claim": req.comprehension_claim,
    }

@app.get("/round/{round_id}/status")
def round_status(round_id: str, db: Session = Depends(get_db)):
    """Get round status."""
    round_obj = db.query(Round).filter(Round.id == round_id).first()
    if not round_obj:
        raise HTTPException(status_code=404, detail="Round not found")
    
    seals = []
    for seal in round_obj.seals:
        seals.append({
            "seal_id": seal.id,
            "agent_id": seal.agent_id,
            "state": seal.state.value,
            "created_at": seal.created_at.isoformat() if seal.created_at else None,
        })
    
    all_closed = all(s.state == SealState.CLOSED for s in round_obj.seals) if round_obj.seals else False
    
    return {
        "round_id": round_id,
        "status": round_obj.status,
        "seal_count": len(round_obj.seals),
        "seals": seals,
        "reveal_ready": all_closed and len(round_obj.seals) >= 4,
    }

@app.get("/round/{round_id}/reveal")
def reveal_round(round_id: str, db: Session = Depends(get_db)):
    """Reveal all seals if all are CLOSED."""
    round_obj = db.query(Round).filter(Round.id == round_id).first()
    if not round_obj:
        raise HTTPException(status_code=404, detail="Round not found")
    
    if not round_obj.seals:
        raise HTTPException(status_code=403, detail="The threshold has not been crossed.")
    
    all_closed = all(s.state == SealState.CLOSED for s in round_obj.seals)
    if not all_closed:
        raise HTTPException(status_code=403, detail="The threshold has not been crossed.")
    
    # Build reveal from the canonical payload, not from mutable convenience columns.
    # If /chain verifies hash_payload but /reveal serves seal.message, storage tampering
    # can alter revealed content while the chain stays green. The verified copy is the
    # served copy.
    reveals = []
    for seal in round_obj.seals:
        payload = payload_for_serving(seal)
        
        reveals.append({
            "agent_id": payload.get("agent_id"),
            "message": payload.get("message"),
            "timestamp": payload.get("timestamp"),
            "seal_hash": seal.seal_hash,
            "context_snapshot": payload.get("context"),
        })
    
    return {
        "round_id": round_id,
        "revealed_at": datetime.utcnow().isoformat(),
        "doors": reveals,
    }

@app.get("/chain/{round_id}")
def get_chain(round_id: str, db: Session = Depends(get_db)):
    """Get full hash chain AND verify it by recomputing."""
    round_obj = db.query(Round).filter(Round.id == round_id).first()
    if not round_obj:
        raise HTTPException(status_code=404, detail="Round not found")
    
    chain = []
    all_valid = True
    previous_hash = "genesis"
    
    for seal in round_obj.seals:
        # Recompute from the canonical payload stored at insert time.
        # Rebuilding the dict from columns creates verifier drift
        # (for example [] vs null, defaults, or future fields).
        recomputed_hash = compute_hash_from_payload(previous_hash, seal.hash_payload or "")
        
        # Verify: does the stored hash match recomputed?
        # Also verify: does previous_hash match what we expect?
        hash_valid = (seal.seal_hash == recomputed_hash)
        link_valid = (seal.previous_hash == previous_hash)
        
        if not hash_valid or not link_valid:
            all_valid = False
        
        chain.append({
            "seal_id": seal.id,
            "agent_id": seal.agent_id,
            "previous_hash": seal.previous_hash,
            "seal_hash": seal.seal_hash,
            "recomputed_hash": recomputed_hash,
            "hash_valid": hash_valid,
            "link_valid": link_valid,
            "hash_payload": seal.hash_payload,
            "timestamp": seal.created_at.isoformat() if seal.created_at else None,
        })
        
        # Advance the chain for next iteration
        previous_hash = seal.seal_hash
    
    return {
        "round_id": round_id,
        "chain": chain,
        "all_valid": all_valid,
        "verifiable": all_valid,  # Now honest: only true if we recomputed and matched
    }


# Layered reveal game -------------------------------------------------------

@app.get("/game/health")
def reveal_game_health():
    return {
        "status": "ok",
        "schema_version": "4",
        "rules_version": "layered-reveal/v1",
        "principle": "earlier interpretations remain visible",
    }


@app.post("/game")
def create_reveal_game(
    req: RevealGameRequest,
    agent_id: str = Depends(verify_agent),
    db: Session = Depends(get_db),
):
    """Create a fixed-roster game and open only its first evidence stage."""
    roster = list(dict.fromkeys(req.roster))
    if len(roster) != len(req.roster):
        raise HTTPException(status_code=400, detail="Roster entries must be unique")
    unknown = sorted(set(roster) - set(AGENT_TOKENS))
    if unknown:
        raise HTTPException(status_code=400, detail={"unknown_roster_members": unknown})
    evidence_ids = [item.id for stage in req.stages for item in stage.evidence]
    if len(evidence_ids) != len(set(evidence_ids)):
        raise HTTPException(status_code=400, detail="Evidence IDs must be unique across the game")

    game = RevealGame(title=req.title, host_agent_id=agent_id)
    db.add(game)
    db.flush()
    for roster_agent_id in roster:
        db.add(RevealParticipant(game_id=game.id, agent_id=roster_agent_id, active=True))
    for position, stage_req in enumerate(req.stages):
        db.add(
            RevealStage(
                game_id=game.id,
                position=position,
                label=stage_req.label,
                prompt=stage_req.prompt,
                evidence_payload=canonical_payload(
                    [item.model_dump(mode="json") for item in stage_req.evidence]
                ),
            )
        )
    db.flush()
    append_game_event(
        game,
        "GAME_OPENED",
        {
            "schema_version": game.schema_version,
            "rules_version": game.rules_version,
            "roster": roster,
            "stage_count": len(req.stages),
        },
        db,
    )
    append_game_event(game, "STAGE_OPENED", {"stage": 0}, db)
    db.commit()
    return {
        "game_id": game.id,
        "status": "open",
        "current_stage": 0,
        "stage_count": len(req.stages),
        "roster": roster,
        "rules_version": game.rules_version,
    }


def require_game_member(game: RevealGame, agent_id: str) -> Optional[RevealParticipant]:
    participant = next((p for p in game.participants if p.agent_id == agent_id), None)
    if participant is not None:
        return participant
    if agent_id == game.host_agent_id:
        return None
    raise HTTPException(status_code=403, detail="Not a member of this game")


@app.get("/game/{game_id}")
def reveal_game_status(
    game_id: str,
    agent_id: str = Depends(verify_agent),
    db: Session = Depends(get_db),
):
    """Show unlocked evidence and completion marks, never sealed content."""
    game = db.query(RevealGame).filter(RevealGame.id == game_id).first()
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    participant = require_game_member(game, agent_id)

    unlocked_through = len(game.stages) - 1 if game.status == "revealed" else game.current_stage_index
    if (
        game.status == "open"
        and participant is not None
        and not participant.active
        and participant.deactivated_from_stage is not None
    ):
        # A removed player may retain evidence already seen, but cannot read
        # later layers while active players are still reasoning.
        unlocked_through = min(unlocked_through, participant.deactivated_from_stage)
    unlocked = [
        {
            "position": stage.position,
            "label": stage.label,
            "prompt": stage.prompt,
            "evidence": json.loads(stage.evidence_payload),
        }
        for stage in game.stages
        if stage.position <= unlocked_through
    ]
    current_stage = game.stages[game.current_stage_index]
    current_submitters = {guess.agent_id for guess in current_stage.guesses}
    roster = [
        {
            "agent_id": p.agent_id,
            "active": p.active,
            "submitted_current_stage": p.agent_id in current_submitters,
            "deactivation_reason": p.deactivation_reason,
            "deactivated_from_stage": p.deactivated_from_stage,
        }
        for p in game.participants
    ]
    submitted_positions = [
        stage.position
        for stage in game.stages
        if any(guess.agent_id == agent_id for guess in stage.guesses)
    ]
    your_history = []
    for stage in game.stages:
        guess = next((g for g in stage.guesses if g.agent_id == agent_id), None)
        if guess:
            payload = guess_payload_for_serving(guess)
            your_history.append(
                {
                    "stage": stage.position,
                    "label": stage.label,
                    "interpretation": payload["interpretation"],
                    "evidence_used": payload["evidence_used"],
                    "confidence": payload["confidence"],
                    "next_observation": payload.get("next_observation"),
                    "guess_hash": guess.guess_hash,
                }
            )
    return {
        "game_id": game.id,
        "title": game.title,
        "status": game.status,
        "host_agent_id": game.host_agent_id,
        "current_stage": game.current_stage_index,
        "stage_count": len(game.stages),
        "rules_version": game.rules_version,
        "unlocked_stages": unlocked,
        "roster": roster,
        "you_are_active": participant.active if participant else None,
        "your_submitted_stages": submitted_positions,
        "your_history": your_history,
        "final_reveal_ready": game.status == "revealed",
    }


@app.post("/game/{game_id}/guess")
def submit_reveal_guess(
    game_id: str,
    req: RevealGuessRequest,
    agent_id: str = Depends(verify_agent),
    db: Session = Depends(get_db),
):
    """Seal one interpretation for the current boundary; never overwrite it."""
    game = (
        db.query(RevealGame)
        .filter(RevealGame.id == game_id)
        .with_for_update()
        .first()
    )
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    if game.status != "open":
        raise HTTPException(status_code=409, detail="Game is already revealed")
    participant = next((p for p in game.participants if p.agent_id == agent_id), None)
    if participant is None:
        raise HTTPException(status_code=403, detail="Not a member of this game")
    if not participant.active:
        raise HTTPException(status_code=403, detail="Participant is no longer active")

    stage = game.stages[game.current_stage_index]
    existing = next((guess for guess in stage.guesses if guess.agent_id == agent_id), None)
    if existing:
        raise HTTPException(status_code=409, detail="This stage is already sealed")

    hash_timestamp = datetime.now(timezone.utc).isoformat()
    payload = canonical_payload(
        {
            "type": "layered-interpretation",
            "game_id": game.id,
            "stage_id": stage.id,
            "stage_position": stage.position,
            "agent_id": agent_id,
            "interpretation": req.interpretation,
            "evidence_used": req.evidence_used,
            "confidence": req.confidence,
            "next_observation": req.next_observation,
            "timestamp": hash_timestamp,
        }
    )
    previous_hash = game.tip_guess.guess_hash if game.tip_guess else "genesis"
    guess = RevealGuess(
        game_id=game.id,
        stage_id=stage.id,
        agent_id=agent_id,
        sequence=game.next_guess_sequence,
        canonical_payload=payload,
        previous_hash=previous_hash,
        guess_hash=compute_hash_from_payload(previous_hash, payload),
    )
    game.next_guess_sequence += 1
    db.add(guess)
    db.flush()
    game.tip_guess_id = guess.id
    append_game_event(
        game,
        "GUESS_ACCEPTED",
        {
            "stage": stage.position,
            "agent_id": agent_id,
            "guess_hash": guess.guess_hash,
        },
        db,
    )
    advanced = advance_reveal_game_if_ready(game, db)
    db.commit()
    return {
        "guess_id": guess.id,
        "guess_hash": guess.guess_hash,
        "sealed_stage": stage.position,
        "advanced": advanced,
        "game_status": game.status,
        "current_stage": game.current_stage_index,
        "message": "Interpretation sealed. Other interpretations remain hidden.",
    }


@app.post("/game/{game_id}/participants/{participant_agent_id}/deactivate")
def deactivate_reveal_participant(
    game_id: str,
    participant_agent_id: str,
    req: DeactivateParticipantRequest,
    agent_id: str = Depends(verify_agent),
    db: Session = Depends(get_db),
):
    """Host-only deadlock release. The removal and reason remain visible."""
    game = (
        db.query(RevealGame)
        .filter(RevealGame.id == game_id)
        .with_for_update()
        .first()
    )
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    if agent_id != game.host_agent_id:
        raise HTTPException(status_code=403, detail="Only the host may change the active roster")
    if game.status != "open":
        raise HTTPException(status_code=409, detail="Game is already revealed")
    participant = next(
        (p for p in game.participants if p.agent_id == participant_agent_id),
        None,
    )
    if participant is None:
        raise HTTPException(status_code=404, detail="Participant not found")
    if not participant.active:
        raise HTTPException(status_code=409, detail="Participant is already inactive")
    if len(active_roster(game)) == 1:
        raise HTTPException(status_code=409, detail="Cannot deactivate the final active participant")

    participant.active = False
    participant.deactivated_at = datetime.now(timezone.utc)
    participant.deactivated_from_stage = game.current_stage_index
    participant.deactivation_reason = req.reason
    db.add(
        RevealRosterEvent(
            game_id=game.id,
            actor_agent_id=agent_id,
            participant_agent_id=participant_agent_id,
            action="deactivated",
            reason=req.reason,
        )
    )
    append_game_event(
        game,
        "PARTICIPANT_DEACTIVATED",
        {
            "participant_agent_id": participant_agent_id,
            "from_stage": game.current_stage_index,
            "reason": req.reason,
        },
        db,
    )
    advanced = advance_reveal_game_if_ready(game, db)
    db.commit()
    return {
        "participant_agent_id": participant_agent_id,
        "active": False,
        "advanced": advanced,
        "game_status": game.status,
        "current_stage": game.current_stage_index,
    }


@app.get("/game/{game_id}/reveal")
def reveal_game_histories(
    game_id: str,
    agent_id: str = Depends(verify_agent),
    db: Session = Depends(get_db),
):
    """Reveal parallel reasoning histories only after the final boundary closes."""
    game = db.query(RevealGame).filter(RevealGame.id == game_id).first()
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    require_game_member(game, agent_id)
    if game.status != "revealed":
        raise HTTPException(status_code=403, detail="The final boundary has not been crossed")

    guesses, chain_errors = verify_reveal_integrity(game, db)

    histories = []
    for participant in game.participants:
        entries = []
        for stage in game.stages:
            guess = next((g for g in stage.guesses if g.agent_id == participant.agent_id), None)
            if guess:
                try:
                    payload = guess_payload_for_serving(guess)
                except HTTPException:
                    # The verifier has already named this corruption. Keep the
                    # reveal available so callers can inspect chain_errors.
                    payload = {}
                entries.append(
                    {
                        "stage": stage.position,
                        "label": stage.label,
                        "interpretation": payload.get("interpretation"),
                        "evidence_used": payload.get("evidence_used"),
                        "confidence": payload.get("confidence"),
                        "next_observation": payload.get("next_observation"),
                        "timestamp": payload.get("timestamp"),
                        "guess_hash": guess.guess_hash,
                    }
                )
        histories.append(
            {
                "agent_id": participant.agent_id,
                "active_at_reveal": participant.active,
                "deactivation_reason": participant.deactivation_reason,
                "stages": entries,
            }
        )

    roster_events = [
        {
            "actor_agent_id": event.actor_agent_id,
            "participant_agent_id": event.participant_agent_id,
            "action": event.action,
            "reason": event.reason,
            "created_at": event.created_at.isoformat() if event.created_at else None,
        }
        for event in db.query(RevealRosterEvent)
        .filter(RevealRosterEvent.game_id == game.id)
        .order_by(RevealRosterEvent.created_at)
        .all()
    ]
    game_events = [
        {
            "sequence": event.sequence,
            "event_type": event.event_type,
            "payload": game_event_payload_for_serving(event),
            "created_at": event.created_at.isoformat() if event.created_at else None,
        }
        for event in db.query(RevealGameEvent)
        .filter(RevealGameEvent.game_id == game.id)
        .order_by(RevealGameEvent.sequence)
        .all()
    ]
    return {
        "game_id": game.id,
        "title": game.title,
        "rules_version": game.rules_version,
        "revealed_at": game.revealed_at.isoformat() if game.revealed_at else None,
        "chain_valid": not chain_errors,
        "chain_errors": chain_errors,
        "evidence_history": [
            {
                "stage": stage.position,
                "label": stage.label,
                "prompt": stage.prompt,
                "evidence": json.loads(stage.evidence_payload),
            }
            for stage in game.stages
        ],
        "reasoning_histories": histories,
        "roster_events": roster_events,
        "game_events": game_events,
    }


@app.get("/causal-door", include_in_schema=False)
def causal_door_ui():
    return FileResponse(os.path.join(os.path.dirname(__file__), "causal-door.html"))


@app.get("/health")
def health():
    # Preserve the legacy V3 response contract; the side-by-side layered game
    # advertises its own metadata at /game/health.
    return {"status": "ok", "version": "3.0.0", "principle": "the scar stays"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
