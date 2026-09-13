import json
from datetime import UTC, datetime

import httpx

from front_office.espn.writes import EspnWriteClient, add_drop_request_body, refusal_messages
from front_office.proposals.binding import terms_hash


def test_add_drop_body_matches_capture():
    body = add_drop_request_body(8, 1, "{S}", 4360078, 4697815)
    assert body["type"] == "FREEAGENT" and body["executionType"] == "EXECUTE"
    assert body["items"] == [
        {"playerId": 4360078, "type": "ADD", "toTeamId": 8},
        {"playerId": 4697815, "type": "DROP", "fromTeamId": 8},
    ]


def test_refusal_messages_parse_espn_details():
    body = {
        "details": [
            {
                "message": "Too many players on roster (maximum 16).",
                "type": "TRAN_ROSTER_LIMIT_EXCEEDED_ONE",
            }
        ]
    }
    assert refusal_messages(body) == ["Too many players on roster (maximum 16)."]
    assert refusal_messages({"messages": ["locked"]}) == ["locked"]
    assert refusal_messages("html") == []


def test_client_add_drop_409_is_not_executed():
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["type"] == "FREEAGENT"
        return httpx.Response(409, json={"details": [{"message": "Too many players"}]})

    c = EspnWriteClient(
        2026,
        {"espn_s2": "s", "SWID": "{S}"},
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = c.add_drop(1, 8, 1, 1, None)
    assert not res.executed and res.status_code == 409


def test_terms_hash_distinguishes_item_types():
    exp = datetime(2026, 9, 14, tzinfo=UTC)
    a = terms_hash(1, 1, [{"type": "ADD", "player_id": 5}], 1, exp)
    b = terms_hash(1, 1, [{"type": "DROP", "player_id": 5}], 1, exp)
    assert a != b


def test_waiver_body_matches_capture():
    from front_office.espn.writes import waiver_request_body

    body = waiver_request_body(8, 1, "{S}", 4697815, 4870795, None)
    assert body["type"] == "WAIVER" and body["bidAmount"] is None
    assert [i["type"] for i in body["items"]] == ["ADD", "DROP"]


def test_client_waiver_pending():
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["type"] == "WAIVER"
        return httpx.Response(200, json={"status": "PENDING", "id": "claim-1"})

    c = EspnWriteClient(
        2026,
        {"espn_s2": "s", "SWID": "{S}"},
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = c.waiver_claim(1, 8, 1, 4697815, 4870795)
    assert res.pending and not res.executed and res.transaction_id == "claim-1"
