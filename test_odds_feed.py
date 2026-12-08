"""The live odds feed: margin applied, settled rows protected, key never leaked."""
import pytest

from app import odds_feed
from test_api import client  # noqa: F401  (the shared app fixture + test database)

OWNER = {"X-Owner-Pin": "4321"}


class _FakeResponse:
    def __init__(self, payload, status=200, remaining="487"):
        self._payload = payload
        self.status_code = status
        self.headers = {"x-requests-remaining": remaining}

    def json(self):
        return self._payload


def _game(gid, home, away, prices, commence="2030-12-06T18:30:00Z"):
    """One vendor fixture with two books, so the averaging is exercised."""
    return {
        "id": gid, "home_team": home, "away_team": away, "commence_time": commence,
        "bookmakers": [
            {"key": "a", "markets": [{"key": "h2h", "outcomes": [
                {"name": home, "price": prices[0]},
                {"name": "Draw", "price": prices[1]},
                {"name": away, "price": prices[2]}]}]},
            {"key": "b", "markets": [{"key": "h2h", "outcomes": [
                {"name": home, "price": prices[0]},
                {"name": "Draw", "price": prices[1]},
                {"name": away, "price": prices[2]}]}]},
        ],
    }


def _wire(monkeypatch, payload, remaining="487"):
    """Replace the odds feed's narrow HTTP seam, never httpx itself.

    Patching httpx.Client.get would also patch the TestClient, because
    TestClient is a subclass - the app would then answer with our fake payload.
    """
    def fake_get(client, url, params=None):
        return _FakeResponse(payload, remaining=remaining)
    monkeypatch.setattr(odds_feed, "_get", fake_get)


def test_no_key_is_a_clear_refusal(client):
    from app.money import to_etb  # noqa: F401
    r = client.post("/api/admin/odds/sync", headers={"X-Owner-Pin": "0000"})
    assert r.status_code == 401


def test_sync_adds_fixture_without_publishing_vendor_prices(client, monkeypatch):
    owner = dict(OWNER)
    client.post("/api/admin/settings", headers=owner,
                data={"payload": '{"odds_api_key":"TESTKEY","odds_source_margin_pct":"10"}'})
    _wire(monkeypatch, [_game("abc123", "Lazio", "Inter", (2.60, 3.10, 2.75))])

    r = client.post("/api/admin/odds/sync", headers=owner)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] == 1, body

    ev = client.get("/api/sports/events").json()["events"]
    ours = [e for e in ev if e["home"] == "Lazio"][0]
    # Feed is fixture discovery only: no vendor odds are opened to players.
    assert ours["odds"] == {"home": None, "draw": None, "away": None}, ours
    assert ours["open_for_bets"] is False
    assert ours["id"].startswith("O")


def test_second_sync_updates_instead_of_duplicating(client, monkeypatch):
    owner = dict(OWNER)
    client.post("/api/admin/settings", headers=owner,
                data={"payload": '{"odds_api_key":"TESTKEY","odds_source_margin_pct":"0"}'})
    _wire(monkeypatch, [_game("dup1", "Roma", "Verona", (1.80, 3.50, 4.00))])
    client.post("/api/admin/odds/sync", headers=owner)
    _wire(monkeypatch, [_game("dup1", "Roma", "Verona", (1.90, 3.40, 3.90))])
    r = client.post("/api/admin/odds/sync", headers=owner)
    assert r.json()["updated"] == 1, r.json()
    ev = [e for e in client.get("/api/sports/events").json()["events"] if e["home"] == "Roma"]
    assert len(ev) == 1, ev
    assert ev[0]["odds"] == {"home": None, "draw": None, "away": None}


def test_a_settled_match_is_never_rewritten(client, monkeypatch):
    owner = dict(OWNER)
    client.post("/api/admin/settings", headers=owner,
                data={"payload": '{"odds_api_key":"TESTKEY","odds_source_margin_pct":"0"}'})
    _wire(monkeypatch, [_game("settled1", "Milan", "Napoli", (2.00, 3.20, 3.60))])
    client.post("/api/admin/odds/sync", headers=owner)

    ev = [e for e in client.get("/api/sports/events").json()["events"] if e["home"] == "Milan"][0]
    s = client.post(f"/api/admin/sports/events/{ev['id']}/settle", headers=owner,
                    json={"result": "home"})
    assert s.status_code == 200, s.text

    _wire(monkeypatch, [_game("settled1", "Milan", "Napoli", (1.10, 9.00, 15.00))])
    r = client.post("/api/admin/odds/sync", headers=owner)
    assert r.json()["created"] == 0 and r.json()["updated"] == 0, r.json()
    after = [e for e in client.get("/api/sports/events").json()["events"] if e["home"] == "Milan"][0]
    assert after["result"] == "home", after          # the result still stands
    assert after["odds"]["home"] is None, after        # fixture feed never set prices


def test_operator_prices_survive_feed_refresh(client, monkeypatch):
    owner = dict(OWNER)
    client.post("/api/admin/settings", headers=owner,
                data={"payload": '{"odds_api_key":"TESTKEY","odds_source_margin_pct":"0"}'})
    _wire(monkeypatch, [_game("local1", "Newcastle United", "Sunderland", (1.60, 3.40, 4.30), "2030-06-06T18:30:00Z")])
    client.post("/api/admin/odds/sync", headers=owner)
    ev = [e for e in client.get("/api/admin/sports/events", headers=owner).json()["events"]
          if e["home"] == "Newcastle United"][0]

    r = client.put(f"/api/admin/sports/events/{ev['id']}/markets", headers=owner, json={
        "odds": {"home": 1.78, "draw": 3.75, "away": 4.70},
        "markets": {"btts": {"yes": 1.85, "no": 1.95}},
    })
    assert r.status_code == 200, r.text

    _wire(monkeypatch, [_game("local1", "Newcastle United", "Sunderland", (1.30, 4.00, 6.00), "2030-06-06T18:30:00Z")])
    r = client.post("/api/admin/odds/sync", headers=owner)
    assert r.json()["updated"] == 1, r.json()
    after = [e for e in client.get("/api/admin/sports/events", headers=owner).json()["events"]
             if e["id"] == ev["id"]][0]
    assert after["odds"] == {"home": 1.78, "draw": 3.75, "away": 4.70}
    assert after["markets"]["btts"] == [
        {"outcome": "yes", "price": 1.85}, {"outcome": "no", "price": 1.95}]
    assert after["odds_manual"] is True


def test_the_key_never_comes_back_out(client):
    owner = dict(OWNER)
    client.post("/api/admin/settings", headers=owner,
                data={"payload": '{"odds_api_key":"SUPERSECRET123"}'})
    s = client.get("/api/admin/settings", headers=owner)
    assert "SUPERSECRET123" not in s.text
    assert s.json().get("odds_api_key") == "saved"
    st = client.get("/api/admin/odds/status", headers=owner)
    assert st.status_code == 200
    assert "SUPERSECRET123" not in st.text
    assert st.json()["key_saved"] is True


def test_a_refused_key_says_so(client, monkeypatch):
    owner = dict(OWNER)
    client.post("/api/admin/settings", headers=owner,
                data={"payload": '{"odds_api_key":"BAD"}'})
    monkeypatch.setattr(odds_feed, "_get",
                        lambda client, url, params=None: _FakeResponse([], status=401))
    r = client.post("/api/admin/odds/sync", headers=owner)
    assert r.status_code == 400
    assert "refused" in r.text.lower()
