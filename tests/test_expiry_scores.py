"""/api/signals/{id}/expiry-scores used an undefined `segment` and always failed with HTTP 500."""

from conftest import make_app


def test_expiry_scores_uses_the_signal_segment(SessionLocal, signal, monkeypatch):
    from backend.api import scanner

    seen = []

    class Dhan:
        def __init__(self, *a, **k):
            pass

        async def get_expiry_list(self, security_id, segment):
            seen.append((security_id, segment))
            return []

        async def close(self):
            pass

    monkeypatch.setattr(scanner, "DhanClient", Dhan)
    res = make_app(SessionLocal, scanner.router).get(f"/api/signals/{signal.id}/expiry-scores")
    assert res.status_code == 200 and res.json() == {"scores": {}}
    assert seen == [("1", "NSE_EQ")]          # a stock signal uses the equity segment
