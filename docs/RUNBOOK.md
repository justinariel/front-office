# Runbook

Operator steps for Front Office. Secrets never go through chat, files in the repo, or commits.

## 1. Local setup (once)

```bash
cd ~/Projects/front-office
uv sync
cp .env.example .env
uv run fo keygen            # paste the output into .env as FO_SECRET_KEY
brew services start postgresql@17   # if not running; creates nothing else
createdb front_office; createdb front_office_test   # if missing
uv run fo db upgrade
```

## 2. ESPN accounts and teams

1. Edit `config/teams.yaml`: one entry per account name, one entry per team with `league_id`,
   `team_name` exactly as it appears in ESPN, and the account it belongs to.
   The league id is the number in the league URL (`leagueId=...`).
2. For each account, sign in to fantasy.espn.com in a browser, open developer tools,
   Application > Cookies > espn.com, and copy the values of `espn_s2` and `SWID`.
3. Store them, one account at a time. Values are prompted without echo:
   ```bash
   uv run fo secrets set-espn --account main
   ```
4. Validate every league and team (AT-24). This prints the checklist to compare against the ESPN site:
   ```bash
   uv run fo secrets check-espn
   uv run fo teams validate
   ```
   Check roster slots, reception value, FAAB budget, waiver type, and the roster against the league page.
   A team is only considered validated when its ESPN team id was found.

## 3. Discord

1. Create a private server. In Server Settings > Advanced enable Developer Mode; right-click the server
   name > Copy Server ID (`FO_DISCORD_GUILD_ID`); right-click your own name > Copy User ID (`FO_DISCORD_OWNER_ID`).
2. https://discord.com/developers/applications > New Application "Front Office" > Bot > Reset Token.
   Put the token in `.env` as `FO_DISCORD_BOT_TOKEN`. Copy the Application ID from General Information.
3. Invite the bot with the permissions it needs:
   ```bash
   uv run fo discord invite-url --client-id <application id>
   ```
   Open the URL, pick the server, authorize.
4. Create channels and webhooks and post a hello:
   ```bash
   uv run fo discord setup
   ```
   This creates `#front-office`, `#alerts`, `#briefings`, `#ops`, and one `#team-<slug>` per validated team.
   Webhook URLs are stored encrypted. The watchdog reads the `#ops` webhook from the vault, so the
   URL never needs to be displayed. If a webhook URL is ever exposed: `uv run fo discord rotate-webhook ops`.

## 4. Run locally

```bash
uv run fo worker      # heartbeat, jobs, scheduler, bot
uv run fo status      # switches, heartbeat, snapshots, queue
uv run fo sync        # take snapshots now
```

## 5. Render

1. New > Blueprint > pick the repo. Render reads `render.yaml` and creates the worker, the Postgres, and the cron.
2. Set the `sync: false` environment variables in the dashboard: `FO_SECRET_KEY` (a new key from `fo keygen`,
   different from local), `FO_DISCORD_BOT_TOKEN`, `FO_DISCORD_GUILD_ID`, `FO_DISCORD_OWNER_ID`, the two model
   API keys, `HUB_REQUEST_KEY` if the owner's hub is in use (section 8), and on the cron the same
   `FO_SECRET_KEY` as the worker.
3. After the first deploy, open the worker's Shell tab and enter the cookies for each account:
   ```bash
   uv run fo secrets set-espn --account main
   uv run fo teams validate
   uv run fo discord setup
   ```
   Production secrets are encrypted with the production key, so local and Render vaults are independent.

## 6. Switches

```bash
uv run fo kill on                    # stop all execution now
uv run fo kill off
uv run fo execute-mode lineup live   # per category: lineup | add_drop | waiver; shadow is the default
```

## 7. When something breaks

- Cookie failure: `#ops` reports it from the daily health check. Re-enter with `fo secrets set-espn`.
- Watchdog alerts (stale heartbeat, Postgres unreachable, stuck urgent work) come from the cron, not the worker.
  If the worker is down, Render's dashboard shows why; the deep link in any alert is the manual path.
- Stalled execution jobs (`fo status` shows `stalled`): reconciliation is required before anything is resent.
  In M0 there are no executions; from M1 the retry card in Discord is the only path.
- A request from the hub failed or hangs in `pending`: section 8 says what each outcome means.
  `uv run fo hub-requests` lists the latest ones with their outcomes.
- `!health` in any Discord channel: heartbeat and gateway age, each model provider (and the
  provider's own words if it is refusing us), what each job lane is running, and what failed for good
  in the last 24 hours. Start here when the staff goes quiet.
- A model provider refuses every call (`#ops` tags the owner: "Anthropic rejected our API key", "is out
  of credit", "hit its spend or usage limit", "the account or organization is disabled"): everything
  on that provider is down until a person acts (the alert says what). For an expired or revoked key: create a new key at console.anthropic.com (API Keys; give
  it no expiry, or put a reminder a week before it ends), set it as `FO_ANTHROPIC_API_KEY` on Render's
  `front-office-worker` (saving restarts the worker), then disable the old key. OpenAI is the same with
  platform.openai.com and `FO_OPENAI_API_KEY`. The worker checks both keys hourly and a minute after
  each start, and posts "is answering again" once a real call works (the key check alone clears only
  a rejected key; credit and limits need a call that goes through).
- The watchdog's "background jobs failed for good" counts failures other than a provider refusing us
  and the kickoff lane's jobs; `!health` lists all of them. "kickoff status checks failed" and "T-20
  policy check failed" are the kickoff lane: check the lineup in ESPN by hand before kickoff.
- "does not have the model we asked for" names the model and the roles on it: set a model the account
  has in `ROLE_MODELS` or `ROLE_FALLBACKS` (`src/front_office/agents/base.py`) and deploy. The fault
  clears on the next answer once no role uses the old model.

## 8. The owner's hub (Pure80)

The hub can approve or reject an open card and chat with the GM. It does not write decisions itself:
it inserts a signed request and the worker runs it (DESIGN D56). The worker and the hub must hold the
same key.

1. Generate the key once, in a private shell, and do not paste it into chat, a file in the repo, or a
   commit:
   ```bash
   openssl rand -hex 32
   ```
2. Render: add `HUB_REQUEST_KEY` to the worker's environment (`render.yaml` lists it as `sync: false`,
   so a blueprint sync leaves the value alone). Vercel: set the same value as `FO_HUB_REQUEST_KEY`
   (Sensitive). The key is used exactly as written, so paste it with no space or newline at either end.
   Redeploy both.
3. First time only, in this order: let the worker deploy (its start command applies the migration that
   creates `hub_requests` and `hub_messages`), then run the hub's `front-office-setup.sql`, which
   creates the functions that insert into them. Requests sent before the worker has the key are
   refused as `disabled`; send them again once it has it.
4. Check that the worker has the key. The last line of the status output says so:
   ```bash
   uv run fo status        # ... hub requests: {"done": 12}; HUB_REQUEST_KEY set
   uv run fo hub-requests  # the latest requests, how each ended, and the message the hub shows
   ```
5. To rotate, set the new value on Render, then on Vercel, redeploying each. A request signed with the
   old key in between fails as `bad_signature` and is simply sent again.

When a request fails, the hub shows the outcome and message; `fo hub-requests` shows the same.

| Outcome | What it means | What to do |
| --- | --- | --- |
| `disabled` | `HUB_REQUEST_KEY` is not set on the worker, or is blank | Set it on Render and redeploy the worker |
| `bad_signature` | The hub and the worker hold different keys, or the request was altered | Compare the two values (a stray space or newline is enough) and set them again |
| `stale` | The request was signed more than 5 minutes before it was filed, or is dated more than a minute ahead of the database's clock, or it waited for the worker longer than 5 minutes (a chat: 40) | Send it again. If it repeats, check that the worker is up (`fo status`) and the hub's clock |
| `approved`, `rejected` | Done, exactly as a Discord tap. If the message ends "The Discord card could not be updated", the decision is recorded (an approval is executing) but the card in Discord may still show its buttons; tapping one answers "already decided" | Nothing |
| `already_decided`, `superseded`, `expired`, `mismatch` | The card's own answer, the same as a tap would get | Nothing; a newer card may be waiting in Discord |
| `replied` | The GM answered; the message says if Discord missed the post | If it did, the reply is in the hub but not in the channel |
| `error` | Anything else; the message says what: `FO_DISCORD_OWNER_ID` not set, no Discord channel for that team (`fo discord setup`), a database error while recording a decision (it may not have been recorded), the GM could not answer (a model error, an empty reply, no answer in 15 minutes, or the chat was still busy with an earlier message after 10 minutes), or the worker stopped before it reported back | Read the message. For a decision that may not have been recorded, check whether the card is still open before deciding again |

Requests wait in `pending` while the worker is down, and fail as `stale` when it returns if they have
waited more than 5 minutes (a chat: 40), counted from when the hub filed them. A request the worker
lost mid-way (it died or was restarted) sits in `working` until 10 minutes after the worker last
renewed it, which it does every minute while it runs a request, and is then failed with a message
and a note in `#ops`; it is never run a second time. The worker renews a decision for at most 10
minutes and a chat for at most 35 (10 waiting for its conversation, 15 to answer, and 10 for the
consult in flight when the 15 run out), so a turn that hangs with the worker still up is failed the
same way. Failed chats also post a line in the team's channel and a note in `#ops`. Nothing in the
logs carries the key, a signature, or a message.

**Rolling the migration back.** The hub's views `hub.requests` and `hub.gm_thread` read
`hub_requests` and `hub_messages`, so `uv run alembic downgrade` past the hub-requests migration
stops with "cannot drop table hub_messages because other objects depend on it" while the `hub`
schema exists. Before downgrading, connect as the database owner and run:

```sql
drop schema hub cascade;
```

This removes only what lives in `hub` (the views and the request functions): no Front Office table,
and neither the `pure80_hub` role nor its password. Until the next step the hub cannot read Front
Office or send it anything. After upgrading again, run the hub's `front-office-setup.sql` once more;
it rebuilds the schema, the functions and the grants, and is safe to run over whatever is there. The
downgrade itself deletes the hub's request log and its side of the chat history (Discord still has
every exchange). Any migration that drops or changes a column the hub's views read needs the same
two steps.
