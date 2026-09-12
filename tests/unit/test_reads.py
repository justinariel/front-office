import httpx
import pytest

from front_office.espn.reads import CookieError, EspnReadClient, LeagueNotFound


def _client(handler):
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return EspnReadClient(
        "https://example.test/apis/v3/games/ffl", 2026, {"espn_s2": "s", "SWID": "{w}"}, http=http
    )


def test_league_request_shape_and_cookies():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["cookie"] = request.headers.get("cookie", "")
        return httpx.Response(200, json={"settings": {"name": "L"}, "teams": []})

    data = _client(handler).league(42)
    assert data["settings"]["name"] == "L"
    assert "/seasons/2026/segments/0/leagues/42" in seen["url"]
    assert "view=mSettings" in seen["url"] and "view=mRoster" in seen["url"]
    assert "espn_s2=s" in seen["cookie"] and "SWID=" in seen["cookie"]


def test_list_payload_is_unwrapped():
    def handler(_):
        return httpx.Response(200, json=[{"settings": {"name": "L"}}])

    assert _client(handler).league(1)["settings"]["name"] == "L"


@pytest.mark.parametrize(
    "code,exc", [(401, CookieError), (403, CookieError), (404, LeagueNotFound)]
)
def test_errors(code, exc):
    def handler(_):
        return httpx.Response(code, json={})

    with pytest.raises(exc):
        _client(handler).league(1)
