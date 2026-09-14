# Front Office

An AI front office for ESPN redraft fantasy football teams. Agents watch the leagues and the news,
prepare moves with reasons and sources, ask for approval in Discord, execute on ESPN once, verify,
and report how the calls turned out.

- Product requirements: [docs/PRD.md](docs/PRD.md)
- Technical design and decision log: [docs/DESIGN.md](docs/DESIGN.md)
- Operator runbook (setup, secrets, deploy): [docs/RUNBOOK.md](docs/RUNBOOK.md)
- Capturing ESPN write requests: [docs/CAPTURE.md](docs/CAPTURE.md)

## Quick start (local)

```bash
uv sync
cp .env.example .env            # then fill FO_SECRET_KEY from `uv run fo keygen`
uv run fo db upgrade
uv run fo secrets set-espn --account main
uv run fo teams validate        # reads config/teams.yaml
uv run fo worker
```

## Checks before pushing

```bash
uv run ruff check . && uv run ruff format --check . && uv run alembic check && uv run pytest
```

## System diagram

Open [docs/wiring.html](docs/wiring.html) in a browser: an interactive map of the agents, harness, tools, data sources, Discord surfaces, execution path, and schedule, with a step-through of one news event. Snapshot as of 2026-09-13; DESIGN.md is the source of truth.
