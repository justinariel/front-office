"""`fo`: the operator command line."""

from __future__ import annotations

import asyncio
import getpass
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from sqlalchemy import func, select

from front_office import __version__
from front_office.config import load_teams_config
from front_office.db.models import (
    EspnAccount,
    Heartbeat,
    HubRequest,
    Job,
    LeagueSnapshot,
    Team,
)
from front_office.db.session import all_settings, get_setting, session_scope, set_setting
from front_office.espn.reads import CookieError, EspnReadClient, LeagueNotFound
from front_office.espn.snapshot import ppr_value, summarize
from front_office.espn.store import mark_account, store_snapshot
from front_office.redaction import configure_logging
from front_office.secrets_store import (
    Vault,
    VaultError,
    espn_cookies,
    get_secret,
    list_secret_names,
    put_secret,
    set_espn_cookies,
)
from front_office.settings import get_settings

app = typer.Typer(
    no_args_is_help=True, help="Front Office operator commands", pretty_exceptions_enable=False
)
secrets_app = typer.Typer(no_args_is_help=True, help="Encrypted secrets")
teams_app = typer.Typer(no_args_is_help=True, help="Teams and league validation")
db_app = typer.Typer(no_args_is_help=True, help="Database migrations")
discord_app = typer.Typer(no_args_is_help=True, help="Discord setup")
capture_app = typer.Typer(no_args_is_help=True, help="ESPN write-request captures")
playbook_app = typer.Typer(no_args_is_help=True, help="Playbooks")
app.add_typer(secrets_app, name="secrets")
app.add_typer(teams_app, name="teams")
app.add_typer(db_app, name="db")
app.add_typer(discord_app, name="discord")
app.add_typer(capture_app, name="capture")
app.add_typer(playbook_app, name="playbook")
console = Console()

REPO_ROOT = Path(__file__).resolve().parents[2]


def _vault() -> Vault:
    try:
        return Vault(get_settings().secret_key)
    except VaultError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=2) from e


@app.callback()
def _init() -> None:
    configure_logging(logging.WARNING)


@app.command()
def version() -> None:
    console.print(f"front-office {__version__}")


@app.command()
def keygen() -> None:
    """Print a new Fernet key for FO_SECRET_KEY.

    Store it in Render's environment, not in the repo.
    """
    console.print(Vault.generate_key())


# ---- db --------------------------------------------------------------------


@db_app.command("upgrade")
def db_upgrade(revision: str = "head") -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    command.upgrade(cfg, revision)
    console.print(f"[green]database at {revision}[/green]")


# ---- secrets ---------------------------------------------------------------


@secrets_app.command("set")
def secrets_set(name: str) -> None:
    """Store one secret by name. The value is prompted without echo."""
    value = getpass.getpass(f"value for {name}: ")
    with session_scope() as session:
        put_secret(session, _vault(), name, value)
    console.print(f"[green]stored {name}[/green]")


@secrets_app.command("set-espn")
def secrets_set_espn(
    account: str = typer.Option(..., help="account name from config/teams.yaml"),
) -> None:
    """Store the espn_s2 and SWID cookies for an ESPN account. Values are prompted without echo."""
    espn_s2 = getpass.getpass("espn_s2: ")
    swid = getpass.getpass("SWID (with or without braces): ")
    if len(espn_s2) < 50:
        raise typer.BadParameter("that espn_s2 looks too short; copy the full cookie value")
    with session_scope() as session:
        set_espn_cookies(session, _vault(), account, espn_s2, swid)
    console.print(f"[green]stored cookies for account {account!r}[/green]")


@secrets_app.command("show")
def secrets_show(name: str) -> None:
    """Print one secret's value. Deliberate: use only in a private shell, never in chat."""
    with session_scope() as session:
        value = get_secret(session, _vault(), name)
    if value is None:
        raise typer.BadParameter(f"no secret named {name!r}")
    typer.echo(value)


@secrets_app.command("list")
def secrets_list() -> None:
    with session_scope() as session:
        for name in list_secret_names(session):
            console.print(name)


@secrets_app.command("check-espn")
def secrets_check_espn() -> None:
    """Try an authenticated read for every account using its first configured league."""
    settings = get_settings()
    cfg = load_teams_config(settings.teams_config)
    with session_scope() as session:
        for acct in cfg.accounts:
            team = next(
                (t for t in cfg.teams if t.account == acct.name and not t.is_placeholder), None
            )
            row = session.execute(
                select(EspnAccount).where(EspnAccount.name == acct.name)
            ).scalar_one_or_none()
            if not row:
                console.print(f"[yellow]{acct.name}: no cookies stored[/yellow]")
                continue
            if not team:
                console.print(
                    f"[yellow]{acct.name}: no non-placeholder team to probe with[/yellow]"
                )
                continue
            try:
                client = EspnReadClient(
                    settings.espn_reads_base,
                    settings.season,
                    espn_cookies(session, _vault(), acct.name),
                )
                data = client.probe(team.league_id)
                mark_account(session, row, ok=True)
                console.print(f"[green]{acct.name}: ok ({data['settings'].get('name')})[/green]")
            except (CookieError, LeagueNotFound) as e:
                mark_account(session, row, ok=False, error=str(e))
                console.print(f"[red]{acct.name}: {e}[/red]")


# ---- teams -----------------------------------------------------------------


def _print_summary(summary: dict) -> None:
    console.rule(f"{summary['league_name']} (league {summary['league_id']}, {summary['season']})")
    console.print(
        f"teams: {summary['team_count']}   scoring period: {summary['scoring_period']}   "
        f"matchup period: {summary['matchup_period']}   "
        f"settings hash: {summary['settings_hash'][:12]}"
    )
    slots = Table(title="Roster slots", show_lines=False)
    slots.add_column("Slot")
    slots.add_column("Count", justify="right")
    for label, count in summary["roster_slots"].items():
        slots.add_row(label, str(count))
    console.print(slots)
    ppr = ppr_value(summary)
    acq = summary["acquisition"]
    console.print(
        f"reception value: {ppr if ppr is not None else 'none (standard)'}   "
        f"acquisition: {acq['type']}   FAAB: {acq['budget'] if acq['uses_faab'] else 'no'}   "
        f"waiver hours: {acq['waiver_hours']}"
    )
    scoring = Table(title="Scoring (labeled items)")
    scoring.add_column("Stat")
    scoring.add_column("Points", justify="right")
    for row in summary["scoring"]:
        if not row["label"].startswith("stat-"):
            scoring.add_row(row["label"], str(row["points"]))
    console.print(scoring)
    unlabeled = [r for r in summary["scoring"] if r["label"].startswith("stat-")]
    if unlabeled:
        console.print(f"[dim]{len(unlabeled)} unlabeled scoring items stored raw[/dim]")
    if summary.get("my_team"):
        mt = summary["my_team"]
        roster = Table(title=f"My team: {mt['name']} (id {mt['id']}, record {mt['record']})")
        roster.add_column("Slot")
        roster.add_column("Player")
        roster.add_column("Pos")
        roster.add_column("Status")
        for r in mt["roster"]:
            roster.add_row(r["slot"], str(r["name"]), r["position"], r["injury"] or "")
        console.print(roster)
    else:
        console.print(
            "[red]my team not found; league teams are: "
            + ", ".join(t["name"] for t in summary["teams"])
            + "[/red]"
        )


@teams_app.command("validate")
def teams_validate(slug: str | None = typer.Option(None, help="only this team")) -> None:
    """AT-24: read each league, find our team, print the checklist, store the snapshot."""
    settings = get_settings()
    cfg = load_teams_config(settings.teams_config)
    vault = _vault()
    failures = 0
    for tc in cfg.teams:
        if slug and tc.slug != slug:
            continue
        if tc.is_placeholder:
            console.print(
                f"[yellow]{tc.slug}: placeholder league_id; fill in config/teams.yaml[/yellow]"
            )
            failures += 1
            continue
        with session_scope() as session:
            account = session.execute(
                select(EspnAccount).where(EspnAccount.name == tc.account)
            ).scalar_one_or_none()
            if not account:
                console.print(f"[red]{tc.slug}: no cookies for account {tc.account!r}[/red]")
                failures += 1
                continue
            try:
                client = EspnReadClient(
                    settings.espn_reads_base,
                    settings.season,
                    espn_cookies(session, vault, tc.account),
                )
                data = client.league(tc.league_id)
            except (CookieError, LeagueNotFound) as e:
                mark_account(session, account, ok=False, error=str(e))
                console.print(f"[red]{tc.slug}: {e}[/red]")
                failures += 1
                continue
            mark_account(session, account, ok=True)
            summary = summarize(data, tc.team_name)
            _print_summary(summary)
            team = session.execute(select(Team).where(Team.slug == tc.slug)).scalar_one_or_none()
            if not team:
                team = Team(
                    slug=tc.slug,
                    league_id=tc.league_id,
                    team_name=tc.team_name,
                    account_id=account.id,
                )
                session.add(team)
                session.flush()
            team.league_id = tc.league_id
            team.team_name = tc.team_name
            team.account_id = account.id
            team.playbook_path = tc.playbook
            if summary.get("my_team"):
                team.espn_team_id = summary["my_team"]["id"]
                team.validated_at = datetime.now(UTC)
            else:
                failures += 1
            snap, inserted = store_snapshot(session, team, data)
            console.print(f"snapshot {snap.id} {'stored' if inserted else 'unchanged'}\n")
    if failures:
        raise typer.Exit(code=1)
    console.print("[green]all configured teams validated[/green]")


@app.command()
def sync(slug: str | None = typer.Option(None)) -> None:
    """Take a snapshot now for validated teams."""
    from front_office.jobs.handlers import league_sync

    with session_scope() as session:
        slugs = [
            t.slug
            for t in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars()
        ]
    for s in slugs:
        if slug and s != slug:
            continue
        console.print(f"{s}: {league_sync({'slug': s})}")


# ---- switches --------------------------------------------------------------


@app.command()
def kill(state: str = typer.Argument(..., help="on | off")) -> None:
    """Global kill switch. `on` stops all execution immediately."""
    if state not in ("on", "off"):
        raise typer.BadParameter("use on or off")
    with session_scope() as session:
        set_setting(session, "kill_switch", state == "on")
    console.print(f"kill switch {state}")


@app.command("execute-mode")
def execute_mode(category: str, mode: str) -> None:
    """Set shadow or live per action category: lineup | add_drop | waiver."""
    if category not in ("lineup", "add_drop", "waiver") or mode not in ("shadow", "live"):
        raise typer.BadParameter("category in lineup|add_drop|waiver, mode in shadow|live")
    with session_scope() as session:
        set_setting(session, f"execution_mode:{category}", mode)
    console.print(f"{category}: {mode}")


@app.command()
def status() -> None:
    """Switches, heartbeat, recent snapshots, and the job queue at a glance."""
    with session_scope() as session:
        s = all_settings(session)
        console.print(f"kill switch: {'ON' if s.get('kill_switch') else 'off'}")
        for cat in ("lineup", "add_drop", "waiver"):
            console.print(f"  {cat}: {s.get(f'execution_mode:{cat}', 'shadow')}")
        hb = (
            session.execute(select(Heartbeat).order_by(Heartbeat.last_beat_at.desc()))
            .scalars()
            .first()
        )
        beat = hb.last_beat_at.isoformat() if hb else "none"
        console.print(f"last heartbeat: {beat} ({hb.worker_id if hb else ''})")
        for team in session.execute(select(Team).order_by(Team.slug)).scalars():
            snap = session.execute(
                select(LeagueSnapshot)
                .where(LeagueSnapshot.team_id == team.id)
                .order_by(LeagueSnapshot.taken_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            console.print(
                f"  {team.slug}: espn team {team.espn_team_id} "
                f"validated {team.validated_at.date() if team.validated_at else 'no'}; "
                f"latest snapshot {snap.taken_at.isoformat() if snap else 'none'}"
            )
        counts: dict[str, int] = {}
        for job in session.execute(select(Job)).scalars():
            counts[job.status] = counts.get(job.status, 0) + 1
        console.print(f"jobs: {json.dumps(counts)}")
        hub = dict(
            session.execute(select(HubRequest.status, func.count()).group_by(HubRequest.status))
            .tuples()
            .all()
        )
        key_state = "set" if get_settings().hub_request_key else "NOT SET (hub requests refused)"
        console.print(f"hub requests: {json.dumps(hub)}; HUB_REQUEST_KEY {key_state}")


# ---- discord ---------------------------------------------------------------


@discord_app.command("invite-url")
def discord_invite_url(
    client_id: int | None = typer.Option(
        None, help="Application ID; derived from FO_DISCORD_BOT_TOKEN when omitted"
    ),
) -> None:
    from front_office.chat.discord_bot import client_id_from_token, invite_url

    if client_id is None:
        token = get_settings().discord_bot_token
        if not token:
            raise typer.BadParameter("set FO_DISCORD_BOT_TOKEN or pass --client-id")
        client_id = client_id_from_token(token)
    console.print(invite_url(client_id))


@discord_app.command("setup")
def discord_setup() -> None:
    """Create channels and webhooks in the configured server and post a hello to #ops."""
    from front_office.chat.cards import post_ops
    from front_office.chat.discord_bot import one_shot, setup_guild

    settings = get_settings()
    if not settings.discord_bot_token or not settings.discord_guild_id:
        raise typer.BadParameter("set FO_DISCORD_BOT_TOKEN and FO_DISCORD_GUILD_ID first")
    vault = _vault()

    async def action(bot) -> None:
        ids = await setup_guild(bot, vault)
        console.print(f"channels: {ids}")

    asyncio.run(one_shot(settings, action))
    post_ops(f"Front Office online ({__version__}). Channels ready.")
    console.print("[green]posted hello to #ops[/green]")


@discord_app.command("rotate-webhook")
def discord_rotate_webhook(channel: str) -> None:
    """Replace a channel's webhook with a new one. Use after a webhook URL has been exposed."""
    from front_office.chat.discord_bot import one_shot, rotate_webhook

    settings = get_settings()
    vault = _vault()
    with session_scope() as session:
        channel_id = get_setting(session, f"discord:channel:{channel}")
    if not channel_id:
        raise typer.BadParameter(f"channel {channel!r} not set up")

    async def action(bot) -> None:
        await rotate_webhook(bot, int(channel_id), vault, channel)

    asyncio.run(one_shot(settings, action))
    console.print(f"[green]rotated webhook for #{channel}; old URL is dead[/green]")


@discord_app.command("purge")
def discord_purge(channel: str, limit: int = 50) -> None:
    """Delete this bot's messages (and old webhook posts) in a channel; scans the last `limit`."""
    from front_office.chat.cards import channel_id_for
    from front_office.chat.surface import bot_user_id, delete_message, own_message_ids

    token = get_settings().discord_bot_token
    cid = channel_id_for(channel)
    ids = own_message_ids(token, cid, bot_user_id(token), limit)
    deleted = sum(1 for mid in ids if delete_message(token, cid, mid))
    console.print(f"deleted {deleted} of {len(ids)} messages in #{channel}")


@discord_app.command("hello")
def discord_hello(message: str = "Front Office says hello.") -> None:
    from front_office.chat.cards import post_ops

    if post_ops(message) is None:
        raise typer.BadParameter("set FO_DISCORD_BOT_TOKEN first")
    console.print("[green]posted[/green]")


@capture_app.command("import")
def capture_import(
    har: Path = typer.Argument(..., exists=True, readable=True, help="HAR file in captures/"),
    name: str = typer.Option("lineup", help="template name prefix"),
) -> None:
    """Strip credentials from a HAR and save each ESPN write request as a sanitized template."""
    from front_office.espn.capture import describe, import_har

    out_dir = REPO_ROOT / "src" / "front_office" / "espn" / "templates"
    written = import_har(har, out_dir, name)
    if not written:
        console.print(
            "[yellow]no POST/PUT/PATCH/DELETE requests to espn.com found in that HAR[/yellow]"
        )
        raise typer.Exit(code=1)
    for p in written:
        console.print(
            f"[green]{p.relative_to(REPO_ROOT)}[/green]  {describe(json.loads(p.read_text()))}"
        )


@app.command("spike")
def spike(
    team: str = typer.Option(..., help="team slug"),
    player_a: int = typer.Option(..., help="starter to bench"),
    player_b: int = typer.Option(..., help="bench player to start"),
    slot: int = typer.Option(2, help="lineup slot id A currently holds (2 = RB)"),
    live: bool = typer.Option(False, help="actually send the two writes; default is dry run"),
) -> None:
    """M0 gate spike: swap A and B, read back, swap back, read back. Dry run unless --live."""
    from front_office.spike import lineup_roundtrip, save_report

    report = lineup_roundtrip(team, player_a, player_b, slot, live)
    path = save_report(report)
    for step in report["steps"]:
        console.print(step)
    console.print(f"request (forward): {json.dumps(report.get('request_forward'))}")
    console.print(f"request (reverse): {json.dumps(report.get('request_reverse'))}")
    color = "green" if report.get("outcome") in ("dry_run", "roundtrip_verified") else "red"
    console.print(f"[{color}]outcome: {report.get('outcome')}[/{color}]  report: {path}")
    if live:
        from front_office.chat.cards import post_ops

        post_ops(f"Gate spike on {team}: {report.get('outcome')} (report {path.name})")
    if report.get("outcome") not in ("dry_run", "roundtrip_verified"):
        raise typer.Exit(code=1)


@playbook_app.command("draft")
def playbook_draft(
    team: str = typer.Option(..., help="team slug"),
    post: bool = typer.Option(True, help="post the card and thread to the team's Discord channel"),
) -> None:
    """Have the GM draft the owner-specific playbook sections from the latest snapshot."""
    from front_office.agents.gm import draft_playbook

    _draft, report_id, _ctx = draft_playbook(team)
    console.print(f"[green]GM report {report_id}[/green]")
    _publish_playbook(team, post)


@playbook_app.command("post")
def playbook_post(team: str = typer.Option(..., help="team slug")) -> None:
    """Re-post the latest stored playbook draft as a card plus thread, without a model call."""
    _publish_playbook(team, True)


def _publish_playbook(team: str, post: bool) -> None:
    from front_office.agents.gm import (
        PlaybookDraft,
        latest_draft_report,
        render_card,
        render_playbook,
        write_proposed,
    )
    from front_office.chat.cards import post_card_with_thread

    report_id, team_name, output = latest_draft_report(team)
    draft = PlaybookDraft.model_validate(output)
    card = render_card(team, draft)
    text = render_playbook(team_name, draft, report_id)
    path = write_proposed(team, text)
    console.print(card)
    console.print(f"[green]written {path.relative_to(REPO_ROOT)} (GM report {report_id})[/green]")
    if post:
        post_card_with_thread(
            f"team-{team}", card, text, role="gm", thread_name=f"Playbook draft: {team_name}"
        )
        console.print("[green]posted card and thread to Discord[/green]")


@app.command()
def propose(
    team: str = typer.Option(..., help="team slug"),
    scheduled: bool = False,
    post: bool = typer.Option(True, help="post the card to Discord"),
) -> None:
    """Run the lineup proposal pipeline for one team now."""
    from front_office.proposals.lineup import propose_lineup

    out = propose_lineup(team, scheduled=scheduled, post=post)
    for k, v in out.items():
        console.print(f"{k}: {v}")


@app.command()
def executions(limit: int = 10) -> None:
    """Recent executions and their states."""
    from front_office.db.models import Execution

    with session_scope() as session:
        for ex in session.execute(
            select(Execution).order_by(Execution.id.desc()).limit(limit)
        ).scalars():
            console.print(
                f"#{ex.id} team {ex.team_id} {ex.authorization_kind}:{ex.authorization_ref} "
                f"{ex.state} ({ex.mode}) {ex.reconciliation or ''}"
            )


@app.command("hub-requests")
def hub_requests(limit: int = 10) -> None:
    """Recent requests from the owner's hub and how each ended. Never prints a body or signature."""
    with session_scope() as session:
        for r in session.execute(
            select(HubRequest).order_by(HubRequest.id.desc()).limit(limit)
        ).scalars():
            done = r.finished_at.isoformat(timespec="seconds") if r.finished_at else "-"
            if r.proposal_id:
                what = f"card {r.proposal_id} v{r.version} {r.decision}"
            else:
                what = f"chat {escape(r.team_slug or 'general')}"
            console.print(
                f"#{r.id} {r.created_at.isoformat(timespec='seconds')} {what}: "
                f"{r.status}/{r.outcome or '-'} (finished {done}) {escape(r.message or '')}"
            )


@app.command()
def worker() -> None:
    """Run the worker: heartbeat, jobs, scheduler, and the Discord bot."""
    from front_office.worker import main

    main()


if __name__ == "__main__":
    app()
