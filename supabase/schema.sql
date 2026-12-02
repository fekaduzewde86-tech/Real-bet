-- ============================================================================
-- REAL BET - Supabase PostgreSQL Schema & Row-Level Security (RLS) Policies
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- 1. LEAGUES TABLE
CREATE TABLE IF NOT EXISTS public.leagues (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL UNIQUE,
    country TEXT NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. MATCHES TABLE
CREATE TABLE IF NOT EXISTS public.matches (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    league_id UUID NOT NULL REFERENCES public.leagues(id) ON DELETE CASCADE,
    home_team TEXT NOT NULL,
    away_team TEXT NOT NULL,
    kickoff_time TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'SCHEDULED' CHECK (status IN ('SCHEDULED', 'LIVE', 'FINISHED', 'POSTPONED')),
    home_form TEXT,
    away_form TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT unique_fixture UNIQUE (home_team, away_team, kickoff_time)
);

-- 3. ODDS & POISSON PREDICTIONS TABLE
CREATE TABLE IF NOT EXISTS public.odds_and_predictions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    match_id UUID NOT NULL UNIQUE REFERENCES public.matches(id) ON DELETE CASCADE,
    bookmaker_name TEXT NOT NULL,
    bookie_home_odds NUMERIC(6, 2) NOT NULL,
    bookie_draw_odds NUMERIC(6, 2) NOT NULL,
    bookie_away_odds NUMERIC(6, 2) NOT NULL,
    fair_home_odds NUMERIC(6, 2) NOT NULL,
    fair_draw_odds NUMERIC(6, 2) NOT NULL,
    fair_away_odds NUMERIC(6, 2) NOT NULL,
    value_edge_pct NUMERIC(6, 2) NOT NULL DEFAULT 0.00,
    recommended_pick TEXT NOT NULL DEFAULT 'NONE' CHECK (recommended_pick IN ('HOME', 'DRAW', 'AWAY', 'NONE')),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 4. INDEXES FOR FAST MOBILE QUERIES
CREATE INDEX IF NOT EXISTS idx_matches_league_id ON public.matches(league_id);
CREATE INDEX IF NOT EXISTS idx_matches_kickoff_time ON public.matches(kickoff_time);
CREATE INDEX IF NOT EXISTS idx_odds_value_edge ON public.odds_and_predictions(value_edge_pct DESC);
CREATE INDEX IF NOT EXISTS idx_odds_recommended_pick ON public.odds_and_predictions(recommended_pick);

-- 5. ROW-LEVEL SECURITY (RLS) POLICIES
ALTER TABLE public.leagues ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.matches ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.odds_and_predictions ENABLE ROW LEVEL SECURITY;

CREATE POLICY "Public read access for leagues"
    ON public.leagues FOR SELECT
    USING (true);

CREATE POLICY "Public read access for matches"
    ON public.matches FOR SELECT
    USING (true);

CREATE POLICY "Public read access for odds_and_predictions"
    ON public.odds_and_predictions FOR SELECT
    USING (true);
