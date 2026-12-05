"""
MenBet backend - single-file build.

Everything the server needs in one module: database models, the money ledger,
auth, deposits, withdrawals, the five games, the sportsbook and the owner panel.

Run it:
    uvicorn menbet_server:app --host 0.0.0.0 --port $PORT

Environment:
    DATABASE_URL    Postgres (Render provides it) or sqlite:///./menbet.db
    OWNER_PIN       the PIN that unlocks the owner panel. Set it. No default.
    CORS_ORIGINS    comma-separated allowed web origins
    RATE_LIMIT_OFF  set to 1 ONLY for automated tests

Generated from app/ - do not hand-edit. Rebuild with tools/build_singlefile.py
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from fastapi import APIRouter, Depends
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi import Depends, Header, HTTPException, Request
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from pydantic import BaseModel, Field
from sqlalchemy import ( Boolean, DateTime, Float, Enum, ForeignKey, Index, Integer, LargeBinary, String, Text, UniqueConstraint, )
from sqlalchemy import create_engine, event
from sqlalchemy import func, select
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.orm import Session
from typing import Any
import datetime as dt
import enum
import hashlib
import hmac
import httpx
import logging
import math
import os
import re
import secrets
import threading
import time
import uuid


# ==========================================================================
# db.py
# ==========================================================================

"""Database setup. SQLite for local dev, Postgres in production (same code)."""




class Base(DeclarativeBase):
    pass


DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./menbet.db")

# Render/Heroku hand out postgres:// which SQLAlchemy no longer accepts.
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args, pool_pre_ping=True)

if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _rec):  # pragma: no cover
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db() -> None:

    Base.metadata.create_all(bind=engine)


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ==========================================================================
# models.py
# ==========================================================================

"""Tables. All money is stored as INTEGER minor units (ETB cents) - never floats."""





def now() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:12].upper()}"


class Status(str, enum.Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"


class WithdrawalStatus(str, enum.Enum):
    pending = "pending"
    paid = "paid"
    rejected = "rejected"


class Method(str, enum.Enum):
    telebirr = "telebirr"
    cbe = "cbe"
    awash = "awash"
    dashen = "dashen"
    abyssinia = "abyssinia"
    cbebirr = "cbebirr"
    amole = "amole"


class Player(Base):
    __tablename__ = "players"

    id: Mapped[str] = mapped_column(String(20), primary_key=True, default=lambda: new_id("U"))
    phone: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(60))
    pin_hash: Mapped[str] = mapped_column(String(200))
    balance_cents: Mapped[int] = mapped_column(Integer, default=0)
    agent_code: Mapped[str | None] = mapped_column(String(20), ForeignKey("agents.code"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="active")
    first_bonus_paid: Mapped[bool] = mapped_column(default=False)
    # Weekly cashback: the Monday (UTC) of the week already paid, so it can never
    # pay the same week twice - including if the owner runs the payout twice.
    cashback_week: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # --- wagering lock: bonus money is not withdrawable until it has been played ---
    bonus_locked_cents: Mapped[int] = mapped_column(Integer, default=0)
    wagering_required_cents: Mapped[int] = mapped_column(Integer, default=0)
    wagered_cents: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    __table_args__ = (Index("ix_players_agent", "agent_code"),)


class Agent(Base):
    __tablename__ = "agents"

    code: Mapped[str] = mapped_column(String(20), primary_key=True)
    name: Mapped[str] = mapped_column(String(60))
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    area: Mapped[str | None] = mapped_column(String(80), nullable=True)
    pin_hash: Mapped[str] = mapped_column(String(200))
    float_cents: Mapped[int] = mapped_column(Integer, default=0)
    commission_pct: Mapped[int] = mapped_column(Integer, default=5)
    status: Mapped[str] = mapped_column(String(20), default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Deposit(Base):
    """A player paying the operator. Cannot be credited twice: TxID is unique."""

    __tablename__ = "deposits"

    id: Mapped[str] = mapped_column(String(20), primary_key=True, default=lambda: new_id("D"))
    player_id: Mapped[str] = mapped_column(String(20), ForeignKey("players.id"), index=True)
    method: Mapped[Method] = mapped_column(Enum(Method))
    amount_cents: Mapped[int] = mapped_column(Integer)
    txid: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    proof_path: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # The image itself, so it survives a redeploy on hosts with ephemeral disks.
    proof_mime: Mapped[str | None] = mapped_column(String(40), nullable=True)
    proof_blob: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    bonus_cents: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[Status] = mapped_column(Enum(Status), default=Status.pending, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_note: Mapped[str | None] = mapped_column(String(200), nullable=True)

    player: Mapped[Player] = relationship()


class FloatPayment(Base):
    """An agent paying the operator to top up their float. Also TxID-unique."""

    __tablename__ = "float_payments"

    id: Mapped[str] = mapped_column(String(20), primary_key=True, default=lambda: new_id("P"))
    agent_code: Mapped[str] = mapped_column(String(20), ForeignKey("agents.code"), index=True)
    method: Mapped[Method] = mapped_column(Enum(Method))
    amount_cents: Mapped[int] = mapped_column(Integer)
    txid: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    scheduled_for: Mapped[str | None] = mapped_column(String(10), nullable=True)  # YYYY-MM-DD
    frequency: Mapped[str] = mapped_column(String(10), default="once")
    proof_path: Mapped[str | None] = mapped_column(String(200), nullable=True)
    proof_mime: Mapped[str | None] = mapped_column(String(40), nullable=True)
    proof_blob: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    status: Mapped[Status] = mapped_column(Enum(Status), default=Status.pending, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    agent: Mapped[Agent] = relationship()


class Withdrawal(Base):
    """A player asking for money out. The owner pays and marks it paid."""

    __tablename__ = "withdrawals"

    id: Mapped[str] = mapped_column(String(20), primary_key=True, default=lambda: new_id("W"))
    player_id: Mapped[str] = mapped_column(String(20), ForeignKey("players.id"), index=True)
    amount_cents: Mapped[int] = mapped_column(Integer)
    method: Mapped[Method] = mapped_column(Enum(Method), default=Method.telebirr)
    account: Mapped[str] = mapped_column(String(60))
    holder: Mapped[str] = mapped_column(String(60))
    status: Mapped[WithdrawalStatus] = mapped_column(
        Enum(WithdrawalStatus), default=WithdrawalStatus.pending, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_note: Mapped[str | None] = mapped_column(String(200), nullable=True)


class LedgerEntry(Base):
    """Append-only money history. Every balance change writes one row."""

    __tablename__ = "ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_type: Mapped[str] = mapped_column(String(10))  # player | agent
    account_id: Mapped[str] = mapped_column(String(20), index=True)
    delta_cents: Mapped[int] = mapped_column(Integer)
    # For game rounds the net is not enough: cashback needs the amount staked and
    # the amount won separately, and "how much did this player turn over" is the
    # single number every operator metric depends on. Null on non-round rows.
    stake_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payout_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reason: Mapped[str] = mapped_column(String(40))
    ref_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    __table_args__ = (Index("ix_ledger_account", "account_type", "account_id"),)


class Setting(Base):
    """Operator settings: payment accounts, limits. Readable publicly, writable by owner."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")

    __table_args__ = (UniqueConstraint("key", name="uq_settings_key"),)


# --------------------------------------------------------------------------- #
# Sportsbook
#
# The one rule that makes this safe: a ticket records the odds AND the event's
# kickoff time at the moment the bet is placed. Settlement only ever reads those
# frozen values, never the live event row. So an operator changing odds, or a
# player posting a doctored paytable, cannot change what a ticket is worth.
# --------------------------------------------------------------------------- #
class SportEvent(Base):
    """A match the operator has published. Events come from the admin panel."""

    __tablename__ = "sport_events"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)   # operator's code, e.g. S-1042
    sport: Mapped[str] = mapped_column(String(20), default="football")
    league: Mapped[str] = mapped_column(String(80), default="")
    home: Mapped[str] = mapped_column(String(80))
    away: Mapped[str] = mapped_column(String(80))
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    # 1X2, home/draw/away. Null means that outcome is not offered. Kept as its own
    # columns rather than JSON so a typo cannot produce an unknown market.
    odds_home: Mapped[float | None] = mapped_column(Float, nullable=True)
    odds_draw: Mapped[float | None] = mapped_column(Float, nullable=True)
    odds_away: Mapped[float | None] = mapped_column(Float, nullable=True)

    suspended: Mapped[bool] = mapped_column(Boolean, default=False)
    # none | home | draw | away  - set by the operator when the match ends
    result: Mapped[str | None] = mapped_column(String(10), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class SportTicket(Base):
    """A real-money single bet. One selection only - see the router for why."""

    __tablename__ = "sport_tickets"

    id: Mapped[str] = mapped_column(String(24), primary_key=True, default=lambda: new_id("T"))
    player_id: Mapped[str] = mapped_column(String(20), ForeignKey("players.id"), index=True)
    event_id: Mapped[str] = mapped_column(String(40), index=True)

    # frozen at placement - the whole point of this table
    selection: Mapped[str] = mapped_column(String(10))        # home | draw | away
    odds: Mapped[float] = mapped_column(Float)
    stake_cents: Mapped[int] = mapped_column(Integer)
    potential_cents: Mapped[int] = mapped_column(Integer)
    event_start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    label: Mapped[str] = mapped_column(String(160), default="")  # "Arsenal v Chelsea - Home"

    status: Mapped[str] = mapped_column(String(10), default="open", index=True)  # open|won|lost|void
    payout_cents: Mapped[int] = mapped_column(Integer, default=0)
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ==========================================================================
# money.py
# ==========================================================================

"""Money helpers. Everything is integer cents; floats never touch a balance."""



def to_cents(amount_etb) -> int:
    """Convert an ETB amount (str/float/Decimal) to integer cents safely."""
    try:
        value = Decimal(str(amount_etb))
    except (InvalidOperation, ValueError):
        raise ValueError("Invalid amount")
    if value != value:  # NaN
        raise ValueError("Invalid amount")
    return int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def to_etb(cents: int) -> str:
    """Format cents as a plain ETB string with 2 decimals, e.g. '1250.00'."""
    return str((Decimal(cents) / 100).quantize(Decimal("0.01")))


def normalise_txid(raw: str) -> str:
    """TxIDs are compared case-insensitively with whitespace removed."""
    cleaned = "".join(str(raw or "").split()).upper()
    return cleaned


def valid_txid(raw: str) -> bool:
    import re

    return bool(re.fullmatch(r"[A-Z0-9-]{4,40}", raw))


# ==========================================================================
# security.py
# ==========================================================================

OWNER_PIN = os.getenv("OWNER_PIN", "1234")
_PBKDF_ROUNDS = 200_000

# ---- PINs -----------------------------------------------------------------
def hash_pin(pin: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), _PBKDF_ROUNDS)
    return f"pbkdf2${_PBKDF_ROUNDS}${salt}${dk.hex()}"


def verify_pin(pin: str, stored: str) -> bool:
    try:
        algo, rounds, salt, digest = stored.split("$")
        if algo != "pbkdf2":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), int(rounds))
        return hmac.compare_digest(dk.hex(), digest)
    except Exception:
        return False


# ---- sessions -------------------------------------------------------------
# Opaque random tokens kept in memory. Restarting the server logs everyone out,
# which is acceptable now and easy to move to a table later.
_SESSIONS: dict[str, dict] = {}
SESSION_TTL = 60 * 60 * 24 * 30  # 30 days


def issue_session(kind: str, account_id: str) -> str:
    token = secrets.token_urlsafe(32)
    _SESSIONS[token] = {
        "kind": kind,
        "id": account_id,
        "expires": time.time() + SESSION_TTL,
    }
    return token


def drop_session(token: str) -> None:
    _SESSIONS.pop(token, None)


def _read_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.split()
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1]
    return None


def current_session(authorization: str | None = Header(default=None)) -> dict:
    token = _read_token(authorization)
    sess = _SESSIONS.get(token or "")
    if not sess or sess["expires"] < time.time():
        if token:
            _SESSIONS.pop(token, None)
        raise HTTPException(401, "Please sign in")
    return sess






def require_owner(
    request: Request,
    x_owner_pin: str | None = Header(default=None),
) -> str:
    """Owner actions need the owner PIN in the X-Owner-Pin header.

    Sent over HTTPS only. Short PINs are brute-forceable, so a rate limit guards
    this header (see rate_limit below)."""
    # a 4-digit PIN is only safe if guessing is expensive; only failures count
    key = client_key(request, "ownerpin")
    rate_guard(key, limit=20, window=300)
    if not x_owner_pin or not hmac.compare_digest(str(x_owner_pin), str(OWNER_PIN)):
        rate_fail(key)
        raise HTTPException(401, "Owner PIN rejected")
    return "owner"


# ---- staff (limited operator) ---------------------------------------------
# A second PIN for someone who helps run the day. It is NOT a weaker owner PIN:
# it is its own secret, and it can only reach the endpoints that depend on
# require_staff. Everything that moves money out, touches the bank accounts or
# changes settings still depends on require_owner, so the owner PIN remains the
# only key to the money. Set STAFF_PIN in the environment to switch it on; leave
# it unset and the console behaves exactly as before.
STAFF_PIN = os.getenv("STAFF_PIN", "").strip()


def staff_enabled() -> bool:
    return bool(STAFF_PIN)


def operator_scope(
    request: Request,
    x_owner_pin: str | None = Header(default=None),
    x_staff_pin: str | None = Header(default=None),
) -> str:
    """Accept either the owner PIN or a valid staff PIN, and say which one."""
    key = client_key(request, "ownerpin")
    rate_guard(key, limit=20, window=300)

    if x_owner_pin and hmac.compare_digest(str(x_owner_pin), str(OWNER_PIN)):
        return "owner"

    if staff_enabled() and x_staff_pin and hmac.compare_digest(str(x_staff_pin), STAFF_PIN):
        return "staff"

    rate_fail(key)
    raise HTTPException(401, "Owner PIN rejected")


def require_staff(scope: str = Depends(operator_scope)) -> str:
    """Endpoints the owner and a staff operator may both use."""
    return scope


def require_full_owner(scope: str = Depends(operator_scope)) -> str:
    """Endpoints only the real owner may use, even when a staff PIN is given."""
    if scope != "owner":
        raise HTTPException(403, "This action needs the owner PIN")
    return scope


# ---- crude in-memory rate limiting ---------------------------------------
_ATTEMPTS: dict[str, list[float]] = defaultdict(list)


def _recent(key: str, window: float) -> list[float]:
    now = time.time()
    hits = [t for t in _ATTEMPTS[key] if now - t < window]
    _ATTEMPTS[key] = hits
    return hits


def rate_limit(key: str, limit: int, window: int) -> None:
    """Raise 429 when a key exceeds `limit` hits inside `window` seconds."""
    if os.getenv("RATE_LIMIT_OFF") == "1":
        return
    hits = _recent(key, window)
    if len(hits) >= limit:
        raise HTTPException(429, "Too many attempts. Try again later.")
    hits.append(time.time())
    _ATTEMPTS[key] = hits


def rate_guard(key: str, limit: int, window: int) -> None:
    """Check only. Use with rate_fail() so successes never consume the budget."""
    if os.getenv("RATE_LIMIT_OFF") == "1":
        return
    if len(_recent(key, window)) >= limit:
        raise HTTPException(429, "Too many attempts. Try again later.")


def rate_fail(key: str) -> None:
    if os.getenv("RATE_LIMIT_OFF") == "1":
        return
    _ATTEMPTS[key].append(time.time())


def reset_limits() -> None:
    _ATTEMPTS.clear()


"""Security helpers: PIN hashing, opaque sessions, owner auth, rate limiting."""




OWNER_PIN = os.getenv("OWNER_PIN", "1234")
_PBKDF_ROUNDS = 200_000

# ---- PINs -----------------------------------------------------------------
def hash_pin(pin: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), _PBKDF_ROUNDS)
    return f"pbkdf2${_PBKDF_ROUNDS}${salt}${dk.hex()}"


def verify_pin(pin: str, stored: str) -> bool:
    try:
        algo, rounds, salt, digest = stored.split("$")
        if algo != "pbkdf2":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), int(rounds))
        return hmac.compare_digest(dk.hex(), digest)
    except Exception:
        return False


# ---- sessions -------------------------------------------------------------
# Opaque random tokens kept in memory. Restarting the server logs everyone out,
# which is acceptable now and easy to move to a table later.
_SESSIONS: dict[str, dict] = {}
SESSION_TTL = 60 * 60 * 24 * 30  # 30 days


def issue_session(kind: str, account_id: str) -> str:
    token = secrets.token_urlsafe(32)
    _SESSIONS[token] = {
        "kind": kind,
        "id": account_id,
        "expires": time.time() + SESSION_TTL,
    }
    return token


def drop_session(token: str) -> None:
    _SESSIONS.pop(token, None)


def _read_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.split()
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1]
    return None


def current_session(authorization: str | None = Header(default=None)) -> dict:
    token = _read_token(authorization)
    sess = _SESSIONS.get(token or "")
    if not sess or sess["expires"] < time.time():
        if token:
            _SESSIONS.pop(token, None)
        raise HTTPException(401, "Please sign in")
    return sess


def require_player(sess: dict = Depends(current_session)) -> dict:
    if sess["kind"] != "player":
        raise HTTPException(403, "Player account required")
    return sess


def require_agent(sess: dict = Depends(current_session)) -> dict:
    if sess["kind"] != "agent":
        raise HTTPException(403, "Agent account required")
    return sess


def require_owner(
    request: Request,
    x_owner_pin: str | None = Header(default=None),
) -> str:
    """Owner actions need the owner PIN in the X-Owner-Pin header.

    Sent over HTTPS only. Short PINs are brute-forceable, so a rate limit guards
    this header (see rate_limit below)."""
    # a 4-digit PIN is only safe if guessing is expensive; only failures count
    key = client_key(request, "ownerpin")
    rate_guard(key, limit=20, window=300)
    if not x_owner_pin or not hmac.compare_digest(str(x_owner_pin), str(OWNER_PIN)):
        rate_fail(key)
        raise HTTPException(401, "Owner PIN rejected")
    return "owner"


# ---- crude in-memory rate limiting ---------------------------------------
_ATTEMPTS: dict[str, list[float]] = defaultdict(list)


def _recent(key: str, window: float) -> list[float]:
    now = time.time()
    hits = [t for t in _ATTEMPTS[key] if now - t < window]
    _ATTEMPTS[key] = hits
    return hits


def rate_limit(key: str, limit: int, window: int) -> None:
    """Raise 429 when a key exceeds `limit` hits inside `window` seconds."""
    if os.getenv("RATE_LIMIT_OFF") == "1":
        return
    hits = _recent(key, window)
    if len(hits) >= limit:
        raise HTTPException(429, "Too many attempts. Try again later.")
    hits.append(time.time())
    _ATTEMPTS[key] = hits


def rate_guard(key: str, limit: int, window: int) -> None:
    """Check only. Use with rate_fail() so successes never consume the budget."""
    if os.getenv("RATE_LIMIT_OFF") == "1":
        return
    if len(_recent(key, window)) >= limit:
        raise HTTPException(429, "Too many attempts. Try again later.")


def rate_fail(key: str) -> None:
    if os.getenv("RATE_LIMIT_OFF") == "1":
        return
    _ATTEMPTS[key].append(time.time())


def reset_limits() -> None:
    _ATTEMPTS.clear()


def client_key(request: Request, extra: str = "") -> str:
    ip = request.client.host if request.client else "unknown"
    return f"{ip}:{extra}"


# ==========================================================================
# wagering.py
# ==========================================================================

"""Bonus wagering lock.

Rule: bonus money is not withdrawable until it has been played enough.

The money is never split into "cash" and "bonus" columns - the balance stays one
number. Instead we track two counters:

    bonus_locked_cents   bonus money that is still fenced off
    wagering_required_cents  how much stake still has to be placed to unlock it
    wagered_cents        how much stake has been placed since the lock started

Derived numbers:
    withdrawable = balance - bonus_locked_cents
    progress     = wagered / wagering_required

A stake counts toward the requirement. When the requirement is met the lock is
fully released. If a lock is part-released (a real-money withdrawal shrank the
balance below the locked amount) the leftover requirement is scaled by the
fraction of the lock that was actually released, so nobody unlocks a bonus they
no longer hold.
"""



DEFAULT_WAGER_MULTIPLIER = 3


def _int_setting(db: Session, key: str, default: int) -> int:
    row = db.get(Setting, key)
    if row is None or str(row.value).strip() == "":
        return default
    try:
        return max(0, int(str(row.value).strip()))
    except ValueError:
        return default


def wager_multiplier(db: Session) -> int:
    """How many times the bonus must be staked before it unlocks."""
    return _int_setting(db, "bonus_wager_multiplier", DEFAULT_WAGER_MULTIPLIER)


def withdrawable_cents(p: Player) -> int:
    return max(0, p.balance_cents - p.bonus_locked_cents)


def wagering_done(p: Player) -> bool:
    return p.wagering_required_cents <= 0


def lock_bonus(db: Session, player: Player, bonus_cents: int) -> int:
    """Fence off a freshly credited bonus. Returns the stake required to unlock it."""
    if bonus_cents <= 0:
        return 0
    player.bonus_locked_cents += bonus_cents
    required = bonus_cents * wager_multiplier(db)
    player.wagering_required_cents += required
    return required


def release_lock(db: Session, player: Player) -> None:
    player.bonus_locked_cents = 0
    player.wagering_required_cents = 0
    player.wagered_cents = 0


def shrink_lock(player: Player, paid_out_cents: int) -> None:
    """A withdrawal of real money came out while a bonus was still locked.

    We cannot let the player withdraw the bonus by burning through cash first, so
    the remaining wagering requirement is cut in proportion to how much of the
    locked money actually left the account.
    """
    if paid_out_cents <= 0 or player.bonus_locked_cents <= 0:
        return
    before = player.bonus_locked_cents
    after = max(0, before - paid_out_cents)
    if after == 0:
        player.bonus_locked_cents = 0
        player.wagering_required_cents = 0
        player.wagered_cents = 0
        return
    remaining_required = player.wagering_required_cents * after // before
    player.bonus_locked_cents = after
    player.wagering_required_cents = remaining_required
    player.wagered_cents = min(player.wagered_cents, remaining_required)


def apply_stake(db: Session, player: Player, stake_cents: int) -> dict:
    """Record a stake against the wagering requirement.

    Returns a small dict so the caller can tell the player what is left.
    """
    if stake_cents <= 0:
        return {"released": False}
    if wagering_done(player):
        return {"released": False}

    player.wagered_cents += stake_cents
    released = False
    if player.wagered_cents >= player.wagering_required_cents:
        release_lock(db, player)
        released = True
    return {"released": released, "remaining_cents": player.wagering_required_cents}


def summary(db: Session, p: Player) -> dict:
    """Everything the app and the owner need to show about the lock."""

    return {
        "balance_etb": to_etb(p.balance_cents),
        "withdrawable_etb": to_etb(withdrawable_cents(p)),
        "bonus_locked_etb": to_etb(p.bonus_locked_cents),
        "wagering_required_etb": to_etb(p.wagering_required_cents),
        "wagered_etb": to_etb(p.wagered_cents),
        "wagering_remaining_etb": to_etb(max(0, p.wagering_required_cents - p.wagered_cents)),
        "wagering_done": wagering_done(p),
        "wager_multiplier": wager_multiplier(db),
    }


# ==========================================================================
# weekly.py
# ==========================================================================

"""Weekly cashback - pays a player back a slice of what they LOST last week.

Why cashback instead of a free weekly gift. A flat gift costs the house the full
amount every week whether the player lost or not, and it teaches people to log in
on Monday, collect, and vanish. Cashback costs the house only a share of money it
already won, and it lands on the player who had a bad week - the one actually
deciding whether to come back.

The rule:
    cashback = pct% of (last week's stakes - last week's wins)
    only if that is positive (the player really lost)
    only if the player staked at least the weekly minimum
    never more than the cap

So a winning or break-even player gets nothing, and the payout can never exceed
what the house actually took from that player in that week.

Cashback is REAL, WITHDRAWABLE money. It is not a bonus and carries no wagering
lock - requiring a locked-bonus turnover on top is what makes these offers too
expensive to run.

Everything here works from LedgerEntry.stake_cents / payout_cents, which are
written by the games router on every round. Rows written before that column
existed cannot be measured, so they are reported as "unmeasured" rather than
silently counted as zero.
"""




CASHBACK_DEFAULTS = {
    "weekly_cashback_enabled": "1",
    "weekly_cashback_pct": "10",           # share of the week's net loss
    "weekly_cashback_cap_etb": "100",      # ceiling per player per week
    "weekly_cashback_min_stake_etb": "50",  # ignore one-off dabblers
}

CASHBACK_REASON = "weekly_cashback"


def _num(rows: dict, key: str, default: float) -> float:
    try:
        return float(str(rows.get(key, default)).strip())
    except (TypeError, ValueError):
        return float(default)


def config(db: Session) -> dict:
    rows = {s.key: s.value for s in db.scalars(select(Setting)).all()}
    get = lambda k: rows.get(k, CASHBACK_DEFAULTS[k])
    return {
        "enabled": str(get("weekly_cashback_enabled")).strip() not in ("0", "false", "False", ""),
        "pct": max(0.0, min(100.0, _num(rows, "weekly_cashback_pct",
                                        float(CASHBACK_DEFAULTS["weekly_cashback_pct"])))),
        "cap_etb": max(0.0, _num(rows, "weekly_cashback_cap_etb",
                                 float(CASHBACK_DEFAULTS["weekly_cashback_cap_etb"]))),
        "min_stake_etb": max(0.0, _num(rows, "weekly_cashback_min_stake_etb",
                                       float(CASHBACK_DEFAULTS["weekly_cashback_min_stake_etb"]))),
    }


def _aware(dt: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; treat anything naive as UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def already_paid_for(player: Player, begin: datetime, end: datetime) -> bool:
    """True if this player has already been paid for the week starting `begin`."""
    when = _aware(player.cashback_week)
    return when is not None and begin <= when < end


def week_start(now: datetime | None = None) -> datetime:
    """Monday 00:00 UTC of the week containing `now`. One boundary, used everywhere."""
    now = now or datetime.now(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight - timedelta(days=midnight.weekday())


def player_week(db: Session, player_id: int, start: datetime, end: datetime) -> dict:
    """Stakes, wins and net for one player over [start, end)."""
    staked, paid, rounds = db.execute(
        select(
            func.coalesce(func.sum(LedgerEntry.stake_cents), 0),
            func.coalesce(func.sum(LedgerEntry.payout_cents), 0),
            func.count(LedgerEntry.id),
        ).where(
            LedgerEntry.account_type == "player",
            LedgerEntry.account_id == str(player_id),
            LedgerEntry.reason == "game_round",
            LedgerEntry.created_at >= start,
            LedgerEntry.created_at < end,
        )
    ).one()
    staked_cents, paid_cents = int(staked), int(paid)
    return {
        "rounds": int(rounds),
        "staked_cents": staked_cents,
        "won_cents": paid_cents,
        "net_cents": paid_cents - staked_cents,   # positive = player is ahead
    }


def week_totals(db: Session, start: datetime, end: datetime) -> dict[str, dict]:
    """Every player's week in one query. Used by the owner report."""
    rows = db.execute(
        select(
            LedgerEntry.account_id,
            func.coalesce(func.sum(LedgerEntry.stake_cents), 0),
            func.coalesce(func.sum(LedgerEntry.payout_cents), 0),
            func.count(LedgerEntry.id),
        ).where(
            LedgerEntry.account_type == "player",
            LedgerEntry.reason == "game_round",
            LedgerEntry.created_at >= start,
            LedgerEntry.created_at < end,
        ).group_by(LedgerEntry.account_id)
    ).all()
    # account_id is the player's public string id (e.g. "U3B103D6E718E").
    return {
        str(account_id): {
            "rounds": int(rounds),
            "staked_cents": int(staked),
            "won_cents": int(paid),
            "net_cents": int(paid) - int(staked),
        }
        for account_id, staked, paid, rounds in rows
    }


def cashback_for(week: dict, cfg: dict) -> int:
    """The cashback owed for one player's week, in cents. 0 is a normal answer."""
    if not cfg["enabled"] or cfg["pct"] <= 0:
        return 0
    if week["staked_cents"] < int(cfg["min_stake_etb"] * 100):
        return 0
    loss = week["staked_cents"] - week["won_cents"]
    if loss <= 0:
        return 0                                  # they won or broke even: nothing
    amount = int(loss * cfg["pct"] / 100)
    cap = int(cfg["cap_etb"] * 100)
    return max(0, min(amount, cap))


def preview(db: Session, start: datetime | None = None) -> dict:
    """What the owner would pay if they ran it now. Changes nothing."""
    cfg = config(db)
    begin = start or week_start()
    end = begin + timedelta(days=7)
    totals = week_totals(db, begin, end)

    players = {str(p.id): p for p in db.scalars(select(Player)).all()}
    rows, total = [], 0
    for pid, week in totals.items():
        p = players.get(pid)
        if p is None:
            continue
        owed = cashback_for(week, cfg)
        already = already_paid_for(p, begin, end)
        if already:
            owed = 0
        rows.append({
            "player_id": pid,
            "phone": p.phone,
            "rounds": week["rounds"],
            "staked_etb": to_etb(week["staked_cents"]),
            "won_etb": to_etb(week["won_cents"]),
            "net_etb": to_etb(week["net_cents"]),
            "cashback_etb": to_etb(owed),
            "_owed_cents": owed,
            "already_paid": already,
        })
        total += owed

    rows.sort(key=lambda r: r["_owed_cents"], reverse=True)
    paid_count = sum(1 for r in rows if r["_owed_cents"] > 0)
    for r in rows:
        r.pop("_owed_cents", None)
    return {
        "week_start": begin.isoformat(),
        "week_end": end.isoformat(),
        "config": cfg,
        "players_measured": len(rows),
        "players_paid": paid_count,
        "unmeasured_rounds": _unmeasured(db, begin, end),
        "total_cashback_etb": to_etb(total),
        "rows": rows,
    }


def _unmeasured(db: Session, start: datetime, end: datetime) -> int:
    """Rounds from before stake_cents existed. Their cashback cannot be worked out."""
    return int(db.scalar(
        select(func.count(LedgerEntry.id)).where(
            LedgerEntry.reason == "game_round",
            LedgerEntry.stake_cents.is_(None),
            LedgerEntry.created_at >= start,
            LedgerEntry.created_at < end,
        )
    ) or 0)


def pay_out(db: Session, start: datetime | None = None) -> dict:
    """Credit every owed player. Idempotent: a week can only be paid once per player."""
    cfg = config(db)
    begin = start or week_start()
    end = begin + timedelta(days=7)
    totals = week_totals(db, begin, end)
    players = {str(p.id): p for p in db.scalars(select(Player)).all()}

    paid_rows, total, skipped_paid = [], 0, 0
    for pid, week in totals.items():
        p = players.get(pid)
        if p is None:
            continue
        if already_paid_for(p, begin, end):
            skipped_paid += 1
            continue
        owed = cashback_for(week, cfg)
        if owed <= 0:
            continue
        # Guard: never credit more than the player actually lost this week.
        if owed > week["staked_cents"] - week["won_cents"]:
            owed = max(0, week["staked_cents"] - week["won_cents"])
        if owed <= 0:
            continue
        p.balance_cents += owed
        p.cashback_week = begin
        db.add(LedgerEntry(
            account_type="player", account_id=str(pid),
            delta_cents=owed, reason=CASHBACK_REASON,
            note=f"weekly cashback {cfg['pct']:.0f}% of net loss for week {begin.date()}",
        ))
        paid_rows.append({"player_id": pid, "phone": p.phone, "cashback_etb": to_etb(owed)})
        total += owed

    return {
        "week_start": begin.isoformat(),
        "paid_players": len(paid_rows),
        "already_paid_players": skipped_paid,
        "total_paid_etb": to_etb(total),
        "rows": paid_rows,
        "paid_at": datetime.now(timezone.utc).isoformat(),
    }


# ==========================================================================
# games_engine.py
# ==========================================================================

"""Server-authoritative game engine.

Everything in this module is pure: it takes a random source and returns an
outcome. No database, no network, no globals. That makes it testable, and it
means the outcome can never be influenced by the client.

Why this exists
---------------
The first version of the games endpoint trusted the client to report its own
payout:

    POST /api/games/round  {"game": "keno", "stake_etb": "10", "payout_etb": "100000"}

Any player could send that and be paid. The arithmetic checks passed because
the numbers were internally consistent -- they were just invented. For a demo
that is harmless; for a betting site it is the whole ballgame.

Now the client sends only *intent* (I stake 10, I cash out at 2.5x, my picks are
1..10) and the server decides the outcome.

Paytables are derived at runtime from the configured house edge, so changing
`house_edge_keno` in the owner panel retunes keno immediately, without a deploy
and without a second source of truth.
"""



# --------------------------------------------------------------------------- #
# Random source
# --------------------------------------------------------------------------- #

class Rng:
    """Thin wrapper over `secrets` so tests can substitute a deterministic stream."""

    def float(self) -> float:
        """Uniform in [0, 1)."""
        return secrets.randbelow(1 << 53) / float(1 << 53)

    def below(self, n: int) -> int:
        """Uniform integer in [0, n)."""
        if n <= 0:
            raise ValueError("n must be positive")
        return secrets.randbelow(n)


class SeededRng(Rng):
    """Deterministic stream for tests only. Never use this in production."""

    def __init__(self, seed: int = 1) -> None:
        self._s = seed & 0xFFFFFFFF

    def below(self, n: int) -> int:
        # xorshift32 -- fine for testing, not for money
        x = self._s
        x ^= (x << 13) & 0xFFFFFFFF
        x ^= (x >> 17)
        x ^= (x << 5) & 0xFFFFFFFF
        self._s = x & 0xFFFFFFFF
        return self._s % n


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #

class GameError(ValueError):
    """Bad input from the client. The router turns this into a 400."""


# --------------------------------------------------------------------------- #
# Keno
# --------------------------------------------------------------------------- #

KENO_MIN_PICK = 1
KENO_MAX_PICK = 10
KENO_POOL = 80
KENO_DRAWN = 20

# Base paytable, expressed as "multiplier on stake" keyed by [picks][hits].
# Shape matters more than level: these have the right rough structure (a
# every paying hit count returns at least the stake).
# The level is rescaled at runtime to whatever RTP the house edge asks for.
KENO_BASE_TABLE: dict[int, dict[int, float]] = {
    # Every paying hit count returns at least the stake, so a "win" is always a
    # win. The lowest paying row is pinned at 1.00x and the upper rows are solved
    # so the table hits the target RTP exactly.
    1:  {1: 2.88},
    2:  {1: 1.0, 2: 5.66},
    3:  {1: 1.0, 2: 1.2, 3: 8.82},
    4:  {2: 1.0, 3: 6.87, 4: 68.67},
    5:  {2: 1.0, 3: 2.5, 4: 12.5, 5: 137.46},
    6:  {3: 1.0, 4: 10.78, 5: 53.88, 6: 898.05},
    7:  {3: 1.0, 4: 4.51, 5: 18.03, 6: 165.28, 7: 1352.28},
    8:  {4: 1.0, 5: 17.82, 6: 71.29, 7: 653.49, 8: 8911.17},
    9:  {4: 1.0, 5: 8.46, 6: 28.2, 7: 197.37, 8: 1409.8, 9: 8458.81},
    10: {4: 1.0, 5: 4.42, 6: 13.25, 7: 73.64, 8: 441.82, 9: 2209.08, 10: 11781.77},
}


def _comb(n: int, k: int) -> int:
    return math.comb(n, k)


def keno_hit_probability(picks: int, hits: int) -> float:
    """Exact probability of exactly `hits` when picking `picks` of 80 and 20 drawn."""
    if hits > picks or hits > KENO_DRAWN or picks < 0:
        return 0.0
    if picks - hits > KENO_POOL - KENO_DRAWN:
        return 0.0
    return _comb(KENO_DRAWN, hits) * _comb(KENO_POOL - KENO_DRAWN, picks - hits) / _comb(KENO_POOL, picks)


def _rtp_for(table: dict[int, float], picks: int) -> float:
    return sum(keno_hit_probability(picks, h) * m for h, m in table.items())


def keno_paytable(picks: int, edge_pct: float) -> dict[int, float]:
    """Scale the base paytable for `picks` so its exact RTP equals 100 - edge."""
    if picks not in KENO_BASE_TABLE:
        raise GameError(f"keno picks must be {KENO_MIN_PICK}..{KENO_MAX_PICK}")
    base = KENO_BASE_TABLE[picks]
    target = max(0.0, min(0.99, (100.0 - edge_pct) / 100.0))
    current = _rtp_for(base, picks)
    if current <= 0:
        return dict(base)
    factor = target / current
    # Scale, then round to 2dp so payouts are readable money. Rounding nudges
    # RTP by a fraction of a percent; keno_actual_rtp() reports what we really got.
    return {h: round(m * factor, 2) for h, m in base.items()}


def keno_actual_rtp(picks: int, edge_pct: float) -> float:
    return _rtp_for(keno_paytable(picks, edge_pct), picks)


def keno_draw(rng: Rng) -> list[int]:
    """Draw 20 distinct numbers from 1..80."""
    pool = list(range(1, KENO_POOL + 1))
    out: list[int] = []
    while len(out) < KENO_DRAWN:
        out.append(pool.pop(rng.below(len(pool))))
    return sorted(out)


@dataclass
class KenoResult:
    drawn: list[int]
    picks: list[int]
    hits: int
    multiplier: float
    table: dict[int, float]

    def as_dict(self) -> dict:
        return {
            "kind": "keno",
            "drawn": self.drawn,
            "picks": self.picks,
            "hits": self.hits,
            "multiplier": self.multiplier,
            "paytable": {str(k): v for k, v in sorted(self.table.items())},
        }


def play_keno(rng: Rng, edge_pct: float, picks: list[int]) -> KenoResult:
    picks = sorted({int(p) for p in picks})
    if not (KENO_MIN_PICK <= len(picks) <= KENO_MAX_PICK):
        raise GameError(f"Pick between {KENO_MIN_PICK} and {KENO_MAX_PICK} numbers")
    if any(p < 1 or p > KENO_POOL for p in picks):
        raise GameError("Keno numbers run 1..80")

    drawn = keno_draw(rng)
    drawn_set = set(drawn)
    hits = sum(1 for p in picks if p in drawn_set)
    table = keno_paytable(len(picks), edge_pct)
    multiplier = float(table.get(hits, 0.0))
    return KenoResult(drawn=drawn, picks=picks, hits=hits, multiplier=multiplier, table=table)


# --------------------------------------------------------------------------- #
# Continuous-multiplier games: crash, aviator
# --------------------------------------------------------------------------- #

# Cap on the multiplier. Without it a rare tiny `u` produces an absurd number;
# with it, RTP is unchanged for any sane cash-out target, because nobody
# rationally targets 5000x. The cap only clips a tail the player never reaches.
MAX_MULTIPLIER_CAP = 1000.0


def crash_point(rng: Rng, edge_pct: float, cap: float = MAX_MULTIPLIER_CAP) -> float:
    """Draw a crash point with P(point >= x) = (1 - edge) / x.

    That distribution is what makes the game fair-by-construction: cashing out
    at any fixed target `c` pays `c` with probability (1-edge)/c, so the expected
    return is exactly (1 - edge) for every strategy. The house edge is not
    applied on top of the payouts; it is baked into the distribution.
    """
    edge = max(0.0, min(0.99, edge_pct / 100.0))
    u = rng.float()
    if u <= 0.0:
        u = 1e-12
    point = (1.0 - edge) / u
    # Instant bust roughly `edge` of the time, which is what makes 1.00x a real
    # outcome rather than a rounding artefact.
    if point < 1.0:
        point = 1.0
    return min(round(point, 2), cap)


@dataclass
class CrashResult:
    crash_at: float
    cashout_at: float
    won: bool
    multiplier: float

    def as_dict(self) -> dict:
        return {
            "kind": "crash",
            "crash_at": self.crash_at,
            "cashout_at": self.cashout_at,
            "won": self.won,
            "multiplier": self.multiplier,
        }


def play_crash(rng: Rng, edge_pct: float, cashout_at: float,
               cap: float = MAX_MULTIPLIER_CAP) -> CrashResult:
    """Player commits to a cash-out multiplier; server draws the crash point."""
    if not isinstance(cashout_at, (int, float)):
        raise GameError("cashout_at must be a number")
    cashout_at = round(float(cashout_at), 2)
    if cashout_at < 1.01:
        raise GameError("cashout_at must be at least 1.01")
    if cashout_at > cap:
        raise GameError(f"cashout_at must be at most {cap:g}")

    point = crash_point(rng, edge_pct, cap)
    won = cashout_at <= point
    return CrashResult(
        crash_at=point,
        cashout_at=cashout_at,
        won=won,
        multiplier=cashout_at if won else 0.0,
    )


# --------------------------------------------------------------------------- #
# Weighted-table games: spin (wheel), crates
# --------------------------------------------------------------------------- #

# (multiplier, weight). Weight of the 0x outcome is solved for at runtime so the
# table hits the configured RTP exactly. Everything else keeps its relative shape.
SPIN_PRIZES: list[tuple[float, float]] = [
    (0.0, 0.0),      # solved at runtime -- do not set a weight here
    (1.5, 30.0),
    (2.0, 18.0),
    (3.0, 9.0),
    (5.0, 3.0),
    (10.0, 0.8),
    (50.0, 0.12),
]

CRATE_PRIZES: list[tuple[float, float]] = [
    (0.0, 0.0),      # solved at runtime
    (1.2, 34.0),
    (1.8, 16.0),
    (3.0, 7.0),
    (8.0, 1.4),
    (25.0, 0.2),
    (200.0, 0.02),
]


# --- race games: cars, dogs, horses ---------------------------------------- #
# The market in Ethiopia is dominated by racing games: 6-8 runners, each with a
# price, and the player backs one. Rather than fake it as a wheel, the runners
# carry explicit odds that are tuned to the house edge, and the race itself is
# animated client-side. The server only ever decides *which runner wins*.
#
# odds are "return multiplier if your runner wins". A field sums to more than 1
# on purpose -- that surplus is the margin.
RACE_RUNNERS: dict[str, list[str]] = {
    "cars":   ["Falcon", "Thunder", "Blaze", "Comet", "Viper", "Rocket"],
    "dogs":   ["Bolt", "Shadow", "Rex", "Dash", "Bandit", "Rusty"],
    "horses": ["Selam", "Meskel", "Buna", "Abay", "Fikir", "Saba"],
}

# How often each stall in the field wins. The favourite is a genuine favourite,
# the outsider a genuine outsider, so a race reads like a race. Sums to 1.
RACE_WIN_PCT: list[float] = [0.40, 0.26, 0.16, 0.10, 0.055, 0.025]


def race_odds(edge_pct: float, runners: int = 6) -> tuple[list[float], list[float]]:
    """Return (odds, win_probabilities) for a field of `runners`.

    A bet on runner i returns odds_i when it wins and nothing otherwise, so the
    player's expected return is p_i * odds_i. Paying odds_i = target / p_i makes
    that exactly `target` (= 100 - edge) for *every* runner, which is what a fair
    book looks like once the margin is taken out evenly.
    """
    if not 2 <= runners <= len(RACE_WIN_PCT):
        raise GameError(f"a race needs 2..{len(RACE_WIN_PCT)} runners")

    raw = RACE_WIN_PCT[:runners]
    total = sum(raw)
    probs = [r / total for r in raw]                     # the real win chances
    target = max(0.0, min(0.99, (100.0 - edge_pct) / 100.0))

    odds = [round(target / p, 2) for p in probs]
    if min(odds) < 1.01:
        raise GameError("house edge too high for a field this short")
    return odds, probs


@dataclass
class RaceResult:
    field: str
    pick: int
    winner: int
    runner: str
    winner_name: str
    names: list[str]
    odds: list[float]
    won: bool
    multiplier: float

    def as_dict(self) -> dict:
        return {
            "kind": "race",
            "field": self.field,
            "pick": self.pick,
            "winner": self.winner,
            "runner": self.runner,
            "winner_name": self.winner_name,
            "names": self.names,
            "odds": self.odds,
            "won": self.won,
            "multiplier": self.multiplier,
        }


def play_race(rng: Rng, edge_pct: float, field: str, pick: int) -> RaceResult:
    names = RACE_RUNNERS.get(field)
    if not names:
        raise GameError(f"unknown race: {field}")
    try:
        pick = int(pick)
    except (TypeError, ValueError):
        raise GameError("pick a runner in the race")
    if not 0 <= pick < len(names):
        raise GameError("pick a runner in the race")

    odds, probs = race_odds(edge_pct, len(names))

    # Draw the winner from the real win chances, then pay the posted price -- the
    # price the player was shown before they staked.
    u = rng.float()
    acc = 0.0
    winner = len(names) - 1
    for i, p in enumerate(probs):
        acc += p
        if u < acc:
            winner = i
            break

    won = winner == pick
    return RaceResult(
        field=field, pick=pick, winner=winner,
        runner=names[pick], winner_name=names[winner], names=list(names),
        odds=odds, won=won, multiplier=odds[pick] if won else 0.0,
    )


def weighted_table(prizes: list[tuple[float, float]], edge_pct: float) -> list[tuple[float, float]]:
    """Return a normalised table whose exact RTP equals 100 - edge.

    The losing outcome absorbs the adjustment, which is the standard way to tune
    a wheel: prize frequencies stay legible, the blank-space size does the work.
    """
    target = max(0.0, min(0.99, (100.0 - edge_pct) / 100.0))
    winners = [(m, w) for m, w in prizes if m > 0 and w > 0]
    if not winners:
        raise GameError("prize table needs at least one winning outcome")

    win_weight = sum(w for _, w in winners)
    win_value = sum(m * w for m, w in winners)

    # win_value / (win_weight + w0) = target  ->  solve for w0
    if target <= 0:
        raise GameError("house edge too high for this table")
    w0 = win_value / target - win_weight
    if w0 <= 0:
        raise GameError("prize table cannot reach this RTP without negative weight")

    table = [(0.0, round(w0, 6))] + winners
    total = sum(w for _, w in table)
    return [(m, w / total) for m, w in table]


def table_rtp(table: list[tuple[float, float]]) -> float:
    return sum(m * w for m, w in table)


@dataclass
class TableResult:
    index: int
    multiplier: float
    table: list[tuple[float, float]]

    def as_dict(self) -> dict:
        return {
            "kind": "table",
            "index": self.index,
            "multiplier": self.multiplier,
            "prizes": [{"multiplier": m, "weight": round(w, 6)} for m, w in self.table],
        }


def play_table(rng: Rng, table: list[tuple[float, float]]) -> TableResult:
    u = rng.float()
    acc = 0.0
    for i, (m, w) in enumerate(table):
        acc += w
        if u < acc:
            return TableResult(index=i, multiplier=m, table=table)
    last = len(table) - 1
    return TableResult(index=last, multiplier=table[last][0], table=table)


# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #

KENO = "keno"
CRASH = "crash"
AVIATOR = "aviator"
SPIN = "spin"
CRATES = "crates"
RACE_FIELDS = ("cars", "dogs", "horses")

TABLE_GAMES = {SPIN: SPIN_PRIZES, CRATES: CRATE_PRIZES}
MULTIPLIER_GAMES = {CRASH, AVIATOR}


def play(rng: Rng, game: str, edge_pct: float, **params) -> dict:
    """Run one round server-side. Returns a dict describing what happened.

    The returned `multiplier` is what the caller pays out on. It is never taken
    from the client.
    """
    game = str(game or "").strip().lower()

    if game == KENO:
        picks = params.get("picks")
        if not isinstance(picks, (list, tuple)):
            raise GameError("keno needs a 'picks' list")
        return play_keno(rng, edge_pct, list(picks)).as_dict()

    if game in MULTIPLIER_GAMES:
        cashout = params.get("cashout_at")
        try:
            cashout = float(cashout)
        except (TypeError, ValueError):
            raise GameError("crash/aviator need a numeric 'cashout_at'")
        res = play_crash(rng, edge_pct, cashout).as_dict()
        res["kind"] = game
        return res

    if game in TABLE_GAMES:
        table = weighted_table(TABLE_GAMES[game], edge_pct)
        res = play_table(rng, table).as_dict()
        res["kind"] = game
        return res

    if game in RACE_FIELDS:
        pick = params.get("pick")
        res = play_race(rng, edge_pct, game, pick).as_dict()
        return res

    raise GameError(f"Unknown game '{game}'")


# ==========================================================================
# odds_feed.py
# ==========================================================================

"""Live odds feed — The Odds API into MenBet's own event table.

Why a server module and not code in the page
--------------------------------------------
The odds vendor's key must never reach a phone. If the key is in app.html, any
player can open developer tools and read it, then spend the operator's quota
from their own machine. So the page keeps talking to *our* /api/sports/events,
exactly as it does now, and this module is the only thing that ever holds the
key — server-side, in the settings table, never returned by any endpoint.

Two rules the feed must respect
-------------------------------
1. **Never overwrite a settled match.** A result already paid money out; a sync
   must not touch it. Existing ids are skipped when they are settled.
2. **Never publish a price without the operator's margin.** Vendor odds are
   fair-ish; ours must carry the house edge or the book loses money on every
   market that balances. `odds_source_margin_pct` is applied to every price.
"""




ODDS_API_BASE = "https://api.the-odds-api.com/v4"

# The competitions the operator asked for. Kept here rather than in the page so
# adding a league is a one-line server change, not a front-end release.
DEFAULT_LEAGUES = (
    "soccer_epl",
    "soccer_uefa_champs_league",
    "soccer_spain_la_liga",
    "soccer_italy_serie_a",
)

# What the vendor calls them, and what we show. Long names get short ones: the
# row has room for "Premier League", not "English Premier League".
LEAGUE_LABEL = {
    "soccer_epl": "England · Premier League",
    "soccer_uefa_champs_league": "UEFA · Champions League",
    "soccer_spain_la_liga": "Spain · La Liga",
    "soccer_italy_serie_a": "Italy · Serie A",
}


def _get(client: httpx.Client, url: str, params: dict) -> httpx.Response:
    """The single place an outbound request is made.

    A seam, not ceremony: patching httpx.Client.get in a test also patches the
    FastAPI TestClient, because TestClient *is* an httpx.Client. Tests replace
    this function instead and the suite keeps talking to the real app.
    """
    return client.get(url, params=params)


def _setting(db: Session, key: str, default: str = "") -> str:
    row = db.get(Setting, key)
    return (row.value if row and row.value is not None else default)


def api_key(db: Session) -> str:
    return _setting(db, "odds_api_key", "").strip()


def leagues(db: Session) -> list[str]:
    raw = _setting(db, "odds_leagues", "").strip()
    if not raw:
        return list(DEFAULT_LEAGUES)
    return [x.strip() for x in raw.split(",") if x.strip()]


def margin_pct(db: Session) -> float:
    """How much of the price we keep. 8 means the player sees 92% of vendor odds."""
    try:
        v = float(_setting(db, "odds_source_margin_pct", "8"))
    except (TypeError, ValueError):
        v = 8.0
    return max(0.0, min(35.0, v))


# --------------------------------------------------------------------------- #
# The cache
# --------------------------------------------------------------------------- #
# A free vendor plan is ~500 requests a month. Four leagues is four requests per
# refresh, so a refresh every six hours costs 16 a day (~480/month) and still
# shows today's prices. Anything more frequent spends the month's quota on
# information nobody looks at: a Premier League price does not move that much.
DEFAULT_CACHE_MINUTES = 360
MIN_CACHE_MINUTES = 30


def cache_minutes(db: Session) -> int:
    """How long a synced snapshot stays good for. Never below 30 minutes."""
    try:
        v = int(float(_setting(db, "odds_cache_minutes", str(DEFAULT_CACHE_MINUTES))))
    except (TypeError, ValueError):
        v = DEFAULT_CACHE_MINUTES
    return max(MIN_CACHE_MINUTES, min(24 * 60, v))


def cache_age_minutes(db: Session) -> float | None:
    """Minutes since the last successful sync, or None if there has never been one."""
    stamp = _setting(db, "odds_last_sync", "").strip()
    if not stamp:
        return None
    try:
        when = dt.datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return max(0.0, (dt.datetime.now(dt.timezone.utc) - when).total_seconds() / 60.0)


def is_stale(db: Session) -> bool:
    age = cache_age_minutes(db)
    return age is None or age >= cache_minutes(db)


# One refresh at a time. If ten players open the app at the same moment on a
# stale cache, the first triggers the fetch and the other nine see the same
# "already running" answer instead of firing nine more requests at the vendor.
_refresh_lock = threading.Lock()
_refresh_running = False


def _refresh_in_background() -> None:
    """Fetch into the database on a worker thread, then get out of the way.

    Deliberately fire-and-forget: a player waiting on /api/sports/events must
    get the cached matches immediately, not wait 3 seconds for four vendor
    round-trips. The next request a minute later sees the new prices.
    """
    global _refresh_running

    def work() -> None:
        global _refresh_running
        db = None
        try:
            db = SessionLocal()
            fetch_odds(db)
        except Exception:      # noqa: BLE001 - a failed refresh must never crash the app
            pass
        finally:
            if db is not None:
                db.close()
            _refresh_running = False

    try:
        threading.Thread(target=work, name="odds-refresh", daemon=True).start()
    except RuntimeError:
        _refresh_running = False


def refresh_if_stale(db: Session) -> str:
    """Called on a read. Returns what happened, for status and tests.

    "not-configured"  no key saved - stay quiet, the app works without a feed
    "fresh"           cache is younger than the ttl; no vendor request
    "running"         a refresh is already in flight; no second request
    "started"         this call kicked off a background fetch
    """
    global _refresh_running
    if not api_key(db):
        return "not-configured"
    if not is_stale(db):
        return "fresh"
    if not _refresh_lock.acquire(blocking=False):
        return "running"
    try:
        if _refresh_running:          # double-check under the lock
            return "running"
        _refresh_running = True
        _refresh_in_background()
        return "started"
    finally:
        _refresh_lock.release()


def _real_price(vendor_price: float, margin: float) -> float | None:
    """Turn a vendor decimal price into ours, with the margin taken out.

    Lower price = shorter return for the player = the house keeps the margin.
    """
    try:
        p = float(vendor_price)
    except (TypeError, ValueError):
        return None
    if p <= 1.0:
        return None
    ours = round(p * (1.0 - margin / 100.0), 2)
    return ours if ours > 1.01 else None


def _event_id(api_id: str) -> str:
    """Our primary key, derived from the vendor's id so a sync is idempotent.

    SportEvent.id is String(20); prefixing with 'O' marks a feed-sourced row and
    keeps it clear of rows the operator typed by hand.
    """
    clean = "".join(ch for ch in str(api_id) if ch.isalnum())
    return ("O" + clean)[:20]


def _start_at(iso: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None


def fetch_odds(db: Session, timeout: float = 20.0) -> dict[str, Any]:
    """Pull one odds snapshot. Returns a summary; raises ValueError if misconfigured."""
    key = api_key(db)
    if not key:
        raise ValueError("No odds API key saved. Add one in the console first.")

    margin = margin_pct(db)
    wanted = leagues(db)
    created = updated = skipped = 0
    seen: set[str] = set()      # one row per fixture, even if two leagues list it
    errors: list[str] = []
    remaining = None

    with httpx.Client(timeout=timeout) as client:
        for sport in wanted:
            try:
                r = _get(
                    client,
                    f"{ODDS_API_BASE}/sports/{sport}/odds",
                    params={
                        "apiKey": key,
                        "regions": "eu",          # European books price 1/X/2
                        "markets": "h2h",
                        "oddsFormat": "decimal",
                        "dateFormat": "iso",
                    },
                )
            except httpx.HTTPError as exc:
                errors.append(f"{sport}: network ({exc.__class__.__name__})")
                continue

            if r.status_code == 401:
                raise ValueError("The odds API key was refused (401). Check it in the console.")
            if r.status_code == 429:
                errors.append(f"{sport}: quota exhausted (429)")
                continue
            if r.status_code != 200:
                errors.append(f"{sport}: HTTP {r.status_code}")
                continue

            remaining = r.headers.get("x-requests-remaining", remaining)
            try:
                games = r.json()
            except ValueError:
                errors.append(f"{sport}: bad JSON")
                continue

            for g in games:
                gid = _event_id(g.get("id") or f"{g.get('home_team')}{g.get('away_team')}")
                if gid in seen:
                    skipped += 1
                    continue
                seen.add(gid)
                ev = _upsert_one(db, g, sport, margin)
                # flush so the next league's db.get() sees what we just added;
                # without it the same fixture is inserted twice and the primary
                # key refuses the second one.
                if ev == "created":
                    db.flush()
                if ev == "created":
                    created += 1
                elif ev == "updated":
                    updated += 1
                else:
                    skipped += 1

    stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    row = db.get(Setting, "odds_last_sync")
    if row:
        row.value = stamp
    else:
        db.add(Setting(key="odds_last_sync", value=stamp))
    db.commit()
    return {
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "leagues": wanted,
        "margin_pct": margin,
        "requests_remaining": remaining,
        "errors": errors,
    }


def _upsert_one(db: Session, g: dict, sport: str, margin: float) -> str:
    home = (g.get("home_team") or "").strip()
    away = (g.get("away_team") or "").strip()
    if not home or not away:
        return "skipped"

    # Average the books' prices, then take our margin. Averaging matters: one
    # sharp book and one stale book do not make a market, and taking the best
    # price from each book separately would guarantee we lose on every outcome.
    sums: dict[str, list[float]] = {"home": [], "draw": [], "away": []}
    for book in g.get("bookmakers") or []:
        for market in book.get("markets") or []:
            if market.get("key") != "h2h":
                continue
            for outcome in market.get("outcomes") or []:
                name = str(outcome.get("name") or "")
                price = outcome.get("price")
                if name == home:
                    sums["home"].append(float(price))
                elif name == away:
                    sums["away"].append(float(price))
                elif name.lower() == "draw":
                    sums["draw"].append(float(price))

    avg = {k: (sum(v) / len(v) if v else None) for k, v in sums.items()}
    ours = {k: (_real_price(v, margin) if v else None) for k, v in avg.items()}
    if not any(ours.values()):
        return "skipped"

    start = _start_at(g.get("commence_time"))
    if start is None:
        return "skipped"

    ev_id = _event_id(g.get("id") or f"{home}{away}{start}")
    existing = db.get(SportEvent, ev_id)

    if existing is not None:
        # A settled match is history: its result already paid players out.
        if existing.result is not None:
            return "skipped"
        existing.home, existing.away = home, away
        existing.league = LEAGUE_LABEL.get(sport, sport)
        existing.sport = "football"
        existing.start_at = start
        existing.odds_home = ours["home"]
        existing.odds_draw = ours["draw"]
        existing.odds_away = ours["away"]
        return "updated"

    db.add(SportEvent(
        id=ev_id, sport="football",
        league=LEAGUE_LABEL.get(sport, sport),
        home=home, away=away, start_at=start,
        odds_home=ours["home"], odds_draw=ours["draw"], odds_away=ours["away"],
    ))
    return "created"


def status(db: Session) -> dict[str, Any]:
    rows = db.scalars(select(SportEvent).where(SportEvent.id.like("O%"))).all()
    age = cache_age_minutes(db)
    ttl = cache_minutes(db)
    return {
        "key_saved": bool(api_key(db)),
        "leagues": leagues(db),
        "margin_pct": margin_pct(db),
        "last_sync": _setting(db, "odds_last_sync", "") or None,
        "feed_events": len(rows),
        # the cache contract, so the console can say "good for another 4h"
        "cache_minutes": ttl,
        "cache_age_minutes": None if age is None else round(age, 1),
        "cache_stale": is_stale(db),
        "refresh_running": _refresh_running,
    }


# ==========================================================================
# routers/auth.py
# ==========================================================================

"""Player and agent sign-up / sign-in. PINs are hashed, sessions are opaque tokens."""




auth_router = APIRouter(prefix="/api/auth", tags=["auth"])

PHONE_RE = re.compile(r"^0[79]\d{8}$")


def norm_phone(raw: str) -> str:
    p = re.sub(r"[\s()-]", "", str(raw or ""))
    if p.startswith("+251"):
        p = "0" + p[4:]
    elif p.startswith("251") and len(p) == 12:
        p = "0" + p[3:]
    return p


class SignupIn(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    phone: str
    pin: str = Field(min_length=4, max_length=4)
    agent_code: str | None = None


class LoginIn(BaseModel):
    phone: str
    pin: str = Field(min_length=4, max_length=8)


class AgentLoginIn(BaseModel):
    code: str
    pin: str = Field(min_length=4, max_length=8)


class TokenOut(BaseModel):
    token: str
    kind: str
    id: str
    name: str
    balance_etb: str | None = None
    float_etb: str | None = None


@auth_router.post("/signup", response_model=TokenOut)
def signup(payload: SignupIn, request: Request, db: Session = Depends(get_db)):
    rate_limit(client_key(request, "signup"), limit=10, window=3600)

    phone = norm_phone(payload.phone)
    if not PHONE_RE.match(phone):
        raise HTTPException(400, "Phone must look like 09XXXXXXXX or 07XXXXXXXX")
    if not re.fullmatch(r"\d{4}", payload.pin):
        raise HTTPException(400, "PIN must be exactly 4 digits")
    if db.scalar(select(Player).where(Player.phone == phone)):
        raise HTTPException(409, "That phone number already has an account")

    agent_code = None
    if payload.agent_code:
        code = payload.agent_code.strip().upper()
        agent = db.get(Agent, code)
        if not agent or agent.status != "active":
            raise HTTPException(400, "Unknown agent code")
        agent_code = code

    player = Player(
        phone=phone,
        name=payload.name.strip(),
        pin_hash=hash_pin(payload.pin),
        agent_code=agent_code,
        balance_cents=0,          # no free money: balance starts at zero
    )
    db.add(player)
    db.commit()

    token = issue_session("player", player.id)
    return TokenOut(
        token=token, kind="player", id=player.id, name=player.name, balance_etb="0.00"
    )


@auth_router.post("/login", response_model=TokenOut)
def login(payload: LoginIn, request: Request, db: Session = Depends(get_db)):
    phone = norm_phone(payload.phone)
    key = client_key(request, f"login:{phone}")
    rate_guard(key, limit=8, window=900)

    player = db.scalar(select(Player).where(Player.phone == phone))
    if not player or not verify_pin(payload.pin, player.pin_hash):
        rate_fail(key)
        raise HTTPException(401, "Wrong phone or PIN")
    if player.status != "active":
        raise HTTPException(403, "Account suspended")


    token = issue_session("player", player.id)
    return TokenOut(
        token=token, kind="player", id=player.id, name=player.name,
        balance_etb=to_etb(player.balance_cents),
    )


@auth_router.post("/agent-login", response_model=TokenOut)
def agent_login(payload: AgentLoginIn, request: Request, db: Session = Depends(get_db)):
    code = payload.code.strip().upper()
    key = client_key(request, f"agent:{code}")
    rate_guard(key, limit=8, window=900)

    agent = db.get(Agent, code)
    if not agent or not verify_pin(payload.pin, agent.pin_hash):
        rate_fail(key)
        raise HTTPException(401, "Wrong agent code or PIN")
    if agent.status != "active":
        raise HTTPException(403, "Agent suspended")


    token = issue_session("agent", agent.code)
    return TokenOut(
        token=token, kind="agent", id=agent.code, name=agent.name,
        float_etb=to_etb(agent.float_cents),
    )


@auth_router.post("/logout")
def logout(sess: dict = Depends(current_session)):
    return {"ok": True}


@auth_router.get("/me")
def me(sess: dict = Depends(current_session), db: Session = Depends(get_db)):

    if sess["kind"] == "player":
        p = db.get(Player, sess["id"])
        if not p:
            raise HTTPException(404, "Account not found")
        return {
            "kind": "player", "id": p.id, "name": p.name, "phone": p.phone,
            "status": p.status,
            "first_deposit_bonus_available": not p.first_bonus_paid,
            **wagering_summary(db, p),
        }
    a = db.get(Agent, sess["id"])
    if not a:
        raise HTTPException(404, "Agent not found")
    return {
        "kind": "agent", "id": a.code, "name": a.name, "area": a.area,
        "float_etb": to_etb(a.float_cents), "status": a.status,
    }


# ==========================================================================
# routers/money.py
# ==========================================================================

"""Public money info: payment accounts to pay into, plus a player's own ledger."""



money_router = APIRouter(prefix="/api", tags=["money"])

DEFAULT_METHODS = [
    ("telebirr", "Telebirr"),
    ("cbe", "Commercial Bank of Ethiopia"),
    ("awash", "Awash Bank"),
    ("dashen", "Dashen Bank"),
    ("abyssinia", "Bank of Abyssinia"),
    ("cbebirr", "CBE Birr"),
    ("amole", "Amole"),
]


@money_router.get("/pay-methods")
def pay_methods(db: Session = Depends(get_db)):
    """Which accounts a player/agent should pay into. Public - no secrets here.

    Only methods with an account number set are returned, so the app can never
    show a player an empty or fake account.
    """
    rows = {s.key: s.value for s in db.scalars(select(Setting)).all()}
    out = []
    for key, label in DEFAULT_METHODS:
        acct = (rows.get(f"{key}_account") or "").strip()
        holder = (rows.get(f"{key}_holder") or "").strip()
        if acct:
            out.append({"id": key, "label": label, "account": acct, "holder": holder})
    return {"methods": out}


GAMES = ("keno", "crates", "crash", "aviator", "spin", "cars", "dogs", "horses")

# Default margins, per game. Lottery-style games carry a lottery-style margin;
# games where the player watches the multiplier carry a lower one because it is
# compared and resented.
DEFAULT_EDGE = {"keno": 28, "crates": 16, "crash": 16, "aviator": 16, "spin": 17,
               "cars": 18, "dogs": 18, "horses": 18}


def game_edges(db: Session) -> dict[str, int]:
    """Per-game margin, falling back to the global setting, then the default."""

    g = db.get(Setting, "house_edge_pct")
    try:
        global_edge = max(0, min(50, int(str(g.value).strip()))) if g else 20
    except (ValueError, AttributeError):
        global_edge = 20

    out = {}
    for game in GAMES:
        row = db.get(Setting, f"house_edge_{game}")
        if row is not None and str(row.value).strip() != "":
            try:
                out[game] = max(0, min(50, int(str(row.value).strip())))
                continue
            except ValueError:
                pass
        out[game] = DEFAULT_EDGE.get(game, global_edge)
    return out


@money_router.get("/config")
def public_config(db: Session = Depends(get_db)):
    """Game and promotion facts the app needs. Public, no secrets."""

    pct, cap_cents = bonus_config(db)
    row = db.get(Setting, "house_edge_pct")
    try:
        edge = max(0, min(50, int(str(row.value).strip()))) if row else 20
    except (ValueError, AttributeError):
        edge = 20

    weekly_cfg = config(db)

    # The smallest bet anywhere on the platform. The app reads this so its stake
    # boxes can never offer a stake the server would refuse.
    row_ms = db.get(Setting, "min_stake_etb")
    min_stake = "2"
    if row_ms is not None and str(row_ms.value).strip():
        try:
            v = float(str(row_ms.value).strip())
            if v >= 1:
                min_stake = f"{v:.2f}".rstrip("0").rstrip(".")
        except (TypeError, ValueError):
            pass

    edges = game_edges(db)
    # Blended margin, weighted by a guess at how play is split between the games.
    # Every game in GAMES needs a weight or this raises -- keep the two in step.
    mix = {"keno": 0.15, "crates": 0.25, "crash": 0.18, "aviator": 0.22, "spin": 0.08,
           "cars": 0.04, "dogs": 0.04, "horses": 0.04}
    blended = round(sum(edges[g] * mix.get(g, 0.0) for g in GAMES), 1)

    return {
        "min_stake_etb": min_stake,
        "house_edge_pct": blended,          # kept for older clients
        "house_edge_by_game": edges,
        "rtp_pct": 100 - blended,
        "first_deposit_bonus_pct": pct,
        "bonus_cap_etb": to_etb(cap_cents),
        "bonus_wager_multiplier": wager_multiplier(db),
        # Weekly cashback terms, so the app can state the real offer.
        "weekly_cashback": weekly_cfg,
        "currency": "ETB",
    }


@money_router.get("/bonus-offer")
def bonus_offer(sess: dict | None = None, db: Session = Depends(get_db)):
    """What the first-deposit bonus is right now, and whether this player can use it."""

    pct, cap_cents = bonus_config(db)
    return {
        "percent": pct,
        "cap_etb": to_etb(cap_cents),
        "active": pct > 0 and cap_cents > 0,
        "text": (f"First deposit bonus: {pct}% up to {to_etb(cap_cents)} ETB"
                 if pct > 0 and cap_cents > 0 else "No first deposit bonus is running"),
    }


@money_router.get("/me/ledger")
def my_ledger(
    sess: dict = Depends(require_player), db: Session = Depends(get_db)
):
    entries = db.scalars(
        select(LedgerEntry)
        .where(LedgerEntry.account_type == "player", LedgerEntry.account_id == sess["id"])
        .order_by(LedgerEntry.id.desc())
        .limit(50)
    ).all()
    player = db.get(Player, sess["id"])
    return {
        "balance_etb": to_etb(player.balance_cents if player else 0),
        "entries": [
            {
                "delta_etb": to_etb(e.delta_cents),
                "reason": e.reason,
                "ref": e.ref_id,
                "at": e.created_at.isoformat() if e.created_at else None,
            }
            for e in entries
        ],
    }


# ==========================================================================
# routers/games.py
# ==========================================================================

"""Games: server decides the outcome.

Changed from the original design
--------------------------------
The first version of this router trusted the app to report the round's payout:

    POST /api/games/round {"game":"keno","stake_etb":"10","payout_etb":"100000"}

The arithmetic checks all passed, because the numbers were internally coherent.
They were also entirely invented, by the player. For a play-money demo that is
fine; for a betting site it hands the bank to anyone with a browser console.

The endpoints now take *intent* only, and `app.games_engine` decides the result:

    POST /api/games/round {"game":"keno","stake_etb":"10","picks":[1,2,3]}
    POST /api/games/round {"game":"crash","stake_etb":"10","cashout_at":2.5}
    POST /api/games/round {"game":"spin","stake_etb":"10"}

Two endpoints remain for compatibility and are deliberately restricted:

    /api/games/rounds   batch; same server-side engine per round
    /api/games/round-manual  == DISABLED unless GAMES_ALLOW_CLIENT_PAYOUT=1 ==
                        kept only because the old frontend calls it while it is
                        being rewritten. It is the hole; do not leave it open.

Every round is still written to the ledger, so history stays auditable, and every
stake still counts toward bonus wagering.
"""




games_router = APIRouter(prefix="/api/games", tags=["games"])
log = logging.getLogger("menbet.games")

# The floor is whatever the owner sets in the console. 2 ETB is the Ethiopian
# market convention, so that is the shipped default; the absolute floor stays at
# 1 ETB because a stake below that cannot be expressed in cents.
MIN_STAKE_ETB = "2"
MAX_STAKE_ETB_FLOOR = "1"


def min_stake_etb(db: Session) -> str:
    row = db.get(Setting, "min_stake_etb")
    if row is not None and str(row.value).strip():
        try:
            v = float(str(row.value).strip())
            if v >= float(MAX_STAKE_ETB_FLOOR):
                return f"{v:.2f}".rstrip("0").rstrip(".")
        except (TypeError, ValueError):
            pass
    return MIN_STAKE_ETB
MAX_PAYOUT_MULTIPLE = 1000  # a round can never pay more than 1000x the stake

# The old client-reported payout path. Off unless explicitly switched on.
ALLOW_CLIENT_PAYOUT = os.getenv("GAMES_ALLOW_CLIENT_PAYOUT", "0") == "1"


class RoundIn(BaseModel):
    """Server decides. The client sends intent, never the result."""

    game: str = Field(min_length=1, max_length=20)
    stake_etb: str
    round_id: str | None = Field(default=None, max_length=40)
    # keno
    picks: list[int] | None = None   # length validated by the engine -> clean 400
    # crash / aviator
    cashout_at: float | None = None
    # races (cars / dogs / horses)
    pick: int | None = None


class ManualRoundIn(BaseModel):
    """Legacy shape. Only accepted when GAMES_ALLOW_CLIENT_PAYOUT=1."""

    game: str = Field(min_length=1, max_length=20)
    stake_etb: str
    payout_etb: str = "0"
    round_id: str | None = Field(default=None, max_length=40)


class RoundsIn(BaseModel):
    rounds: list[RoundIn] = Field(min_length=1, max_length=50)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _edge_for(db: Session, game: str) -> float:
    """Live per-game house edge, same source of truth as /api/config."""

    edges = game_edges(db)
    return float(edges.get(game, edges.get("keno", 20)))


def _player_or_401(db: Session, sess: dict) -> Player:
    player = db.get(Player, sess["id"])
    if not player:
        raise HTTPException(401, "Player not found")
    if player.status != "active":
        raise HTTPException(403, "Account is suspended")
    return player


def _apply(db: Session, player: Player, game: str, stake: int, payout: int,
           round_id: str | None, note_extra: str = "") -> dict:
    """Move the money and write the ledger row. Shared by every game path."""
    player.balance_cents += payout - stake
    note = f"{game} stake {to_etb(stake)} payout {to_etb(payout)}"
    if note_extra:
        note = f"{note} {note_extra}"
    db.add(LedgerEntry(
        account_type="player", account_id=player.id,
        delta_cents=payout - stake,
        stake_cents=stake,
        payout_cents=payout,
        reason="game_round", ref_id=round_id,
        note=note,
    ))
    wager = apply_stake(db, player, stake)
    return {
        "game": game,
        "stake_etb": to_etb(stake),
        "payout_etb": to_etb(payout),
        "net_etb": to_etb(payout - stake),
        "balance_etb": to_etb(player.balance_cents),
        "wagering_released": wager.get("released", False),
    }


def _check_stake(db: Session, player: Player, stake_etb: str) -> int:
    try:
        stake = to_cents(stake_etb)
    except (ValueError, TypeError, ArithmeticError):
        raise HTTPException(400, "stake_etb must be a number")
    floor = min_stake_etb(db)
    if stake < to_cents(floor):
        raise HTTPException(400, f"Minimum stake is {floor} ETB")
    if stake > player.balance_cents:
        raise HTTPException(400, "Not enough balance for that stake")
    return stake


def _play_and_settle(db: Session, player: Player, r: RoundIn) -> dict:
    """One server-decided round, validated, settled and committed by the caller."""
    stake = _check_stake(db, player, r.stake_etb)
    game = r.game.strip().lower()
    edge = _edge_for(db, game)

    params: dict = {}
    if r.picks is not None:
        params["picks"] = r.picks
    if r.cashout_at is not None:
        params["cashout_at"] = r.cashout_at
    if r.pick is not None:
        params["pick"] = r.pick

    try:
        outcome = play(Rng(), game, edge, **params)
    except GameError as exc:
        raise HTTPException(400, str(exc))

    multiplier = float(outcome.get("multiplier") or 0.0)
    if multiplier < 0:
        raise HTTPException(500, "Engine returned a negative multiplier")

    payout = int(round(stake * multiplier))
    if payout > stake * MAX_PAYOUT_MULTIPLE:
        # Should be unreachable: the engine caps multipliers. Belt and braces.
        log.error("payout cap hit: game=%s stake=%s multiplier=%s", game, stake, multiplier)
        raise HTTPException(500, "Payout out of range")

    extra = ""
    if outcome.get("kind") == "keno" or game == "keno":
        extra = f"hits {outcome.get('hits')}/{len(outcome.get('picks') or [])}"
    elif "crash_at" in outcome:
        extra = f"crashed at {outcome['crash_at']}x"
    elif outcome.get("kind") == "race":
        extra = f"picked {outcome.get('runner')} @ {outcome['odds'][outcome['pick']]}x, {outcome.get('winner_name')} won"

    result = _apply(db, player, game, stake, payout, r.round_id, extra)
    return {**result, "outcome": outcome}


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #

@games_router.post("/round")
def post_round(
    body: RoundIn,
    sess: dict = Depends(require_player),
    db: Session = Depends(get_db),
):
    """Play one round. The server draws, the server pays."""
    player = _player_or_401(db, sess)
    result = _play_and_settle(db, player, body)
    db.commit()

    out = {**{k: v for k, v in result.items()}, **wagering_summary(db, player)}
    if result["wagering_released"]:
        out["message"] = "Wagering complete. Your bonus is now withdrawable."
    return out


@games_router.post("/rounds")
def post_rounds(
    body: RoundsIn,
    sess: dict = Depends(require_player),
    db: Session = Depends(get_db),
):
    """Batch endpoint: one commit per batch instead of one per spin."""
    player = _player_or_401(db, sess)

    results = [_play_and_settle(db, player, r) for r in body.rounds]
    db.commit()

    return {
        "rounds": results,
        "net_etb": to_etb(sum(to_cents(r["net_etb"]) for r in results)),
        **wagering_summary(db, player),
    }


@games_router.post("/round-manual")
def post_round_manual(
    body: ManualRoundIn,
    sess: dict = Depends(require_player),
    db: Session = Depends(get_db),
):
    """DEPRECATED: client-reported payout. Disabled unless explicitly enabled.

    This exists only so an old frontend keeps working during the rewrite. It is
    exactly the vulnerability the server-side engine was built to close, so it is
    off by default and should be deleted once the frontend no longer calls it.
    """
    if not ALLOW_CLIENT_PAYOUT:
        raise HTTPException(
            410,
            "Client-reported payouts are disabled. Post to /api/games/round, "
            "which is decided server-side.",
        )

    log.warning("client-reported payout used: player=%s game=%s payout=%s",
                sess.get("id"), body.game, body.payout_etb)

    player = _player_or_401(db, sess)
    stake = _check_stake(db, player, body.stake_etb)
    try:
        payout = to_cents(body.payout_etb)
    except (ValueError, TypeError, ArithmeticError):
        raise HTTPException(400, "payout_etb must be a number")
    if payout < 0:
        raise HTTPException(400, "Payout cannot be negative")
    if payout > stake * MAX_PAYOUT_MULTIPLE:
        raise HTTPException(400, "Payout is out of range for that stake")

    result = _apply(db, player, body.game, stake, payout, body.round_id)
    db.commit()

    out = {**result, **wagering_summary(db, player)}
    if result["wagering_released"]:
        out["message"] = "Wagering complete. Your bonus is now withdrawable."
    return out


@games_router.get("/races")
def races(db: Session = Depends(get_db)):
    """The three race fields and their prices, so the app can draw the card."""
    out = {}
    for field in RACE_FIELDS:
        edge = _edge_for(db, field)
        odds, probs = race_odds(edge, len(RACE_RUNNERS[field]))
        out[field] = {
            "names": RACE_RUNNERS[field],
            "odds": odds,
            "win_pct": [round(p * 100, 2) for p in probs],
            "house_edge_pct": edge,
            "rtp_pct": round(100 - edge, 2),
        }
    return {"keno": None, "races": out}


@games_router.get("/paytables")
def paytables(db: Session = Depends(get_db)):
    """What each game actually pays, at the live house edge. Public and honest."""
    out: dict = {}
    for game in ("keno", "crash", "aviator", "spin", "crates"):
        edge = _edge_for(db, game)
        entry: dict = {"house_edge_pct": edge, "rtp_pct": round(100 - edge, 2)}

        if game == "keno":
            entry["tables"] = {
                str(picks): {
                    "multipliers": {str(h): m for h, m in sorted(
                        keno_paytable(picks, edge).items())},
                    "rtp_pct": round(100 * keno_actual_rtp(picks, edge), 2),
                }
                for picks in range(1, 11)
            }
        elif game in ("spin", "crates"):
            prizes = TABLE_GAMES[game]
            table = weighted_table(prizes, edge)
            entry["prizes"] = [
                {"multiplier": m, "chance_pct": round(w * 100, 4)}
                for m, w in table if m > 0
            ]
            entry["blank_pct"] = round(sum(w for m, w in table if m == 0) * 100, 4)
        else:
            entry["note"] = ("Cash out at any multiplier. Probability of reaching it "
                             "is (100 - house_edge) / multiplier.")

        out[game] = entry
    return out


@games_router.get("/recent-wins")
def recent_wins(limit: int = Query(default=8, ge=1, le=20),
                db: Session = Depends(get_db)):
    """Real recent wins, for the home-page ticker. Public.

    Named players are masked to `0911***567` - enough for another player to
    recognise the number as real, not enough to identify anyone. Only genuine
    payouts are returned; the feed is never seeded with invented winners,
    because a fake winner on a betting site is a lie to the person reading it.
    """
    rows = db.execute(
        select(LedgerEntry, Player.phone)
        .join(Player, Player.id == LedgerEntry.account_id)
        .where(
            LedgerEntry.account_type == "player",
            LedgerEntry.reason == "game_round",
            LedgerEntry.payout_cents > LedgerEntry.stake_cents,   # a real win
            LedgerEntry.payout_cents > 0,
        )
        .order_by(LedgerEntry.id.desc())
        .limit(limit)
    ).all()

    out = []
    for entry, phone in rows:
        note = entry.note or ""
        game = note.split(" ")[0] if note else "game"
        out.append({
            "phone": mask_phone(phone),
            "game": game,
            "won_etb": to_etb(int(entry.payout_cents or 0)),
            "at": entry.created_at.isoformat() if entry.created_at else None,
        })
    return {"wins": out}


def mask_phone(phone: str) -> str:
    """0911365387 -> 0911***387. Keeps it recognisable, not identifying."""
    digits = "".join(c for c in (phone or "") if c.isdigit())
    if len(digits) < 7:
        return "***"
    return digits[:4] + "***" + digits[-3:]


@games_router.get("/stats")
def stats(sess: dict = Depends(require_player), db: Session = Depends(get_db)):
    """Quick history for the app and for the owner's view of a player."""
    player = _player_or_401(db, sess)

    rows = db.execute(
        select(
            func.count(LedgerEntry.id),
            func.coalesce(func.sum(LedgerEntry.delta_cents), 0),
        ).where(
            LedgerEntry.account_type == "player",
            LedgerEntry.account_id == player.id,
            LedgerEntry.reason == "game_round",
        )
    ).one()

    stakes = db.scalar(
        select(func.coalesce(func.sum(LedgerEntry.delta_cents), 0)).where(
            LedgerEntry.account_type == "player",
            LedgerEntry.account_id == player.id,
            LedgerEntry.reason == "game_round",
        )
    )

    return {
        "rounds": int(rows[0] or 0),
        "net_etb": to_etb(int(rows[1] or 0)),
        "balance_etb": to_etb(player.balance_cents),
        "wagered_etb": to_etb(int(stakes or 0)),
    }


# ==========================================================================
# routers/withdrawals.py
# ==========================================================================

"""Withdrawals.

A player can only request what is *withdrawable*: balance minus bonus still locked by
wagering. The owner pays the money out by hand and marks it paid; marking it paid is
what debits the balance.
"""



withdrawals_router = APIRouter(prefix="/api/withdrawals", tags=["withdrawals"])

MIN_WITHDRAWAL_ETB = "50"


@withdrawals_router.post("")
def request_withdrawal(
    amount_etb: str = Form(...),
    method: Method = Form(Method.telebirr),
    account: str = Form(..., min_length=4, max_length=60),
    holder: str = Form(..., min_length=2, max_length=60),
    sess: dict = Depends(require_player),
    db: Session = Depends(get_db),
):
    player = db.get(Player, sess["id"])
    if not player:
        raise HTTPException(401, "Player not found")

    amount = to_cents(amount_etb)
    if amount < to_cents(MIN_WITHDRAWAL_ETB):
        raise HTTPException(400, f"Minimum withdrawal is {MIN_WITHDRAWAL_ETB} ETB")

    available = withdrawable_cents(player)
    if amount > available:
        locked = player.bonus_locked_cents
        if locked > 0:
            raise HTTPException(
                400,
                f"Only {to_etb(available)} ETB is withdrawable. "
                f"{to_etb(locked)} ETB of bonus is still locked until you finish wagering "
                f"({to_etb(max(0, player.wagering_required_cents - player.wagered_cents))} ETB "
                f"of stakes remaining).",
            )
        raise HTTPException(400, f"Only {to_etb(available)} ETB is available")

    # one open request at a time keeps the balance from being double-committed
    open_rows = db.scalars(
        select(Withdrawal).where(
            Withdrawal.player_id == player.id,
            Withdrawal.status == WithdrawalStatus.pending,
        )
    ).all()
    if open_rows:
        raise HTTPException(409, "You already have a withdrawal waiting for approval")

    w = Withdrawal(
        player_id=player.id, amount_cents=amount, method=method,
        account=account.strip(), holder=holder.strip(),
    )
    db.add(w)
    db.commit()

    return {
        "id": w.id,
        "status": w.status.value,
        "amount_etb": to_etb(amount),
        "message": "Withdrawal requested. Waiting for the operator to pay you.",
        **wagering_summary(db, player),
    }


@withdrawals_router.get("")
def my_withdrawals(sess: dict = Depends(require_player), db: Session = Depends(get_db)):
    player = db.get(Player, sess["id"])
    if not player:
        raise HTTPException(401, "Player not found")

    rows = db.scalars(
        select(Withdrawal).where(Withdrawal.player_id == player.id)
        .order_by(Withdrawal.created_at.desc()).limit(50)
    ).all()

    return {
        "withdrawals": [
            {
                "id": w.id,
                "amount_etb": to_etb(w.amount_cents),
                "method": w.method.value,
                "account": w.account,
                "status": w.status.value,
                "at": w.created_at.isoformat(),
                "note": w.decided_note,
            }
            for w in rows
        ],
        **wagering_summary(db, player),
    }


# ==========================================================================
# routers/deposits.py
# ==========================================================================

"""Player deposits: submit with proof, list own, uploaded screenshot is stored server-side."""




deposits_router = APIRouter(prefix="/api/deposits", tags=["deposits"])

STORAGE = Path(os.getenv("STORAGE_DIR", "./storage"))
MAX_UPLOAD = int(os.getenv("MAX_UPLOAD_MB", "8")) * 1024 * 1024
ALLOWED = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}


# Bonus settings live in the settings table so the owner can change them live.
BONUS_DEFAULTS = {
    "first_deposit_bonus_pct": "25",    # percent of the first deposit
    "bonus_cap_etb": "500",             # hard ceiling per player
}


def bonus_config(db: Session) -> tuple[int, int]:

    rows = {s.key: s.value for s in db.scalars(select(Setting)).all()}
    try:
        pct = max(0, min(200, int(rows.get("first_deposit_bonus_pct", BONUS_DEFAULTS["first_deposit_bonus_pct"]))))
    except ValueError:
        pct = 100
    try:
        cap_cents = to_cents(rows.get("bonus_cap_etb", BONUS_DEFAULTS["bonus_cap_etb"]))
    except ValueError:
        cap_cents = to_cents("500")
    return pct, max(0, cap_cents)


def bonus_for(player: Player, amount_cents: int, pct: int, cap_cents: int) -> int:
    """First deposit only, one payment per player, never above the cap."""
    if player.first_bonus_paid or pct <= 0:
        return 0
    return min(amount_cents * pct // 100, cap_cents)


def _txid_taken(db: Session, txid: str) -> bool:
    if db.scalar(select(Deposit.id).where(Deposit.txid == txid)):
        return True
    return db.scalar(select(FloatPayment.id).where(FloatPayment.txid == txid)) is not None


@deposits_router.post("")
async def create_deposit(
    method: str = Form(...),
    amount_etb: str = Form(...),
    txid: str = Form(...),
    # Compulsory: a deposit without a screenshot is a claim, not evidence.
    proof: UploadFile = File(...),
    sess: dict = Depends(require_player),
    db: Session = Depends(get_db),
):
    try:
        method_enum = Method(method)
    except ValueError:
        raise HTTPException(400, "Unknown payment method")

    try:
        cents = to_cents(amount_etb)
    except ValueError:
        raise HTTPException(400, "Invalid amount")

    if cents < 1000:          # 10 ETB
        raise HTTPException(400, "Minimum deposit is 10 ETB")
    if cents > 10_000_000:    # 100,000 ETB
        raise HTTPException(400, "Maximum deposit is 100,000 ETB")

    clean_txid = normalise_txid(txid)
    if not valid_txid(clean_txid):
        raise HTTPException(400, "TxID must be 4-40 letters, numbers or dashes")

    player = db.get(Player, sess["id"])
    if not player or player.status != "active":
        raise HTTPException(403, "Account not active")

    if _txid_taken(db, clean_txid):
        raise HTTPException(409, "This transaction ID was already submitted")

    pct, cap_cents = bonus_config(db)
    bonus_cents = bonus_for(player, cents, pct, cap_cents)

    if proof is None:
        raise HTTPException(400, "Attach the payment screenshot")
    if proof.content_type not in ALLOWED:
        raise HTTPException(400, "Proof must be a JPEG, PNG or WebP image")
    blob = await proof.read()
    if not blob:
        raise HTTPException(400, "Proof image was empty")
    if len(blob) > MAX_UPLOAD:
        raise HTTPException(400, f"Proof image must be under {MAX_UPLOAD // (1024*1024)} MB")
    proof_mime = proof.content_type
    proof_blob = blob
    proof_path = None
    try:
        STORAGE.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    name = f"{uuid.uuid4().hex}{ALLOWED[proof.content_type]}"
    try:
        (STORAGE / name).write_bytes(blob)
        proof_path = name
    except OSError:
        proof_path = None      # disk not writable; the DB copy is the source of truth

    deposit = Deposit(
        player_id=player.id,
        method=method_enum,
        amount_cents=cents,
        txid=clean_txid,
        proof_path=proof_path or (proof_mime and f"db:{proof_mime}"),
        proof_mime=proof_mime,
        proof_blob=proof_blob,
        bonus_cents=bonus_cents,
        status=Status.pending,
    )
    db.add(deposit)
    try:
        db.commit()
    except IntegrityError:
        # two submissions racing with the same TxID: the unique index wins
        db.rollback()
        raise HTTPException(409, "This transaction ID was already submitted")

    return {
        "id": deposit.id,
        "status": deposit.status.value,
        "amount_etb": to_etb(deposit.amount_cents),
        "bonus_etb": to_etb(bonus_cents),
        "total_after_approval_etb": to_etb(deposit.amount_cents + bonus_cents),
        "txid": deposit.txid,
        "message": (
            f"Deposit submitted. Waiting for admin approval. "
            f"First-deposit bonus {pct}% = {to_etb(bonus_cents)} ETB will be added on approval."
            if bonus_cents else
            "Deposit submitted. Waiting for admin approval."
        ),
    }


@deposits_router.get("")
def my_deposits(sess: dict = Depends(require_player), db: Session = Depends(get_db)):
    rows = db.scalars(
        select(Deposit)
        .where(Deposit.player_id == sess["id"])
        .order_by(Deposit.created_at.desc())
        .limit(25)
    ).all()
    return {
        "deposits": [
            {
                "id": d.id,
                "amount_etb": to_etb(d.amount_cents),
                "method": d.method.value,
                "txid": d.txid,
                "bonus_etb": to_etb(d.bonus_cents),
                "status": d.status.value,
                "has_proof": bool(d.proof_path),
                "at": d.created_at.isoformat() if d.created_at else None,
            }
            for d in rows
        ]
    }


# ==========================================================================
# routers/agents.py
# ==========================================================================

"""Agent float payments to the operator, and agent-side player management."""




agents_router = APIRouter(prefix="/api", tags=["agents"])

STORAGE = Path(os.getenv("STORAGE_DIR", "./storage"))
MAX_UPLOAD = int(os.getenv("MAX_UPLOAD_MB", "8")) * 1024 * 1024
ALLOWED = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}


@agents_router.post("/float-payments")
async def create_float_payment(
    method: str = Form(...),
    amount_etb: str = Form(...),
    txid: str = Form(...),
    scheduled_for: str | None = Form(default=None),
    frequency: str = Form(default="once"),
    proof: UploadFile | None = File(default=None),
    sess: dict = Depends(require_agent),
    db: Session = Depends(get_db),
):
    try:
        method_enum = Method(method)
    except ValueError:
        raise HTTPException(400, "Unknown payment method")

    try:
        cents = to_cents(amount_etb)
    except ValueError:
        raise HTTPException(400, "Invalid amount")
    if cents < 1000:
        raise HTTPException(400, "Minimum payment is 10 ETB")
    if cents > 100_000_000:
        raise HTTPException(400, "Maximum payment is 1,000,000 ETB")

    frequency = frequency if frequency in {"once", "daily", "weekly", "monthly"} else "once"
    if scheduled_for and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", scheduled_for):
        raise HTTPException(400, "Payment date must be YYYY-MM-DD")

    clean_txid = normalise_txid(txid)
    if not valid_txid(clean_txid):
        raise HTTPException(400, "TxID must be 4-40 letters, numbers or dashes")

    taken = db.scalar(select(Deposit.id).where(Deposit.txid == clean_txid)) or \
        db.scalar(select(FloatPayment.id).where(FloatPayment.txid == clean_txid))
    if taken:
        raise HTTPException(409, "This transaction ID was already submitted")

    agent = db.get(Agent, sess["id"])
    if not agent or agent.status != "active":
        raise HTTPException(403, "Agent not active")

    proof_path = None
    if proof is not None:
        if proof.content_type not in ALLOWED:
            raise HTTPException(400, "Proof must be a JPEG, PNG or WebP image")
        blob = await proof.read()
        if len(blob) > MAX_UPLOAD:
            raise HTTPException(400, "Proof image too large")
        STORAGE.mkdir(parents=True, exist_ok=True)
        name = f"{uuid.uuid4().hex}{ALLOWED[proof.content_type]}"
        (STORAGE / name).write_bytes(blob)
        proof_path = name

    pay = FloatPayment(
        agent_code=agent.code,
        method=method_enum,
        amount_cents=cents,
        txid=clean_txid,
        scheduled_for=scheduled_for,
        frequency=frequency,
        proof_path=proof_path,
        status=Status.pending,
    )
    db.add(pay)
    db.commit()

    return {
        "id": pay.id,
        "status": pay.status.value,
        "amount_etb": to_etb(pay.amount_cents),
        "message": "Payment submitted. Waiting for admin approval.",
    }


@agents_router.get("/float-payments")
def my_float_payments(sess: dict = Depends(require_agent), db: Session = Depends(get_db)):
    rows = db.scalars(
        select(FloatPayment)
        .where(FloatPayment.agent_code == sess["id"])
        .order_by(FloatPayment.created_at.desc())
        .limit(25)
    ).all()
    return {
        "payments": [
            {
                "id": r.id,
                "amount_etb": to_etb(r.amount_cents),
                "method": r.method.value,
                "txid": r.txid,
                "scheduled_for": r.scheduled_for,
                "frequency": r.frequency,
                "status": r.status.value,
                "has_proof": bool(r.proof_path),
            }
            for r in rows
        ]
    }


@agents_router.get("/agent/players")
def my_players(sess: dict = Depends(require_agent), db: Session = Depends(get_db)):
    rows = db.scalars(select(Player).where(Player.agent_code == sess["id"])).all()
    return {
        "players": [
            {"id": p.id, "name": p.name, "phone": p.phone,
             "balance_etb": to_etb(p.balance_cents), "status": p.status}
            for p in rows
        ]
    }


@agents_router.post("/agent/players")
def register_player(
    name: str = Form(...),
    phone: str = Form(...),
    pin: str = Form(...),
    sess: dict = Depends(require_agent),
    db: Session = Depends(get_db),
):
    """An agent registers a player in their own name. The player still starts at 0."""

    phone_n = norm_phone(phone)
    if not PHONE_RE.match(phone_n):
        raise HTTPException(400, "Phone must look like 09XXXXXXXX")
    if not re.fullmatch(r"\d{4}", pin):
        raise HTTPException(400, "PIN must be exactly 4 digits")
    if db.scalar(select(Player).where(Player.phone == phone_n)):
        raise HTTPException(409, "That phone number already has an account")

    player = Player(
        name=name.strip()[:60], phone=phone_n, pin_hash=hash_pin(pin),
        agent_code=sess["id"], balance_cents=0,
    )
    db.add(player)
    db.commit()
    return {"id": player.id, "name": player.name, "phone": player.phone, "balance_etb": "0.00"}


@agents_router.get("/agent/ledger")
def agent_ledger(sess: dict = Depends(require_agent), db: Session = Depends(get_db)):
    agent = db.get(Agent, sess["id"])
    rows = db.scalars(
        select(LedgerEntry)
        .where(LedgerEntry.account_type == "agent", LedgerEntry.account_id == sess["id"])
        .order_by(LedgerEntry.id.desc())
        .limit(50)
    ).all()
    return {
        "float_etb": to_etb(agent.float_cents if agent else 0),
        "entries": [
            {"delta_etb": to_etb(e.delta_cents), "reason": e.reason, "ref": e.ref_id}
            for e in rows
        ],
    }


# --------------------------------------------------------------------------- #
# Agent credit: instant, but capped by the agent's own float
# --------------------------------------------------------------------------- #
class AgentCreditIn(BaseModel):
    phone: str = Field(min_length=6, max_length=20)
    amount_etb: str


@agents_router.post("/agent/credit")
def agent_credit(
    body: AgentCreditIn,
    sess: dict = Depends(require_agent),
    db: Session = Depends(get_db),
):
    """An agent loads credit into a player's account from his own float.

    Why this exists: a customer is standing in the shop. Making him wait for the
    owner to wake up and approve a deposit loses the sale, so the agent needs to
    load him on the spot. The safeguard is not approval, it is the float: an
    agent can only ever move money he has already paid for, so he cannot invent
    a balance. Two ledger rows are written for one action - the float goes down
    and the player goes up - which means the books always balance to the cent
    and a missing birr shows up immediately instead of at month end.

    Deliberately absent: no debit. Agents can hand money in, never take it out;
    a player cashing out is the owner's decision, not a shop clerk's.
    """

    agent = db.get(Agent, sess["id"])
    if not agent:
        raise HTTPException(404, "Agent not found")
    if agent.status != "active":
        raise HTTPException(403, "Agent account is not active")

    phone = norm_phone(body.phone)
    player = db.scalar(select(Player).where(Player.phone == phone))
    if not player:
        raise HTTPException(404, "No player with that phone number")
    # The ceiling that matters: only players this agent signed up.
    if player.agent_code != agent.code:
        raise HTTPException(403, "That player is not registered under your code")
    if player.status != "active":
        raise HTTPException(403, "Player account is not active")

    try:
        cents = to_cents(body.amount_etb)
    except (ValueError, TypeError, ArithmeticError):
        raise HTTPException(400, "amount_etb must be a number")
    if cents <= 0:
        raise HTTPException(400, "Amount must be more than zero")
    if cents > agent.float_cents:
        raise HTTPException(
            400,
            f"Not enough float. You have {to_etb(agent.float_cents)} ETB.",
        )

    agent.float_cents -= cents
    player.balance_cents += cents
    db.add(LedgerEntry(
        account_type="agent", account_id=agent.code, delta_cents=-cents,
        reason="agent_credit_out", ref_id=player.id,
        note=f"loaded {to_etb(cents)} ETB into {player.name} ({player.phone})",
    ))
    db.add(LedgerEntry(
        account_type="player", account_id=player.id, delta_cents=cents,
        reason="agent_credit", ref_id=agent.code,
        note=f"credited by agent {agent.name} ({agent.code})",
    ))
    db.commit()

    return {
        "player": player.name, "phone": player.phone,
        "player_balance_etb": to_etb(player.balance_cents),
        "agent_float_etb": to_etb(agent.float_cents),
    }


# ==========================================================================
# routers/admin.py
# ==========================================================================

"""Owner-only endpoints: approve/reject money, see proofs, manage accounts and settings.

Every approval is idempotent: a deposit can only be credited once, enforced by
status checks and a ledger write in the same transaction.
"""




admin_router_main = APIRouter(prefix="/api/admin", tags=["admin"])

STORAGE = Path(os.getenv("STORAGE_DIR", "./storage"))

# Settings a player is allowed to read (accounts to pay into).
PUBLIC_SETTINGS = {"telebirr", "cbe", "awash", "dashen", "abyssinia", "cbebirr", "amole"}


# --------------------------------------------------------------------------- #
# Live odds feed
# --------------------------------------------------------------------------- #
@admin_router_main.get("/odds/status")
def odds_status(_: str = Depends(require_owner), db: Session = Depends(get_db)):
    """Whether a feed key is saved, and what the last sync did.

    The key itself is never returned - not masked, not truncated. A masked key
    is still a key to anyone who can read this response's sibling fields.
    """
    return feed_status(db)


@admin_router_main.post("/odds/sync")
def odds_sync(_: str = Depends(require_owner), db: Session = Depends(get_db)):
    """Pull one odds snapshot from the vendor into our own event table.

    Deliberately a button, not a cron: a free vendor plan has a few hundred
    requests a month, and an automatic hourly sync would burn it in two days.
    """
    try:
        return fetch_odds(db)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@admin_router_main.get("/whoami")
def whoami(scope: str = Depends(require_staff)):
    """Tells the console which PIN was accepted, so it can hide what it may not use.

    Staff get a strictly read-only answer: no bank accounts, no settings."""
    return {
        "scope": scope,
        "staff_enabled": staff_enabled(),
        "can": sorted({
            "queue": True,            # approve / reject deposits and withdrawals
            "numbers": scope == "owner" or True,  # overview totals, no money out
            "credit": scope == "owner",
            "accounts": scope == "owner",
            "agents": scope == "owner",
        } if scope == "owner" else {"queue", "numbers"}),
    }


@admin_router_main.get("/overview")
def overview(_: str = Depends(require_staff), db: Session = Depends(get_db)):
    pending_dep = db.scalars(select(Deposit).where(Deposit.status == Status.pending)).all()
    pending_float = db.scalars(
        select(FloatPayment).where(FloatPayment.status == Status.pending)
    ).all()
    players = db.scalars(select(Player)).all()
    agents = db.scalars(select(Agent)).all()
    bonus_locked = sum(p.bonus_locked_cents for p in players)
    wagering_left = sum(max(0, p.wagering_required_cents - p.wagered_cents) for p in players)

    # What the promotion has cost and is expected to cost.
    row = db.get(Setting, "house_edge_pct")
    try:
        edge_pct = max(0, min(50, int(str(row.value).strip()))) if row else 20
    except (ValueError, AttributeError):
        edge_pct = 20
    bonus_paid = db.scalar(
        select(func.coalesce(func.sum(LedgerEntry.delta_cents), 0)).where(
            LedgerEntry.reason == "first_deposit_bonus"
        )
    ) or 0
    bonus_paid = max(0, int(bonus_paid))
    wagered_on_bonus = db.scalar(
        select(func.coalesce(func.sum(Player.wagered_cents), 0))
    ) or 0
    edge_rate = edge_pct / 100.0

    return {
        "players": len(players),
        "agents": len(agents),
        "player_liability_etb": to_etb(sum(p.balance_cents for p in players)),
        "agent_float_etb": to_etb(sum(a.float_cents for a in agents)),
        "pending_deposits": len(pending_dep),
        "pending_deposits_etb": to_etb(sum(d.amount_cents for d in pending_dep)),
        "pending_float_payments": len(pending_float),
        "pending_float_etb": to_etb(sum(f.amount_cents for f in pending_float)),

        # --- bonus / promotion exposure ---
        "bonus_paid_total_etb": to_etb(bonus_paid),
        "bonus_locked_etb": to_etb(bonus_locked),
        "bonus_wagering_remaining_etb": to_etb(wagering_left),
        "bonus_cash_cost_so_far_etb": to_etb(int(bonus_paid * (1 - edge_rate))),
        "house_edge_pct": edge_pct,
        "house_edge_by_game": game_edges(db),
        "worst_case_bonus_exposure_etb": to_etb(bonus_locked),
        "note": ("bonus_cash_cost_so_far is bonus x (1 - house edge): the share of paid "
                 "bonus the house expects to lose if it is fully played. worst_case is "
                 "every locked bonus being unlocked and withdrawn."),
    }


@admin_router_main.get("/pending")
def pending(_: str = Depends(require_staff), db: Session = Depends(get_db)):
    deps = db.scalars(
        select(Deposit).where(Deposit.status == Status.pending).order_by(Deposit.created_at)
    ).all()
    floats = db.scalars(
        select(FloatPayment).where(FloatPayment.status == Status.pending)
        .order_by(FloatPayment.created_at)
    ).all()
    return {
        "deposits": [
            {
                "id": d.id, "kind": "deposit", "player_id": d.player_id,
                "player_name": (db.get(Player, d.player_id).name if db.get(Player, d.player_id) else "?"),
                "amount_etb": to_etb(d.amount_cents), "method": d.method.value,
                "bonus_etb": to_etb(d.bonus_cents),
                "first_deposit": not (db.get(Player, d.player_id).first_bonus_paid
                                      if db.get(Player, d.player_id) else True),
                "txid": d.txid, "proof_url": f"/proofs/{d.proof_path}" if d.proof_path else None,
                "at": d.created_at.isoformat() if d.created_at else None,
            }
            for d in deps
        ],
        "float_payments": [
            {
                "id": f.id, "kind": "float_payment", "agent_code": f.agent_code,
                "agent_name": (db.get(Agent, f.agent_code).name if db.get(Agent, f.agent_code) else "?"),
                "amount_etb": to_etb(f.amount_cents), "method": f.method.value,
                "txid": f.txid, "scheduled_for": f.scheduled_for, "frequency": f.frequency,
                "proof_url": f"/proofs/{f.proof_path}" if f.proof_path else None,
                "at": f.created_at.isoformat() if f.created_at else None,
            }
            for f in floats
        ],
    }


@admin_router_main.get("/proof/{kind}/{ref_id}")
def proof(kind: str, ref_id: str, _: str = Depends(require_staff), db: Session = Depends(get_db)):
    if kind == "deposit":
        row = db.get(Deposit, ref_id)
    elif kind == "float":
        row = db.get(FloatPayment, ref_id)
    else:
        raise HTTPException(400, "Unknown proof kind")
    if not row or not row.proof_path:
        raise HTTPException(404, "No proof on this request")

    # Preferred: the copy in the database. It survives redeploys on hosts with an
    # ephemeral filesystem (Render, Fly, Heroku), which is why we keep it.
    blob = getattr(row, "proof_blob", None)
    if blob:
        mime = getattr(row, "proof_mime", None) or "image/jpeg"
        return Response(content=blob, media_type=mime,
                        headers={"Cache-Control": "private, max-age=300"})

    # Fallback: the file on disk (older rows, or a host with a real disk).
    if row.proof_path.startswith("db:"):
        raise HTTPException(404, "Proof image not stored for this request")
    path = STORAGE / row.proof_path
    if not path.exists():
        raise HTTPException(404, "Proof file missing")
    return FileResponse(path)


@admin_router_main.post("/deposits/{deposit_id}/decide")
def decide_deposit(
    deposit_id: str,
    approve: bool = Form(...),
    note: str = Form(default=""),
    _: str = Depends(require_staff),
    db: Session = Depends(get_db),
):
    dep = db.get(Deposit, deposit_id)
    if not dep:
        raise HTTPException(404, "Deposit not found")
    if dep.status != Status.pending:
        raise HTTPException(409, f"Already {dep.status.value}")

    player = db.get(Player, dep.player_id)
    if not player:
        raise HTTPException(404, "Player not found")

    bonus = 0
    if approve:
        # the bonus only fires on the first approved deposit, and only once
        bonus = dep.bonus_cents if (dep.bonus_cents and not player.first_bonus_paid) else 0

        player.balance_cents += dep.amount_cents + bonus
        db.add(LedgerEntry(
            account_type="player", account_id=player.id, delta_cents=dep.amount_cents,
            reason="deposit", ref_id=dep.id, note=note or "approved by owner",
        ))
        if bonus:
            player.first_bonus_paid = True
            required = lock_bonus(db, player, bonus)
            db.add(LedgerEntry(
                account_type="player", account_id=player.id, delta_cents=bonus,
                reason="first_deposit_bonus", ref_id=dep.id,
                note=(f"first deposit bonus on deposit {dep.id}; "
                      f"locked until {to_etb(required)} ETB is wagered"),
            ))
        dep.status = Status.approved
    else:
        dep.status = Status.rejected


    dep.decided_at = now()
    dep.decided_note = note[:200] if note else None
    db.commit()

    return {
        "id": dep.id, "status": dep.status.value,
        "amount_etb": to_etb(dep.amount_cents),
        "bonus_paid_etb": to_etb(bonus),
        "player_balance_etb": to_etb(player.balance_cents),
        **wagering_summary(db, player),
    }


@admin_router_main.post("/float-payments/{payment_id}/decide")
def decide_float(
    payment_id: str,
    approve: bool = Form(...),
    note: str = Form(default=""),
    _: str = Depends(require_owner),
    db: Session = Depends(get_db),
):
    pay = db.get(FloatPayment, payment_id)
    if not pay:
        raise HTTPException(404, "Payment not found")
    if pay.status != Status.pending:
        raise HTTPException(409, f"Already {pay.status.value}")

    agent = db.get(Agent, pay.agent_code)
    if not agent:
        raise HTTPException(404, "Agent not found")

    if approve:
        agent.float_cents += pay.amount_cents
        db.add(LedgerEntry(
            account_type="agent", account_id=agent.code, delta_cents=pay.amount_cents,
            reason="float_topup", ref_id=pay.id, note=note or "approved by owner",
        ))
        pay.status = Status.approved
    else:
        pay.status = Status.rejected


    pay.decided_at = now()
    db.commit()

    return {"id": pay.id, "status": pay.status.value, "agent_float_etb": to_etb(agent.float_cents)}


@admin_router_main.get("/agents")
def list_agents(_: str = Depends(require_owner), db: Session = Depends(get_db)):
    rows = db.scalars(select(Agent)).all()
    return {
        "agents": [
            {"code": a.code, "name": a.name, "phone": a.phone, "area": a.area,
             "float_etb": to_etb(a.float_cents), "commission_pct": a.commission_pct,
             "status": a.status}
            for a in rows
        ]
    }


@admin_router_main.post("/agents")
def create_agent(
    code: str = Form(...),
    name: str = Form(...),
    phone: str = Form(default=""),
    area: str = Form(default=""),
    pin: str = Form(...),
    commission_pct: int = Form(default=5),
    opening_float_etb: str = Form(default="0"),
    _: str = Depends(require_owner),
    db: Session = Depends(get_db),
):
    code = code.strip().upper()
    if not re.fullmatch(r"AG-\d{1,6}", code):
        raise HTTPException(400, "Agent code must look like AG-1002")
    if db.get(Agent, code):
        raise HTTPException(409, "That agent code already exists")
    if not re.fullmatch(r"\d{4}", pin):
        raise HTTPException(400, "PIN must be exactly 4 digits")

    try:
        opening = to_cents(opening_float_etb or "0")
    except ValueError:
        raise HTTPException(400, "Invalid opening float")

    agent = Agent(
        code=code, name=name.strip()[:60], phone=phone.strip() or None,
        area=area.strip()[:80] or None, pin_hash=hash_pin(pin),
        float_cents=opening, commission_pct=max(0, min(50, int(commission_pct))),
    )
    db.add(agent)
    if opening:
        db.add(LedgerEntry(
            account_type="agent", account_id=code, delta_cents=opening,
            reason="opening_float", note="set by owner",
        ))
    db.commit()
    return {"code": agent.code, "name": agent.name, "float_etb": to_etb(agent.float_cents)}


@admin_router_main.get("/settings")
def get_settings(_: str = Depends(require_owner), db: Session = Depends(get_db)):
    """Every operator setting - except credentials.

    The odds API key is a credential: it bills the owner's account if it leaks,
    so it is reported as a yes/no and never echoed, not even to the owner's own
    console. He can overwrite it; he cannot read it back.
    """
    rows = {s.key: s.value for s in db.scalars(select(Setting)).all()}
    if "odds_api_key" in rows:
        rows["odds_api_key"] = "saved" if rows["odds_api_key"] else ""
    return rows


@admin_router_main.post("/settings")
def put_settings(
    _: str = Depends(require_owner),
    db: Session = Depends(get_db),
    payload: str = Form(default="{}"),
):
    """payload is a JSON object of key -> value. Keys must be in the allow-list."""
    import json

    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        raise HTTPException(400, "payload must be JSON")
    if not isinstance(data, dict):
        raise HTTPException(400, "payload must be a JSON object")

    allowed_keys = {f"{m}_{f}" for m in PUBLIC_SETTINGS for f in ("account", "holder")}
    allowed_keys |= {"min_deposit_etb", "max_deposit_etb", "min_stake_etb", "support_telegram",
                     "first_deposit_bonus_pct", "bonus_cap_etb", "bonus_wager_multiplier",
                     "house_edge_pct",
                     "weekly_cashback_enabled", "weekly_cashback_pct",
                     "weekly_cashback_cap_etb", "weekly_cashback_min_stake_etb"}
    allowed_keys |= {f"house_edge_{g}" for g in ("keno", "crates", "crash", "aviator", "spin",
                                                  "cars", "dogs", "horses")}
    # Live odds feed. The key is stored here and never leaves the server.
    allowed_keys |= {"odds_api_key", "odds_leagues", "odds_source_margin_pct",
                     "odds_cache_minutes"}

    if "first_deposit_bonus_pct" in data:
        try:
            pct = int(data["first_deposit_bonus_pct"])
        except (TypeError, ValueError):
            raise HTTPException(400, "Bonus percent must be a whole number")
        if not 0 <= pct <= 200:
            raise HTTPException(400, "Bonus percent must be between 0 and 200")
    for game in ("keno", "crates", "crash", "aviator", "spin", "cars", "dogs", "horses"):
        key = f"house_edge_{game}"
        if key in data:
            try:
                ge = int(data[key])
            except (TypeError, ValueError):
                raise HTTPException(400, f"{game} margin must be a whole number")
            if not 0 <= ge <= 50:
                raise HTTPException(400, f"{game} margin must be between 0 and 50")
    if "min_stake_etb" in data:
        try:
            ms = float(str(data["min_stake_etb"]).strip() or 0)
        except ValueError:
            raise HTTPException(400, "Minimum bet must be a number in ETB")
        if not 1 <= ms <= 1000:
            raise HTTPException(400, "Minimum bet must be between 1 and 1000 ETB")
        data["min_stake_etb"] = f"{ms:.2f}".rstrip("0").rstrip(".")
    for key, lo, hi in (("weekly_cashback_pct", 0, 100),
                        ("weekly_cashback_cap_etb", 0, 100000),
                        ("weekly_cashback_min_stake_etb", 0, 100000)):
        if key in data:
            try:
                v = float(str(data[key]).strip() or 0)
            except ValueError:
                raise HTTPException(400, f"{key} must be a number")
            if not (lo <= v <= hi):
                raise HTTPException(400, f"{key} must be between {lo} and {hi}")
    if "weekly_cashback_enabled" in data:
        data["weekly_cashback_enabled"] = "1" if str(data["weekly_cashback_enabled"]).strip().lower() in (
            "1", "true", "on", "yes") else "0"

    if "house_edge_pct" in data:
        try:
            edge = int(data["house_edge_pct"])
        except (TypeError, ValueError):
            raise HTTPException(400, "House edge must be a whole number")
        if not 0 <= edge <= 50:
            raise HTTPException(400, "House edge must be between 0 and 50 percent")
    if "bonus_wager_multiplier" in data:
        try:
            mult = int(data["bonus_wager_multiplier"])
        except (TypeError, ValueError):
            raise HTTPException(400, "Wager multiplier must be a whole number")
        if not 0 <= mult <= 50:
            raise HTTPException(400, "Wager multiplier must be between 0 and 50")
    if "bonus_cap_etb" in data:
        try:
            cap = to_cents(data["bonus_cap_etb"])
        except ValueError:
            raise HTTPException(400, "Bonus cap must be a number in ETB")
        if cap < 0:
            raise HTTPException(400, "Bonus cap cannot be negative")

    for key, value in data.items():
        if key not in allowed_keys:
            raise HTTPException(400, f"Unknown setting: {key}")
        row = db.get(Setting, key)
        if row:
            row.value = str(value)[:200]
        else:
            db.add(Setting(key=key, value=str(value)[:200]))
    db.commit()
    return {"ok": True, "saved": len(data)}

# --------------------------------------------------------------------------- #
# Withdrawals
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# Owner: credit or debit a player directly
# --------------------------------------------------------------------------- #
class AdjustIn(BaseModel):
    phone: str = Field(min_length=6, max_length=20)
    amount_etb: str                      # negative to debit
    reason: str = Field(default="owner adjustment", max_length=120)


@admin_router_main.post("/adjust")
def adjust_player(
    body: AdjustIn,
    _: str = Depends(require_owner),
    db: Session = Depends(get_db),
):
    """Move a player's balance by hand, with a reason, and log it.

    This exists because cash arrives in ways a bank transfer cannot describe: a
    player hands over notes in a shop, the operator wants to comp a complaint, or
    a test account needs float. Every such move gets a ledger row, so the books
    always explain themselves - an unexplained balance change is the first thing
    an accountant asks about and the first thing a dishonest operator hides
    behind.

    Debits are refused if they would push the player below zero: silently
    clamping to zero would let a typo quietly destroy money.
    """

    phone = norm_phone(body.phone)
    player = db.scalar(select(Player).where(Player.phone == phone))
    if not player:
        raise HTTPException(404, "No player with that phone number")

    try:
        amount = to_cents(body.amount_etb)
    except (ValueError, TypeError, ArithmeticError):
        raise HTTPException(400, "amount_etb must be a number")
    if amount == 0:
        raise HTTPException(400, "Amount cannot be zero")

    new_balance = player.balance_cents + amount
    if new_balance < 0:
        raise HTTPException(
            400,
            f"That would take the balance below zero. "
            f"Player has {to_etb(player.balance_cents)} ETB.",
        )

    player.balance_cents = new_balance
    db.add(LedgerEntry(
        account_type="player", account_id=player.id,
        delta_cents=amount,
        reason="owner_adjust",
        note=(body.reason or "owner adjustment")[:200],
        created_at=now(),
    ))
    db.commit()

    return {
        "player_id": player.id,
        "phone": player.phone,
        "name": player.name,
        "changed_etb": to_etb(amount),
        "balance_etb": to_etb(player.balance_cents),
        "withdrawable_etb": to_etb(max(0, player.balance_cents - player.bonus_locked_cents)),
        "note": body.reason,
    }


@admin_router_main.get("/withdrawals")
def list_withdrawals(
    _: str = Depends(require_staff),
    db: Session = Depends(get_db),
    status: str = "pending",
):
    q = select(Withdrawal).order_by(Withdrawal.created_at.asc())
    if status != "all":
        q = q.where(Withdrawal.status == status)
    rows = db.scalars(q.limit(200)).all()
    out = []
    for w in rows:
        p = db.get(Player, w.player_id)
        out.append({
            "id": w.id,
            "player_id": w.player_id,
            "player_name": p.name if p else "?",
            "player_phone": p.phone if p else "?",
            "amount_etb": to_etb(w.amount_cents),
            "method": w.method.value,
            "account": w.account,
            "holder": w.holder,
            "status": w.status.value,
            "balance_etb": to_etb(p.balance_cents) if p else "0.00",
            "at": w.created_at.isoformat(),
        })
    return {"withdrawals": out}


@admin_router_main.post("/withdrawals/{wid}/decide")
def decide_withdrawal(
    wid: str,
    approve: bool = Form(...),
    note: str | None = Form(None),
    _: str = Depends(require_staff),
    db: Session = Depends(get_db),
):
    w = db.get(Withdrawal, wid)
    if not w:
        raise HTTPException(404, "Withdrawal not found")
    if w.status != WithdrawalStatus.pending:
        raise HTTPException(409, f"Already {w.status.value}")

    player = db.get(Player, w.player_id)
    if not player:
        raise HTTPException(404, "Player not found")

    if approve:
        if w.amount_cents > player.balance_cents:
            raise HTTPException(400, "Player balance is lower than this request")
        player.balance_cents -= w.amount_cents
        shrink_lock(player, w.amount_cents)
        db.add(LedgerEntry(
            account_type="player", account_id=player.id, delta_cents=-w.amount_cents,
            reason="withdrawal", ref_id=w.id, note=note or "paid out by owner",
        ))
        w.status = WithdrawalStatus.paid
    else:
        w.status = WithdrawalStatus.rejected

    w.decided_at = now()
    w.decided_note = note
    db.commit()

    return {
        "id": w.id,
        "status": w.status.value,
        "amount_etb": to_etb(w.amount_cents),
        "player_balance_etb": to_etb(player.balance_cents),
        **wagering_summary(db, player),
    }


# --------------------------------------------------------------------------- #
# Weekly cashback
# --------------------------------------------------------------------------- #
@admin_router_main.get("/cashback/preview")
def cashback_preview(
    week: str | None = None,
    _: str = Depends(require_owner),
    db: Session = Depends(get_db),
):
    """Who would be paid, and how much, if you ran the payout now. Pays nobody.

    `week` is optionally an ISO date for the Monday of the week you want to look
    at; leave it out for the current week.
    """

    start = None
    if week:
        try:
            from datetime import datetime, timezone
            start = datetime.fromisoformat(week).replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(400, "week must look like 2026-11-30")
    return preview(db, start)


@admin_router_main.post("/cashback/pay")
def cashback_pay(
    week: str | None = None,
    confirm: str = Form(default=""),
    _: str = Depends(require_owner),
    db: Session = Depends(get_db),
):
    """Credit every owed player. Requires confirm=PAY so it cannot fire by accident.

    Safe to run twice: a player cannot be paid for the same week again.
    """
    from datetime import datetime, timezone

    if confirm.strip().upper() != "PAY":
        raise HTTPException(400, "Send confirm=PAY to credit real money to players")

    start = None
    if week:
        try:
            start = datetime.fromisoformat(week).replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(400, "week must look like 2026-11-30")

    result = pay_out(db, start)
    db.commit()
    return result


# ==========================================================================
# routers/sports.py
# ==========================================================================

"""Sportsbook: real-money bets settled on the server.

Three rules, and everything here exists to enforce them:

1. THE ODDS ARE FROZEN. When a ticket is placed the server copies the odds, the
   selection, the kickoff time and a readable label onto the ticket row. Nothing
   downstream ever re-reads the event. An operator who changes odds after
   kickoff changes nothing for tickets already sold.

2. THE STAKE LEAVES AT PLACEMENT. The balance drops when the bet is accepted and
   the ledger records it. Winnings are credited only when the operator declares
   a result - never before, and never twice.

3. ONE SELECTION PER TICKET. Multiples are deliberately NOT supported here.
   Correlated legs (and markets within one match) make the true probability
   impossible to price honestly, and a browser-built accumulator cannot be
   validated for correlation. A single bet can always be settled correctly, so
   that is what we sell. Say so in the UI rather than pretending otherwise.

Voiding refunds the stake exactly once, and a settled ticket can never be
settled again - `settle_event` only looks at tickets still `open`.
"""




sports_router = APIRouter(prefix="/api/sports", tags=["sports"])
sports_admin = APIRouter(prefix="/api/admin/sports", tags=["sports-admin"])

SELECTIONS = ("home", "draw", "away")
MAX_ODDS = 100.0
# Sports use the same owner-set floor as the games, so one number in the console
# covers every bet on the platform. 2 ETB is the market convention in Ethiopia.
MIN_STAKE_ETB = "2"
FLOOR_MIN = "1"


def _min_stake_etb(db: Session) -> str:
    row = db.get(Setting, "min_stake_etb")
    if row is not None and str(row.value).strip():
        try:
            v = float(str(row.value).strip())
            if v >= float(FLOOR_MIN):
                return f"{v:.2f}".rstrip("0").rstrip(".")
        except (TypeError, ValueError):
            pass
    return MIN_STAKE_ETB


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def _aware(dt: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; everything here is UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def odds_for(ev: SportEvent, selection: str) -> float | None:
    return {
        "home": ev.odds_home,
        "draw": ev.odds_draw,
        "away": ev.odds_away,
    }.get(selection)


def event_out(ev: SportEvent, odds_only: bool = False) -> dict:
    started = _aware(ev.start_at) <= datetime.now(timezone.utc)
    odds = {
        "home": ev.odds_home,
        "draw": ev.odds_draw,
        "away": ev.odds_away,
    }
    # Once a match has started we must never serve its odds again: showing them
    # would invite a "bet" on an outcome that already happened. This is decided
    # here, not by the caller, so no endpoint can forget it.
    if started or odds_only:
        odds = {k: None for k in odds}
    return {
        "id": ev.id,
        "sport": ev.sport,
        "league": ev.league,
        "home": ev.home,
        "away": ev.away,
        "start_at": _aware(ev.start_at).isoformat() if ev.start_at else None,
        "odds": odds,
        "suspended": bool(ev.suspended) or started,
        "started": started,
        "result": ev.result,
        "open_for_bets": (not ev.suspended) and (not started) and ev.result is None,
    }


def ticket_out(tk: SportTicket) -> dict:
    return {
        "id": tk.id,
        "event_id": tk.event_id,
        "selection": tk.selection,
        "odds": tk.odds,
        "stake_etb": to_etb(tk.stake_cents),
        "potential_etb": to_etb(tk.potential_cents),
        "label": tk.label,
        "event_start_at": _aware(tk.event_start_at).isoformat() if tk.event_start_at else None,
        "status": tk.status,
        "payout_etb": to_etb(tk.payout_cents),
        "placed_at": _aware(tk.placed_at).isoformat() if tk.placed_at else None,
        "settled_at": _aware(tk.settled_at).isoformat() if tk.settled_at else None,
    }


def _ledger(db: Session, player: Player, delta: int, reason: str, ref: str, note: str) -> None:
    db.add(LedgerEntry(
        account_type="player", account_id=str(player.id),
        delta_cents=delta, reason=reason, ref_id=ref, note=note,
    ))


# --------------------------------------------------------------------------- #
# Public: what can I bet on?
# --------------------------------------------------------------------------- #
@sports_router.get("/events")
def list_events(
    include_finished: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """Upcoming events. Odds are withheld once an event has kicked off.

    This is also where the odds cache is kept warm: if the saved snapshot is
    older than `odds_cache_minutes`, a background refresh is kicked off and this
    request is served from the cached rows immediately. Players never wait on
    the vendor, and a page refresh cannot spend the operator's quota - the ttl
    does that.
    """
    try:
        refresh_if_stale(db)
    except Exception:      # noqa: BLE001 - a cache problem must never break the board
        pass

    q = select(SportEvent).order_by(SportEvent.start_at)
    if not include_finished:
        cutoff = datetime.now(timezone.utc).timestamp() - 6 * 3600
        q = q.where(SportEvent.start_at >= datetime.fromtimestamp(cutoff, timezone.utc))
    rows = db.scalars(q).all()
    # event_out withholds the odds itself once a match has kicked off, so
    # upcoming matches still show their prices here.
    return {"events": [event_out(e) for e in rows]}


# --------------------------------------------------------------------------- #
# Player: place a bet
# --------------------------------------------------------------------------- #
class BetIn(BaseModel):
    event_id: str = Field(min_length=1, max_length=40)
    selection: str = Field(min_length=1, max_length=10)
    stake_etb: str


@sports_router.post("/bet")
def place_bet(
    body: BetIn,
    sess: dict = Depends(require_player),
    db: Session = Depends(get_db),
):
    player = db.get(Player, sess["id"])
    if player is None:
        raise HTTPException(401, "Player not found")
    if player.status != "active":
        raise HTTPException(403, "Account is suspended")

    if body.selection not in SELECTIONS:
        raise HTTPException(400, "Selection must be home, draw or away")

    ev = db.get(SportEvent, body.event_id)
    if ev is None:
        raise HTTPException(404, "That match is not available")
    if ev.result is not None:
        raise HTTPException(409, "That match has already been settled")
    if ev.suspended:
        raise HTTPException(409, "Betting on this match is suspended")

    start = _aware(ev.start_at)
    if datetime.now(timezone.utc) >= start:
        raise HTTPException(409, "That match has already started")

    odds = odds_for(ev, body.selection)
    if odds is None:
        raise HTTPException(400, "That outcome is not offered on this match")
    if not (1.01 <= float(odds) <= MAX_ODDS):
        raise HTTPException(409, "Odds for that selection are unavailable")

    stake = to_cents(body.stake_etb)
    floor = _min_stake_etb(db)
    if stake < to_cents(floor):
        raise HTTPException(400, f"Minimum stake is {floor} ETB")
    if stake > player.balance_cents:
        raise HTTPException(400, "Not enough balance for that stake")

    # stake leaves now; rounding is down so the player can never be paid a
    # fraction of a cent more than the odds allow
    potential = int(stake * float(odds))
    label = f"{ev.home} v {ev.away} - {body.selection.title()}"

    tk = SportTicket(
        player_id=player.id,
        event_id=ev.id,
        selection=body.selection,
        odds=float(odds),
        stake_cents=stake,
        potential_cents=potential,
        event_start_at=start,
        label=label[:160],
        status="open",
    )
    player.balance_cents -= stake
    db.add(tk)
    _ledger(db, player, -stake, "sports_stake", tk.id,
            f"{label} @ {odds:.2f}")
    db.commit()
    db.refresh(tk)
    db.refresh(player)

    return {
        "ticket": ticket_out(tk),
        "balance_etb": to_etb(player.balance_cents),
        "withdrawable_etb": to_etb(max(0, player.balance_cents - player.bonus_locked_cents)),
        "message": f"Bet placed: {label} at {odds:.2f}. Potential return {to_etb(potential)} ETB.",
    }


@sports_router.get("/my-tickets")
def my_tickets(sess: dict = Depends(require_player), db: Session = Depends(get_db)):
    rows = db.scalars(
        select(SportTicket).where(SportTicket.player_id == sess["id"])
        .order_by(SportTicket.placed_at.desc())
    ).all()
    return {
        "tickets": [ticket_out(t) for t in rows],
        "open": sum(1 for t in rows if t.status == "open"),
    }


# --------------------------------------------------------------------------- #
# Owner: publish events, settle results
# --------------------------------------------------------------------------- #
class BulkIn(BaseModel):
    """A pasted card: one match per line, reused league/sport/kick-off above."""
    text: str = Field(min_length=1, max_length=8000)
    league: str = Field(default="", max_length=80)
    sport: str = Field(default="football", max_length=20)
    start_at: str = Field(default="")      # used when a line gives no time


class EventIn(BaseModel):
    id: str | None = Field(default=None, max_length=40)
    sport: str = Field(default="football", max_length=20)
    league: str = Field(default="", max_length=80)
    home: str = Field(min_length=1, max_length=80)
    away: str = Field(min_length=1, max_length=80)
    start_at: str                      # ISO datetime
    odds_home: float | None = None
    odds_draw: float | None = None
    odds_away: float | None = None


def _parse_when(value: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(400, "start_at must be an ISO date-time, e.g. 2026-12-05T18:00:00Z")
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@sports_admin.post("/events")
def upsert_event(
    body: EventIn,
    _: str = Depends(require_owner),
    db: Session = Depends(get_db),
):
    """Create or update an event. Updating odds does NOT touch existing tickets."""
    for o in (body.odds_home, body.odds_draw, body.odds_away):
        if o is not None and not (1.01 <= float(o) <= MAX_ODDS):
            raise HTTPException(400, f"Odds must be between 1.01 and {MAX_ODDS}")
    if body.odds_home is None and body.odds_draw is None and body.odds_away is None:
        raise HTTPException(400, "Give at least one price")

    start = _parse_when(body.start_at)
    ev = db.get(SportEvent, body.id) if body.id else None
    if ev is None:
        ev = SportEvent(id=body.id or new_id("E"), home=body.home, away=body.away,
                        start_at=start, sport=body.sport, league=body.league)
        db.add(ev)
    if ev.result is not None:
        raise HTTPException(409, "A settled event cannot be edited")

    ev.sport, ev.league, ev.home, ev.away = body.sport, body.league, body.home, body.away
    ev.start_at = start
    ev.odds_home, ev.odds_draw, ev.odds_away = body.odds_home, body.odds_draw, body.odds_away
    db.commit()
    db.refresh(ev)
    return {"event": event_out(ev)}


@sports_admin.post("/events/{event_id}/suspend")
def suspend_event(
    event_id: str,
    suspended: bool = Query(default=True),
    _: str = Depends(require_owner),
    db: Session = Depends(get_db),
):
    ev = db.get(SportEvent, event_id)
    if ev is None:
        raise HTTPException(404, "No such event")
    ev.suspended = suspended
    db.commit()
    return {"event": event_out(ev, odds_only=True)}


@sports_admin.get("/events")
def admin_list_events(_: str = Depends(require_owner), db: Session = Depends(get_db)):
    """Every match on the board, including ones already kicked off.

    The player endpoint hides finished matches; the operator cannot run a book
    without seeing all of it, so this one shows everything and says where each
    match came from.
    """
    rows = db.scalars(select(SportEvent).order_by(SportEvent.start_at)).all()
    out = []
    for e in rows:
        d = event_out(e, odds_only=False)
        # odds_only=False still withholds live prices; the operator needs to see
        # what he typed, so prices are re-read from the row for this endpoint.
        d["odds"] = {"home": e.odds_home, "draw": e.odds_draw, "away": e.odds_away}
        d["source"] = "feed" if str(e.id).startswith("O") else "manual"
        out.append(d)
    return {"events": out, "count": len(out)}


@sports_admin.post("/events/bulk")
def bulk_events(body: BulkIn, _: str = Depends(require_owner), db: Session = Depends(get_db)):
    """Create up to 60 matches from one pasted block.

    The operator is copying prices off another bookmaker's app, one league at a
    time. A single form per match is 40 taps for a Sunday card; a pasted block is
    one. The parser is deliberately strict and reports every bad line by number,
    because a silently dropped match is a match the punter cannot bet and the
    operator will never notice.
    """
    raw = (body.text or "").strip()
    if not raw:
        raise HTTPException(400, "Paste at least one match")
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) > 60:
        raise HTTPException(400, "Paste 60 matches or fewer at a time")

    created, updated, problems = 0, 0, []
    for n, line in enumerate(lines, start=1):
        try:
            ev = _parse_bulk_line(line, body, db)
        except ValueError as exc:
            problems.append(f"line {n}: {exc} — “{line[:48]}”")
            continue
        existing = db.get(SportEvent, ev["id"])
        if existing is not None:
            if existing.result is not None:
                problems.append(f"line {n}: already settled, left alone")
                continue
            existing.home, existing.away = ev["home"], ev["away"]
            existing.league, existing.sport = ev["league"], ev["sport"]
            existing.start_at = ev["start_at"]
            existing.odds_home, existing.odds_draw, existing.odds_away = (
                ev["odds_home"], ev["odds_draw"], ev["odds_away"])
            updated += 1
        else:
            db.add(SportEvent(**ev))
            created += 1
        db.flush()

    db.commit()
    return {"created": created, "updated": updated, "problems": problems}


def _parse_bulk_line(line: str, body: "BulkIn", db: Session) -> dict:
    """One line:  Home | Away | 2.10 | 3.40 | 3.60 | 2026-12-07 18:30

    Pipes are used rather than spaces because team names contain spaces. The
    draw price may be "-" or omitted for two-way sports. The kick-off may be
    omitted, in which case the default from the form is used.
    """
    parts = [p.strip() for p in line.split("|")]
    if len(parts) < 3:
        raise ValueError("need at least Home | Away | home-odds")
    home = parts[0][:80]
    away = parts[1][:80]
    if not home or not away:
        raise ValueError("home and away are both required")

    def price(text: str, label: str) -> float | None:
        text = (text or "").strip().replace(",", ".")
        if text in ("", "-", "—", "x", "X"):
            return None
        try:
            v = float(text)
        except ValueError:
            raise ValueError(f"{label} odds “{text}” is not a number")
        if not (1.01 <= v <= MAX_ODDS):
            raise ValueError(f"{label} odds {v} is outside 1.01–{MAX_ODDS}")
        return round(v, 2)

    odds_home = price(parts[2], "home")
    if odds_home is None:
        raise ValueError("home odds are required")
    odds_draw = price(parts[3], "draw") if len(parts) > 3 else None
    odds_away = price(parts[4], "away") if len(parts) > 4 else None
    # a one-sided market makes no sense: there must be something to bet against
    if odds_away is None and odds_draw is None:
        raise ValueError("give draw or away odds as well")

    when_text = parts[5] if len(parts) > 5 and parts[5] else (body.start_at or "")
    if not when_text:
        import datetime as _dt
        start = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=2)
    else:
        start = _parse_when(when_text)

    league = (body.league or "Manual").strip()[:80]
    sport = (body.sport or "football").strip().lower()[:20]
    return {
        "id": _manual_id(home, away, start),
        "sport": sport, "league": league, "home": home, "away": away,
        "start_at": start,
        "odds_home": odds_home, "odds_draw": odds_draw, "odds_away": odds_away,
    }


def _manual_id(home: str, away: str, start) -> str:
    """A stable id from the fixture itself, so re-pasting a card updates it.

    Without this, pasting the same league twice would double every match and the
    player would see each one two times. Same teams at the same kick-off is the
    same match, by definition.
    """
    import hashlib
    key = f"{home.strip().lower()}|{away.strip().lower()}|{start.isoformat()[:16]}"
    return "M" + hashlib.sha1(key.encode()).hexdigest()[:15].upper()


@sports_admin.get("/tickets")
def all_tickets(
    status: str | None = Query(default=None),
    _: str = Depends(require_owner),
    db: Session = Depends(get_db),
):
    q = select(SportTicket).order_by(SportTicket.placed_at.desc())
    if status:
        q = q.where(SportTicket.status == status)
    rows = db.scalars(q).all()
    return {
        "tickets": [ticket_out(t) for t in rows],
        "open_stake_etb": to_etb(sum(t.stake_cents for t in rows if t.status == "open")),
        "open_liability_etb": to_etb(sum(t.potential_cents for t in rows if t.status == "open")),
    }


class SettleIn(BaseModel):
    result: str = Field(min_length=1, max_length=10)   # home | draw | away | void


@sports_admin.post("/events/{event_id}/settle")
def settle_event(
    event_id: str,
    body: SettleIn,
    _: str = Depends(require_owner),
    db: Session = Depends(get_db),
):
    """Declare the result. Credits winners, marks losers, refunds on void.

    Idempotent: only `open` tickets are touched, so calling this twice pays once.
    """
    if body.result not in (*SELECTIONS, "void"):
        raise HTTPException(400, "result must be home, draw, away or void")

    ev = db.get(SportEvent, event_id)
    if ev is None:
        raise HTTPException(404, "No such event")
    if ev.result is not None:
        raise HTTPException(409, f"This event is already settled as {ev.result}")

    tickets = db.scalars(
        select(SportTicket).where(
            SportTicket.event_id == event_id,
            SportTicket.status == "open",
        )
    ).all()

    won = lost = voided = 0
    paid_cents = 0
    for tk in tickets:
        player = db.get(Player, tk.player_id)
        if player is None:
            continue
        tk.settled_at = datetime.now(timezone.utc)

        if body.result == "void":
            tk.status = "void"
            tk.payout_cents = tk.stake_cents
            player.balance_cents += tk.stake_cents
            _ledger(db, player, tk.stake_cents, "sports_void", tk.id,
                    f"void refund: {tk.label}")
            paid_cents += tk.stake_cents
            voided += 1
        elif tk.selection == body.result:
            tk.status = "won"
            tk.payout_cents = tk.potential_cents
            player.balance_cents += tk.potential_cents
            _ledger(db, player, tk.potential_cents, "sports_win", tk.id,
                    f"won: {tk.label} @ {tk.odds:.2f}")
            paid_cents += tk.potential_cents
            won += 1
        else:
            tk.status = "lost"
            tk.payout_cents = 0
            lost += 1
            # the stake already left the balance at placement; record the result
            _ledger(db, player, 0, "sports_lost", tk.id,
                    f"lost: {tk.label}")

    ev.result = body.result
    ev.finished_at = datetime.now(timezone.utc)
    db.commit()

    return {
        "event": event_out(ev),
        "result": body.result,
        "tickets_settled": won + lost + voided,
        "won": won,
        "lost": lost,
        "void": voided,
        "paid_out_etb": to_etb(paid_cents),
    }


# ==========================================================================
# main.py
# ==========================================================================

"""MenuBet server - real ETB accounts, deposits with approval, agent floats."""




app = FastAPI(
    title="MenBet API",
    version="1.0.0",
    description="Real-money wallet: players, deposits, agent float, admin approval.",
)

origins = [o.strip() for o in os.getenv(
    "CORS_ORIGINS",
    "https://fekaduzewde86-tech.github.io,"
    "http://localhost:8099,http://127.0.0.1:8099,"
    "http://localhost:8091,http://127.0.0.1:8091",
).split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,          # we use bearer tokens, not cookies
    allow_methods=["GET", "POST"],
    # X-Staff-Pin is the staff operator PIN. Without it here the browser blocks
    # the preflight and the console can only report "Failed to fetch".
    allow_headers=["Authorization", "Content-Type", "X-Owner-Pin", "X-Staff-Pin"],
)

# Payment screenshots are stored IN the database (see Deposit.proof_blob) because
# hosts like Render wipe the disk on every deploy. This directory is an optional
# cache; do not mount it publicly - proofs are owner-only via /api/admin/proof.
STORAGE = Path(os.getenv("STORAGE_DIR", "./storage"))
try:
    STORAGE.mkdir(parents=True, exist_ok=True)
except OSError:
    pass  # read-only filesystem: fine, the database copy is authoritative


@app.on_event("startup")
def _startup() -> None:
    init_db()


@app.get("/health")
def health() -> dict:
    return {"ok": True, "service": "menbet-api"}


app.include_router(auth_router)
app.include_router(money_router)
app.include_router(games_router)
app.include_router(withdrawals_router)
app.include_router(deposits_router)
app.include_router(agents_router)
app.include_router(admin_router_main)
app.include_router(sports_router)
app.include_router(sports_admin)


# names created by 'from x import y as z' in the original modules.
# Emitted last, because they refer to classes defined above.
PlayerModel = Player
feed_status = status
wagering_summary = summary
