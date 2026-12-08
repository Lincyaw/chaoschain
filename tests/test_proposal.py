"""Proposal flow contract tests.

Two layers:

  - Pure-Python unit tests against ProposalRepository / schema /
    threshold helpers — fast, no CLI runner.
  - End-to-end CLI tests via Typer's CliRunner that exercise the
    new -> endorse -> apply path through stderr/stdout/exit codes.

Each test verifies one rule. Don't add a test that's symmetric to an
existing one — it doesn't earn its place. (See CLAUDE.md.)
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from chaoschain import exit_codes
from chaoschain.cli import app
from chaoschain.schemas import (
    Endorsement,
    Proposal,
    ProposalKind,
    ProposalStatus,
)
from chaoschain.store import ProposalRepository, get_proposal_threshold

REPO = Path(__file__).resolve().parents[1]
CARDS = REPO / "cards"
FIXTURES = REPO / "tests" / "fixtures"


# ------------------------- fixtures -------------------------


@pytest.fixture
def cards_dir(tmp_path: Path) -> Path:
    """Per-test copy of cards/, in a fresh git repo so commit paths work."""
    project = tmp_path / "project"
    project.mkdir()
    dest = project / "cards"
    shutil.copytree(CARDS, dest)
    # Make it a git repo so versioning auto-commit succeeds in apply tests.
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=project, check=True)
    subprocess.run(["git", "add", "-A"], cwd=project, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "seed"],
        cwd=project,
        check=True,
        env={"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e", "PATH": "/usr/bin:/bin"},
    )
    return dest


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def _root(cards_dir: Path, *args: str) -> list[str]:
    return ["--cards-root", str(cards_dir), *args]


def _amend_fixture_with_id(target_dir: Path, pid: str = "PR-0001") -> Path:
    """Copy proposal_amend.yaml into a temp file, optionally rewriting id."""
    src = FIXTURES / "proposal_amend.yaml"
    body = yaml.safe_load(src.read_text())
    body["id"] = pid
    out = target_dir / f"{pid}.yaml"
    out.write_text(yaml.safe_dump(body, sort_keys=False))
    return out


# ------------------------- unit -------------------------


def test_threshold_default_is_two(tmp_path: Path) -> None:
    cards = tmp_path / "cards"
    cards.mkdir()
    assert get_proposal_threshold(cards) == 2


def test_threshold_env_overrides_default(tmp_path: Path, monkeypatch) -> None:
    cards = tmp_path / "cards"
    cards.mkdir()
    monkeypatch.setenv("CHAOSCHAIN_PROPOSAL_THRESHOLD", "5")
    assert get_proposal_threshold(cards) == 5


def test_threshold_toml_overrides_default(tmp_path: Path) -> None:
    project = tmp_path / "p"
    project.mkdir()
    (project / "cards").mkdir()
    (project / "chaoschain.toml").write_text("[proposals]\nthreshold = 3\n")
    assert get_proposal_threshold(project / "cards") == 3


def test_endorsement_dedup_by_source() -> None:
    p = Proposal(
        id="PR-0001",
        kind=ProposalKind.AMEND,
        target="FC-0001",
        title="t",
        rationale="r",
        created_at="2026-05-07",
        endorsements=[
            Endorsement(source="A", observed_at="2026-05-01", confirmed_in_chaos=True),
            Endorsement(source="A", observed_at="2026-05-02", confirmed_in_chaos=True),
            Endorsement(source="B", observed_at="2026-05-03", confirmed_in_chaos=True),
            Endorsement(source="C", observed_at="2026-05-04", confirmed_in_chaos=False),
        ],
    )
    # Three sources total, two of which confirmed in chaos.
    assert p.distinct_sources() == {"A", "B", "C"}
    assert p.distinct_confirmed_sources() == {"A", "B"}


def test_proposal_repository_round_trip(tmp_path: Path) -> None:
    prepo = ProposalRepository(tmp_path / "proposals")
    p = Proposal(
        id="PR-0007",
        kind=ProposalKind.AMEND,
        target="FC-0001",
        title="t",
        rationale="r",
        created_at="2026-05-07",
    )
    written = prepo.write(p)
    assert written.exists()
    loaded = prepo.get("PR-0007")
    assert loaded is not None
    assert loaded.proposal.id == "PR-0007"
    assert loaded.proposal.status is ProposalStatus.OPEN


# ------------------------- CLI: new -------------------------


def test_proposal_new_creates_file_in_open(runner: CliRunner, cards_dir: Path) -> None:
    fixture = FIXTURES / "proposal_amend.yaml"
    r = runner.invoke(app, _root(cards_dir, "--format", "json", "proposal", "new", str(fixture)))
    assert r.exit_code == 0, r.stderr
    payload = json.loads(r.stdout)
    assert payload["action"] == "new"
    assert payload["id"] == "PR-0001"
    proposals_root = cards_dir.parent / "proposals"
    assert (proposals_root / "open" / "PR-0001.yaml").exists()


def test_proposal_new_rejects_duplicate_id(runner: CliRunner, cards_dir: Path) -> None:
    fixture = FIXTURES / "proposal_amend.yaml"
    r1 = runner.invoke(app, _root(cards_dir, "proposal", "new", str(fixture)))
    assert r1.exit_code == 0, r1.stderr
    r2 = runner.invoke(app, _root(cards_dir, "proposal", "new", str(fixture)))
    assert r2.exit_code == exit_codes.CONFLICT


def test_proposal_new_amend_requires_existing_target(
    runner: CliRunner, cards_dir: Path, tmp_path: Path
) -> None:
    # Rewrite target to an FC id that doesn't exist.
    src = FIXTURES / "proposal_amend.yaml"
    body = yaml.safe_load(src.read_text())
    body["target"] = "FC-9999"
    body["patch"]["activation"]["timescale"] = "seconds"
    bad = tmp_path / "p.yaml"
    bad.write_text(yaml.safe_dump(body))
    r = runner.invoke(app, _root(cards_dir, "proposal", "new", str(bad)))
    assert r.exit_code == exit_codes.NOT_FOUND


# ------------------------- CLI: endorse -------------------------


def _new_amend(runner: CliRunner, cards_dir: Path) -> None:
    r = runner.invoke(
        app,
        _root(cards_dir, "proposal", "new", str(FIXTURES / "proposal_amend.yaml")),
    )
    assert r.exit_code == 0, r.stderr


def test_endorse_dedups_same_source(runner: CliRunner, cards_dir: Path) -> None:
    _new_amend(runner, cards_dir)
    for _ in range(2):
        r = runner.invoke(
            app,
            _root(
                cards_dir,
                "proposal",
                "endorse",
                "PR-0001",
                "--source",
                "alice",
                "--confirmed-in-chaos",
            ),
        )
        assert r.exit_code == 0, r.stderr
    r = runner.invoke(
        app,
        _root(cards_dir, "--format", "json", "proposal", "get", "PR-0001"),
    )
    body = json.loads(r.stdout)["proposal"]
    assert len(body["endorsements"]) == 1


# ------------------------- CLI: apply -------------------------


def _endorse(
    runner: CliRunner,
    cards_dir: Path,
    pid: str,
    source: str,
    *,
    confirmed: bool = True,
) -> None:
    args = _root(
        cards_dir,
        "proposal",
        "endorse",
        pid,
        "--source",
        source,
    )
    args.append("--confirmed-in-chaos" if confirmed else "--not-confirmed")
    r = runner.invoke(app, args)
    assert r.exit_code == 0, r.stderr


def test_apply_blocked_below_threshold(runner: CliRunner, cards_dir: Path) -> None:
    _new_amend(runner, cards_dir)
    _endorse(runner, cards_dir, "PR-0001", "alice")
    # Default threshold = 2; one confirmed source is not enough.
    r = runner.invoke(app, _root(cards_dir, "--yes", "proposal", "apply", "PR-0001"))
    assert r.exit_code == exit_codes.REFUSED
    # Card unchanged: timescale still minutes_to_hours.
    card = yaml.safe_load(
        (cards_dir / "resource_leak" / "db-connection-exception-path.yaml").read_text()
    )
    assert card["activation"]["timescale"] == "minutes_to_hours"


def test_apply_unconfirmed_endorsements_dont_count(runner: CliRunner, cards_dir: Path) -> None:
    _new_amend(runner, cards_dir)
    _endorse(runner, cards_dir, "PR-0001", "alice", confirmed=False)
    _endorse(runner, cards_dir, "PR-0001", "bob", confirmed=False)
    r = runner.invoke(app, _root(cards_dir, "--yes", "proposal", "apply", "PR-0001"))
    assert r.exit_code == exit_codes.REFUSED


def test_apply_amend_mutates_card_when_threshold_met(runner: CliRunner, cards_dir: Path) -> None:
    _new_amend(runner, cards_dir)
    _endorse(runner, cards_dir, "PR-0001", "alice")
    _endorse(runner, cards_dir, "PR-0001", "bob")
    r = runner.invoke(
        app,
        _root(cards_dir, "--format", "json", "--yes", "proposal", "apply", "PR-0001"),
    )
    assert r.exit_code == 0, r.stderr
    payload = json.loads(r.stdout)
    assert payload["action"] == "apply"
    assert payload["target"] == "FC-0001"

    # Card mutated.
    card = yaml.safe_load(
        (cards_dir / "resource_leak" / "db-connection-exception-path.yaml").read_text()
    )
    assert card["activation"]["timescale"] == "seconds"

    # Proposal moved to _applied/.
    proposals = cards_dir.parent / "proposals"
    assert not (proposals / "open" / "PR-0001.yaml").exists()
    assert (proposals / "_applied" / "PR-0001.yaml").exists()


def test_apply_new_creates_card(runner: CliRunner, cards_dir: Path) -> None:
    fixture = FIXTURES / "proposal_new.yaml"
    r = runner.invoke(app, _root(cards_dir, "proposal", "new", str(fixture)))
    assert r.exit_code == 0, r.stderr
    _endorse(runner, cards_dir, "PR-0002", "alice")
    _endorse(runner, cards_dir, "PR-0002", "bob")
    r = runner.invoke(app, _root(cards_dir, "--yes", "proposal", "apply", "PR-0002"))
    assert r.exit_code == 0, r.stderr
    new_card_path = cards_dir / "concurrency" / "FC-9200.yaml"
    assert new_card_path.exists()


def test_apply_requires_yes(runner: CliRunner, cards_dir: Path) -> None:
    _new_amend(runner, cards_dir)
    _endorse(runner, cards_dir, "PR-0001", "alice")
    _endorse(runner, cards_dir, "PR-0001", "bob")
    r = runner.invoke(app, _root(cards_dir, "proposal", "apply", "PR-0001"))
    assert r.exit_code == exit_codes.REFUSED


def test_amend_patch_cannot_change_id(runner: CliRunner, cards_dir: Path, tmp_path: Path) -> None:
    src = FIXTURES / "proposal_amend.yaml"
    body = yaml.safe_load(src.read_text())
    body["patch"]["id"] = "FC-9999"
    bad = tmp_path / "p.yaml"
    bad.write_text(yaml.safe_dump(body))
    r = runner.invoke(app, _root(cards_dir, "proposal", "new", str(bad)))
    assert r.exit_code == 0, r.stderr
    _endorse(runner, cards_dir, "PR-0001", "alice")
    _endorse(runner, cards_dir, "PR-0001", "bob")
    r = runner.invoke(app, _root(cards_dir, "--yes", "proposal", "apply", "PR-0001"))
    assert r.exit_code == exit_codes.VALIDATION


def test_reject_archives_without_touching_card(runner: CliRunner, cards_dir: Path) -> None:
    _new_amend(runner, cards_dir)
    r = runner.invoke(app, _root(cards_dir, "--yes", "proposal", "reject", "PR-0001"))
    assert r.exit_code == 0, r.stderr
    proposals = cards_dir.parent / "proposals"
    assert (proposals / "_rejected" / "PR-0001.yaml").exists()
    # Card still untouched.
    card = yaml.safe_load(
        (cards_dir / "resource_leak" / "db-connection-exception-path.yaml").read_text()
    )
    assert card["activation"]["timescale"] == "minutes_to_hours"
