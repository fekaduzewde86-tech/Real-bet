"""Fetch a small, quota-safe slice of API-Football odds for Real-Bet's odds.json.

The API key must be supplied as the GitHub Actions secret API_FOOTBALL_KEY.
Extra markets are published for display only; they are not bettable/settled.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

BASE_URL = "https://v3.football.api-sports.io"
API_KEY = os.getenv("API_FOOTBALL_KEY", "").strip()
OUTFILE = Path(__file__).resolve().parents[1] / "odds.json"
# Four fixture-list requests + at most 18 per-match odds requests per run.
# With four scheduled runs/day, that is at most 88 of the free 100 calls/day.
MAX_ODDS_FIXTURES = 18
FIXTURES_PER_LEAGUE = 20
PREFERRED_BOOKMAKER = "melbet"  # use it if the free API returns it; otherwise use an available book.
LEAGUES = [
    {"id": 39, "name": "Premier League", "country": "England"},
    {"id": 140, "name": "La Liga", "country": "Spain"},
    {"id": 135, "name": "Serie A", "country": "Italy"},
    {"id": 2, "name": "UEFA Champions League", "country": "Europe"},
]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("api_football_feed")


def season_year(now: datetime | None = None) -> int:
    """European football seasons start in July; Jan-Jun belongs to prior year."""
    now = now or datetime.now(timezone.utc)
    return now.year if now.month >= 7 else now.year - 1


def api_get(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
    if not API_KEY:
        raise RuntimeError("Missing API_FOOTBALL_KEY GitHub Actions secret")
    response = requests.get(
        f"{BASE_URL}/{endpoint.lstrip('/')}",
        params=params,
        headers={"x-apisports-key": API_KEY},
        timeout=25,
    )
    response.raise_for_status()
    data = response.json()
    errors = data.get("errors")
    if errors:
        raise RuntimeError(f"API-Football {endpoint} error: {errors}")
    remaining = response.headers.get("x-ratelimit-requests-remaining")
    if remaining is not None:
        log.info("API daily requests remaining: %s", remaining)
    return data


def valid_price(raw: Any) -> float | None:
    try:
        price = float(str(raw).replace(",", "."))
    except (TypeError, ValueError):
        return None
    return round(price, 3) if 1.0 < price <= 10000 else None


def outcome_key(value: str, home: str, away: str) -> str | None:
    v = value.strip().casefold()
    h = home.strip().casefold()
    a = away.strip().casefold()
    if v in {"1", "home", "home win", "team 1", h}:
        return "1"
    if v in {"x", "draw", "tie"}:
        return "X"
    if v in {"2", "away", "away win", "team 2", a}:
        return "2"
    return None


def is_full_time_result(name: str) -> bool:
    n = name.casefold()
    if any(x in n for x in ("half", "1st", "2nd", "first", "second", "h1", "h2")):
        return False
    return any(x in n for x in ("match winner", "match result", "full time result", "1x2", "winner"))


def bookmaker_list(odds_payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = odds_payload.get("response") or []
    all_books: list[dict[str, Any]] = []
    for row in rows:
        all_books.extend(row.get("bookmakers") or [])
    return all_books


def choose_bookmaker(books: list[dict[str, Any]]) -> dict[str, Any] | None:
    books = [b for b in books if b.get("bets")]
    if not books:
        return None
    preferred = [b for b in books if PREFERRED_BOOKMAKER in str(b.get("name", "")).casefold()]
    return preferred[0] if preferred else books[0]


def normalize_markets(book: dict[str, Any] | None, home: str, away: str) -> list[dict[str, Any]]:
    if not book:
        return []
    book_name = str(book.get("name") or "Available bookmaker")[:50]
    bets = book.get("bets") or []
    result: list[dict[str, Any]] = []
    used_result = False

    for bet in bets:
        market_name = str(bet.get("name") or "Market").strip()[:80]
        values = bet.get("values") or []
        # Turn full-time 1X2 into the app's normal, selectable main market.
        if not used_result and is_full_time_result(market_name):
            o: dict[str, float] = {}
            for item in values:
                key = outcome_key(str(item.get("value", "")), home, away)
                price = valid_price(item.get("odd"))
                if key and price:
                    o[key] = price
            if all(k in o for k in ("1", "X", "2")):
                result.append({
                    "t": "1X2",
                    "title": f"Match Result · {book_name}",
                    "o": {k: o[k] for k in ("1", "X", "2")},
                })
                used_result = True
                continue

        labels: dict[str, str] = {}
        prices: dict[str, float] = {}
        for item in values:
            label = str(item.get("value", "")).strip()[:80]
            price = valid_price(item.get("odd"))
            if not label or not price:
                continue
            key = f"x{len(labels)}"
            labels[key] = label
            prices[key] = price
        if len(prices) < 2:
            continue
        idx = len(result)
        result.append({
            "t": f"CUSTOM_{idx}",
            "title": f"{book_name} · {market_name}",
            "displayOnly": True,
            "labels": labels,
            "o": prices,
        })
    return result


def collect_fixture_candidates() -> list[dict[str, Any]]:
    season = season_year()
    candidates: list[dict[str, Any]] = []
    for league in LEAGUES:
        data = api_get("fixtures", {
            "league": league["id"],
            "season": season,
            "next": FIXTURES_PER_LEAGUE,
        })
        for item in data.get("response") or []:
            fixture = item.get("fixture") or {}
            teams = item.get("teams") or {}
            h = (teams.get("home") or {}).get("name")
            a = (teams.get("away") or {}).get("name")
            fid = fixture.get("id")
            kickoff = fixture.get("date")
            if not fid or not h or not a or not kickoff:
                continue
            status = ((fixture.get("status") or {}).get("short") or "").upper()
            if status not in {"NS", "TBD"}:
                continue
            candidates.append({
                "fixture_id": int(fid),
                "home": h,
                "away": a,
                "start": kickoff,
                "league": league,
                "status": status,
            })
    candidates.sort(key=lambda x: x["start"])
    # Deduplicate in case the same fixture appears in more than one query.
    unique: dict[int, dict[str, Any]] = {}
    for item in candidates:
        unique[item["fixture_id"]] = item
    return list(unique.values())[:MAX_ODDS_FIXTURES]


def fetch_event_odds(candidate: dict[str, Any]) -> dict[str, Any] | None:
    payload = api_get("odds", {"fixture": candidate["fixture_id"]})
    book = choose_bookmaker(bookmaker_list(payload))
    markets = normalize_markets(book, candidate["home"], candidate["away"])
    if not markets:
        return None
    fixture_id = candidate["fixture_id"]
    kickoff = candidate["start"]
    try:
        kickoff = datetime.fromisoformat(kickoff.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    except ValueError:
        pass
    return {
        "id": f"api_football_{fixture_id}",
        "code": 50000 + (fixture_id % 40000),
        "sport": "football",
        "league": candidate["league"]["name"],
        "flag": "⚽",
        "home": candidate["home"],
        "away": candidate["away"],
        "start": kickoff,
        "featured": False,
        "suspended": False,
        "mk": markets,
    }


def main() -> None:
    if not API_KEY:
        raise RuntimeError("Set API_FOOTBALL_KEY in GitHub repository Actions secrets first")
    candidates = collect_fixture_candidates()
    log.info("Checking odds for %d upcoming fixtures (free-plan safe cap %d)", len(candidates), MAX_ODDS_FIXTURES)
    matches: list[dict[str, Any]] = []
    for candidate in candidates:
        try:
            match = fetch_event_odds(candidate)
            if match:
                matches.append(match)
        except Exception as exc:  # continue while preserving the rest of the feed
            log.warning("Fixture %s skipped: %s", candidate["fixture_id"], exc)
    payload = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "site": "MenBet",
        "source": "API-Football",
        "matches": matches,
    }
    OUTFILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("Wrote %s with %d matches", OUTFILE, len(matches))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log.exception("Feed sync failed: %s", exc)
        sys.exit(1)
