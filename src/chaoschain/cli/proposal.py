"""`chaoschain proposal ...` — gated change requests against the library.

The flow:

    proposal new <yaml>           # draft a change request
    proposal endorse <pid> ...    # independent corroboration (de-dup'd by source)
    proposal apply <pid>          # gate-checked mutation of cards/
    proposal reject <pid>         # archive without applying

Apply is the only path that mutates `cards/` through this surface. It
refuses unless the proposal has at least N distinct *confirmed-in-chaos*
endorsements (N from chaoschain.toml or the CHAOSCHAIN_PROPOSAL_THRESHOLD
env var; default 2). Direct `card add / rm / rollback` remain available
for admin/seed work.
"""

from __future__ import annotations

import datetime as _dt
from pathlib import Path
from typing import Any

import typer
import yaml
from pydantic import ValidationError

from .. import exit_codes
from ..schemas import (
    Endorsement,
    FaultCard,
    Proposal,
    ProposalKind,
    ProposalStatus,
)
from ..store import (
    CardRepository,
    LoadedProposal,
    ProposalRepository,
    get_proposal_threshold,
    versioning,
)
from ..store.repository import LoadedCard
from ._common import (
    STATE,
    CLIError,
    OutputFormat,
    assert_writable,
    emit_data,
    emit_info,
    open_repo,
    require_yes,
    run_command,
)

proposal_app = typer.Typer(no_args_is_help=True, add_completion=False)


# ------------------------- helpers -------------------------


def _open_proposals() -> ProposalRepository:
    return ProposalRepository.for_cards_root(STATE.cards_root)


def _load_yaml_mapping(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    except FileNotFoundError as e:
        raise CLIError(
            f"file not found: {path}", exit_code=exit_codes.NOT_FOUND, type="not_found"
        ) from e
    except yaml.YAMLError as e:
        raise CLIError(
            f"{path}: yaml parse error: {e}",
            exit_code=exit_codes.VALIDATION,
            type="yaml_parse_error",
        ) from e
    if not isinstance(raw, dict):
        raise CLIError(
            f"{path}: top-level YAML must be a mapping",
            exit_code=exit_codes.VALIDATION,
            type="yaml_parse_error",
        )
    return raw


def _require_proposal(pid: str, *, prepo: ProposalRepository | None = None) -> LoadedProposal:
    prepo = prepo or _open_proposals()
    lp = prepo.get(pid)
    if lp is None:
        raise CLIError(
            f"no proposal with id {pid}",
            exit_code=exit_codes.NOT_FOUND,
            type="not_found",
        )
    return lp


def _require_card(card_id: str, *, repo: CardRepository) -> LoadedCard:
    lc = repo.get(card_id)
    if lc is None:
        raise CLIError(
            f"no card with id {card_id}",
            exit_code=exit_codes.NOT_FOUND,
            type="not_found",
        )
    return lc


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Recursive merge. Lists are *replaced* (not concatenated); nested
    dicts are merged; scalars overwrite. The replace-list rule is a
    deliberate quality choice — if a card's evidence/effects list is
    being amended, the proposal must restate the list it wants, so a
    reviewer can see exactly what the post-apply card looks like."""
    out: dict[str, Any] = dict(base)
    for k, v in patch.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _proposal_summary(p: Proposal) -> dict[str, Any]:
    return {
        "id": p.id,
        "kind": p.kind.value,
        "target": p.target,
        "title": p.title,
        "status": p.status.value,
        "created_at": p.created_at,
        "endorsements": len(p.endorsements),
        "distinct_sources": len(p.distinct_sources()),
        "distinct_confirmed_sources": len(p.distinct_confirmed_sources()),
    }


def _today() -> str:
    return _dt.date.today().isoformat()


# ------------------------- commands -------------------------


@proposal_app.command("new", help="Validate + register a change-request proposal.")
def proposal_new(
    path: Path = typer.Argument(..., help="YAML proposal body."),
    no_commit: bool = typer.Option(False, "--no-commit", help="Skip git commit."),
) -> None:
    run_command(_proposal_new_impl, path, no_commit)


def _proposal_new_impl(path: Path, no_commit: bool) -> None:
    raw = _load_yaml_mapping(path)
    prepo = _open_proposals()

    # Auto-fill id and created_at if the author omitted them — agents
    # writing proposals shouldn't have to track ids.
    if "id" not in raw:
        raw["id"] = prepo.next_id()
    if "created_at" not in raw:
        raw["created_at"] = _today()
    raw.setdefault("status", ProposalStatus.OPEN.value)

    try:
        proposal = Proposal.model_validate(raw)
    except ValidationError as e:
        raise CLIError(
            f"{path}: {e}",
            exit_code=exit_codes.VALIDATION,
            type="validation_error",
        ) from e

    if proposal.status is not ProposalStatus.OPEN:
        raise CLIError(
            f"new proposals must have status=open, got {proposal.status.value}",
            exit_code=exit_codes.VALIDATION,
            type="validation_error",
        )

    if prepo.get(proposal.id) is not None:
        raise CLIError(
            f"proposal {proposal.id} already exists",
            exit_code=exit_codes.CONFLICT,
            type="conflict",
        )

    # For amend/deprecate, the target card MUST already exist.
    if proposal.kind in (ProposalKind.AMEND, ProposalKind.DEPRECATE):
        repo = open_repo()
        if repo.get(proposal.target) is None:
            raise CLIError(
                f"proposal targets {proposal.target} but no such card exists",
                exit_code=exit_codes.NOT_FOUND,
                type="not_found",
            )
    elif proposal.kind is ProposalKind.NEW:
        repo = open_repo()
        if repo.get(proposal.target) is not None:
            raise CLIError(
                f"proposal kind=new targets {proposal.target} which already exists",
                exit_code=exit_codes.CONFLICT,
                type="conflict",
            )

    if STATE.dry_run:
        if STATE.format is OutputFormat.JSON:
            emit_data(
                json_value={
                    "action": "new",
                    "would_write": str(prepo.root),
                    **_proposal_summary(proposal),
                }
            )
        else:
            emit_data(f"would register {proposal.id} -> {prepo.root}")
        return

    assert_writable()
    written = prepo.write(proposal)
    emit_info(f"wrote {written}")
    committed = False
    commit_sha: str | None = None
    if not no_commit:
        try:
            commit_sha = versioning.commit_file(
                written, f"proposal new {proposal.id}: {proposal.title}"
            )
            committed = True
            emit_info(f"committed: proposal new {proposal.id}")
        except versioning.GitError as e:
            emit_info(f"warning: skipped auto-commit ({e})")

    if STATE.format is OutputFormat.JSON:
        emit_data(
            json_value={
                "action": "new",
                "path": str(written),
                "committed": committed,
                "commit": commit_sha,
                **_proposal_summary(proposal),
            }
        )
    else:
        emit_data(f"registered {proposal.id} -> {written}")


@proposal_app.command("list", help="List proposals, optionally filtered by status.")
def proposal_list(
    status: ProposalStatus | None = typer.Option(
        None, "--status", help="Filter: open / applied / rejected / superseded."
    ),
) -> None:
    run_command(_proposal_list_impl, status)


def _proposal_list_impl(status: ProposalStatus | None) -> None:
    prepo = _open_proposals()
    rows = [_proposal_summary(lp.proposal) for lp in prepo.load_all(status=status)]
    if STATE.format is OutputFormat.JSON:
        emit_data(json_value={"proposals": rows})
    else:
        for r in rows:
            emit_data(
                f"{r['id']}\t{r['status']}\t{r['kind']}\t{r['target']}\t"
                f"endorsed={r['distinct_confirmed_sources']}/{r['distinct_sources']}"
                f"\t{r['title']}"
            )


@proposal_app.command("get", help="Print one proposal in full.")
def proposal_get(pid: str = typer.Argument(..., help="Proposal id, e.g. PR-0001")) -> None:
    run_command(_proposal_get_impl, pid)


def _proposal_get_impl(pid: str) -> None:
    lp = _require_proposal(pid)
    body = lp.proposal.model_dump(mode="json", by_alias=True, exclude_none=True)
    if STATE.format is OutputFormat.JSON:
        emit_data(json_value={"proposal": body, "path": str(lp.path)})
    else:
        emit_data(yaml.safe_dump(body, sort_keys=False, allow_unicode=True))


@proposal_app.command("endorse", help="Add a corroborating endorsement (de-dup'd by source).")
def proposal_endorse(
    pid: str = typer.Argument(...),
    source: str = typer.Option(..., "--source", help="De-dup key. Required."),
    observed_at: str | None = typer.Option(
        None, "--observed-at", help="ISO date. Defaults to today."
    ),
    chaos_run_id: str | None = typer.Option(None, "--chaos-run-id"),
    confirmed_in_chaos: bool = typer.Option(
        False,
        "--confirmed-in-chaos/--not-confirmed",
        help="Did this endorsement actually reproduce in chaos? Counts toward the apply gate.",
    ),
    note: str | None = typer.Option(None, "--note"),
    no_commit: bool = typer.Option(False, "--no-commit", help="Skip git commit."),
) -> None:
    run_command(
        _proposal_endorse_impl,
        pid,
        source,
        observed_at,
        chaos_run_id,
        confirmed_in_chaos,
        note,
        no_commit,
    )


def _proposal_endorse_impl(
    pid: str,
    source: str,
    observed_at: str | None,
    chaos_run_id: str | None,
    confirmed_in_chaos: bool,
    note: str | None,
    no_commit: bool,
) -> None:
    prepo = _open_proposals()
    lp = _require_proposal(pid, prepo=prepo)

    if lp.proposal.status is not ProposalStatus.OPEN:
        raise CLIError(
            f"proposal {pid} is {lp.proposal.status.value}, not open",
            exit_code=exit_codes.CONFLICT,
            type="conflict",
        )

    new_endorsement = Endorsement(
        source=source,
        observed_at=observed_at or _today(),
        chaos_run_id=chaos_run_id,
        confirmed_in_chaos=confirmed_in_chaos,
        note=note,
    )

    # De-dup by source: replace existing endorsement from the same source
    # so a re-endorsement updates rather than stacking. The threshold
    # counts distinct sources, so duplicates would be silently ignored
    # anyway — making it explicit avoids confusion in `proposal get`.
    kept = [e for e in lp.proposal.endorsements if e.source != source]
    updated = lp.proposal.model_copy(update={"endorsements": [*kept, new_endorsement]})

    if STATE.dry_run:
        if STATE.format is OutputFormat.JSON:
            emit_data(json_value={"action": "endorse", **_proposal_summary(updated)})
        else:
            emit_data(f"would endorse {pid} from {source}")
        return

    assert_writable()
    written = prepo.write(updated)
    emit_info(f"wrote {written}")
    committed = False
    commit_sha: str | None = None
    if not no_commit:
        try:
            commit_sha = versioning.commit_file(written, f"proposal endorse {pid} ({source})")
            committed = True
            emit_info(f"committed: proposal endorse {pid}")
        except versioning.GitError as e:
            emit_info(f"warning: skipped auto-commit ({e})")

    summary = _proposal_summary(updated)
    if STATE.format is OutputFormat.JSON:
        emit_data(
            json_value={
                "action": "endorse",
                "path": str(written),
                "committed": committed,
                "commit": commit_sha,
                **summary,
            }
        )
    else:
        emit_data(
            f"endorsed {pid}: {summary['distinct_confirmed_sources']}"
            f" confirmed source(s), {summary['distinct_sources']} total"
        )


@proposal_app.command("apply", help="Apply a proposal to cards/. Destructive: requires --yes.")
def proposal_apply(
    pid: str = typer.Argument(...),
    no_commit: bool = typer.Option(False, "--no-commit", help="Skip git commit."),
) -> None:
    run_command(_proposal_apply_impl, pid, no_commit)


def _proposal_apply_impl(pid: str, no_commit: bool) -> None:
    require_yes("proposal apply")
    prepo = _open_proposals()
    lp = _require_proposal(pid, prepo=prepo)
    proposal = lp.proposal

    if proposal.status is not ProposalStatus.OPEN:
        raise CLIError(
            f"proposal {pid} is {proposal.status.value}, not open",
            exit_code=exit_codes.CONFLICT,
            type="conflict",
        )

    threshold = get_proposal_threshold(STATE.cards_root)
    confirmed = proposal.distinct_confirmed_sources()
    if len(confirmed) < threshold:
        raise CLIError(
            f"proposal {pid} has {len(confirmed)} distinct confirmed-in-chaos "
            f"endorsement(s); threshold is {threshold}",
            exit_code=exit_codes.REFUSED,
            type="threshold_not_met",
        )

    repo = open_repo()

    if STATE.dry_run:
        if STATE.format is OutputFormat.JSON:
            emit_data(
                json_value={
                    "action": "apply",
                    "id": pid,
                    "kind": proposal.kind.value,
                    "target": proposal.target,
                    "would_apply": True,
                    "threshold": threshold,
                    "confirmed_sources": sorted(confirmed),
                }
            )
        else:
            emit_data(f"would apply {pid} ({proposal.kind.value} {proposal.target})")
        return

    assert_writable()

    if proposal.kind is ProposalKind.AMEND:
        applied_card_path, applied_card = _apply_amend(proposal, repo=repo)
    elif proposal.kind is ProposalKind.NEW:
        applied_card_path, applied_card = _apply_new(proposal, repo=repo)
    elif proposal.kind is ProposalKind.DEPRECATE:
        applied_card_path = _apply_deprecate(proposal, repo=repo)
        applied_card = None
    else:  # pragma: no cover — exhaustive
        raise CLIError(
            f"unknown proposal kind {proposal.kind!r}",
            exit_code=exit_codes.VALIDATION,
            type="validation_error",
        )

    # Commit card change first (under its own message) so history reads cleanly.
    card_commit: str | None = None
    if not no_commit and proposal.kind is not ProposalKind.DEPRECATE:
        try:
            card_commit = versioning.commit_file(
                applied_card_path,
                f"{proposal.kind.value} {proposal.target} via {pid}: {proposal.title}",
            )
            emit_info(f"committed card: {proposal.kind.value} {proposal.target}")
        except versioning.GitError as e:
            emit_info(f"warning: skipped card auto-commit ({e})")
    elif not no_commit and proposal.kind is ProposalKind.DEPRECATE:
        # _apply_deprecate already removed via git rm + commit (or fell back).
        pass

    # Move the proposal to _applied/ and commit.
    _, new_path = prepo.transition(proposal, old_path=lp.path, new_status=ProposalStatus.APPLIED)
    proposal_commit: str | None = None
    if not no_commit:
        try:
            proposal_commit = versioning.commit_file(new_path, f"proposal apply {pid}")
            emit_info(f"committed proposal: apply {pid}")
        except versioning.GitError as e:
            emit_info(f"warning: skipped proposal auto-commit ({e})")

    if STATE.format is OutputFormat.JSON:
        payload: dict[str, Any] = {
            "action": "apply",
            "id": pid,
            "kind": proposal.kind.value,
            "target": proposal.target,
            "card_path": str(applied_card_path),
            "card_commit": card_commit,
            "proposal_path": str(new_path),
            "proposal_commit": proposal_commit,
        }
        if applied_card is not None:
            payload["card_id"] = applied_card.id
        emit_data(json_value=payload)
    else:
        emit_data(f"applied {pid} ({proposal.kind.value} {proposal.target})")


def _apply_amend(proposal: Proposal, *, repo: CardRepository) -> tuple[Path, FaultCard]:
    lc = _require_card(proposal.target, repo=repo)
    base = lc.card.model_dump(mode="json", by_alias=True, exclude_none=True)
    merged = _deep_merge(base, proposal.patch)
    # The id MUST NOT shift via patch — that would orphan history.
    if merged.get("id") != proposal.target:
        raise CLIError(
            f"amend patch attempted to change id from {proposal.target} to {merged.get('id')!r}",
            exit_code=exit_codes.VALIDATION,
            type="validation_error",
        )
    try:
        new_card = FaultCard.model_validate(merged)
    except ValidationError as e:
        raise CLIError(
            f"amended card fails validation: {e}",
            exit_code=exit_codes.VALIDATION,
            type="validation_error",
        ) from e
    # Write back to the *existing* file path so the card's filename and
    # git history are preserved. CardRepository.write would re-derive the
    # path from the id, which orphans cards that were authored under a
    # human-readable filename (e.g. db-connection-exception-path.yaml).
    with lc.path.open("w") as f:
        yaml.safe_dump(
            new_card.model_dump(mode="json", by_alias=True, exclude_none=True),
            f,
            sort_keys=False,
            allow_unicode=True,
        )
    emit_info(f"amended {proposal.target} -> {lc.path}")
    return lc.path, new_card


def _apply_new(proposal: Proposal, *, repo: CardRepository) -> tuple[Path, FaultCard]:
    body = dict(proposal.patch)
    body.setdefault("id", proposal.target)
    if body["id"] != proposal.target:
        raise CLIError(
            f"new patch id {body['id']!r} does not match proposal target {proposal.target}",
            exit_code=exit_codes.VALIDATION,
            type="validation_error",
        )
    try:
        new_card = FaultCard.model_validate(body)
    except ValidationError as e:
        raise CLIError(
            f"new card fails validation: {e}",
            exit_code=exit_codes.VALIDATION,
            type="validation_error",
        ) from e
    written = repo.write(new_card)
    emit_info(f"created {proposal.target} -> {written}")
    return written, new_card


def _apply_deprecate(proposal: Proposal, *, repo: CardRepository) -> Path:
    lc = _require_card(proposal.target, repo=repo)
    msg = f"deprecate {proposal.target} via {proposal.id}: {proposal.title}"
    try:
        versioning.remove_file(lc.path, msg)
    except versioning.GitError as e:
        # Fall back to an unstaged delete; user can commit by hand.
        lc.path.unlink(missing_ok=True)
        emit_info(f"deleted {lc.path}; skipped commit ({e})")
    else:
        emit_info(f"removed {proposal.target}")
    return lc.path


@proposal_app.command("reject", help="Archive a proposal without applying. Requires --yes.")
def proposal_reject(
    pid: str = typer.Argument(...),
    reason: str | None = typer.Option(None, "--reason", help="Optional rejection note."),
    no_commit: bool = typer.Option(False, "--no-commit", help="Skip git commit."),
) -> None:
    run_command(_proposal_reject_impl, pid, reason, no_commit)


def _proposal_reject_impl(pid: str, reason: str | None, no_commit: bool) -> None:
    require_yes("proposal reject")
    prepo = _open_proposals()
    lp = _require_proposal(pid, prepo=prepo)

    if lp.proposal.status is not ProposalStatus.OPEN:
        raise CLIError(
            f"proposal {pid} is {lp.proposal.status.value}, not open",
            exit_code=exit_codes.CONFLICT,
            type="conflict",
        )

    if STATE.dry_run:
        if STATE.format is OutputFormat.JSON:
            emit_data(json_value={"action": "reject", "id": pid, "would_apply": True})
        else:
            emit_data(f"would reject {pid}")
        return

    assert_writable()
    _, new_path = prepo.transition(
        lp.proposal, old_path=lp.path, new_status=ProposalStatus.REJECTED
    )
    suffix = f" ({reason})" if reason else ""
    committed = False
    commit_sha: str | None = None
    if not no_commit:
        try:
            commit_sha = versioning.commit_file(new_path, f"proposal reject {pid}{suffix}")
            committed = True
            emit_info(f"committed: proposal reject {pid}")
        except versioning.GitError as e:
            emit_info(f"warning: skipped auto-commit ({e})")

    if STATE.format is OutputFormat.JSON:
        emit_data(
            json_value={
                "action": "reject",
                "id": pid,
                "path": str(new_path),
                "committed": committed,
                "commit": commit_sha,
            }
        )
    else:
        emit_data(f"rejected {pid}")
