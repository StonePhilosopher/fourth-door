"""
Fourth Door V3 — Database Models
SQLAlchemy ORM for SQLite backend
"""

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.orm import declarative_base, relationship, Session
from sqlalchemy.sql import func
import enum
import os
import uuid

Base = declarative_base()

class SealState(enum.Enum):
    OPEN = "open"
    CLOSED = "closed"
    CANCELLED = "cancelled"

class CancellationType(enum.Enum):
    REFUSAL = "refusal"
    SUPERSESSION = "supersession"
    HONEST_INCOMPATIBILITY = "honest_incompatibility"

class Round(Base):
    __tablename__ = "rounds"
    
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    created_at = Column(DateTime, server_default=func.now())
    status = Column(String, default="open")  # open, ready, revealed
    
    # Tip pointer: explicit serialization point for the hash chain
    # The tip_seal_id is the latest seal in this round.
    # Every new seal chains off the tip, making the chain a chain, not a star.
    tip_seal_id = Column(String, ForeignKey("seals.id"), nullable=True)
    
    seals = relationship("Seal", back_populates="round", foreign_keys="Seal.round_id", order_by="Seal.created_at")
    tip_seal = relationship("Seal", foreign_keys=[tip_seal_id])

class Seal(Base):
    __tablename__ = "seals"
    
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    round_id = Column(String, ForeignKey("rounds.id"))
    agent_id = Column(String, nullable=False)
    # TODO(v3g-schema-prune): drop this convenience cache after validation.
    # These columns are not authoritative, not hashed, and never served on the hot
    # path; hash_payload is the single source of truth.
    message = Column(Text, nullable=False)
    operator = Column(String)
    constraints = Column(Text)  # JSON array as string
    declared_scope = Column(Text)
    implicit_background = Column(Text)
    
    created_at = Column(DateTime, server_default=func.now())
    
    # Hash chain
    previous_hash = Column(String)
    seal_hash = Column(String, nullable=False, unique=True)
    hash_timestamp = Column(String)  # exact timestamp used during hash computation, for honest verification
    hash_payload = Column(Text)  # canonical serialized payload used during hash computation
    
    # State machine
    state = Column(Enum(SealState), default=SealState.OPEN)
    cancellation_type = Column(Enum(CancellationType))
    
    # Succession
    successor_seal_id = Column(String, ForeignKey("seals.id"), nullable=True)

    # Back-pointer from a successor to the scar it succeeds. UNIQUE makes one
    # succession per scar a database invariant rather than a check-then-act
    # promise that depends on SQLite's write serialization.
    succeeds_seal_id = Column(String, ForeignKey("seals.id"), nullable=True, unique=True)
    
    round = relationship("Round", back_populates="seals", foreign_keys=[round_id])
    attestations = relationship("Attestation", back_populates="seal", order_by="Attestation.created_at")
    successor_seal = relationship("Seal", remote_side=[id], foreign_keys=[successor_seal_id])

class Attestation(Base):
    __tablename__ = "attestations"
    
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    seal_id = Column(String, ForeignKey("seals.id"))
    agent_id = Column(String, nullable=False)
    affirmation = Column(String, nullable=False)  # "true" or "false"
    comprehension_claim = Column(Text)  # for succession
    created_at = Column(DateTime, server_default=func.now())
    
    seal = relationship("Seal", back_populates="attestations")


class RevealGame(Base):
    """A fixed-roster sequence of evidence stages and sealed interpretations."""

    __tablename__ = "reveal_games"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    title = Column(String, nullable=False)
    host_agent_id = Column(String, nullable=False)
    schema_version = Column(String, nullable=False, default="4")
    rules_version = Column(String, nullable=False, default="layered-reveal/v1")
    status = Column(String, nullable=False, default="open")  # open | revealed
    current_stage_index = Column(Integer, nullable=False, default=0)
    next_guess_sequence = Column(Integer, nullable=False, default=0)
    next_event_sequence = Column(Integer, nullable=False, default=0)
    tip_guess_id = Column(String, ForeignKey("reveal_guesses.id"), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    revealed_at = Column(DateTime, nullable=True)

    stages = relationship(
        "RevealStage",
        back_populates="game",
        order_by="RevealStage.position",
        cascade="all, delete-orphan",
        foreign_keys="RevealStage.game_id",
    )
    participants = relationship(
        "RevealParticipant",
        back_populates="game",
        order_by="RevealParticipant.joined_at",
        cascade="all, delete-orphan",
    )
    tip_guess = relationship("RevealGuess", foreign_keys=[tip_guess_id], post_update=True)


class RevealStage(Base):
    __tablename__ = "reveal_stages"
    __table_args__ = (UniqueConstraint("game_id", "position", name="uq_reveal_stage_position"),)

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    game_id = Column(String, ForeignKey("reveal_games.id"), nullable=False)
    position = Column(Integer, nullable=False)
    label = Column(String, nullable=False)
    prompt = Column(Text, nullable=False)
    evidence_payload = Column(Text, nullable=False)  # canonical JSON array
    created_at = Column(DateTime, server_default=func.now())

    game = relationship("RevealGame", back_populates="stages", foreign_keys=[game_id])
    guesses = relationship(
        "RevealGuess",
        back_populates="stage",
        order_by="RevealGuess.submitted_at",
        cascade="all, delete-orphan",
        foreign_keys="RevealGuess.stage_id",
    )


class RevealParticipant(Base):
    __tablename__ = "reveal_participants"
    __table_args__ = (UniqueConstraint("game_id", "agent_id", name="uq_reveal_participant"),)

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    game_id = Column(String, ForeignKey("reveal_games.id"), nullable=False)
    agent_id = Column(String, nullable=False)
    active = Column(Boolean, nullable=False, default=True)
    joined_at = Column(DateTime, server_default=func.now())
    deactivated_at = Column(DateTime, nullable=True)
    deactivated_from_stage = Column(Integer, nullable=True)
    deactivation_reason = Column(Text, nullable=True)

    game = relationship("RevealGame", back_populates="participants")


class RevealRosterEvent(Base):
    """Append-only account of host interventions in the active roster."""

    __tablename__ = "reveal_roster_events"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    game_id = Column(String, ForeignKey("reveal_games.id"), nullable=False)
    actor_agent_id = Column(String, nullable=False)
    participant_agent_id = Column(String, nullable=False)
    action = Column(String, nullable=False)  # deactivated
    reason = Column(Text, nullable=False)
    created_at = Column(DateTime, server_default=func.now())


class RevealGameEvent(Base):
    """Immutable coordination history for stage transitions and receipts."""

    __tablename__ = "reveal_game_events"
    __table_args__ = (UniqueConstraint("game_id", "sequence", name="uq_reveal_game_event"),)

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    game_id = Column(String, ForeignKey("reveal_games.id"), nullable=False)
    sequence = Column(Integer, nullable=False)
    event_type = Column(String, nullable=False)
    canonical_payload = Column(Text, nullable=False)
    created_at = Column(DateTime, server_default=func.now())


class RevealGuess(Base):
    __tablename__ = "reveal_guesses"
    __table_args__ = (
        UniqueConstraint("stage_id", "agent_id", name="uq_reveal_guess_stage_agent"),
        UniqueConstraint("game_id", "sequence", name="uq_reveal_guess_sequence"),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    game_id = Column(String, ForeignKey("reveal_games.id"), nullable=False)
    stage_id = Column(String, ForeignKey("reveal_stages.id"), nullable=False)
    agent_id = Column(String, nullable=False)
    sequence = Column(Integer, nullable=False)
    canonical_payload = Column(Text, nullable=False)
    previous_hash = Column(String, nullable=False)
    guess_hash = Column(String, nullable=False, unique=True)
    submitted_at = Column(DateTime, server_default=func.now())

    stage = relationship("RevealStage", back_populates="guesses", foreign_keys=[stage_id])

# Create tables
def init_db(db_path="fourth_door.db"):
    url = os.environ.get("FD_DATABASE_URL") or f"sqlite:///{db_path}"
    engine = create_engine(url)
    is_sqlite = engine.dialect.name == "sqlite"
    
    # BEGIN IMMEDIATE: take write lock at transaction start, before any reads.
    # This serializes the entire read-compute-write sequence for seal placement,
    # preventing the concurrent-read race that creates a star chain.
    # Marey (2026-07-08): "the write lock at the start of the transaction"
    if is_sqlite:
        @event.listens_for(engine, "begin")
        def _begin_immediate(conn):
            conn.exec_driver_sql("BEGIN IMMEDIATE")
    
    Base.metadata.create_all(engine)

    if not is_sqlite:
        return engine

    # Prototype migrations for existing local SQLite databases created by v3a-v3d.
    # create_all() does not add columns to existing tables.
    with engine.begin() as conn:
        seal_columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(seals)")}
        if "hash_timestamp" not in seal_columns:
            conn.exec_driver_sql("ALTER TABLE seals ADD COLUMN hash_timestamp VARCHAR")
        if "hash_payload" not in seal_columns:
            conn.exec_driver_sql("ALTER TABLE seals ADD COLUMN hash_payload TEXT")
        if "succeeds_seal_id" not in seal_columns:
            # SQLite cannot add a UNIQUE column in-place; add it, then index it.
            conn.exec_driver_sql("ALTER TABLE seals ADD COLUMN succeeds_seal_id VARCHAR")
        conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_seals_succeeds_seal_id "
            "ON seals (succeeds_seal_id)"
        )

    return engine
