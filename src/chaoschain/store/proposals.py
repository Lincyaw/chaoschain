"""ProposalRepository — file-backed CRUD for change-request proposals.

Layout:

    proposals/
      open/         PR-NNNN.yaml — accepting endorsements, not yet applied
      _applied/     PR-NNNN.yaml — frozen, kept for audit
      _rejected/    PR-NNNN.yaml — frozen, kept for audit
      _superseded/  PR-NNNN.yaml — replaced by a later proposal

A proposal moves between subdirectories on status transitions; the file
itself is never deleted by the CLI. The only state mutation in `open/`
is `endorse` (append to `endorsements[]`).

Proposals live as a sibling to `cards/`, not under it, because they are
not knowledge — they are *requests* to change knowledge.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import yaml

from ..schemas import Proposal, ProposalStatus


@dataclass(frozen=True)
class LoadedProposal:
    proposal: Proposal
    path: Path


_STATUS_DIR = {
    ProposalStatus.OPEN: "open",
    ProposalStatus.APPLIED: "_applied",
    ProposalStatus.REJECTED: "_rejected",
    ProposalStatus.SUPERSEDED: "_superseded",
}


class ProposalRepository:
    def __init__(self, root: Path):
        # We accept the cards-root parent (i.e. repo root) and locate
        # proposals/ next to cards/. This keeps the CLI single-rooted —
        # one --cards-root flag, one repo.
        self.root = Path(root).resolve()

    @classmethod
    def for_cards_root(cls, cards_root: Path) -> ProposalRepository:
        """Sibling to cards/. Created on first write."""
        cards_root = Path(cards_root).resolve()
        return cls(cards_root.parent / "proposals")

    # ------------------------- read paths -------------------------

    def _ensure(self, status: ProposalStatus) -> Path:
        d = self.root / _STATUS_DIR[status]
        d.mkdir(parents=True, exist_ok=True)
        return d

    def iter_files(self, *, status: ProposalStatus | None = None) -> Iterator[Path]:
        statuses = [status] if status is not None else list(ProposalStatus)
        for s in statuses:
            d = self.root / _STATUS_DIR[s]
            if not d.exists():
                continue
            for ext in ("*.yaml", "*.yml"):
                yield from sorted(d.rglob(ext))

    def load_all(self, *, status: ProposalStatus | None = None) -> list[LoadedProposal]:
        out: list[LoadedProposal] = []
        for p in self.iter_files(status=status):
            with p.open() as f:
                raw = yaml.safe_load(f)
            out.append(LoadedProposal(proposal=Proposal.model_validate(raw), path=p))
        return out

    def get(self, pid: str) -> LoadedProposal | None:
        for lp in self.load_all():
            if lp.proposal.id == pid:
                return lp
        return None

    def next_id(self) -> str:
        existing = {lp.proposal.id for lp in self.load_all()}
        n = 1
        while True:
            candidate = f"PR-{n:04d}"
            if candidate not in existing:
                return candidate
            n += 1

    # ------------------------- write paths ------------------------

    def write(self, proposal: Proposal) -> Path:
        """Persist a proposal to its status directory. Validates first."""
        Proposal.model_validate(proposal.model_dump(by_alias=True))
        target_dir = self._ensure(proposal.status)
        target = target_dir / f"{proposal.id}.yaml"
        with target.open("w") as f:
            yaml.safe_dump(
                proposal.model_dump(mode="json", by_alias=True, exclude_none=True),
                f,
                sort_keys=False,
                allow_unicode=True,
            )
        return target

    def transition(
        self,
        proposal: Proposal,
        *,
        old_path: Path,
        new_status: ProposalStatus,
    ) -> tuple[Path, Path]:
        """Move a proposal to a new status directory, rewriting its body
        with status updated. Returns (old_path, new_path)."""
        proposal_with_status = proposal.model_copy(update={"status": new_status})
        new_path = self.write(proposal_with_status)
        if old_path.resolve() != new_path.resolve():
            old_path.unlink(missing_ok=True)
        return old_path, new_path
