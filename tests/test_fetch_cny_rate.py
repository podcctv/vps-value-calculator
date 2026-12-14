from app.utils import fetch_cny_rate, RATE_API, FALLBACK_RATE_API


class DummyResponse:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


def test_fetch_cny_rate_uses_primary(monkeypatch):
    calls = []

    def fake_get(url, timeout=10):
        calls.append(url)
        return DummyResponse({'rates': {'CNY': 7.1}})

    monkeypatch.setattr('app.utils.requests.get', fake_get)
    assert fetch_cny_rate('USD') == 7.1
    assert calls == [f'{RATE_API}USD']


def test_fetch_cny_rate_falls_back_when_primary_fails(monkeypatch):
    calls = []

    def fake_get(url, timeout=10):
        calls.append(url)
        if url.startswith(RATE_API):
            raise ConnectionError('down')
        return DummyResponse({'rates': {'CNY': 7.2}})

    monkeypatch.setattr('app.utils.requests.get', fake_get)
    assert fetch_cny_rate('USD') == 7.2
    assert calls == [f'{RATE_API}USD', f'{FALLBACK_RATE_API}USD']


def test_fetch_cny_rate_returns_none_when_both_fail(monkeypatch):
    def fake_get(url, timeout=10):
        return DummyResponse({'result': 'error'})

    monkeypatch.setattr('app.utils.requests.get', fake_get)
    assert fetch_cny_rate('USD') is None
