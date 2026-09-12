import json

from front_office.espn.capture import describe, extract_writes, import_har

HAR = {
    "log": {
        "entries": [
            {
                "startedDateTime": "2026-09-12T20:00:00Z",
                "time": 120,
                "request": {
                    "method": "GET",
                    "url": "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/2026"
                    "/segments/0/leagues/1?view=mTeam",
                    "headers": [
                        {
                            "name": "Cookie",
                            "value": "espn_s2=AEBsecret; SWID={11111111-2222-3333-4444-555555555555}",
                        }
                    ],
                },
                "response": {"status": 200, "headers": [], "content": {"text": "{}"}},
            },
            {
                "startedDateTime": "2026-09-12T20:00:01Z",
                "time": 300,
                "request": {
                    "method": "POST",
                    "url": "https://lm-api-writes.fantasy.espn.com/apis/v3/games/ffl/seasons/2026"
                    "/segments/0/leagues/1/transactions/",
                    "headers": [
                        {
                            "name": "Cookie",
                            "value": "espn_s2=AEBsecret; SWID={11111111-2222-3333-4444-555555555555}",
                        },
                        {"name": "Content-Type", "value": "application/json"},
                        {"name": "X-Fantasy-Source", "value": "kona"},
                    ],
                    "postData": {
                        "text": json.dumps(
                            {
                                "memberId": "{11111111-2222-3333-4444-555555555555}",
                                "teamId": 7,
                                "type": "ROSTER",
                                "items": [
                                    {
                                        "playerId": 4241457,
                                        "type": "LINEUP",
                                        "fromLineupSlotId": 20,
                                        "toLineupSlotId": 2,
                                    }
                                ],
                            }
                        )
                    },
                },
                "response": {
                    "status": 200,
                    "headers": [{"name": "Set-Cookie", "value": "x=y"}],
                    "content": {"text": '{"status": "EXECUTED"}'},
                },
            },
        ]
    }
}


def test_extract_writes_strips_credentials_and_keeps_shape():
    writes = extract_writes(HAR)
    assert len(writes) == 1
    w = writes[0]
    assert w["method"] == "POST" and w["host"] == "lm-api-writes.fantasy.espn.com"
    assert (
        "cookie" not in w["request_headers"] and w["request_headers"]["x-fantasy-source"] == "kona"
    )
    assert w["request_body"]["memberId"] == "{SWID}"
    assert w["request_body"]["items"][0]["toLineupSlotId"] == 2
    assert "set-cookie" not in w["response_headers"]
    assert "AEBsecret" not in json.dumps(w) and "11111111" not in json.dumps(w)
    assert "LINEUP(4241457: 20->2)" in describe(w)


def test_import_har_writes_files(tmp_path):
    har_path = tmp_path / "x.har"
    har_path.write_text(json.dumps(HAR))
    written = import_har(har_path, tmp_path / "out", "lineup")
    assert [p.name for p in written] == ["lineup-01.json"]
    assert "AEBsecret" not in written[0].read_text()
