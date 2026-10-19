# Front Office — Technical Design and Decision Log

**Status:** Draft v1.1 for review · **Date:** 2026-09-12 · Companion to [PRD.md](PRD.md)

Every non-obvious choice in this document has a numbered entry in the decision log (section 14) with the alternatives considered and the condition under which we would revisit it.

## 0. Changes in v1.1

An independent review of v1 on 2026-09-12 found that several reliability guarantees were stated more strongly than the design supported. Justin confirmed the scope decisions the review questioned. This revision makes these changes, each logged as D25 through D39:

- One authorization per proposal version, written atomically with its execution record and job. The account lock is taken before the state recheck and held through readback.
- Jobs have expiring leases, heartbeats, and a reclaim policy. Execution jobs are owned by a fencing token; a reclaimed execution is never resent, and a resumed stale worker cannot send.
- An uncertain execution blocks conflicting moves until reconciliation establishes the outcome. A fresh proposal approval cannot resolve it. Retries need a separate retry authorization.
- The timeliness promise is split into measured source delay and our own detection-to-alert time, backed by thirty-second status checks and a deterministic first alert.
- Live status comes from ESPN. Sleeper's player dump is a daily source for identity, depth chart, and practice fields, not a live feed.
- Projections are ESPN's league-scoped values bound to settings and snapshot; no scalar conversion. Rest-of-season valuation is a hypothesis until a captured response shows a remaining-season horizon.
- Optimizer rules for locked bench players, missing versus zero, kickoff-order tiebreaks, and no playable replacement.
- Standing rules are owner-approved policy versions with their own authorization path, OUT-only trigger, explicit-rejection override, and evidence thresholds.
- Secrets are entered through the worker's shell on Render. A separate cron watchdog covers stale heartbeat, unreachable Postgres, and stuck urgent work.
- Evaluation freezes the decision-time information set and attaches realized outcomes separately. The Reviewer ranks from raw evidence before it critiques.
- Discovery evaluates backups whose opportunity changed, not only players other managers are already adding.
- Prompt layout and cost estimate corrected for what caching actually delivers across teams and days.
- The gate spike moves into M0 and the first milestone is one verified vertical slice. Estimates are labeled as estimates.
- The framework rationale for D3 is corrected.

---

## 1. Architecture at a glance

One Python worker process, one Postgres database, one Discord bot, one watchdog cron, two model providers. No web tier in v1. The owner's separate hub (Pure80, on Vercel) reads Front Office through views and sends signed requests that the worker runs (D56); it never writes a decision itself.

```mermaid
flowchart LR
    subgraph Sources
        E[ESPN league API<br/>per account cookies]
        N1[ESPN public news and<br/>player status]
        N2[Sleeper daily dump<br/>and hourly trending]
    end
    subgraph Worker["Render background worker (one process)"]
        S[Scheduler and job queue<br/>priorities, leases, deadlines]
        SY[League sync and<br/>kickoff-window status checks]
        NW[News ingest, dedupe,<br/>candidate discovery]
        OPT[Projections, optimizer,<br/>feasible alternatives]
        AG[Agents: Scout, Head Coach,<br/>Personnel, GM, Reviewer]
        PR[Proposal service and<br/>approval binding]
        EX[Executor: lock, recheck, intent,<br/>send, readback, reconcile]
        BOT[Discord bot]
        HR[Hub request loop<br/>verify, decide, chat]
    end
    HUB[Pure80 hub on Vercel<br/>reads views, signs requests]
    WD[Render cron watchdog]
    DB[(Postgres<br/>source of truth)]
    D[Discord server]
    LLM1[Anthropic API]
    LLM2[OpenAI API]

    E --> SY --> DB
    N1 --> NW
    N2 --> NW --> DB
    DB --> OPT --> AG
    AG <--> LLM1
    AG <--> LLM2
    AG --> PR --> DB
    PR --> BOT <--> D
    D -- Approve --> BOT --> PR --> EX
    HUB -- signed request rows --> DB
    DB --> HR
    HR --> PR
    HR --> AG
    HR -. mirror .-> D
    EX --> E
    EX --> DB
    S --> SY
    S --> NW
    S --> OPT
    WD --> DB
    WD -. webhook .-> D
```

The flow for any move: sync state, compute or detect something worth doing, let the agents judge and write it up, post a proposal, wait for approval, take the account lock, recheck state, persist intent, send one request, read back, record the outcome.

## 2. Runtime and hosting

| Component | Choice | Monthly |
| --- | --- | --- |
| Worker | Render background worker, Starter (512 MB), Python 3.12, region Ohio | $7 |
| Database | Render Postgres, Basic-256mb | $6 |
| Watchdog | Render cron job, every two minutes, same region, posts through a Discord webhook | about $1 |
| Queue and scheduler | In-process: APScheduler for cron, a `jobs` table with leases and `SELECT ... FOR UPDATE SKIP LOCKED` for work | $0 |
| Chat | Discord, one private server, one bot in gateway mode (no public URL) | $0 |
| Source control and CI | GitHub private repo `justinariel/front-office`, GitHub Actions | $0 |
| Model APIs | Anthropic and OpenAI, usage billed | see section 6 |

The worker runs its asyncio tasks in one process: the Discord gateway client and two job lanes, one for kickoff-critical jobs (status checks, the T-20 policy check, executions, reconciliation) and one for everything else (D53), plus a hub request loop with threads of its own (D56). Render restarts the process on crash. Render deploys overlap the old and new instance briefly, so two workers can exist for a short time; the lease and fencing design in section 11 assumes that. Splitting into two workers is a one-line change in `render.yaml` if the gateway and job loop ever interfere.

There is no Redis, no Celery, no FastAPI, no Vercel, and no Playwright in v1. See D8, D9, D10.

## 3. Repository layout

```
front-office/
  pyproject.toml              # uv-managed; ruff, pytest, alembic
  render.yaml                 # worker + postgres + watchdog cron blueprint
  config/
    teams.yaml                # team slug, league id, team id, ESPN account name, Discord channel
  playbook/
    <team-slug>.md            # owner preferences per team: untouchables, FAAB stance, risk appetite
  prompts/
    gm.md  scout.md  head_coach.md  personnel.md  reviewer_rank.md  reviewer_critique.md
  src/front_office/
    espn/        reads.py  writes.py  templates/  cookies.py  status.py
    news/        espn_news.py  espn_player_news.py  sleeper.py  normalize.py  dedupe.py  identity.py  discovery.py
    projections/ ingest.py  contract.py
    optimizer/   lineup.py  rules.py  alternatives.py
    agents/      base.py  gm.py  scout.py  head_coach.py  personnel.py  reviewer.py  tools.py
    proposals/   models.py  service.py  binding.py
    execution/   executor.py  handlers.py  ownership.py  reconcile.py  retry.py  policy.py  guards.py
    chat/        surface.py  discord_bot.py  cards.py  personas.py  conversation.py
    hub/         signing.py  inbox.py  process.py  loop.py
    jobs/        scheduler.py  queue.py  leases.py  handlers.py
    reports/     briefing.py  weekly_review.py  spend.py
    db/          models.py  session.py
    cli.py       # `fo` command: secrets, sync, propose, execute-mode, kill, policy
  watchdog/
    check.py                  # run by the Render cron; no dependency on the worker
  migrations/
  tests/
    unit/  fixtures/  recorded_espn/  scenarios/   # scenarios = AT-1..AT-26 from the PRD
  docs/
    PRD.md  DESIGN.md  RUNBOOK.md  CAPTURE.md
```

Prompts and playbooks are Markdown files in the repo, versioned with the code. Every agent report records the git hash of the prompt it ran with. See D17.

## 4. Data model

Postgres tables, all keyed by `team_id` where the record is team-specific. Times are stored in UTC and displayed in US Pacific.

| Table | Purpose | Key fields |
| --- | --- | --- |
| `espn_accounts` | One row per ESPN login | name, encrypted cookies, last_ok_at, last_error, cookie_first_seen_at |
| `teams` | One row per fantasy team | slug, league_id, espn_team_id, account_id, discord_channel_id, playbook_path, validated_at |
| `league_snapshots` | Full league state as read, never mutated | team_id, scoring_period, taken_at, payload, content_hash, settings_hash |
| `players` | Identity map across sources | espn_id, sleeper_id, name, nfl_team, position, status, depth_chart_position, depth_chart_order, updated_at |
| `news_items` | Every ingested item | source, source_id, published_at, fetched_at, headline, body, player_ids[], content_hash, triage |
| `candidates` | Discovery output | player_id, reason (trending, ownership_jump, opportunity), cause_news_id, expires_at |
| `projections` | Per player per scoring period per league | player_id, team_id, season, scoring_period, settings_hash, snapshot_id, source, fetched_at, points_league, components, horizon, is_missing |
| `agent_reports` | Every agent run | team_id, role, stage, provider, model, prompt_hash, input_ref, output, sources[], usage, cost_usd, latency_ms |
| `proposals` | Versioned, immutable per version | team_id, kind, version, status, items, reasoning, expected_gain, risks, sources[], expires_at, supersedes_id, report_id, terms_hash, origin (agent or fast_path) |
| `approvals` | Exactly one per proposal version | proposal_id, version, terms_hash, approver_discord_id, message_id, decision (approve or reject), created_at. **Unique (proposal_id, version)** |
| `executions` | One per authorization | authorization_kind (exact_move or policy), authorization_ref, idempotency_key, state, mode, owner_token, lease_expires_at, intent_persisted_at, sent_at, request, response, readback, reconciliation, attempts, started_at, finished_at. **Unique (authorization_kind, authorization_ref)** |
| `retry_authorizations` | Owner consent to resend a reconciled execution | execution_id, reconciliation_hash, approver_discord_id, created_at |
| `policy_versions` | Standing rules as approved records | team_id, kind, policy, terms_hash, approved_by, approved_at, enabled, enabled_at, superseded_by |
| `policy_firings` | Every simulated or live firing | policy_version_id, event_ref, mode (shadow or live), fired_at, matched_owner_decision, execution_id |
| `decision_records` | Frozen decision-time information sets | team_id, proposal_id, snapshot_id, projection_ids[], news_ids[], feasible_set, staff_choice, unchanged_choice, optimizer_choice, expected_points{}, created_at |
| `outcomes` | Realized results attached later | decision_record_id, realized_points{}, waiver_result, accepted, computed_at |
| `jobs` | Work queue | kind, priority, run_at, deadline, payload, idempotency_key (unique), status, owner, owner_token, lease_expires_at, heartbeat_at, attempts, max_attempts, last_error |
| `heartbeats` | Worker liveness | worker_id, last_beat_at, version |
| `model_calls` | Every provider call | report_id, provider, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, latency_ms |
| `settings` | Global switches | execution_mode per category (shadow or live), kill_switch, daily_write_cap, weekly_write_cap |
| `hub_requests` | Signed requests from the owner's hub and how each ended (D56) | nonce (unique), kind (decision or chat), proposal_id, version, decision, team_slug, body, requested_ms, signature, status (pending, working, done, failed), outcome, message, claimed_at, finished_at |
| `hub_messages` | The hub's side of each chat exchange that began there | request_id, role (owner or gm), body |

Rules that keep this honest:

1. A snapshot is never updated. A new read is a new row. Proposals reference the snapshot they were built from.
2. A projection used in a decision is never overwritten. A newer fetch is a new row.
3. A proposal version is immutable. Changing anything creates a new version that supersedes the old one and voids its approvals.
4. There is exactly one authorization per proposal version, and exactly one execution per authorization. Those two unique constraints, plus the atomic insert in section 11.1, are what make concurrent taps and retries safe.
5. Every execution states who authorized it: an exact-move approval or an owner-approved policy version. There is no third kind.
6. A decision record is written when the proposal is posted, before any outcome is known, and is never edited.

## 5. Agent architecture

### 5.1 Pattern: deterministic pipeline, agents at the judgment points

Code does everything that has a right answer: fetching, deduping, identity resolution, discovery, projection binding, lineup optimization, feasible-alternative generation, rules validation, approval binding, execution, reconciliation, readback. Agents do the things that require judgment or prose: what news matters and to whom, which side of a near-tie to take, what a free agent is worth to this roster, what bid to place, how to explain a decision, and whether a proposal survives an independent look.

This is the single most important design choice in the document (D4). It keeps the organization real as an experience and as a division of labor, while keeping every number reproducible and every dangerous step testable.

### 5.2 Harness: Pydantic AI

Justin chose mixed providers with the best model per role. The harness is **Pydantic AI**: a small Python library where an agent is a model string, an instruction, a typed output, and decorated tool functions. Anthropic models are `anthropic:claude-opus-5`; OpenAI models are `openai:gpt-5.6-luna`. Swapping a role's model is a one-string change, which is what the model A/B protocol in section 10 needs.

What we use from it: typed structured outputs validated by Pydantic, tool registration by decorator, per-agent model and settings, retries on validation failure, usage accounting per run. Anthropic-specific settings (adaptive thinking, effort, prompt caching of instructions and tools) are exposed natively through its Anthropic model settings, and OpenAI settings likewise. It requires the `anthropic` 1.x SDK.

What we do not use: its graph or durable-execution layers. Orchestration stays in our own code so it is readable.

Alternatives and why not: see D3, corrected in v1.1.

### 5.3 The roles as agents

Every agent has the same shape: an instruction file in `prompts/`, a typed input built by code, a typed output consumed by code, a fixed tool list, and a model. Agents never call ESPN write endpoints. Only the executor does, and the executor is not an agent.

| Role | Runs when | Input (built by code) | Output (typed) | Tools |
| --- | --- | --- | --- | --- |
| **Scout** (triage) | Every new news item in the triage scope (rostered, watchlist, trending, ownership jump, opportunity candidate) | The item, the affected players, their current status, depth-chart context, the last known item about them | `severity`, `affected_teams[]`, `status_change`, `opportunity_for[]`, `action_needed`, one-line summary | none |
| **Scout** (briefing) | Daily 7:45am | Triage results since last briefing, grouped by team, plus new candidates | Briefing text per team | none |
| **Head Coach** | Thursday and Sunday lineup runs; after any kickoff-window fast alert | Optimizer result, current lineup, near-ties within a configurable margin, news on involved players, kickoff times | `lineup_decision` with per-slot reasoning, `flags[]`, `confidence` | `get_news(player)`, `compare(player_a, player_b)` |
| **Personnel Director** | Tuesday waiver run; daily free-agent scan; on a Scout `action_needed` or a new opportunity candidate | Roster with projections, free-agent pool ranked by code, FAAB budget and league bid history, playbook, Scout flags, candidates | Ranked `claims[]` each with add, drop, bid, weekly value, `season_outlook` with its evidence, risk; `trade_ideas[]` | `get_news`, `compare`, `get_free_agents(position)`, `get_transaction_history()` |
| **Reviewer** stage 1 (rank) | Any Personnel claim above the FAAB or ownership thresholds; any drop of a top-N player | The raw evidence bundle: roster, projections, pool, league rules, news items, and the feasible alternatives generated by code. Not the proposal | Independent ranking with reasons | none |
| **Reviewer** stage 2 (critique) | Immediately after stage 1 | Its own ranking, then the proposal and the GM's reasoning | `verdict` (concur or dissent), `concerns[]`, `missing_evidence[]` | none |
| **GM** (proposal) | After Head Coach or Personnel produces output | Specialist outputs, Reviewer verdict, playbook, league context | The proposal card text, ordered action items, expected gain, risks, deadline | none |
| **GM** (conversation) | On a Discord mention, under a time and token cap | Thread history, team context | Free text with citations | `get_roster`, `get_projections`, `get_matchup`, `get_news`, `compare`, `get_free_agents`, `ask_scout`, `ask_head_coach`, `ask_personnel` |

The kickoff-window fast alert is not an agent. Code detects the status change, runs the optimizer, builds a versioned proposal, and posts it. The Head Coach explains afterward in the thread.

The three `ask_*` tools run the specialist agents in-process with their own models and return their typed output to the GM. That is how "the GM coordinates specialists" is implemented: a tool call, not a message bus. See D4.

### 5.4 Models per role

Prices are per million tokens, input and output, checked 2026-10-04 (D51). Direction revised 2026-09-21 (D49): the owner chose cost over ceiling after the first weekly bills; spend stays reported weekly. Effort is the main lever on what a Claude call costs, because thinking bills as output; it is set per role in `ROLE_EFFORT`.

| Role | Default model | Settings | Why this one | A/B alternative |
| --- | --- | --- | --- | --- |
| Scout triage | `openai:gpt-6-luna` ($0.10 / $0.50) | short output, strict schema | Highest-volume call in the system. A classification task with a fixed schema. Luna is a tenth the price of the cheapest Anthropic model and adequate for it | `anthropic:claude-haiku-4-5` ($1 / $5) |
| Scout briefing | `anthropic:claude-sonnet-5-5` ($2 / $10) | adaptive thinking, effort low | Daily prose over structured input | `openai:gpt-6.1-sol` ($2 / $10) |
| Head Coach | `anthropic:claude-sonnet-5-5` | adaptive thinking, effort medium | Reasoning over an optimizer result with a small news overlay | `openai:gpt-6.1-sol` |
| Personnel Director | `anthropic:claude-sonnet-5-5` | adaptive thinking, effort high | The highest-judgment task, priced by the owner's D49 call: cost over ceiling, kept in D51. Promote to Opus 5.5 if Tuesday reviews show waiver decisions getting worse | `anthropic:claude-opus-5-5` ($4 / $20) |
| GM proposal and conversation | `anthropic:claude-opus-5-5` ($4 / $20) | adaptive thinking, effort medium in chat and high for playbook drafts; cache on role instructions and tool definitions | Consolidation, prose, and multi-turn tool use in threads | `openai:gpt-6.1-sol` |
| GM notes, game-day updates, injury research | `anthropic:claude-sonnet-5-5` | adaptive thinking, effort low | Short informational blurbs over data the code already computed, and a few web searches per flagged player (roles `gm_notes`, `game_update`, `research`) | Claude Haiku 5.5 when it ships |
| Reviewer, all stages | `openai:gpt-6.1-sol` ($2 / $10) | reasoning on, strict schema | A different model family from GM and Personnel. This is diversity, not a guarantee; whether it catches errors is measured in section 10 | `anthropic:claude-opus-5-5` if GM ever moves to Sol |
| Not used | `claude-fable-5-1`, `gpt-6-astra` ($10 / $50); `claude-haiku-4-5` | | Top-tier reasoning with long turn times, priced for problems this system does not have. Haiku 4.5 may retire from 2026-10-15; Haiku 5.5 is the candidate for the short writers once released | |

Every Anthropic role keeps the model it ran on before D51 in `ROLE_FALLBACKS`: a request the new model rejects (HTTP 400) is retried once there, with the answer through an output tool instead of native JSON. The spend report shows a fallback as its own row.

Two rules apply to every call: a per-run output token cap, and every call logged to `model_calls` with cost. No model ever sees a cookie, a token, or a secret.

### 5.5 Prompts, playbooks, and caching

Each prompt is rendered in a fixed order: role instructions and tool definitions (shared by every team); then the team block, which is league rules rendered from the snapshot plus the team playbook; then the volatile input. Only the first segment is shared across teams, so cross-team cache reuse covers the role prefix and nothing else. The daily briefing runs once a day and gets no cache benefit across days. Where caching does pay: multi-turn GM threads, the Personnel Director's tool loop on waiver night, and bursts where several teams run the same role within a few minutes. Cache writes cost more than uncached input on the first call, so a segment is only marked cacheable when a second call within the window is expected. Cache reads and writes are both logged so the assumption is checked, not believed.

Playbooks have two layers. `playbook/DOCTRINE.md` is the standing charter every role operates under: win first, evidence before opinion, precise actions, one owner. Each team file adds owner-specific sections (untouchables, handcuffs, watchlist, risk posture) that the GM drafts from evidence and the owner approves through a playbook proposal card, so the owner is never asked to write doctrine. The Personnel Director and GM read both on every run (D40).

## 6. Cost estimate

Assumes three teams and the cadence in section 9, with the corrected caching assumptions: no cross-day reuse, role-prefix reuse across teams, and full reuse within a thread or a tool loop. Each additional team adds roughly the per-team column. These are estimates against which the weekly spend report is compared.

| Item | Volume | Per month (3 teams) | Per extra team |
| --- | --- | --- | --- |
| Scout triage on Luna | ~80 items/day in scope after dedupe, ~1.5k in / 0.2k out | $1.50 | $0.40 |
| Scout briefing on Sonnet 5 | 1/day, ~12k in / 1.5k out, uncached | $3 | $0.80 |
| Head Coach on Sonnet 5 | ~3 runs/week/team plus kickoff events, ~15k in / 2k out | $4 | $1.20 |
| Personnel on Opus 5 | ~4 runs/week/team, ~40k in (tool loop partly cached) / 6k out | $28 | $9 |
| GM on Opus 5 | ~5 proposals/week/team plus ~30 thread turns/week (threads cached) | $35 | $8 |
| Reviewer on Sol, two stages | ~4/week total, ~35k in / 4k out | $4 | $1.20 |
| Hosting and watchdog | worker + Postgres + cron | $14 | $0 |
| **Total** | | **about $90** | **about $21** |

## 7. Data sources, identity, and the projection contract

| Need | Source | Access | Cadence | Status |
| --- | --- | --- | --- | --- |
| League settings, rosters, free agents, transactions, matchups, kickoff locks, projections, player injury status | ESPN league API (the `lm-api-reads` host) via the `espn-api` library plus a thin raw client | Two cookies per ESPN account | Full sync every 10 minutes; status-only reads every 30 seconds inside kickoff windows | Community library, proven for reads; validated per league in M0 (AT-24) |
| NFL news | ESPN public NFL news feed | No auth | Every 5 minutes; every 2 minutes in kickoff windows | Confirmed live 2026-09-12 |
| Player-specific fantasy news | ESPN fantasy player news endpoint | No auth | Same as above | Responds; per-player query verified in M0 |
| Identity map, depth chart position and order, practice participation | Sleeper player dump | No auth | Once daily, as Sleeper's documentation asks | Confirmed live 2026-09-12; carries ESPN IDs |
| Trending adds and drops | Sleeper trending endpoint | No auth | Hourly | Confirmed live 2026-09-12 |
| Kickoff times, official inactives | ESPN scoreboard endpoint | No auth | Every 2 minutes in windows | Verify in M0 |
| Historical stats for evaluation | nflverse weekly data | Public files | Weekly | M4, evaluation only |
| Expert consensus and disagreement | FantasyPros API | Paid subscription | | Deferred, D14 |

**Live status.** Kickoff-window swaps are driven by ESPN's own player status in the league feed and by ESPN news, not by Sleeper. How quickly ESPN reflects an official inactive is a measured quantity (source delay), recorded per event from Week 2 and reported weekly. If it proves too slow, the scoreboard endpoint's inactive data is the next candidate, and that is a documented hypothesis, not a fallback that is assumed to work.

**Identity.** ESPN player ID is primary. Sleeper's daily dump maps Sleeper IDs to ESPN IDs and provides names, teams, positions, and depth-chart fields. A news item that cannot be resolved to a player ID is stored but never reaches a model, and the daily `#ops` post lists unresolved counts.

**Discovery.** Triage scope is the union of: players on any of our rosters; watchlists; the top trending adds; players whose ESPN ownership changed by more than a threshold in 24 hours; and opportunity candidates. An opportunity candidate is created when a news item is classified as an injury, suspension, or depth-chart demotion for a player at a position on an NFL team: every player on that team at that position with a lower depth-chart order becomes a candidate for seven days, whether or not anyone rosters or watches him. Candidates are capped per day so a busy news day cannot flood the Personnel Director. Trending and ownership signals reflect what other managers already did; the opportunity path is the one that can be early.

**Projection contract.** v1 uses ESPN's league-scoped projected points exactly as ESPN computes them for that league, bound to the league, the scoring period, a hash of the scoring settings from the same snapshot, and the snapshot ID. Stat components are stored when ESPN provides them, for future local scoring. A missing projection is stored as missing, never as zero. No scalar total is ever converted between scoring systems. A proposal whose projections carry a different settings hash than the league's current settings is blocked (AT-16).

**Rest-of-season value.** The `espn-api` library exposes a season-total projection field, which does not by itself establish a remaining-season forecast or how it updates during the season. Until a captured response shows the horizon and update behavior, the Personnel Director's `season_outlook` is built from weekly projections, role and depth-chart evidence, and ownership trend, and is labeled as such. A rest-of-season valuation is promised only after that capture (D31).

**Freshness.** Every item carries `published_at` from the source and `fetched_at` from us. A proposal shows both for each source it cites. A kickoff-window swap refuses evidence older than a configured age.

## 8. Lineup optimizer

A deterministic assignment problem, not a model call. Slots are expanded from league settings (for example QB, RB, RB, WR, WR, TE, FLEX, D/ST, K). Each player's league-scoped projected points go into a cost matrix against every slot they are eligible for; ineligible cells are forbidden. The solver is `scipy.optimize.linear_sum_assignment`. Rules layered on top, each unit-tested (AT-15):

- A starter whose game has started is pinned to his current slot.
- A bench player whose game has started is excluded from the candidate set; he cannot be moved into the lineup.
- A missing projection is not zero. The player is flagged, and a proposal that depends on him says so.
- Bye-week and confirmed-out players project to zero for this scoring period.
- IR slots are never touched by the optimizer; moving a player in or out of IR is a roster move owned by the Personnel Director.
- When two assignments are within the near-tie margin, prefer the one that preserves the most legal pivots: earlier kickoffs in fixed slots, the latest kickoff among comparable players kept on the bench, and the FLEX chosen so that a later swap remains possible if an earlier game brings bad news. This rule is specified in `optimizer/rules.py` with worked examples before it is implemented.
- When no eligible, unlocked, projected replacement exists, the optimizer returns that fact explicitly and the proposal states it rather than silently starting a zero.

Near-ties that survive the pivot rule go to the Head Coach with the news on both players. Everything else is decided by the numbers. Win probability and custom projection adjustments are not in v1 (D15). The optimizer also emits the feasible-alternative set (every legal lineup within the margin) that the Reviewer's stage 1 receives.

## 9. Scheduling, priorities, and deadlines

All owner-facing times are US Pacific; kickoff windows use the actual kickoff instants. The scheduler reads kickoff times and waiver deadlines from data, not from constants. Every scheduled occurrence has a durable ID (kind, team, occurrence time) used as the job's idempotency key, so a restarted scheduler never enqueues the same occurrence twice.

Jobs carry a priority: **urgent** (approval handling, executions, reconciliation, kickoff-window status checks and fast alerts), **normal** (sync, triage, proposals, briefings), **background** (GM conversation, weekly review, spend). Each job lane always takes the highest-priority runnable job of its kinds; the kickoff lane takes only status checks, the T-20 policy check, executions, and reconciliation, none of which calls a model, so a model call in the other lane never delays them (D53). Conversation jobs run under a wall-clock and token cap and yield between tool calls, so a long thread cannot hold the loop while an approval waits. Every job has a deadline; a job that passes its deadline without progress is what the watchdog looks for (section 11.9).

| Job | Cadence | Priority |
| --- | --- | --- |
| League sync, per team | Every 10 minutes; every 5 minutes through the waiver processing window | normal |
| Kickoff-window status check, per team | Every 30 seconds from 120 minutes before any kickoff involving a rostered player until kickoff | urgent |
| News ingest | Hourly (owner's call, 2026-09-13, to ease API load); more often only inside kickoff windows | normal, urgent in windows |
| Sleeper player dump | Daily 5:00am | background |
| Sleeper trending | Hourly | background |
| Scout triage | On each new item in scope | normal |
| Fast alert | On a status change for a starter inside a window | urgent |
| Morning briefing | Daily 7:45am, after the Personnel scan | normal |
| Lineup proposal, per team | Thursday 9:00am and Sunday 8:00am; on any Scout `action_needed` affecting a starter | normal |
| Waiver proposal, per team | Four hours before the league's waiver deadline | normal |
| Waiver results reconciliation, per team | After the league's processing time | urgent |
| Free-agent scan, per team | Daily 7:00am; within the hour on high-severity news (3h throttle per team); Tuesday 4:00pm claim pass | normal / urgent |
| Weekly review, per team | Tuesday 9:00am | background |
| Spend report | Monday 9:00am | background |
| Cookie and source health | Daily 6:00am, posts to `#ops` on any failure | normal |
| Worker heartbeat | Every 30 seconds | in-process, not a job |
| Hub requests | On a `hub_requests` notification, polled every 3 seconds as the fallback | in-process loop with its own threads, not a job (D56) |

Hub requests are not jobs. The hub's SQL functions can insert into `hub_requests` but not into `jobs`, and the table already has what the queue gives a job: a `SKIP LOCKED` claim, a lease, and terminal states. Neither lane suits them: the kickoff lane carries no network or model waits (D53), and the other lane runs one job at a time behind Personnel and Scout runs that last minutes, so an approval would wait behind a model call and a hub chat would answer slower than the same message in Discord. A decision and a chat message each get a serial consumer on a thread pool of their own, like owner chat in Discord (D54). An approval still reaches the executor the usual way: `decide()` writes the urgent `execute` job in the same transaction.

## 10. Evaluation and learning

Two things are kept apart on purpose: what was knowable at decision time, and what happened.

When a proposal is posted, a `decision_record` freezes the snapshot, the projection rows, the news items, the feasible-alternative set, and three choices with their expected points at that moment: the staff's choice, Justin's unchanged lineup, and the bare optimizer's lineup. After the week, an `outcomes` row attaches realized points for each of the three, and for waiver claims the result. The counterfactual is computed from the frozen record only; AT-25 proves that changing the source data afterward does not change the metric.

Per team, per week, the review reports: expected-points delta of the staff's choice against both baselines at decision time (decision quality); realized delta against both baselines (outcome); hindsight regret against the best lineup in retrospect, labeled as an outcome metric that uses later information; proposal acceptance rate; execution success rate; projection error by source; alert usefulness from Justin's reactions; and, for the Reviewer, how often a dissent was followed and whether followed dissents outperformed.

Model A/B protocol, from M4: for a role, run the default and the alternative on the same frozen decision records for the past N weeks, show Justin both outputs blind for judgment tasks, and use the decision-quality and outcome metrics for measurable ones. A swap is made only on evidence. Every agent run is stored with its prompt hash so prompt changes can be evaluated the same way.

## 11. Approval, execution, and safety

### 11.1 Approval binding, one authorization per version, atomic insert
`terms_hash` is the SHA-256 of the canonical JSON of team, week, ordered action items (player IDs, slots, bid), proposal version, and expiry. The Discord button carries `proposal_id:version`. On tap, the bot checks the tapper's Discord user ID against the owner, loads the proposal, recomputes the hash, and refuses if the version is superseded, expired, or the hash differs. It then inserts, in one transaction, the approval row, the execution row in state `queued` with `authorization_kind = exact_move`, and the urgent job. The unique constraint on (proposal_id, version) makes a concurrent second tap fail its insert; the bot catches that and reports the existing state (AT-1). A Reject tap writes an approval row with `decision = reject`, which also consumes the version's single authorization and is what standing rules check (section 11.8).

**From the hub.** The owner's hub can send the same decision as a signed request (D56). The worker verifies it, then calls the handler a button tap calls, as the owner and with no message id, so every guard above applies unchanged: owner, version, expiry, terms hash, and the atomic insert. The in-place card edit (status line, buttons cleared, logged for the GM) follows the commit and is best effort, for a tap as for a hub request: a Discord error, or an edit that lands and then times out, can neither roll back a decision nor leave a card announcing one that was not recorded, and a Discord outage does not stop the owner deciding from his hub. When the edit fails, the outcome's message says the card could not be updated. A card decided on one surface answers `already_decided` on the other, and the unique authorization still allows one execution. The request's outcome is the `decide()` status and its message. The decision is exactly `approve` or `reject` at every layer: the table's check, the worker's verification (a verb that is neither is refused as `error` once the signature has proved the row genuine), and `decide()` itself (`mismatch`, nothing written), which once treated anything not spelled `reject` as an approval. The hub's database login can insert requests but cannot make one the worker will run: each carries an HMAC-SHA256 over its canonical fields made with `HUB_REQUEST_KEY`, and is refused when the key is not set (`disabled`), the signature does not match (`bad_signature`), or it is stale (`stale`): signed more than five minutes before the row was filed or dated more than a minute ahead of the database's clock, or left waiting for the worker longer than five minutes (forty for a chat). Those times are read from the row's own `created_at`, the database's clock, which the hub cannot set, and not from when the worker happens to reach it.

### 11.2 Execution state machine and lock order
States: `queued → claimed → locked → rechecked → intent_persisted → sent → verified`, with `failed(reason)`, `uncertain`, `not_applied`, and `reconciled` as the other terminal or waiting states.

Order of operations, and the reason for the order:

1. **Claim** the job with a lease (section 11.3).
2. **Lock** the ESPN account: a Postgres session-level advisory lock keyed by account, with a bounded wait. The lock is taken *before* the recheck so that two executions on the same account cannot both validate against the same roster (AT-4). It is held through readback.
3. **Recheck** fresh state under the lock: roster, availability, lock status, budget, deadline, and the absence of any uncertain execution touching the same players or slots. Any material difference stops with `failed(state_changed)` and posts a new proposal version.
4. **Persist intent**: write the exact request that is about to be sent, and move to `intent_persisted`, committed before any network call. From this state onward the execution is never resent by anyone (section 11.3).
5. **Send** after a compare-and-set that moves `intent_persisted → sent` only if this worker's `owner_token` still matches. If the compare-and-set fails, abort without sending (AT-7). Then send exactly one request, respecting the ten-second per-account spacing and the caps.
6. **Verify**: read back the state and diff it against the expected state. Match → `verified`. Mismatch → `failed(partial)` with both states (AT-22). No response or a timeout → `uncertain` (section 11.4).
7. **Release** the lock.

### 11.3 Ownership, leases, and reclaim
Every job claim sets `owner`, `owner_token` (a fresh value per claim), `lease_expires_at`, and starts heartbeats that extend the lease. A job whose lease has expired can be reclaimed by any worker, which bumps `owner_token`. An expired lease does not prove the original worker is dead; it may be stalled and resume. The reclaim policy therefore depends on the job kind:

- **Research jobs** (sync, ingest, triage, proposals, reports) are idempotent by key and simply rerun.
- **Execution jobs** are reclaimed with a fence and a grace period, and the reclaiming worker's action depends on the recorded state. If the state is before `intent_persisted`, the reclaimer restarts from step 2, and any later action by the stale worker fails its compare-and-set. If the state is `intent_persisted` or `sent`, the reclaimer does **not** send. It fences the token, waits a grace period longer than the HTTP timeout so any in-flight request from the stale worker has landed or died, and then runs reconciliation (section 11.4). The stale worker, on resuming, finds its token invalid at the next state transition and aborts.

Attempts are capped per job. A job that exhausts attempts goes to `failed` and `#ops`.

### 11.4 Uncertain executions, reconciliation, and retry authorization
An execution is `uncertain` when a request may have reached ESPN but the outcome is unknown: a timeout after send, a lost response, a stale worker fenced after intent. While uncertain, it blocks every proposal on that team that touches the same players or slots, and the recheck in step 3 refuses them (AT-6). Standing rules do not fire for that team.

Reconciliation reads the roster and transaction state twice, separated by a delay, to allow propagation, and compares to the persisted intent. Applied → `verified`. Not applied → `not_applied`. Still ambiguous → stays `uncertain`, alerts `#ops`, and waits; Justin can resolve it by confirming the ESPN state from the app through a manual-reconciliation card, which records his confirmation as the reconciliation result.

Nothing retries automatically. A `not_applied` execution posts a retry card showing the reconciliation evidence. A retry requires a `retry_authorizations` row referencing the execution and a hash of that reconciliation, created only by Justin's tap. A fresh approval of the original proposal, or of a new proposal for the same move, cannot serve as retry consent and is refused while the execution is uncertain, because ESPN may already hold the first submission. Once a retry is authorized, a new execution row is created with `authorization_kind = exact_move` referencing the retry authorization, and it goes through the full sequence again.

### 11.5 ESPN writes: what is known and what is a hypothesis
The ESPN web client submits lineup changes and transactions as JSON to a writes host, authenticated by the same two cookies used for reads. That is the extent of what is established. Everything below is a hypothesis until the gate spike in M0 and the vertical slice in M1 confirm it: that a captured request replays successfully; that the response shape is stable enough to fail closed on; that the cookies last the season; that recapture after an ESPN change is quick.

`docs/CAPTURE.md` documents the procedure: Justin performs one lineup swap, one free-agent add/drop, and one waiver claim followed by its cancellation on the ESPN website with the browser's network panel recording, then exports the requests. From the capture we build request templates with placeholders, a handler per action, and recorded-fixture tests. Each transaction category is validated separately and goes live separately (AT-27, AT-28). Handlers fail closed: any unexpected status or response shape produces `uncertain`, not `failed`, because a surprising response does not prove nothing happened.

Every alert carries a deep link to the ESPN roster page so Justin can act by hand. That is a degraded mode. It does not satisfy the requirement that approved moves are completed for him, and it is not the plan. If replay fails the gate, browser automation is the next candidate and reopens the gate.

### 11.6 Cookies and secrets
`fo secrets set espn --account <name>` runs on the worker through Render's shell for the service, so the Fernet key in the worker's environment is available to it. The command prompts without echo, encrypts, and stores the ciphertext in `espn_accounts`. Nothing about the cookies passes through chat, a local file, or a commit. The worker decrypts in memory at use. A logging filter redacts anything that looks like either cookie, and AT-23 asserts none appear in stored agent inputs. A daily read per account checks validity and posts to `#ops` on failure, with re-entry instructions. `cookie_first_seen_at` lets the weekly report state observed cookie lifetime instead of assuming it.

`HUB_REQUEST_KEY` (D56) is an environment variable on the worker, not a vault entry, shared with the hub as its `FO_HUB_REQUEST_KEY`. The worker registers it with the log redactor, never logs a signature or a message body, and refuses every hub request while it is unset.

### 11.7 Modes, switches, caps, and priorities
`execution_mode` is per action category and starts as `shadow`: every execution runs through lock, recheck, and intent, records what it would have sent, and stops. Justin flips a category to `live` after that category passes its gate. `kill_switch` stops all execution immediately, while approvals continue to be recorded so nothing is lost; it is toggled with `fo kill on|off` or a Discord command. Daily and weekly write caps are enforced per account in the executor, not in the agents (AT-20). Urgent jobs preempt normal and background jobs at the queue (section 9).

### 11.8 Standing rules as approved policy versions
A standing rule is a `policy_versions` row: the policy text and parameters, a terms hash, and Justin's approval recorded through a policy card in Discord, which looks like a proposal card and is bound to his user ID the same way. Enabling, changing, or disabling a rule creates a new version; only one version per team and kind is enabled at a time.

The only v1 rule is `inactive_swap`: if a starter's ESPN status becomes OUT (or he appears on the official inactive list) inside a kickoff window, and by a configured number of minutes before kickoff Justin has neither approved nor rejected the fast-alert proposal for that event, move the best-projected eligible unlocked bench player into that slot. DOUBTFUL does not qualify. The rule never adds or drops a player and never touches IR.

Guards, all tested in AT-13: an explicit rejection of the fast alert for the same event disables the rule for that event; an uncertain execution on the team disables the rule; the rule runs through the same executor sequence with `authorization_kind = policy` and `authorization_ref = policy_version_id`, so lock, recheck, intent, send, and readback all apply; when it fires live it posts what it did, why, and the evidence in `#alerts`.

Enablement criterion, tested in AT-14: the rule has run in shadow on the team for at least two weeks; at least three qualifying events occurred in that time (a starter went OUT inside a window) and every simulated firing matched what Justin then approved; the replay suite of historical OUT events passes; and the failure tests pass (rejection override, uncertain block, DOUBTFUL non-trigger, no playable replacement). Weeks with zero qualifying events do not count toward the criterion.

### 11.9 Watchdog
A Render cron job runs `watchdog/check.py` every two minutes in the same region. It has its own database connection and its own Discord webhook URL, and no dependency on the worker's process, gateway, or code path. It alerts when: the newest heartbeat is older than two minutes (AT-10); Postgres cannot be reached, in which case it posts through the webhook alone (AT-9); any urgent job has passed its deadline without a state change (AT-8); or any execution has been in `sent` longer than the verification budget. Alerts repeat on a backoff until the condition clears.

Shared failure modes with no independent path in v1, stated plainly: a Render-wide or region outage takes out both worker and watchdog; a Discord outage silences both. The deep link in every alert and the ESPN app remain the manual path in those cases.

## 12. Discord design

One private server. Channels: `#front-office` for GM conversation and anything cross-team; one `#team-<slug>` channel per team for that team's proposals and approvals; `#alerts` for kickoff-window and deadline items across teams; `#briefings` for the daily post; `#ops` for health, cookie status, uncertain executions, retry cards, and spend.

Each proposal is one message with an embed and three buttons: Approve & Execute, Reject, Discuss. Discuss opens a thread where the GM answers. The message is edited in place as state changes: approved, locked, sent, verified with readback, uncertain with what is known, not applied with a retry card, failed with reason. Button custom IDs are `approve:<proposal_id>:<version>` and are re-registered on startup so buttons survive restarts. Retry cards and manual-reconciliation cards carry the execution ID and the reconciliation hash. Policy cards carry the policy version ID.

Roles post through per-channel webhooks with their own display name and avatar. The watchdog has its own webhook in `#ops`. Only Justin's Discord user ID can approve, reject, authorize a retry, confirm a reconciliation, or approve a policy; anyone else tapping a button gets a polite refusal. The one other route is a hub request signed with `HUB_REQUEST_KEY` (D56), which the worker runs as the owner and which can approve or reject a card and talk to the GM, nothing else.

**Chat from the hub.** The GM's memory is a `conversations` row keyed by the id of the Discord channel (or thread) the owner talks in; the bot passes the slug of a `#team-<slug>` channel and none in `#front-office`. A hub message uses the same pair: a team's `discord_channel_id` and slug, or `#front-office` and no team, so the GM remembers both surfaces. The worker posts the owner's message in that channel first ("📱 Justin (from the hub): …", split under Discord's limit), then the GM's reply with the GM persona, split as the bot splits it. Neither goes into the channel log: its eight posts are for the cards, notes and game updates the GM cannot otherwise see, the exchange is already in the shared history, and a Discord turn logs no chat there either. The hub keeps only the exchanges that began in it (`hub_messages`); Discord has all of them. If Discord refuses a post, the reply is still stored for the hub and the request's message says so; if the GM cannot answer, the channel gets a line saying so and `#ops` a note, as in D54. Turns on one conversation never overlap, whichever surface they come from: `chat()` takes a per-conversation Postgres advisory lock, so a turn that is waiting simply starts when the earlier one ends; `!reset` takes the same lock, waits a few seconds for a turn that is finishing, and otherwise declines, because the turn would write the cleared memory back. A turn's clock starts when it holds its conversation, not while it queues: the bot lines up one chat's messages in-process first (an asyncio lock per conversation, taken before a message takes a slot, so a queued message holds no slot and no thread and says "Waiting for the GM to finish your earlier message."), and `chat()` reports `on_wait` when the conversation is busy and `on_acquired` when it is the turn's, which restarts the bot's deadline and "still on it" note and starts the hub's fifteen-minute timer; the request's lease needs no such start, since the worker renews it for as long as it runs the request (D56 e).

The chat layer sits behind a small `ChatSurface` interface (post, edit, thread reply, register buttons) so Slack could replace Discord by implementing one module.

## 13. Build sequence with gates

| Step | Deliverable | Gate to proceed | Estimate |
| --- | --- | --- | --- |
| M0 | Repo, CI, migrations, `fo secrets` through Render shell, ESPN reads for every account, settings and roster snapshot per team, Discord bot posts a hello, watchdog cron alive. Gate spike: capture one lineup change and replay it once on one team | AT-24 per account and per league; the spike either replays with a matching readback or it does not | Weekend of Sep 13; the spike is guessed at an afternoon and is the first hypothesis tested |
| M1 | Vertical slice on one team: sync, optimizer, Head Coach, GM proposal card, approval, lock, recheck, intent, send, readback, verified. Duplicate callbacks and crashes on both sides of the send. Shadow proposals for the other teams, each validated separately | AT-1 through AT-10, AT-15, AT-16, AT-19, AT-20, AT-23, AT-27 | Week of Sep 15 |
| M2 | Briefing, triage with discovery, kickoff-window fast alerts in shadow for all teams, weekly review, spend report. Capture of add/drop and waiver requests. Standing-rule simulation starts | AT-11, AT-12, AT-17, AT-18, AT-25 | Week of Sep 22 |
| M3 | Lineup execution live for all validated teams. Personnel Director and Reviewer. Free-agent and waiver execution live per category | AT-21, AT-22, AT-28 | By Oct 11 |
| M4 | Standing rules per team when earned. Trade suggestions. Eval harness and model A/B. Rest-of-season valuation if verified. Optional read-only web page | AT-13, AT-14 | Oct through Nov |

## 14. Decision log

Each entry: what we decided, what else we considered, why, and when to revisit. D1 through D24 are from v1; D3 is corrected; D25 onward are v1.1.

**D1. Scope: multiple redraft teams across multiple ESPN accounts; no keeper or dynasty.** Confirmed by Justin. Every team is redraft, so long-term valuation is dropped and the Personnel Director reasons about this season only. Revisit if a keeper league is added.

**D2. Discord over Slack.** Both are US companies, which was the constraint. Discord keeps full message history free, needs no workspace administration, and a single bot with per-channel webhooks gives each role its own name and avatar. Slack's free plan hides messages after 90 days and caps integrations. The chat layer is behind an interface so the cost of being wrong is one module. Confirmed by Justin. Revisit if he finds Discord's mobile experience worse.

**D3. Harness: Pydantic AI.** *Corrected in v1.1.* Considered Anthropic's tool runner (Anthropic only), the OpenAI Agents SDK (OpenAI-first; other providers reachable through a LiteLLM adapter, so v1's claim that it is single-provider was wrong), LangGraph (more machinery than this needs), Anthropic Managed Agents (would host the loop, but cookies and Postgres live on our side and a worker is needed anyway), and a hand-rolled loop (most learning, most code, no typed-output validation for free). Pydantic AI supports both providers natively, so Anthropic caching and thinking settings and OpenAI settings are first-class rather than flattened through an adapter, and it gives typed outputs and per-role model choice in the least code. Revisit if a second provider is dropped.

**D4. Deterministic pipeline with agents at the judgment points; specialists as tools of the GM.** Considered six parallel agents with a GM arbitrating. Lineup optimization and rules checking have right answers and should not be re-derived by a model. Parallel agent debate adds latency and cost without a measured quality gain. The organization survives as roles with their own prompts, models, tools, and personas. Revisit if evals show a specialist benefits from open-ended tool use the pipeline cannot provide.

**D5. Reviewer from a different model family.** An independent look from a model that does not share the GM's training is diversity, not a guarantee. Whether it catches errors is measured (section 10). Revisit thresholds after four weeks of data.

**D6. ESPN writes through the captured web-client API, not browser automation.** A JSON request replayed with cookies is testable with recorded fixtures; DOM automation against a frequently changing React app is not. Its reliability is a hypothesis until M0 and M1 (D39). Playwright is the fallback if the gate fails. Revisit if ESPN adds request signing that cannot be replayed.

**D7. Cookies over a stored browser session.** The two cookies are what the read library already uses. No login flow, no MFA handling, no encrypted browser profile. Their lifetime is observed and reported, not assumed. Revisit if cookies start expiring frequently.

**D8. One worker process, Postgres-backed queue, no Redis or Celery.** For one user and a handful of teams, a `jobs` table with leases and `SKIP LOCKED` plus APScheduler is enough, removes two services, and keeps Postgres the only source of truth. Revisit if job volume or fan-out exceeds what one process handles.

**D9. Render for hosting, Postgres, and the watchdog, not Supabase or Vercel.** Justin already operates on Render. One vendor, private networking, no free-tier pause risk, about $14 a month. Supabase stays with pure80. Revisit if a web tier is added.

**D10. No web app in v1; pure80 untouched.** Confirmed by Justin. Discord is the front end and Postgres is the record. A read-only page on a subdomain is an M4 option. Revisit when there is history worth browsing.

**D11. Approval bound to a terms hash and a version.** Binding to terms means a changed proposal can never execute under an old approval. Strengthened by D25. No revisit condition.

**D12. Shadow mode by default, kill switch, write caps.** Shadow mode builds trust on real weeks with no risk; the kill switch is the one control that must always work; caps bound the damage of any bug. Shadow mode is now per action category. No revisit condition.

**D13. Standing rules off until proven.** Justin's choice. Strengthened by D32. Revisit the rule set after the first enabled month.

**D14. Data: ESPN plus Sleeper now; FantasyPros deferred; nflverse for evaluation.** Sleeper's role is narrowed by D30. Revisit after M3 if a decision would have gone differently with consensus data.

**D15. Optimizer by assignment; no win probability or custom adjustments in v1.** Extended by the rules in section 8. Revisit at M4.

**D16. Trades: propose only.** Confirmed by Justin. Revisit next season.

**D17. Prompts and playbooks in the repo, versioned; agent reports record the prompt hash.** Revisit if Justin wants to edit playbooks from his phone; that is the first web-hub feature.

**D18. Secrets: Fernet-encrypted in Postgres, key in Render environment.** Entry path corrected by D33. No revisit condition.

**D19. Every model call logged with cost; weekly spend report.** Quality first still needs visibility. Cache writes are now logged too. No revisit condition.

**D20. US vendors only.** Justin's constraint. No revisit condition.

**D21. Thinking and effort per role.** Adaptive thinking on for every Anthropic call. Effort xhigh for Personnel on waiver night, high for GM, medium for Head Coach and briefing, low for Head Coach after a fast alert. Revisit with eval data.

**D22. Prompt caching.** *Revised in v1.1.* The shared prefix is only the role instructions and tools; team blocks are team-specific; there is no cross-day reuse for daily jobs. Caching is applied where a second call inside the window is expected, and both reads and writes are logged. Verify with `model_calls`; zero reads within a thread means a silent invalidator.

**D23. Models.** *Revised 2026-09-13 by the owner ("smartest possible").* Personnel Director and Head Coach run on Claude Fable 5.1 ($10/$50), the highest-judgment and least time-critical work. The GM in chat stays on Opus 5 for reply speed. The Reviewer moved to GPT-6 Astra the same day so the second opinion is as strong as the first and still a different family; the GM in chat stays on Opus 5 pending two Tuesday reviews, and roster questions in chat now route through the Personnel Director (ask_personnel) so chat and cards cannot diverge. Triage on Luna, briefing on Sonnet 5. Verified 2026-09-13 that Fable 5.1 works with the harness's structured outputs in both tool and native modes.

**D24. Per-account write serialization and rate limits.** Independent locks, cookie health, and caps per account. No revisit condition.

**D25. One authorization per proposal version; approval, execution, and job inserted atomically.** v1 relied on the unique execution-per-approval constraint, which does not stop two concurrent taps from each creating an approval. A unique constraint on (proposal_id, version) and a single transaction close that. A rejection consumes the same slot so a version cannot be both rejected and approved. No revisit condition.

**D26. Account lock before recheck, held through readback.** v1 rechecked first and locked at send, which let two executions validate against the same roster. No revisit condition.

**D27. Execution ownership by fencing token; reclaim policy by job kind; never resend past intent.** An expired lease does not prove the previous worker stopped, and Render deploys overlap instances. Research jobs rerun; execution jobs fence, wait out the HTTP timeout, and reconcile. The compare-and-set on `owner_token` at the send transition is the last line. Considered relying on the single-worker deployment; rejected because deploy overlap and stalls make it false in practice. No revisit condition.

**D28. Uncertain executions block conflicting moves; retry needs a separate authorization; a fresh proposal approval cannot resolve uncertainty.** ESPN may already hold the first submission. Reconciliation must establish the outcome first; only then may Justin authorize a retry that references that reconciliation. Considered treating a new approval as consent; rejected because it can still produce a duplicate move. No revisit condition.

**D29. Timeliness split into source delay and detection-to-alert; thirty-second status checks; deterministic first alert; urgent lane.** v1 promised two minutes end to end while polling every two minutes. We cannot promise ESPN's latency, so we measure it. Ours is bounded by fast status reads, a code-built alert, and priority scheduling. Revisit the thirty-second cadence if ESPN rate-limits it.

**D30. Live status from ESPN; Sleeper daily for identity, depth chart, and practice fields.** Sleeper's player dump is documented as a once-a-day resource and is not a live inactive feed. ESPN status is the live source, with its delay measured. Revisit if measured source delay is too long for kickoff swaps; the scoreboard inactive data is the next hypothesis.

**D31. Projection contract: ESPN league-scoped points bound to settings and snapshot; no scalar conversion; rest-of-season is a hypothesis.** v1 alternated between converting and consuming. A scalar cannot be converted between scoring systems. Rest-of-season valuation is promised only after a captured response shows the horizon and update behavior. Revisit when that capture exists.

**D32. Standing rules as approved policy versions with their own authorization kind; OUT only; rejection overrides; evidence thresholds.** v1 required an approval per execution but let rules execute without one. Policy versions give the rule an owner-approved, hashed authorization; OUT-only keeps the policy narrow; explicit rejection must always win; a minimum count of qualifying shadow events plus a replay suite replaces "two clean weeks," which could contain zero events. Revisit the thresholds after the first enabled month.

**D33. Secrets entered through the worker's shell on Render.** v1 described a local command encrypting with a key that only Render holds, which cannot work. Considered holding the key in two places; rejected as one more secret to lose. No revisit condition.

**D34. Watchdog as a separate Render cron with its own database connection and webhook.** A dead worker cannot report itself. It checks heartbeat, database reachability, stuck urgent jobs, and stuck sends. Render-wide and Discord outages remain shared failure modes and are documented as such. Considered an external monitoring vendor; rejected under the US-vendor rule and as one more account. Revisit if a second region or vendor becomes worth the complexity.

**D35. Evaluation freezes the decision-time information set and attaches realized outcomes separately.** v1 claimed decision-time-only data while defining a hindsight metric. Decision quality is measured against the unchanged lineup and the bare optimizer at decision time; outcomes and hindsight regret are reported as outcomes. No revisit condition.

**D36. Reviewer ranks from raw evidence before it critiques.** A reviewer that only sees the proposer's chosen evidence reviews the argument's persuasiveness. Stage 1 gets the full evidence bundle and feasible alternatives and ranks independently; stage 2 then sees the proposal. Considered giving it everything at once; rejected because of anchoring. Revisit with the dissent metrics in section 10.

**D37. Discovery through opportunity candidates, trending, and ownership jumps, with a daily cap.** Roster-and-watchlist routing misses a backup becoming a starter. Trending and ownership reflect what other managers already did; the depth-chart path can be early. The cap keeps a busy news day from flooding Personnel. Revisit the cap and the seven-day window with data.

**D38. Cost estimate corrected for actual cache reuse.** About $90 a month for three teams instead of $65. The weekly spend report is compared against this. Revisit monthly.

**D40. Playbooks are agent-drafted and owner-approved.** Justin asked that the staff be methodical, precise, and winners, and that it determine what is needed rather than ask him to write preferences. A standing doctrine file sets the rules for every team; the GM proposes the team-specific sections as a playbook proposal that goes through the same approve or reject card as a move. Considered owner-written playbooks; rejected because the owner's time is better spent approving than authoring. Revisit if proposals show the doctrine is missing something only the owner knows.

**D42. Playbooks are decided by the staff, not approved by the owner.** On 2026-09-12 the owner answered the first playbook card with "If you think so, do the assessment and answer." Playbook sections are the GM's call, revised with evidence; the owner's decisions are moves only. Cards exist for moves. Supersedes the approval step in D40.

**D43. One card, one decision; all Discord posting through the bot API.** The owner's first two corrections: cards were too long, then bundled several decisions. Every card asks one yes-or-no. Webhook posts from Render hit Discord's edge rate limit (Cloudflare 429), so every post, thread, and delete goes through the bot's authenticated API; webhooks remain only as a local fallback.

**D59. Kickoff checks survive a database blip, a slow ESPN and a busy snapshot row (2026-10-18).** Before the 10:00 PT games on 2026-10-18 a status check ran past its 90-second deadline, and over the next quarter hour six checks were written off as "lease expired ...; attempts exhausted" while the worker that owned them was still running (the watchdog tagged the owner, D57). The worker restarted at 10:16 with no deploy. The likeliest mechanism, reproduced against Postgres: the task that renews a running job's lease every 40 seconds had no error handling, so one failed renewal (a pool checkout timing out under load, or a dropped connection) ended it for good, and with no log line, since cancelling a finished task in asyncio discards its exception; the check, slowed by ESPN at its busiest hour, then outlived its 120-second lease and the reclaim loop failed it. The renewals, claims, completions, reclaims and the heartbeat all ran synchronously on the event loop through the same 15-connection pool that GM chats, hub turns and job handlers use, so a full pool could freeze the loop for 20 seconds at a time. Two more weaknesses showed up on the way: a status check held its database connection for the whole ESPN read, and it compared each read with the latest snapshot, which league sync, lineup cards and the check itself rewrite, so a check that saved the new snapshot and then failed before its card went out left every later check seeing no change. Changes: (a) the keepalive logs a failed renewal and tries again in 5 seconds, stopping only when the lease is really lost; completing or failing a job is tried three times, and a result discarded for a lost lease is logged. (b) The worker's own bookkeeping (claims, renewals, completions, reclaims, its heartbeat) runs on four threads of its own against a separate pool of up to four connections, never on the event loop and never behind the main pool. (c) Kickoff-lane handlers (status checks, the T-20 policy check, executions) run on two threads of their own rather than the shared default executor, and the scheduler runs its jobs on its own threads, starting a late job up to a minute late instead of skipping it. (d) A status check reads its team and cookies in a short transaction, reads ESPN with no connection held, with a 30-second budget for the whole read (a body that trickles in never trips a per-read timeout), 10 seconds to connect and 20 for the headers or the next chunk (ESPN at its busiest can take over 10 to start answering), so a read ends within about 50 seconds, and compares the read with a record of the statuses already acted on (`status_baseline:<team>`, first taken from the latest snapshot and saved at once). The record moves on only when a check finds nothing to card, or when a lineup card goes out from either lane, in the same transaction as the card's message id, and never back to an older read. A snapshot newer than the record lends it everything but a worsening, so a player back from a ruling (last week's OUT, healthy since) does not hide the next one, while a worsening no one has acted on stays a change. Newer means read later, not stored later: a snapshot from a check, a lineup run or an execution takes the time its ESPN read began (and a row refreshed in place moves to that time), so a slow read stored after a card does not undo what that card asked, and an older read never overwrites a newer row. So a failed check leaves the record as it was and the next one sees the same change, however long after: 30 seconds on, or in the next window when the checks failed until this one closed. And a change that a card already put to the owner is not asked again, whichever lane posted it and whatever the owner decided, even when the checks lagged behind league sync. (A 10-minute reset at the start of each window was tried first and dropped in review: it lost a change that failing checks still held when a window closed, and it did not cover the lagging checks.) A card also records when its ESPN read was made, and an open card from a newer read is not replaced by one from an older read: the 8:45 run, reading before an inactive is announced and then spending a minute with the Head Coach, used to replace the kickoff card that benched the player, and with it the T-20 rule. A check that defers to a newer card this way leaves its record alone, so if that card never went out, the next check still sees the change and posts or replaces it. Because a failed check now retries the card, posting it is made idempotent. A decision card goes to Discord with a nonce (`card-<proposal>-<version>`), so a repeat within a few minutes returns the first message instead of a second card, and that message's thread, which Discord will not make twice (code 160004) and which has the message's id, is reused. A failed detail thread no longer fails the card. The card's message id, its thread id, the T-20 policy check and the explanation job are saved in one transaction, tried three times, so a failure keeps none of them and the next check redoes all four. The #alerts line carries a nonce per change, so a retry does not repeat it but an escalation (DOUBTFUL, then OUT) is alerted even when the card stays the same, and an unchanged card that benches a starter now ruled out gets the T-20 check a new card would have had. The T-20 standing rule is armed only for a card that moves the player ruled out; a card that leaves them in place (no one can take the slot) stays the owner's call, where before any ruled-out starter armed it. A card past its expiry no longer counts as the open card: one with the same moves (next week's, or a later window's) used to come out 'unchanged' and was never posted, while #alerts said it was; now it supersedes the old card, which is marked so, and is posted. League sync's own check for a worthwhile move skips an expired card the same way. The last card's thread id is kept per thread, not per process, since a kickoff card, a general-lane card and GM chat can post at once. It refreshes the snapshot only if the row is free within 3 seconds. The fast card reuses the check's read instead of reading ESPN again, takes kickoff times from the cache, and waits at most 5 and 10 seconds on the snapshot row and the card lock. (e) Every five minutes the worker logs its resident memory and the main pool's checkouts ("worker vitals: ..."), so an out-of-memory restart or a starved pool shows in the log. Not changed: the general lane still holds its snapshot transaction across Intel and kickoff fetches, the Discord post retries on the fast path are not capped, and the main pool keeps its size; a nonce lasts only a few minutes, so a database down for longer than that while a card is posted can still double it, as can an owner deciding a card in the seconds between its post and the failed save of its record; revisit with the Render logs of 2026-10-18 if the vitals line shows the pool full again.

**D58. League news reaches #front-office; the research sweep stops repeating itself (2026-10-16).** A cost review of the week of 2026-10-05 ($18.99 in model spend for two teams, Personnel 55%, GM notes 15%, injury research 13%) turned up three things the owner wanted fixed, none of them a model change. (a) A note on news that names no player on our rosters (a role opening elsewhere, a rival's move, a player we watch) was written, web searches included, under team 0, which has no channel, so it was never shown: the routing D47 promised ("becomes a GM note") was never built. Such notes now post in `#front-office`, where cross-team things go. The note sees each team's starters by position with ESPN's tag, who rosters each player the news says benefits (one of ours, a rival, or a free agent: only a free agent can be added), and the last eight posts in `#front-office`, so the ESPN and FantasyPros versions of one story are not posted twice; it cannot claim a lineup change, and no lineup card follows it. News whose beneficiary is one of our own players (our backup takes over) goes to that team's note instead, which can start the player; a story that helps a player on each team gets a note in each, since a news item is now marked noted per team. Names the Scout writes are resolved to one player before ownership is judged (league rosters, Sleeper's ESPN-mapped players, then Sleeper's active players whatever their mapping, since Sleeper maps only a quarter of them and an unmapped backup is the usual beneficiary). A player is reported as a free agent only when no league roster has a player with the same last name on the same NFL team; any other name reads "not matched", never "free agent". The triage rules for what deserves a note are unchanged. (b) The daily research sweep stored every finding as a news item and sent it to triage, so a player who was still out cost a triage and a GM note every day. A finding with the same availability, reason and expected return as the player's last one is still stored, since it keeps the verdict current for the optimizer and the 20-hour freshness check, but is not triaged again. A healthy player with no projection only because the NFL team is on bye is no longer researched; an injured one still is. The NFL schedule is now keyed by our team abbreviations (by ESPN's pro team id) rather than the schedule's own, which ESPN writes in mixed case for city names ('Chi', 'Wsh'): that mismatch also left most players without the bye and next-opponent intel the Personnel Director and the GM read. (c) A research verdict of out, suspended or exempt marks a player OUT for the optimizer for 7 days when ESPN still tags them active or day-to-day, which is there for ESPN running behind the news. But a player ruled out while ESPN tagged them OUT, whom ESPN then activated, was no longer flagged for research, so the old verdict kept benching them for up to a week. Each verdict now records ESPN's tag at the time of the check; the override gives way when ESPN's tag has improved since then, and any player a verdict still has out is checked again on the next sweep. The roster the GM and the Personnel Director read, and the GM's player lookup, apply the same rule (`ruled_out`), marking such a verdict `superseded_by_espn` instead of labelling the player out, so the staff and the lineup agree. Verdicts stored before this change carry no tag and keep the old behavior until they are checked again or expire. Not changed: news-triggered Personnel reviews still run for every team on any high-severity item (the owner wants every opening evaluated), and no role moved to Claude Haiku 5.5 or Gemini 4 Argon this season (Argon costs Sonnet's price until 2026-11-30 and twice it after; Haiku would save a few dollars a month on roles that drive decisions).

**D57. A dead model key is loud (2026-10-15).** The Anthropic API key expired on 2026-10-12. From then every model call failed: the morning briefing, GM notes, Personnel scans and game-day updates each retried and gave up as a failed job with the 401 in `last_error`, and nothing told the owner, who noticed three days later when a chat reply said only "I couldn't answer that (ModelHTTPError)". The worker's heartbeat, the code-built Tuesday review and the bot itself all kept working, so the watchdog had nothing to report. Changes: (a) every model failure is classified from the provider's status and its own message (`agents/provider_health.py`): a rejected or expired key, a missing permission, an empty balance, a hit spend or usage limit, a disabled account or organization, or a missing model blocks every call until a person acts; a 429, 5xx or overload does not. The model named in the error decides whose fault it is, so an OpenAI refusal raised by a tool inside a GM chat is not taken for Anthropic's. A blocking fault from any agent run or GM chat tags the owner in `#ops` with the provider's words, what stops (Anthropic: briefings, notes, cards, lineup explanations, game updates, research and GM chat; OpenAI: news triage and the Reviewer's second opinions; for a missing model or a permission on one model, only that model and the roles that run on it) and the fix (which console page, which Render variable, or for a missing model which entry in `ROLE_MODELS` or `ROLE_FALLBACKS`), again after 1, 2, 4 and 8 hours and then twice a day while it lasts; an alert that does not reach `#ops` is tried again on the next failure instead of waiting out the backoff. Only a call that proves the fault gone clears it and posts a recovery note: one that began after the latest failure, on the same model when the fault was a missing model or permission (the same name, or that name with a dated snapshot suffix: a fallback such as `claude-sonnet-5` is a prefix of its primary and is not the same model). A missing-model fault also clears once no role is set to that model, since that is the fix the alert gives and the old model is never called again. The state is a setting, so `!health` and every process share it. (b) The worker checks both keys a minute after it starts and hourly after that with a free model listing, on the scheduler rather than a job lane, so a dead key is found within the hour even when no job calls the model or a lane is stuck. A listing proves only that the key is accepted, not credit, limits or model access, so a passing check clears a rejected key (or a fault the check itself found) and nothing else. (c) Chat replies on Discord and in the hub name the provider's reason ("Anthropic rejected our API key (401: invalid x-api-key)") instead of the exception's class. (d) The watchdog, which runs without the worker, tags the owner when three or more jobs fail for good within six hours, with each kind's count and the first line of its last error. A new alert needs a failure within the hour; an open one stays while the latest is under three hours old, so a job that runs hourly and keeps failing does not post "recovered" and tag the owner afresh every hour. It leaves out failures that are a provider refusing us, using the worker's own words for a blocking fault (a test holds the two lists together), since the worker's alert already says so with the fix and they would keep the condition up for hours after it. The kickoff lane's jobs have rules of their own: five failed status checks in 15 minutes (inactive starters may go unseen) and any failed T-20 policy check (an OUT starter may still be in the lineup) each tag the owner. It also tags the owner for a stale heartbeat, a deaf gateway, an unreadable GM channel and an execution sent but unverified, which were posts in `#ops` that did not notify. Posts still back off to hourly; the tag comes when a condition starts and then 1, 2, 4 and 8 hours in and every 12 hours, so a long outage does not buzz the phone all night. A post that does not get through is sent again on the next run, with its tag. (e) `!health` shows, in one message: heartbeat and gateway age, each provider's state with the last answer it gave, what each job lane is running, queued work, what failed for good in the last 24 hours and why, and the hub's request counts. Anthropic's API does not tell a key when it expires, so the runbook says to create keys without expiry or with a reminder.

**D56. The owner's hub can approve, reject, and talk to the GM through signed requests (2026-10-10).** Justin's hub (Pure80, a separate Next.js app on Vercel, the read-only page D10 left open) already reads Front Office through a read-only login and `hub.*` views. He wanted two actions from it: approve or reject an open card as the Discord buttons do, and chat with the GM as one conversation with Discord. The hub never writes decisions or conversation history. It inserts a row into `hub_requests` (through SQL functions its own setup script owns), the worker validates and runs it through the existing code paths, and the outcome is recorded on the row for the hub to read back. (a) **Signed.** Each request carries a lowercase-hex HMAC-SHA256 over a canonical string (`v1|decision|nonce|ms|card|version|verdict`, or `v1|chat|nonce|ms|team|sha256(body)`), keyed by `HUB_REQUEST_KEY`, a secret shared by the worker on Render and the hub on Vercel (as `FO_HUB_REQUEST_KEY`). The hub's database login can therefore insert requests but cannot make one the worker will run: a leaked connection string is not a leaked approval. The worker checks, in order, that the key is set (else every request fails as `disabled`), the signature with `hmac.compare_digest` (`bad_signature`), and the time (`stale`). Time is judged on the row, not on when the worker reaches it: the hub's timestamp may be at most five minutes before the row's `created_at` (the database's clock when the hub's function filed it, which the hub cannot set) and one minute after it, which bounds replay and clock skew, and the row may then wait for the worker (`created_at` to the claim, both the database's clock) at most five minutes for a decision and forty for a chat: a chat is taken in turn, so it can queue behind another hub chat for as long as that one may run (35 minutes, (e)) and must not go stale meanwhile. This replaced an age taken from the worker's clock when it got to the row, which refused every chat that had queued behind a turn for more than five minutes. The variable is `HUB_REQUEST_KEY`, without the `FO_` prefix the other variables carry; the prefixed spelling is accepted too. The nonce is unique by constraint, and a row is taken once by a `SKIP LOCKED` claim, so one request runs at most once. (b) **Decisions use the button's path.** `handle_decision` runs with the owner's id from settings and no message id, so the owner, version, expiry and terms-hash guards, the atomic approval, execution and urgent job, and the in-place card edit are the same code, not a copy. A card decided on either surface comes back `already_decided` on the other, with one execution. The recorded outcome is the `decide()` status and its message, and a refusal like `superseded` is a finished request, not a failed one. `decide()` approves only on exactly `approve` and refuses any other verb as `mismatch` before it touches a row (the tail of the function treated everything not spelled `reject` as an approval, so a signed `REJECT` would have created an execution, kept out only by the table's check); the worker also refuses such a request as `error` once the signature is verified. The decision commits first and the card edit follows, outside the transaction and best effort, for taps and hub requests alike (this was the other way round: the edit sat inside the transaction, so a Discord error rolled back an approval, and an edit that landed but timed out left a card announcing an approval that was not there). A failed edit is logged and the outcome's message says the card could not be updated; the edit is skipped if the executor has already put a newer status on the card. (c) **One conversation, mirrored.** The hub's chat uses the key and channel the bot would: a team's channel and slug, or `#front-office` and no team. The worker posts his message (marked as his and from the hub) and then the reply in that channel, and stores the reply for the hub. It does not write the exchange to the channel log (first built to, then removed: four hub chats pushed every card, note and game update out of its eight slots, and the exchange is in the conversation history already). Discord failures are noted in the request's message and never lose the reply. (d) **Turns never overlap.** `chat()` read the stored history, ran the model for up to ten minutes, and rewrote the row, with nothing to stop two turns doing that together: the later write dropped the earlier exchange, or failed on a duplicate key when the conversation was new. This was already possible with two messages in a channel; the hub made it likely. Every turn now holds a per-conversation advisory lock on a dedicated connection (polled with `pg_try_advisory_lock`, so a cancelled turn stops waiting at once and the engine's 60-second `lock_timeout` does not apply; the server drops it with the connection if the worker dies). Different conversations still run side by side. Waiting on that lock alone was not enough: a Discord message queued behind a hub turn held one of the bot's four slots and a thread, spent its own ten-minute deadline queueing, and posted a false "Still on it". So the bot first serializes a chat's messages in-process, before a message takes a slot, and every turn's deadline and interim note start when it holds its conversation (`chat()` calls `on_wait` and `on_acquired`); the hub's fifteen-minute timer starts then too, and a hub chat waits at most ten minutes for its conversation, as long as the bot's queue and the lock allow. A message queued in the bot gives up after ten minutes with a visible line and a note in `#ops`; a hub chat can now run longer than that, and a message that arrives behind one with more than ten minutes to go gives up. `!reset` takes the same lock: a turn rewrites the stored history when it ends, so a reset typed during one was undone silently. It waits up to five seconds for a turn that is finishing and otherwise says the GM is in the middle of an answer and to try again; it never waits out a turn, and a turn in another chat does not hold it up. (e) **A loop of its own, not the job queue.** The hub cannot write `jobs`, so queue entries would mirror rows that already carry a status, a lease and terminal states, leaving two state machines for one request; and neither lane fits (section 9). The loop LISTENs on `hub_requests` (the hub's function notifies) with a three-second poll as the fallback, runs decisions and chats on separate serial consumers so an approval never waits behind a model call, and takes chats one at a time in order. A request whose lease has run out (in `working` and ten minutes without a renewal: a worker that died or was restarted) is failed with a message and never rerun, because a decision must not be applied on a guess; the table gains one column beyond the hub's contract, `claimed_at`, to tell such a row from a live one. The lease follows the worker's liveness, not the clock: a thread of the worker renews the row of the request it is running every minute until the request is recorded, the row stops being `working`, or a cap passes (ten minutes for a decision; for a chat its ten-minute wait, its fifteen-minute deadline and ten more for the tool in flight, 35 in all), so that a turn that hangs for good is still swept. The lease was ten minutes from the claim, with a chat turn cancelled after eight, inside it, which assumed a cancellation lands at once; it lands only when the tool in flight returns (pydantic_ai runs the GM's sync tools in threads it cannot abandon, and a consult with the Personnel Director can take minutes), so a deadline is soft. A heavy turn could outrun the lease: the sweep then failed the live request as "The worker stopped before the GM answered" and discarded the turn's own ending (the first heavy question from the hub, sent twice, ended with that message both times). A chat turn is now cancelled after fifteen minutes: the hub can wait longer than Discord, and a question that needs the staff must be able to finish. Considered: an urgent job per decision and a normal job per chat (above); the Discord bot's thread pool (a hub chat would take one of its four turn slots); the hub writing `approvals` itself (the worker stays the only writer of decisions, history and executions); an HTTP endpoint on the worker (a public surface on a process with no web tier). Revisit if the hub needs more than approve, reject and chat (each new action is a new signed kind), if the three-second poll ever shows in practice, when `hub_requests` grows enough to prune, or if the watchdog's twelve-minute rule for an owner message with no answer mark (D54 e) starts flagging a message that only waited behind a long turn: a message can now queue for up to ten minutes before its own turn begins, and the watchdog judges by the marks on the message alone.

**D55. A season-ending injury is not a protected drop (2026-10-09).** The GM's note on De'Von Achane's torn ACL said to move him to IR and not drop him, applying the doctrine's "never drop a top-tier starter" and "drops are irreversible" to a player who cannot play again this season. In a redraft league such a player has no rest-of-season value, and IR is a single slot a later injury may need. DOCTRINE (waivers) and the GM prompt (which GM notes read without the doctrine) now say a player out for the season, including a suspension past week 17, is outside the drop protections: IR only when nothing better will need the slot, otherwise drop.

**D54. The GM never goes silent (2026-10-09).** At 06:52 PT the owner asked "Why not just drop him?" under a GM note in #team-locker-room-guy and got nothing: no answer, no error, no typing. An investigation of every path found several pre-existing ways for an owner message to end silently, none introduced by D51 through D53, and the cause on the day cannot be settled without the Render logs: Discord not delivering the message (a reconnect or a fresh session, which the worker cannot see because job posts go through REST); the message claim, typing call or reply send raising outside the handler's try block, which discord.py only logs; a whitespace-only model reply or a single-newline reply over 2,000 characters, which Discord rejects; a channel missing from the gateway cache, read as "not a GM channel"; and a restart mid-turn. Changes: (a) every owner message the GM engages gets an eyes reaction on receipt and a check or cross when it ends, and every failure path posts a visible line in the channel and a note in #ops; (b) replies split under Discord's limit and never blank, and a blank model reply raises instead of being sent or stored; (c) owner chat, the message claim and owner commands, and #ops posts each run on their own thread pool, so `!kill` never waits behind a GM turn, and `!reset` waits at most five seconds for the turn on its own chat (D56); the claim is bounded at 20 seconds; at most four turns run at once and a fifth says it is queued, its clock starting when a thread frees; a turn posts a "still on it" note at 2 minutes and is cancelled with a visible error at 10; a file the GM cannot read gets a visible "text and images only"; the CLI's one-shot Discord sessions neither answer nor announce; (d) the bot records a gateway heartbeat every 30 seconds, announces itself and any re-identify (whose gap loses messages) in #ops, and reports unhandled event errors there; (e) the watchdog alerts when that heartbeat is 5 minutes stale; an owner message in a GM channel or its active threads with no mark 3 minutes after it was sent, or no answer mark after 12, is a one-time event: one reply under the message so the owner knows to ask again, and one note in #ops; it judges only messages sent after the worker began marking, keeps the ids it told in Postgres (only once a reply actually posted), retries Discord's 429s and 5xx before treating a channel as unknown for the run, and raises a standing alert only when the bot cannot read a GM channel at all; the owner and guild ids come from the database; (f) Postgres connections carry a 60-second lock timeout, a connect timeout and TCP keepalives on both ends, so no thread waits forever on a lock or a dead socket and the server drops a dead session's advisory locks within a minute; the executor's unlock no longer masks an execution's result when its lock connection died. The GM's answer on the day was also wrong on the merits: a season-ending injury in a redraft league leaves a player with no rest-of-season value, and keeping him on IR costs the only IR slot.

**D53. Kickoff-critical jobs get their own lane (2026-10-04).** On the first Sunday after D51, #ops filled with "urgent jobs past deadline: status_check (running)" alerts that cleared a few minutes later. A status check has 90 seconds from the tick that queues it, but the worker ran one job at a time, and urgent is also the priority of the slow, model-heavy work news brings during games: Scout triage in a kickoff window, the Personnel scan news triggers (up to five web searches), and GM notes. A check queued behind one of them started late and finished past its deadline. D51's timezone fix made that the common case: the Sunday news ingest (9 am to 8 pm) and the game-day updates now run during the afternoon games instead of overnight. Changes: (a) the worker runs two job lanes in the same process, one taking only status checks, the T-20 policy check (which fires at once when a starter is ruled out inside 20 minutes), executions, and reconciliation, the other everything else, so an approved or policy swap near kickoff no longer waits behind a model call either; (b) a team gets a new status check only when none is already waiting, since the waiting one reads fresh data when it runs (it keeps its own deadline, so a stuck lane still alerts); (c) because jobs can now run side by side, creating or superseding a proposal takes a per-team, per-kind transaction lock, so a status-triggered swap card and a note-triggered lineup card see each other instead of both posting. The GM in chat already ran beside the job loop, so (c) also closes an older race.

**D52. A rejection carries forward; quiet notes stay quiet (2026-10-04).** Two owner complaints from the first two weeks. (a) The owner rejected "add Emmett Johnson, drop J.K. Dobbins" on 2026-09-24, and two days later the staff proposed "add Malik Washington, drop J.K. Dobbins": the Personnel Director saw the owner's notes but not the owner's rejected cards. Its context now carries `owner_refused`, the add/drop and waiver cards rejected in the last 14 days with the dropped player's injury status at the time (now stored on each card's DROP item), and the daily scan will not post a card that drops a player on that list unless the player's injury status has changed since; a refusal recorded before the status was stored holds for the full 14 days. The GM in chat still proposes what the owner asks for. (b) GM notes kept announcing that nothing changed ("Pittman active", unchanged workloads), mostly about bench players, although the prompt says to stay quiet. A note whose intent is `watch` or `none` and whose named players are all on our bench or IR is now suppressed in code and marked on the news item; a note that names a starter, a rival's player, or no resolvable player still posts when the model says it is worth telling, and the prompt now says a confirmation that nothing changed is not.

**D51. Models current, effort wired, spend counted right (2026-10-04).** An audit of every role's model found the lineup a generation behind and two accounting errors. Changes: (a) GM to Claude Opus 5.5 ($4 / $20 against Opus 5's $5 / $25, cache reads at a twentieth of input), every Sonnet role to Claude Sonnet 5.5 (same price), the Reviewer to GPT-6.1 Sol ($2 / $10; GPT-5.6 Sol's $4 / $20 was a promotion promised only through November 21), and triage to GPT-6 Luna ($0.10 / $0.50); the owner kept Personnel on Sonnet (D49) rather than Opus 5.5 at roughly $5–15 a month more. (b) Effort per role is now sent: section 5.4 named medium for the briefing and the Head Coach, but `build_model` dropped the argument, so every Claude role thought at its model's default; now `ROLE_EFFORT` sets high for Personnel, medium for the GM in chat and the Head Coach, high for playbook drafts, and low for notes, game updates, the briefing, and injury research. (c) pydantic-ai 2.54 is required: the 5.5 models reject a forced tool call, which 2.43 sent for every structured answer, and 2.54 asks for native JSON instead and retries a rejected stale thinking block. It does so for every Claude model with adaptive thinking, so structured roles now think before they answer; pydantic-ai notes that a forced call made adaptive thinking answer without thinking. That adds output tokens, which the effort settings in (b) are there to hold down. Anthropic documents native JSON as incompatible with citations, which web search always produces, and four roles combine the two (Personnel, trade verdicts, GM notes, research); no API key was available to test it, so a rejected request retries on the role's pre-D51 model with the answer through an output tool, and the spend report shows whether that happens. (d) GM chat no longer stores earlier turns' thinking: the 5.5 models bind each thinking block to the exact conversation before it, the stored history is edited on purpose (situation headers, media, trimming), and old reasoning billed as input on every later turn. (e) The spend report double-counted cached input: pydantic-ai's input token count already includes cache reads and writes, so cached tokens were billed at the full rate plus the cache rate; it now bills each response at its own model's rates (cache reads per model, 1-hour writes at 2x and 5-minute at 1.25x), adds web searches at $10 per thousand, matches dated model ids by prefix, and logs a model with no price instead of silently recording $0. Reports before this change overstate Claude spend wherever caching applied. (f) Scheduler cron jobs now carry the league timezone: APScheduler's CronTrigger ignores the scheduler's zone, so every daily job had been firing on UTC, seven hours early in Pacific daylight time.

**D50. Game odds stay a tiebreaker, enforced (2026-09-27).** An audit of how betting lines inform lineups found the parser correct but the guardrails leaky. Evidence: lines correlate only about 0.36 with a team's actual score, ESPN's projection likely already prices them, and a 2015–2025 backtest found that, beyond a player's recent scoring, only the spread helped and only for RBs and TEs; implied totals added nothing at any position, and "underdog WRs get garbage time" failed. Changes: (a) the near-tie band binds the whole decision, not each adjustment — one adjustment per player, near-tie players only, no two players moved more than 3 points relative to each other, and the calls together give up at most 3 projected points against the optimizer (before, stacked adjustments could overturn an 8-point gap); (b) when the coach keeps out everyone the optimizer brought in, the owner gets the optimizer's card with the coach's dissent instead of a silent "no action" or a different swap, leaving it alone keeps the current lineup, and a change between backing and dissenting on the same moves posts a new card version; if any coach adjustment is rejected, the card's text is built from the moves instead of the coach's narrative; (c) the game-environment rule in DOCTRINE lens 5 and the Head Coach prompt now says the projection already prices the game, a spread between −2.5 and +2.5 is neutral, an environment call is worth at most 1 point and only for what ESPN may have missed (a line that moved since we first read it — `this_game` now carries `spread_first_seen` and `total_first_seen` — rain or snow at an outdoor game, an RB or TE on a big favorite), and never an underdog-WR boost; roster calls treat one week's line as a hint; wind is still not in the feed; (d) decision records store starters keyed by player (slot labels repeat, which dropped a RB and a WR and graded a +2 card as −27), freeze the judgment inputs with the lines' fetch time in a new `inputs` column, and put the near-ties in `feasible_set`; (e) the Tuesday review grades one record per card (its newest; versions replaced the same week excluded, cards replaced by the next week's card kept), records the owner's approval or rejection on the outcome, updates outcomes instead of appending duplicates, and reports coach calls against the optimizer's lineup with a season total, so section 10's third baseline is now computed; (f) the parser handles pick'em lines (implied = total / 2), refuses a favorite that is neither team, marks neutral sites, and stamps each line with its fetch time and a stale flag when a refresh fails; lineup runs refetch lines older than 15 minutes. Whether odds beat ESPN's projection at all is still open: a season of coach calls from two teams is a few dozen, far short of the roughly 320 needed to see a 1-point edge through the noise; the frozen inputs make a per-position residual check possible later.

**D49. Cost pass (2026-09-21).** The owner reversed D23's "smartest possible" after the first weekly bills. Tradeoffs, chosen by the owner: Personnel Director and Head Coach move from Fable 5.1 to Sonnet 5, GM news notes and game-day updates (new roles `gm_notes`, `game_update`) from Opus 5 to Sonnet 5, and the Reviewer from GPT-6 Astra back to GPT-5.6 Sol, still a second family, both stages kept. GM chat stays on Opus 5. Free wins shipped with it: prompt caching on every Anthropic call (role instructions and tool definitions at a 1-hour TTL, chat message history at 5 minutes), the chat's per-turn situation header moved from the instructions into the owner's message and stripped before history is stored so the cached prefix stays byte-stable, compact JSON in every model-facing payload, and the Reviewer's stage note moved into the prompt so both stages share one cacheable prefix. Cost accounting now prices cache reads (0.1x input rate) and writes (1.25x). Revisit upward if two Tuesday reviews show the waiver calls got worse.

**D48. FantasyPros player news joins the ingest; X deferred (2026-09-13).** FantasyPros republishes beat-writer reports within minutes with a "Fantasy Impact" line, free and parseable, so it is polled with the ESPN feeds (hourly, every 15 minutes on Sunday afternoons). Items name players in text, not ids; names resolve to ESPN ids when unique across active Sleeper players, league rosters, and the top 300 of the pool, and unresolved items still reach the Scout under scope `nfl` with the player named in the body. X's API (about $200 a month for read access with a tight cap) is deferred until two Tuesday reviews show news we saw late; NBC's page loads by script and Reddit blocks unauthenticated reads, so neither was used.

**D47. The Scout reads the whole ESPN feed (2026-09-13).** Every ESPN feed item that names a player is triaged, rostered or not (scope `nfl`), so a role that opens on a team nobody in the league follows reaches the Personnel Director within the hour instead of after Sleeper's trending list catches up. Guardrail: unrostered-player news becomes a GM note only when it is high severity and names who benefits; medium chatter about players nobody wants never reaches the owner. Triage runs on the cheap model, so the cost is cents per day.

**D46. Proposals arrive when the world changes (2026-09-13).** Three cadence fixes the owner approved: (a) high-severity news that opens a role triggers a Personnel decision for each team within the hour, throttled to one per team per three hours, with the 7:00 am pass as the backstop; (b) the daily scan moved from 9:00 to 7:00 and the briefing from 7:30 to 7:45, and the briefing's first bullet per team is now the Personnel Director's call, including the closest call on a hold, so a quiet morning is never ambiguous; (c) a Tuesday 4:00 pm claim pass targets the richest pool of the week before the league's waiver run.

**D45. Holistic evaluation, not projection deltas (2026-09-13).** The owner's standing instruction: the staff judges players and rosters "as if my guys were actually NFL front office folks," never from ESPN numbers alone. Implemented as (a) an intel layer on every player the staff sees: usage log and role trend from ESPN's raw stat lines, depth chart, age and injury detail from Sleeper, bye and next-four and playoff-week schedule from ESPN's pro schedules, and spread, total, implied points and weather from ESPN's scoreboard, all free and cached; (b) a doctrine section of seven evaluation lenses (role, situation, health, schedule, game environment, market, fit) that the Personnel Director and trade verdicts report line by line and the Reviewer audits for the missing lens; (c) a daily scan that also surfaces trending adds and Scout-flagged names regardless of projection; (d) the Head Coach may overrule the optimizer inside a 3-point near-tie band with a stated reason (the optimizer re-runs with the adjustment; the record keeps the optimizer's own lineup so the Tuesday review grades the judgment); (e) a `scout_player` tool for the GM in chat. The optimizer stays the mechanism; judgment enters as bounded, recorded adjustments.

**D44. Gate spike passed 2026-09-12.** One captured lineup POST replayed on The Mambas: EXECUTED, readback verified, reversed, verified. The write path in section 11.5 is no longer a hypothesis for lineup changes. Cookie lifetime and recapture time remain hypotheses.

**D41. This league: priority waivers, no FAAB, order resets weekly; both owner teams in one league.** Personnel reasons about when to spend priority, not how much to bid. The staff never proposes trades between the two owner teams and flags shared free-agent targets. Waiver processing runs on ESPN's schedule read from settings and verified against the site.

**D39. Gate spike in M0; vertical slice as M1; hypotheses labeled.** The write path is the hardest dependency and the cheapest to test, so it is tested first, and the first milestone is one team from recommendation through verified execution with failure tests. The read-only organization follows. "An afternoon" for the spike and "as a byproduct" for other teams are estimates; each account and league is validated on its own. Revisit the order if the spike fails, in which case browser automation becomes the M1 subject.

## 15. Later

Kept here so they are not forgotten: read-only web hub on a subdomain; Slack surface; FantasyPros consensus; keeper and dynasty valuation; trade execution handlers; SMS or email escalation; a second monitoring path outside Render; Managed Agents for hosted scheduling if the worker ever becomes a burden; Playwright executor as fallback; rest-of-season valuation once verified; draft assistance next August.
