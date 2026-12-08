"""Proposal v0.1 — gated change request against the fault-card library.

A Proposal is the only durable, auditable path to *modify* an existing card
or *introduce* a new one through the agent-facing CLI. Direct `card add /
rm / rollback` remain for admin/seed/green-field work; once a card is in
the library, agents revise it via Proposals so that every mutation is:

  - tied to evidence,
  - independently endorsed by N distinct sources,
  - and confirmed in chaos at least the configured number of times,

before it can flip the bits in `cards/`. The proposal file itself is
archived (not deleted) on apply/reject so the audit trail survives.

A Proposal is **not** a card — it does not link into the chain graph and
does not appear in `library stats`. It is the staging area where vague
"there's a bug like this" hypotheses get sharpened, validated, and either
graduated into the library or thrown out.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .fault_card import Evidence

PROPOSAL_SCHEMA_VERSION = 1


class ProposalKind(StrEnum):
    AMEND = "amend"
    NEW = "new"
    DEPRECATE = "deprecate"


class ProposalStatus(StrEnum):
    OPEN = "open"
    APPLIED = "applied"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class Endorsement(BaseModel):
    """A single act of independent corroboration.

    `source` is the de-duplication key — two endorsements from the same
    source count as one. This forces real diversity (different runs,
    different reviewers, different environments) before a proposal can
    cross the threshold.
    """

    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1)
    observed_at: str
    chaos_run_id: str | None = None
    confirmed_in_chaos: bool = False
    note: str | None = None


class Proposal(BaseModel):
    """A change request against the fault-card library.

    For `kind=amend`: `target` is an existing FC id. `patch` is a partial
    mapping deep-merged into the target on apply (lists are *replaced*,
    nested dicts are merged, scalars overwrite).

    For `kind=new`: `target` is the *proposed* FC id (must not yet exist).
    `patch` is the full card body — it is validated as a FaultCard at
    apply time and written to `cards/<class>/<id>.yaml`.

    For `kind=deprecate`: `target` is the FC id to remove. `patch` is
    ignored. The proposal's `rationale` is the canonical removal reason.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str = Field(pattern=r"^PR-\d{4,}$")
    kind: ProposalKind
    target: str = Field(pattern=r"^FC-\d{4,}$")
    title: str = Field(min_length=1)
    rationale: str = Field(min_length=1)

    schema_version: int = Field(default=PROPOSAL_SCHEMA_VERSION)
    status: ProposalStatus = Field(default=ProposalStatus.OPEN)
    created_at: str

    patch: dict[str, Any] = Field(default_factory=dict)
    evidence: list[Evidence] = Field(default_factory=list)
    endorsements: list[Endorsement] = Field(default_factory=list)

    def distinct_confirmed_sources(self) -> set[str]:
        """Sources that have endorsed *and* confirmed in chaos.

        This is the gate quantity: a proposal applies only when this set's
        size meets the configured threshold. The same source endorsing
        twice still counts as one.
        """
        return {e.source for e in self.endorsements if e.confirmed_in_chaos}

    def distinct_sources(self) -> set[str]:
        return {e.source for e in self.endorsements}
