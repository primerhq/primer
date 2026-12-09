"""The egress allowlist setting row: the stored half of the guard's allowlist.

The effective allowlist is the union of the env baseline (``AppConfig.egress_allow``,
``PRIMER_EGRESS_ALLOW``) and this row's ``allow`` list. Each entry is what
``primer.common.netguard.parse_egress_allow`` accepts: a CIDR, a single IP, or an exact
host name. The metadata floor (no entry covering 169.254.0.0/16 or fe80::/10, their
IPv4-mapped forms included, nor the metadata host names; loopback is not under the
floor) is enforced on the write path by the ``allow`` field validator and skipped on the
storage read path (``reading_a_stored_row``): a hand-edited row stays readable, and the
guard's own check (``netguard.install_stored_allow``) decides what a stored list applies.
"""

from __future__ import annotations

from pydantic import Field, ValidationInfo, field_validator

from primer.model.common import Identifiable, reading_a_stored_row

#: The id of the one ``EgressPolicy`` row.
EGRESS_POLICY_ID = "_egress_policy"


class EgressPolicy(Identifiable):
    """The stored egress allowlist, beside the env baseline (which stays as is)."""

    allow: list[str] = Field(
        default_factory=list,
        description=(
            "Internal targets the agent web tools may reach, beside the env baseline "
            "(each entry a CIDR, a single IP, or an exact host name). The metadata floor "
            "refuses an entry covering 169.254.0.0/16 or fe80::/10 (their IPv4-mapped "
            "forms included) or the metadata host names; loopback is not under the floor."
        ),
    )

    @field_validator("allow")
    @classmethod
    def _check_allow(cls, v: list[str], info: ValidationInfo) -> list[str]:
        # Write path only: the storage read-back of a stored row must stay tolerant of a
        # hand-edited entry (the guard's own check then decides what applies).
        if reading_a_stored_row(info):
            return v
        from primer.common.egress_policy import check_allow_entries

        check_allow_entries(v)
        return v


__all__ = [
    "EGRESS_POLICY_ID",
    "EgressPolicy",
]
