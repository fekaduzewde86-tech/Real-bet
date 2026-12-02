# ⚽ REAL BET — Football Odds Intelligence & Value Radar

**REAL BET** is an Android-first sports intelligence platform built for mobile-first emerging markets. It aggregates commercial pre-match bookmaker odds and compares them against a proprietary **Poisson-based probabilistic model ($E_{odds}$)** to highlight statistical value discrepancies (>8% edge).

---

## 🏗️ Zero-Cost Architecture

* **Mobile Frontend:** Flutter (Android-first, offline-first caching via Hive/SQLite)
* **Backend & Database:** Supabase (PostgreSQL, Row-Level Security, Auto-REST APIs)
* **Data & Odds Engine:** Python + GitHub Actions (Automated 6-hour CRON sync & Poisson calculation)

---

## 📂 Repository Structure

```text
├── engine/          # Python Poisson odds calculation & API ingestion pipeline
├── mobile_app/      # Flutter Android application source code
├── supabase/        # Database schema migrations & RLS policies
└── .github/         # GitHub Actions automated sync workflows
