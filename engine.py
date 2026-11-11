import os
import math
from supabase import create_client, Client

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY")

if not SUPABASE_URL or not SUPABASE_KEY:
    raise ValueError("Missing Supabase credentials in environment variables.")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

def poisson_probability(actual: int, lambda_param: float) -> float:
    return (math.exp(-lambda_param) * (lambda_param ** actual)) / math.factorial(actual)

def calculate_match_probabilities(home_lambda: float, away_lambda: float, max_goals: int = 10):
    home_win = 0.0
    draw = 0.0
    away_win = 0.0

    for h in range(max_goals + 1):
        for a in range(max_goals + 1):
            p = poisson_probability(h, home_lambda) * poisson_probability(a, away_lambda)
            if h > a:
                home_win += p
            elif h == a:
                draw += p
            else:
                away_win += p

    return home_win, draw, away_win

def fetch_and_process_odds():
    response = supabase.table("match_odds").select("*").execute()
    matches = response.data

    for match in matches:
        match_id = match['id']
        home_lambda = match.get('home_lambda', 1.5)
        away_lambda = match.get('away_lambda', 1.2)

        hw, dr, aw = calculate_match_probabilities(home_lambda, away_lambda)
        
        # Convert to fair decimal odds
        fair_hw = round(1 / hw, 2) if hw > 0 else 99.0
        fair_dr = round(1 / dr, 2) if dr > 0 else 99.0
        fair_aw = round(1 / aw, 2) if aw > 0 else 99.0

        supabase.table("match_odds").update({
            'fair_home_odds': fair_hw,
            'fair_draw_odds': fair_dr,
            'fair_away_odds': fair_aw
        }).eq('id', match_id).execute()

    print(f"Successfully processed {len(matches)} matches.")

if __name__ == "__main__":
    fetch_and_process_odds()
