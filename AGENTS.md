# t6-core

## Purpose & Boundaries
- **Purpose**: Shared T6 Python library (`t6`, Python >= 3.11), `t6` CLI, API server, workers, and MCP server.
- **Boundaries**: Public repo — never commit secrets, `.env`, DBs, real YAML configs, `data`, or real client/show/person names (`scripts/public_repo_safety.py`). `pyproject.toml` import-linter rules: `t6.domain` imports no other `t6` package; `t6.integrations.llm`/`t6.lookup`/`t6.privacy` avoid `t6.integrations.notion`, `t6.integrations.frameio`, `t6.apps.server`, `t6.apps.worker`, `t6.projects.registry`; `t6.deliverables.vfxprep.rules`, `t6.schedule`, and `t6.integrations.instagantt.schedule_sync` stay pure; `t6.integrations.instagantt.live` stays below `t6.integrations.instagantt.schedule_sync`. Outside repos reach t6-core only through `t6.client`, `t6.verbs` or a `t6 ...` command (`t6 server run`, `t6 worker run`, `t6 bay scan script`, `t6 admin registry migrate PATH`), never `python -m t6.<module>` (`docs/adr/0002-consumer-contract.md`, enforced by `t6 admin consumer-check`); `tests/test_layout.py` fixes the top level of `src/t6`; `t6.apps.server` and `t6.apps.worker` own credentials (`docs/adr/0003-one-owner-per-credential.md`).

## Repo Map
- `src/t6/` — Core library (`domain`, `client`, `verbs`, `privacy`, `lookup`, `drives`, `cameras`, `studios`, `concerns`, `persons`, `job_orders`, `projects`, `bays`, `deliverables` (Deliverable, Package, Version, Media, Transcript, ad-hoc `lists`, `vfxprep` with its pure `rules`), `integrations` (`notion`, `frameio`, `google`, `instagantt`, `resolve`, `transcribe`, `llm`), `apps` (`cli`, `server`, `worker`, `agent`, `mcp`, `wheel`, `ops`))
- `tests/` — Pytest suites and synthetic `tests/fixtures/`
- `scripts/` — `scripts/public_repo_safety.py`, `scripts/generate_models.py`, `scripts/image-smoke-test.sh`
- `docs/` — `docs/agents/` protocols, `docs/adr/` ADRs, runbooks, and schemas
- `apps-script/concerns-sheet/` — Google Apps Script helper (`clasp`)
- `.github/workflows/` — CI (`ci`, `public-repo`, `public-repo-safety`, `image`, `schema-check`)

## Commands
- **Sync**: `uv sync --locked`
- **Single test**: `uv run --locked pytest -q tests/test_public_repo_safety.py`
- **Full lint**: `uv run --locked mypy && uv run --locked lint-imports && uv run --locked deptry src`
- **Privacy contract**: `uv run --locked pytest -n auto -q tests/test_privacy_*.py tests/test_llm_task.py tests/test_public_repo_safety.py && uv run --locked python scripts/public_repo_safety.py --skip-secrets`
- **Full suite**: `uv run --locked pytest -n auto -q`
- **Build**: `uv build`

## Guardrails & Gotchas
- **Ruleset 27257691**: Keep the `Privacy contract` job name and triggers in `.github/workflows/ci.yml`; non-fork PRs check `T6_NAMES_DENYLIST` (`--require-names`).
- **Runners & `.venv`**: Invoke tools via `uv run --locked`, not `.venv/bin` directly. Linux CI uses `TMPDIR=/dev/shm/ci-tmp` and `--basetemp=/dev/shm/ci-tmp`; macOS omits `/dev/shm`.
- **Schema codegen**: Run `uv run --locked python scripts/generate_models.py` after editing `src/t6/integrations/notion/schema_snapshot.json` (`tests/test_notion_schema.py` verifies `--check`).
- **Domain invariants**: Never alias `Drive` to Google Drive; never store linked chat text (`docs/adr/0007-no-chat-text.md`).
- **Offline tests**: `tests/offline.py` blocks non-loopback sockets in every test under pytest, the only supported runner (`unittest discover` does not load `tests/conftest.py`); use a fake or a `127.0.0.1` server. Child processes are not guarded, so keep them offline too (`tests/test_install.py` installs from a local package index).

## Agent Skills & Deeper Docs
- `CONTEXT.md` — Read before domain changes for canonical glossary (`Drive`, `Bay`, `Package`, `Concern`, `vfxprep`).
- `docs/agents/domain.md` — Read before domain exploration or ADR work (`docs/adr/`).
- `docs/agents/issue-tracker.md` — Read before creating, triaging, or closing GitHub issues.
- `docs/agents/triage-labels.md` — Read before triaging issues (five canonical labels).
- `docs/agents/llm-task-specs.md` — Read before adding or changing LLM tasks (`Eval cases` + live-run ticket).
- `docs/handover-2026-11.md` — Read before ops changes for live state and settled rules.
- `docs/deployment.md` — Read before editing `t6.apps.server`, `t6.apps.worker`, or `t6.apps.mcp` config.
