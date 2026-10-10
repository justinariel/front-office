# Front Office — Product Requirements

**Status:** Draft v1.1 for review · **Owner:** Justin · **Date:** 2026-09-12 · **Season:** NFL 2026 (Week 1 in progress)

Companion document: [DESIGN.md](DESIGN.md) holds the technical design, the decision log, and the change list for v1.1. This document says *what* and *why*; that one says *how*.

**Decisions confirmed by Justin on 2026-09-12**, in conversation, and treated as settled requirements: every team is redraft; multiple teams across multiple ESPN accounts are in scope; Discord is the chat surface; there is no web hub in v1; trades are advisory only; spend is quality-first with weekly reporting; automated ESPN writes are accepted at low volume; standing rules stay off until proven.

**Amended 2026-10-10 (D56):** Justin's own hub, a separate app, may approve or reject a card and chat with the GM through signed requests that the worker runs (FR16). Front Office still has no web tier of its own.

---

## 1. Summary

Front Office is a personal AI organization that runs Justin's ESPN redraft fantasy football teams for the 2026 season. The teams live in several leagues under more than one ESPN account. A small staff of agents with distinct roles watches the leagues, NFL news, and projections; prepares moves with reasoning and sources; asks Justin for approval; executes approved moves against ESPN; verifies the result; and reports on how the decisions turned out.

Justin is the owner. He approves every move. Later in the season, after a rule has proven itself in shadow mode on real events, he can approve a narrow written standing rule so a confirmed-out starter gets swapped even when he cannot respond before kickoff.

The home of the front office is a private Discord server. Postgres holds the permanent record. There is no web app of its own in v1; Justin's separate hub can act through signed requests (FR16).

## 2. Goals

Justin's answer when asked what wins a tradeoff: **all three, but I want to win too.** In order of tiebreak:

1. **Win the leagues.** Decision quality and timeliness beat everything else. A move that is late is a move that did not happen.
2. **The front-office experience.** Distinct roles with distinct voices, a morning briefing, proposals that read like a real organization prepared them, and a record of what was decided and why.
3. **Learn to build agent systems.** Explicit architecture, explicit prompts, explicit model choices, and an evaluation loop that shows what actually helped.

Where goals 2 and 3 would cost goal 1, goal 1 wins and the document says so.

## 3. Non-goals for v1

- Keeper and dynasty valuation. Every team is redraft.
- Trade execution. The Personnel Director drafts offers; Justin sends them in the ESPN app.
- Draft automation, future-pick transactions, voice meetings.
- A web dashboard or any change to pure80.com. The training app stays exactly as it is. (Justin's hub is a separate app; it acts on Front Office only through the request interface in FR16.)
- Email or SMS backup channels. Discord push notifications are the channel.
- A general skills or MCP administration layer.
- Rest-of-season player valuation, until a projection source with a verified remaining-season horizon exists (see DESIGN.md section 7).

## 4. The user

One user: Justin, on his phone most of the time. The moments that matter:

| Moment | When (US Pacific) | What he needs |
| --- | --- | --- |
| Morning briefing | Daily, 7:45am | Injuries and news touching his rosters and watchlists, opportunities created by injuries elsewhere, pending decisions, deadlines today |
| Lineup lock | Thursday night, Sunday 1pm/4pm/8pm, Monday night | A legal, optimal lineup already proposed; a fast swap when someone is ruled out |
| Waiver night | Tuesday evening before Wednesday processing | Ranked claims with bids, what to drop, and why |
| Free-agent window | Any time after waivers clear | Pickups worth making right now |
| Weekly review | Tuesday morning | Points left on the bench, what the staff got right and wrong, spend |
| Any time | | Ask the GM a question and get a sourced answer in a thread |

## 5. The organization

| Plan role | v1 implementation | Rationale |
| --- | --- | --- |
| General Manager | **Agent.** Consolidates specialist output into one proposal, writes it, answers questions in Discord | Judgment and writing are what a model is for |
| News & Injury Scout | **Agent** for triage and synthesis; **code** for ingestion, dedupe, and candidate discovery | Fetching, deduping, and finding the next man up is code; deciding what matters and to whom is judgment |
| Analytics Department | **Code.** Projection ingestion, lineup optimizer, comparisons, feasible-alternative generation | Deterministic math should not be re-derived by a model each time |
| Head Coach | **Agent** for explanation and near-ties; **code** for the deterministic kickoff-window alert | The optimizer produces numbers and the first alert; the coach produces the reasoning |
| Personnel Director | **Agent.** Evaluates free agents and waiver claims, sets bids, recommends drops, drafts trade offers | Highest-judgment role in the building |
| Review & Operations | **Code** for rules validation, approval binding, execution, reconciliation, and readback. Plus a **Reviewer agent** that ranks the alternatives independently from raw evidence, then critiques the proposal, using a different model family | Execution must be deterministic and testable. Independent ranking before critique limits anchoring on the proposer's argument |

Launch roster: GM, Scout, Head Coach. Personnel Director and Reviewer join when waiver execution goes live.

Each role has its own written instructions, tool permissions, model, and Discord persona. They share one worker process and one database. Each team has its own playbook, its own Discord channel, and a binding to exactly one ESPN account.

## 6. Scenarios

### S1. Morning briefing
Every day at 7:45am, after the Personnel Director's 7:00am scan, the Scout posts a briefing in `#briefings`, grouped by team: overnight news touching rostered and watchlist players, injury status changes, practice reports, backups whose opportunity changed because of an injury ahead of them, pending proposals awaiting approval, and any deadline in the next 24 hours. A player who matters to two teams is covered once with both teams named. Unchanged items are not repeated.

### S2. Weekly lineup
Thursday morning the optimizer computes the best legal lineup from current projections. The Head Coach explains it, flags near-ties, and notes any player whose status could change before kickoff. The GM posts a lineup proposal in that team's channel showing the diff from the current lineup with projected gain. Sunday morning the proposal refreshes with Sunday projections and inactives so far. Justin taps Approve; the executor sets the lineup and reads it back.

### S3. Kickoff-window swap
From two hours before a game with a rostered player, the system checks that player's status every thirty seconds and news every two minutes. A starter is ruled out. Within sixty seconds of detection, code posts a swap proposal in `#alerts` with the optimizer's replacement, the projected loss avoided, the source and its timestamp, and the deadline. The Head Coach's explanation follows in the thread. If Justin approves, it executes. If an approved standing rule is enabled for this team, Justin has neither approved nor rejected by twenty minutes before kickoff, and no uncertain execution exists for the team, the rule executes the swap and posts what it did and why.

### S4. Waiver night
Tuesday, four hours before the league's deadline, the Personnel Director posts ranked waiver claims: the add, the drop, the bid or priority use, the projected weekly value, the season outlook with its evidence, and the risk. The Reviewer's independent ranking and critique are attached when a claim spends more than a set share of FAAB or drops a widely rostered player. Justin approves some, rejects others, or discusses in the thread. Approved claims are submitted. Wednesday morning the system reads the results, reports which claims won, and reconciles the roster.

### S5. Ask the GM
Justin mentions the GM in any channel. The GM answers in a thread, pulling projections, matchup, and news through tools and asking the Head Coach or Scout when needed. The answer cites its sources and timestamps. Conversation work never delays an approval or a kickoff-window job. He can also type to the GM from his hub: that is the same conversation as the Discord channel it belongs to (the team's channel, or `#front-office`), and the exchange is posted there too, so Discord stays the complete record.

### S6. Weekly review
Tuesday morning the system posts, per team: the decision-time comparison of the staff's choice against the unchanged lineup and the bare optimizer, the realized comparison of the same three, proposals made versus approved versus executed, projection error by source, alerts Justin marked useful or not, execution success, and model spend for the week.

### S7. Trade idea
The Personnel Director notices a fit with another team's roster and drafts an offer with reasoning. It is posted as a suggestion, not a proposal. Justin sends it himself if he likes it.

### S8. Opportunity from an injury elsewhere
A starting running back on an NFL team is ruled out for weeks. Neither he nor his backup is on any of Justin's rosters or watchlists. The Scout's discovery step adds the backup as a candidate, the Personnel Director evaluates him against every league where he is available, and a free-agent suggestion appears in each relevant team channel the same day.

## 7. Functional requirements

| ID | Requirement |
| --- | --- |
| FR1 | For every team, under that team's ESPN account, sync league settings, scoring rules, roster slots, rosters, free-agent pool, transactions, waiver settings, FAAB budget, IR rules, matchup schedule, and player status from ESPN. Full sync every ten minutes; status checks for rostered players every thirty seconds inside a kickoff window; every five minutes through the league's waiver processing window. |
| FR2 | Ingest news from ESPN's public NFL feed and ESPN player news. Ingest Sleeper's player dump daily for identity, depth chart, and practice fields, and Sleeper trending adds hourly. Deduplicate by content hash. Resolve every item to player IDs. Route to a model only items touching the triage scope: rostered players, watchlist players, trending adds, players with a large 24-hour ownership change, and opportunity candidates found by the discovery step (backups behind an injured or demoted player on their NFL depth chart). Discovery is bounded by a daily candidate cap. |
| FR3 | Store ESPN's league-scoped projected points per player per scoring period, bound to the league, the scoring period, a hash of the league's scoring settings, and the snapshot they came from. Store stat components when ESPN provides them. Distinguish a missing projection from zero. Never convert a scalar total between scoring systems. Never overwrite a projection used in a decision. |
| FR4 | Compute the optimal legal lineup: flex eligibility, locked starters pinned, locked bench players excluded, bye weeks, IR restrictions, and slot counts read from live settings. Break near-ties in favor of the assignment that preserves the most legal pivots given kickoff order. State explicitly when no playable replacement exists. Deterministic and unit-tested. |
| FR5 | Every proposal is a versioned, immutable record with team, week, exact action items, reasoning, projected gain, risks, sources with published and fetched timestamps, expiry, and the agent report or code path it came from. Any change to terms creates a new version and voids prior approvals. |
| FR6 | Approve, Reject, and Discuss buttons on every proposal in Discord. Exactly one authorization can exist per proposal version. Approval is bound to Justin's Discord user ID and to a hash of the proposal terms and version, and is written in the same transaction as its execution record and job. Duplicate taps report the existing state. A rejection is recorded and overrides any standing rule for the same event. The same approve or reject can arrive from the owner's hub as a signed request (FR16), through the same handler. |
| FR7 | Execute lineup changes, free-agent add/drop as one transaction, and waiver claim submit and cancel through the same API the ESPN web client uses. Per ESPN account: one execution at a time, the account lock taken before the state recheck and held through readback, never more than one write per ten seconds. Submission intent is persisted before any request is sent. Readback compares the resulting state to the expected state before success is reported. |
| FR8 | An execution whose outcome is unknown after sending enters an uncertain state. It blocks every proposal touching the same players or slots on that team, and it is never retried automatically. Reconciliation must establish whether ESPN applied the move before any further submission. A retry requires a separate retry authorization from Justin that references the reconciled execution, not the original proposal approval. |
| FR9 | Standing rules are owner-approved policy versions with their own terms hash. The only v1 rule is the confirmed-out starter swap. An execution authorized by a rule records the policy version instead of a proposal approval. A rule can be enabled per team only after the enablement criterion in DESIGN.md section 11.6 is met, including a minimum number of qualifying shadow firings and a passing replay suite. Rules never add, drop, or move IR. |
| FR10 | Global execution mode: shadow or live, per action category. Shadow logs what would have been sent. Global kill switch stops all execution immediately while approvals continue to be recorded. Daily and weekly write caps per account. |
| FR11 | Jobs carry a priority and a deadline. Urgent work (approvals, kickoff-window checks, executions, reconciliation) is never queued behind conversation or research work. Every job has an expiring lease, a heartbeat, and a reclaim policy that differs for research jobs and execution jobs. |
| FR12 | An independent watchdog, separate from the worker, alerts when the worker's heartbeat is stale, when Postgres is unreachable, when an urgent job has not progressed past its deadline, or when an execution has been in the sent state too long without verification. |
| FR13 | Weekly review and weekly spend report as in S6, with the decision-time information set frozen and realized outcomes attached separately. Every model call is recorded with role, provider, model, tokens, cache reads and writes, cost, and latency. |
| FR14 | The GM answers questions in Discord threads with tool access to roster, projections, matchups, news, and the specialist agents, under a per-conversation time and token cap. The owner's hub talks to the same conversation (FR16). |
| FR15 | Every record is keyed by team. Each team binds to exactly one ESPN account. A proposal never spans teams. A player status change fans out to every team that rosters or watches that player. Cookie health, rate limits, locks, and caps are per account. |
| FR16 | The owner's hub, a separate app, can approve or reject an open card and chat with the GM by inserting signed requests that the worker validates and runs through the same code as the Discord buttons and the Discord chat. A request is signed with a key only the worker and the hub hold, is filed within five minutes of being signed, is not left waiting for the worker longer than five minutes (a chat, forty), and runs at most once; when the key is not set on the worker every request is refused and says so. A decision follows every FR6 guard, is recorded before its card is edited in place (a failed edit never undoes it), and is exactly `approve` or `reject`; a card decided on either surface answers already decided on the other, with one execution. A chat message joins the GM conversation of the Discord channel it belongs to, is posted there with the GM's reply so that Discord remains the complete record, and never runs at the same time as another turn on that conversation. The hub never writes a decision, a conversation, or an execution itself, and cannot authorize a retry, confirm a reconciliation, approve a policy, or change a switch. |

## 8. Non-functional requirements

- **Reliability.** The worker can be restarted, or briefly overlap with a second instance during a deploy, without losing or duplicating work. Postgres is the only source of truth. Jobs are at-least-once with idempotency keys; ESPN writes are at-most-once with human-authorized retry.
- **Timeliness.** Two numbers, measured separately. *Source delay* is how long ESPN takes to reflect an official status change; it is measured and reported, not promised. *Detection-to-alert* is ours: inside a kickoff window, a detected status change reaches `#alerts` as a deterministic proposal within sixty seconds at the 95th percentile.
- **Security.** ESPN cookies for every account are encrypted at rest with a key that exists only in Render's environment, entered through the worker's shell, decrypted only in worker memory, and never present in prompts, logs, or Discord. Only Justin's Discord user can approve, reject, or authorize a retry. The one other route is a hub request signed with the key the worker and the hub share (FR16); it can approve or reject a card and talk to the GM, nothing more.
- **Vendors.** United States companies only, per Justin: Anthropic, OpenAI, Discord, Render, GitHub.
- **Cost.** Quality first. Spend is reported weekly so it stays visible. The design estimate is in DESIGN.md section 6.
- **Observability.** Structured logs, every agent run stored with inputs and outputs, an `#ops` channel for health, cookie expiry, unresolved identities, uncertain executions, and spend.
- **Testability.** The optimizer, rules validator, approval binding, execution state machine, reconciliation, and standing-rule evaluation are pure functions with unit tests. ESPN handlers have recorded-fixture tests. The scenarios in section 9 are automated where the table says so.

## 9. Acceptance tests

A move category goes live only when every test marked for it passes. Tests marked *auto* run in CI against fakes and recorded fixtures; tests marked *live* run once against ESPN with Justin watching.

| ID | Scenario | Expected | Mode | Gate for |
| --- | --- | --- | --- | --- |
| AT-1 | Two Approve taps arrive concurrently for the same proposal version | One approval row, one execution, one ESPN request. Second tap sees "already approved" | auto | all |
| AT-2 | Approve tap on a superseded version | Refused with the reason; nothing written | auto | all |
| AT-3 | Approve tap after expiry | Refused; nothing written | auto | all |
| AT-4 | Two proposals touching the same slot are approved within seconds of each other | Account lock serializes them; the second recheck sees the changed roster and fails with `state_changed`; a new version is posted | auto | all |
| AT-5 | Worker crashes after persisting intent, before sending | Reclaimed execution is never resent. After fencing and a grace period, reconciliation reads not-applied; a retry card requiring separate authorization is posted | auto | all |
| AT-6 | Submission succeeds at ESPN, the response is lost, then another approval arrives for the same players | Execution enters uncertain. The new approval is refused while uncertain. Reconciliation reads applied; execution becomes verified. The refused proposal is re-evaluated against the new state | auto + live | all |
| AT-7 | An execution lease expires and is reclaimed while the original worker resumes | Original worker's move to sent fails its ownership check and it aborts. Exactly one send or zero, never two. If the state was already at or past intent, the reclaiming worker reconciles and does not send | auto | all |
| AT-8 | Worker heartbeat is fresh but an urgent execution has sat in sent past its deadline | Watchdog alerts `#ops` within one cron interval | auto | all |
| AT-9 | Postgres unreachable from the watchdog | Watchdog alerts through its own Discord webhook, not the bot | auto | all |
| AT-10 | Worker heartbeat stale | Watchdog alerts | auto | all |
| AT-11 | An injured starter on an NFL team creates an opportunity for a backup that no team rosters or watches | Discovery adds the backup; Personnel evaluates him in every league where he is available; a suggestion appears in each relevant channel | auto | personnel |
| AT-12 | A starter flips to OUT 75 minutes before kickoff | Deterministic swap proposal with replacement and buttons within 60 seconds of detection; Head Coach thread follows; source and detection timestamps recorded | auto + live | lineup |
| AT-13 | Standing rule enabled; starter flips to OUT; Justin silent at T-20 | Swap executes with policy authorization and posts evidence. Variants: Justin rejected the alert, rule does not fire; an uncertain execution exists, rule does not fire; status is DOUBTFUL, rule does not fire | auto | standing |
| AT-14 | Attempt to enable a standing rule with fewer than the required matched shadow firings, or with a failing replay suite | Refused with the counts shown | auto | standing |
| AT-15 | Optimizer edge cases | Flex eligibility, bye, locked starter pinned, locked bench excluded, missing projection flagged not zeroed, no playable replacement stated, kickoff-order tiebreak preserves pivots | auto | lineup |
| AT-16 | A proposal references projections whose settings hash differs from the league's current settings | Proposal blocked with the reason | auto | all |
| AT-17 | A news item cannot be resolved to a player ID | Stored, never sent to a model, counted in `#ops` | auto | all |
| AT-18 | Kickoff-window swap with evidence older than the freshness limit, or with conflicting reports | Swap blocked or both reports shown, per rule | auto | lineup |
| AT-19 | Execution request built from a proposal whose terms hash does not match the approval | Refused before sending | auto | all |
| AT-20 | Daily cap reached; kill switch on | Execution refused with reason; approvals still recorded; nothing sent | auto | all |
| AT-21 | Waiver claim lifecycle | Submitted, pending, then won or lost reconciled after processing; roster diff matches | auto + live | waiver |
| AT-22 | Lineup write partially applied | Readback detects it; both states reported; execution marked failed with detail | auto + live | lineup |
| AT-23 | Cookie values in logs or agent inputs | Redaction test finds none in logs; assertion finds none in stored agent reports | auto | all |
| AT-24 | Each ESPN account authenticates and each league's settings match a checklist read from the ESPN site | Pass per account and per league before any proposal for that team | live | all |
| AT-25 | Evaluation counterfactual after the source data changes | Metric unchanged, proving the decision-time set was frozen | auto | review |
| AT-26 | Same role called twice in one run | Cache-read tokens present on the second call; documented expectation of zero across days | auto | none |
| AT-27 | One approved lineup change on one team | Sent once, read back, verified, with the recorded request and response stored | live | lineup |
| AT-28 | Free-agent add/drop and waiver claim followed by cancel | Each category captured, replayed once, read back, verified | live | personnel, waiver |
| AT-29 | A hub request is forged, signed with another key, signed more than five minutes before it was filed, dated more than a minute ahead of the database, left waiting for the worker longer than five minutes (a chat, forty), or sent while the worker has no key | Refused as `bad_signature`, `stale` or `disabled` with a plain message; nothing decided, nothing sent to the GM or posted to Discord | auto | hub |
| AT-30 | The owner approves or rejects from the hub a card already decided in Discord, or the reverse | `already_decided`; one approval and one execution; the card edited once, exactly as a tap edits it | auto | hub |
| AT-31 | The owner chats from the hub while a Discord turn runs on the same conversation, or sends a Discord message while a hub turn runs | The turns run one after the other, both exchanges are in the GM's memory, and the hub exchange is posted in the channel in order; a Discord failure still stores the reply for the hub. A message that has to wait says so, holds none of the bot's turn slots, and its time limit starts when its turn does, not when it queued | auto | hub |
| AT-32 | Discord refuses a card edit, or applies it and then times out, when the owner decides from the hub or taps a button | The decision stands, once: one approval, one execution, the card never announcing a decision that was not recorded; the outcome says the card could not be updated; a Discord outage does not stop a hub decision | auto | hub |
| AT-33 | A signed hub decision names a verb that is not exactly `approve` or `reject` (for example `REJECT`) | Refused; nothing is approved or recorded and the card stays open | auto | hub |
| AT-34 | Several chats from the hub, then the GM reads its channel's recent posts | The cards, notes and game updates are all still there; hub chat is in the conversation history, not the channel log | auto | hub |
| AT-35 | The owner sends `!reset` while a GM turn is running on that chat | Declined with a message to try again once it has posted, and the memory is untouched; once the turn is over `!reset` clears it | auto | chat |

## 10. Milestones

Dated for the season in progress. Durations are estimates. Each ESPN account's authentication and each league's rules are validated individually before that team gets proposals; parameterized code does not make that automatic.

| Milestone | Target | Delivered | Gate |
| --- | --- | --- | --- |
| M0 Foundation and gate spike | Sun Sep 14 | Repo, CI, migrations, secrets entered through the worker shell, ESPN reads for every account, settings and roster snapshot per team, Discord bot posting, watchdog cron. Gate spike: capture one lineup change and replay it once on one team (estimate: an afternoon; a hypothesis until done) | AT-24 for every account and league; the spike either replays or it does not |
| M1 Vertical slice | Sun Sep 20 | One team: sync, optimizer, Head Coach, GM proposal card, approval, lock, recheck, intent, send, readback, verified. Duplicate callbacks and crashes before and after send handled. Shadow proposals for the other teams as a byproduct, each validated separately | AT-1 through AT-10, AT-15, AT-16, AT-19, AT-20, AT-23, AT-27 |
| M2 Read-only organization | Sun Sep 27 | Briefing, triage with discovery, kickoff-window fast alerts in shadow for all teams, weekly review, spend report. Capture of add/drop and waiver requests. Standing-rule simulation starts | AT-11, AT-12, AT-17, AT-18, AT-25 |
| M3 Lineup live everywhere; Personnel | Sun Oct 11 | Lineup execution live for all validated teams. Personnel Director and Reviewer. Free-agent and waiver execution live per category after AT-28 | AT-21, AT-22, AT-28 |
| M4 Season hardening | Oct through Nov | Standing rules per team when earned. Trade suggestions. Eval harness and model A/B. Rest-of-season valuation if a verified source exists. Optional read-only web page | AT-13, AT-14 |

## 11. Risks and hypotheses

Hypotheses are statements the design currently assumes and M0 or M1 must confirm. Until then they are not properties of the system.

| Item | Kind | Likelihood | Impact | Mitigation or test |
| --- | --- | --- | --- | --- |
| ESPN invalidates a session or locks an account after automated writes | Risk | Low at this volume | High for that account's teams | Accepted by Justin. One write per ten seconds per account, never poll the writes host, daily cookie health check, manual deep link in every alert as a degraded mode that does not satisfy the execution requirement |
| The captured write request can be replayed reliably | Hypothesis | | | M0 spike, then AT-27 and AT-28. If it fails, the fallback is browser automation, which reopens the gate |
| Cookies last for the season | Hypothesis | | | Daily health check records lifetime; re-entry documented |
| Recapture after an ESPN change is quick | Hypothesis | | | Timed during M0 and recorded |
| ESPN reflects official inactives quickly enough for kickoff swaps | Hypothesis | | | Source delay measured from Week 2 onward and reported weekly |
| A remaining-season projection exists in ESPN data | Hypothesis | | | Captured response showing its horizon and update behavior, before any rest-of-season valuation is promised |
| ESPN changes the write request shape mid-season | Risk | Medium | Medium | Handlers fail closed; recapture procedure documented |
| News source goes quiet or changes shape | Risk | Medium | Medium | Two independent sources; source health in `#ops`; staleness labels |
| Model produces a confident wrong recommendation | Risk | Certain, occasionally | Medium | Deterministic optimizer, independent Reviewer ranking, sources on every proposal, Justin approves everything |
| Worker outage or Render region outage during a kickoff window | Risk | Low | High for that window | Watchdog on a separate cron; deep links in every alert. Render-wide and Discord outages are shared failure modes with no independent path in v1 |
| Runaway model spend | Risk | Low | Low | Per-run token caps, conversation caps, weekly spend report |

## 12. Open items for Justin

None of these block M0.

1. For each ESPN account, the two cookies, entered through the worker's shell on Render (never in chat). For each team, the league ID and team name. Also the total count of teams and accounts.
2. A Discord server you own. I create the bot, channels, and the watchdog webhook.
3. Anthropic and OpenAI API keys with billing enabled, entered as Render environment variables.
4. Time zone confirmed: US Pacific (San Mateo).
5. Nothing to write for playbooks: the GM drafts the team sections and you approve them in Discord. Add an owner note any time.
6. Persona names for the roles, or keep the plain titles.
7. For the hub: a key from `openssl rand -hex 32`, set on the worker as `HUB_REQUEST_KEY` and in Vercel as `FO_HUB_REQUEST_KEY` (RUNBOOK section 8). Until it is set, hub requests are refused.
