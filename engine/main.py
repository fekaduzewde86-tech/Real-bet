"""
REAL BET - Automated Poisson Odds Intelligence & Value Detection Engine
-----------------------------------------------------------------------
Fetches upcoming football fixtures and commercial bookmaker odds, computes
independent Poisson distribution fair odds (E_odds), flags value discrepancies
exceeding the 8% edge threshold, and upserts clean payloads to Supabase.
"""

import os
import math
import logging
from datetime import datetime, timezone
from typing import Dict, List, Tuple, Optional

import requests
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("real_bet_engine")

VALUE_EDGE_THRESHOLD_PCT = 8.0
MAX_GOALS_MATRIX = 6

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
FOOTBALL_API_KEY = os.getenv("FOOTBALL_API_KEY")
ODDS_API_BASE_URL = os.getenv("ODDS_API_BASE_URL", "https://api.the-odds-api.com/v4/sports")

TARGET_LEAGUES = [
    {"key": "soccer_epl", "name": "Premier League", "country": "England"},
    {"key": "soccer_spain_la_liga", "name": "La Liga", "country": "Spain"},
    {"key": "soccer_italy_serie_a", "name": "Serie A", "country": "Italy"},
    {"key": "soccer_uefa_champs_league", "name": "UEFA Champions League", "country": "Europe"},
]


def init_supabase_client() -> Client:
    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        raise EnvironmentError(
            "Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY environment variables."
        )
    return create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)


def poisson_probability(k: int, lam: float) -> float:
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return ((lam ** k) * math.exp(-lam)) / math.factorial(k)


def calculate_match_probabilities(lambda_home: float, lambda_away: float) -> Dict[str, float]:
    prob_home = 0.0
    prob_draw = 0.0
    prob_away = 0.0

    for home_goals in range(MAX_GOALS_MATRIX):
        p_h = poisson_probability(home_goals, lambda_home)
        for away_goals in range(MAX_GOALS_MATRIX):
            p_a = poisson_probability(away_goals, lambda_away)
            joint_prob = p_h * p_a

            if home_goals > away_goals:
                prob_home += joint_prob
            elif home_goals == away_goals:
                prob_draw += joint_prob
            else:
                prob_away += joint_prob

    total_prob = prob_home + prob_draw + prob_away
    if total_prob > 0:
        prob_home /= total_prob
        prob_draw /= total_prob
        prob_away /= total_prob

    return {
        "prob_home": prob_home,
        "prob_draw": prob_draw,
        "prob_away": prob_away,
        "fair_home_odds": round(1.0 / max(prob_home, 0.01), 2),
        "fair_draw_odds": round(1.0 / max(prob_draw, 0.01), 2),
        "fair_away_odds": round(1.0 / max(prob_away, 0.01), 2),
    }


def evaluate_value_edge(
    bookie_odds: Dict[str, float],
    fair_odds: Dict[str, float]
) -> Tuple[float, str]:
    edges = {
        "HOME": ((bookie_odds["home"] / fair_odds["fair_home_odds"]) - 1.0) * 100.0,
        "DRAW": ((bookie_odds["draw"] / fair_odds["fair_draw_odds"]) - 1.0) * 100.0,
        "AWAY": ((bookie_odds["away"] / fair_odds["fair_away_odds"]) - 1.0) * 100.0,
    }

    best_outcome = max(edges, key=edges.get)
    best_edge = round(edges[best_outcome], 2)

    if best_edge >= VALUE_EDGE_THRESHOLD_PCT:
        return best_edge, best_outcome
    return best_edge, "NONE"


def estimate_team_lambdas(
    home_team: str,
    away_team: str,
    bookie_odds: Dict[str, float],
    league_avg_home_goals: float = 1.52,
    league_avg_away_goals: float = 1.18
) -> Tuple[float, float]:
    inv_home = 1.0 / max(bookie_odds["home"], 1.05)
    inv_away = 1.0 / max(bookie_odds["away"], 1.05)
    strength_ratio = inv_home / max(inv_away, 0.05)

    home_attack_factor = min(max(math.pow(strength_ratio, 0.25), 0.65), 1.65)
    away_attack_factor = min(max(math.pow(1.0 / strength_ratio, 0.25), 0.65), 1.65)

    lambda_home = round(league_avg_home_goals * home_attack_factor, 3)
    lambda_away = round(league_avg_away_goals * away_attack_factor, 3)
    return lambda_home, lambda_away


def fetch_league_odds(sport_key: str) -> List[dict]:
    if not FOOTBALL_API_KEY or FOOTBALL_API_KEY == "dry_run":
        logger.warning("Using sample fallback fixture for dry-run verification.")
        return [
            {
                "id": f"sample_{sport_key}_001",
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "commence_time": datetime.now(timezone.utc).isoformat(),
                "bookmakers": [
                    {
                        "title": "Bet365",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Arsenal", "price": 1.85},
                                    {"name": "Draw", "price": 3.75},
                                    {"name": "Chelsea", "price": 4.40},
                                ],
                            }
                        ],
                    }
                ],
            }
        ]

    url = f"{ODDS_API_BASE_URL}/{sport_key}/odds"
    params = {
        "apiKey": FOOTBALL_API_KEY,
        "regions": "uk,eu",
        "markets": "h2h",
        "oddsFormat": "decimal",
    }

    try:
        response = requests.get(url, params=params, timeout=15)
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        logger.error(f"Failed to fetch odds for {sport_key}: {exc}")
        return []


def parse_best_1x2_odds(fixture: dict) -> Optional[Tuple[str, Dict[str, float]]]:
    home_team = fixture.get("home_team")
    away_team = fixture.get("away_team")
    bookmakers = fixture.get("bookmakers", [])

    if not bookmakers:
        return None

    best_home, best_draw, best_away = 0.0, 0.0, 0.0
    primary_bookie = bookmakers[0].get("title", "Market Average")

    for bookie in bookmakers:
        for market in bookie.get("markets", []):
            if market.get("key") != "h2h":
                continue
            for outcome in market.get("outcomes", []):
                name = outcome.get("name")
                price = float(outcome.get("price", 0.0))
                if name == home_team and price > best_home:
                    best_home = price
                    primary_bookie = bookie.get("title", primary_bookie)
                elif name == "Draw" and price > best_draw:
                    best_draw = price
                elif name == away_team and price > best_away:
                    best_away = price

    if best_home <= 1.0 or best_draw <= 1.0 or best_away <= 1.0:
        return None

    return primary_bookie, {"home": best_home, "draw": best_draw, "away": best_away}


def upsert_league(supabase: Client, league_meta: dict) -> str:
    existing = (
        supabase.table("leagues")
        .select("id")
        .eq("name", league_meta["name"])
        .execute()
    )
    if existing.data:
        return existing.data[0]["id"]

    inserted = (
        supabase.table("leagues")
        .insert({
            "name": league_meta["name"],
            "country": league_meta["country"],
            "is_active": True,
        })
        .execute()
    )
    return inserted.data[0]["id"]


def run_pipeline() -> None:
    logger.info("Starting REAL BET Poisson Odds Engine sync...")
    supabase = init_supabase_client()

    total_processed = 0
    value_picks_found = 0

    for league in TARGET_LEAGUES:
        logger.info(f"Processing league: {league['name']}")
        league_id = upsert_league(supabase, league)
        fixtures = fetch_league_odds(league["key"])

        for fixture in fixtures:
            parsed = parse_best_1x2_odds(fixture)
            if not parsed:
                continue

            bookie_name, bookie_odds = parsed
            home_team = fixture["home_team"]
            away_team = fixture["away_team"]
            kickoff_time = fixture["commence_time"]

            lambda_home, lambda_away = estimate_team_lambdas(
                home_team, away_team, bookie_odds
            )
            poisson_metrics = calculate_match_probabilities(lambda_home, lambda_away)
            edge_pct, recommended_pick = evaluate_value_edge(bookie_odds, poisson_metrics)

            match_query = (
                supabase.table("matches")
                .select("id")
                .eq("home_team", home_team)
                .eq("away_team", away_team)
                .eq("kickoff_time", kickoff_time)
                .execute()
            )

            if match_query.data:
                match_id = match_query.data[0]["id"]
            else:
                match_insert = (
                    supabase.table("matches")
                    .insert({
                        "league_id": league_id,
                        "home_team": home_team,
                        "away_team": away_team,
                        "kickoff_time": kickoff_time,
                        "status": "SCHEDULED",
                    })
                    .execute()
                )
                match_id = match_insert.data[0]["id"]

            prediction_payload = {
                "match_id": match_id,
                "bookmaker_name": bookie_name,
                "bookie_home_odds": bookie_odds["home"],
                "bookie_draw_odds": bookie_odds["draw"],
                "bookie_away_odds": bookie_odds["away"],
                "fair_home_odds": poisson_metrics["fair_home_odds"],
                "fair_draw_odds": poisson_metrics["fair_draw_odds"],
                "fair_away_odds": poisson_metrics["fair_away_odds"],
                "value_edge_pct": edge_pct,
                "recommended_pick": recommended_pick,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }

            existing_pred = (
                supabase.table("odds_and_predictions")
                .select("id")
                .eq("match_id", match_id)
                .execute()
            )

            if existing_pred.data:
                supabase.table("odds_and_predictions").update(prediction_payload).eq(
                    "id", existing_pred.data[0]["id"]
                ).execute()
            else:
                supabase.table("odds_and_predictions").insert(prediction_payload).execute()

            total_processed += 1
            if recommended_pick != "NONE":
                value_picks_found += 1
                logger.info(
                    f"[VALUE ALERT] {home_team} vs {away_team} | Pick: {recommended_pick} (+{edge_pct}% edge)"
                )

    logger.info(
        f"Sync complete. Matches processed: {total_processed} | High-value picks (>8%): {value_picks_found}"
    )


if __name__ == "__main__":
    try:
        run_pipeline()
    except Exception as error:
        logger.critical(f"Pipeline execution aborted: {error}", exc_info=True)
        raise SystemExit(1)
