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


class _Trickle(httpx.SyncByteStream):
    """A body that arrives slowly, in pieces: no per-read timeout trips on it."""

    def __init__(self, body: bytes, pieces: int = 6, gap: float = 0.2):
        self.body, self.pieces, self.gap = body, pieces, gap

    def __iter__(self):
        import time

        n = max(1, len(self.body) // self.pieces)
        for i in range(0, len(self.body), n):
            time.sleep(self.gap)
            yield self.body[i : i + n]


def test_every_read_is_cut_at_the_total_budget():
    """D62: the kickoff lane's budget bounds the player reads as it bounds the league read."""
    import json

    from front_office.espn.reads import EspnError

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("view") == "kona_player_info":
            body = json.dumps({"players": [{"status": "FREEAGENT", "player": {"id": 1}}] * 50})
        else:
            body = json.dumps({"settings": {}, "x": "y" * 2000})
        return httpx.Response(200, stream=_Trickle(body.encode()))

    def client(total):
        http = httpx.Client(transport=httpx.MockTransport(handler))
        return EspnReadClient("https://espn.test", 2026, {}, http=http, total_seconds=total)

    for read in (
        lambda c: c.league(1),
        lambda c: c.free_agents(1, 7, [6], 50),
        lambda c: c.player_entries(1, 7, [1]),
    ):
        with pytest.raises(EspnError):
            read(client(0.3))
    assert len(client(None).free_agents(1, 7, [6], 50)) == 50, "no budget: read as before"
