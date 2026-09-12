import json

import httpx

from front_office.espn.writes import EspnWriteClient, LineupMove, lineup_request_body, sanitized


def test_body_matches_captured_shape():
    body = lineup_request_body(
        8, 1, "{S}", [LineupMove(4427366, 2, 20), LineupMove(3916148, 20, 2)]
    )
    assert body == {
        "isLeagueManager": False,
        "teamId": 8,
        "type": "ROSTER",
        "memberId": "{S}",
        "scoringPeriodId": 1,
        "executionType": "EXECUTE",
        "items": [
            {"playerId": 4427366, "type": "LINEUP", "fromLineupSlotId": 2, "toLineupSlotId": 20},
            {"playerId": 3916148, "type": "LINEUP", "fromLineupSlotId": 20, "toLineupSlotId": 2},
        ],
    }
    assert sanitized(body)["memberId"] == "{SWID}"


def test_client_posts_once_with_headers_and_reports_executed():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "EXECUTED", "id": "tx-1", "memberId": "{S}"})

    client = EspnWriteClient(
        2026,
        {"espn_s2": "s", "SWID": "{S}"},
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = client.lineup(1619287430, 8, 1, [LineupMove(1, 2, 20)])
    assert len(seen) == 1
    req = seen[0]
    assert req.url.path.endswith("/leagues/1619287430/transactions/")
    assert (
        req.headers["x-fantasy-source"] == "kona"
        and req.headers["x-fantasy-platform"] == "espn-fantasy-web"
    )
    assert "SWID=" in req.headers["cookie"]
    assert json.loads(req.content)["memberId"] == "{S}"
    assert res.executed and res.transaction_id == "tx-1" and res.body["memberId"] == "{SWID}"


def test_non_executed_response_is_not_executed():
    def handler(_):
        return httpx.Response(400, json={"messages": ["player locked"]})

    client = EspnWriteClient(
        2026,
        {"espn_s2": "s", "SWID": "{S}"},
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = client.lineup(1, 8, 1, [LineupMove(1, 2, 20)])
    assert not res.executed and res.status_code == 400
