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
   API keys, and on the cron the same `FO_SECRET_KEY` as the worker.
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
