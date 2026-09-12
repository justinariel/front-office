# Capturing ESPN write requests

The ESPN web client submits lineup changes and transactions as JSON to a writes host, authenticated by the
same two cookies we use for reads. We do not guess the request shape. This procedure records it.

## What to capture

One of each, on a team where the change is harmless (for example on a Tuesday, or swap two bench players):

1. A lineup change: move one player from bench to a starting slot, then move him back (two requests).
2. A free-agent add with a drop, on a player nobody wants, then drop him again.
3. A waiver claim with a bid, then cancel the claim.

## How

1. Open the league on fantasy.espn.com in Chrome, signed in to the account that owns the team.
2. Open developer tools (Cmd+Option+I) > Network. Tick "Preserve log". In the filter box type `fantasy.espn.com`.
3. Perform the action in the ESPN UI.
4. In the Network list, find the request whose method is POST or PUT to a `lm-api-writes` or similar host.
   Right-click it > Copy > Copy as cURL. Also right-click > Save all as HAR with content.
5. Paste the cURL and save the HAR into `captures/` locally. That folder is gitignored because the requests
   contain the cookies.
6. Run the importer (arrives with M1): `uv run fo capture import captures/<file>.har`. It strips the cookies,
   writes a template under `src/front_office/espn/templates/`, and prints what it found.

## What we record from each request

Host, path, method, headers other than cookies, the JSON body with player ids, slot ids, team id,
scoring period, and any bid amount replaced by placeholders, and the full response body and status.

## Hypotheses this settles

Whether a captured request replays; whether the response shape lets us fail closed; how long recapture takes.
