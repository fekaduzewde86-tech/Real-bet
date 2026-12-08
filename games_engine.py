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
from __future__ import annotations

import math
import secrets
from dataclasses import dataclass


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
# Mini Keno draws ten distinct balls per round from the 80-ball pool.
KENO_DRAWN = 10
KENO_MAX_MULTIPLIER = 1000.0

# Base paytable, expressed as "multiplier on stake" keyed by [picks][hits].
# Relative payout shape is retained; scale is solved at runtime for the target
# RTP, with the same 1000x ceiling enforced by the settlement router.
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
    """Exact probability of exactly `hits` when picking `picks` of 80 and 10 drawn."""
    if hits > picks or hits > KENO_DRAWN or picks < 0:
        return 0.0
    if picks - hits > KENO_POOL - KENO_DRAWN:
        return 0.0
    return _comb(KENO_DRAWN, hits) * _comb(KENO_POOL - KENO_DRAWN, picks - hits) / _comb(KENO_POOL, picks)


def _rtp_for(table: dict[int, float], picks: int) -> float:
    return sum(keno_hit_probability(picks, h) * m for h, m in table.items())


def keno_paytable(picks: int, edge_pct: float) -> dict[int, float]:
    """Scale the base table toward target RTP, never exceeding the 1000x cap."""
    if picks not in KENO_BASE_TABLE:
        raise GameError(f"keno picks must be {KENO_MIN_PICK}..{KENO_MAX_PICK}")
    base = KENO_BASE_TABLE[picks]
    target = max(0.0, min(0.99, (100.0 - edge_pct) / 100.0))

    def table_at(factor: float) -> dict[int, float]:
        return {h: min(KENO_MAX_MULTIPLIER, round(m * factor, 2))
                for h, m in base.items()}

    # Binary-search the scale because clipping rare, high-hit prizes makes a
    # single linear rescale inaccurate. The capped table is monotone in factor.
    low, high = 0.0, 1.0
    while _rtp_for(table_at(high), picks) < target and high < 1e12:
        high *= 2
    for _ in range(80):
        mid = (low + high) / 2
        if _rtp_for(table_at(mid), picks) < target:
            low = mid
        else:
            high = mid
    return table_at(high)


def keno_actual_rtp(picks: int, edge_pct: float) -> float:
    return _rtp_for(keno_paytable(picks, edge_pct), picks)


def keno_draw(rng: Rng) -> list[int]:
    """Draw ten distinct numbers from 1..80 for Mini Keno."""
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
