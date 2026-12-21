"""The fleet: Machines in Bays, their facts and the fleet rules. Install with `pip install 't6[notion]'`.

- `t6.bays.fleet.rules`: rings, role groups, the manifest chain, machine name
  matching and observation staleness. No I/O.
- `Fleet`: read Bays as `t6.domain.Machine` and write the fleet facts, and edit the
  other approved Bays properties (dry run by default; never creates a row).

munki-repo keeps catalogs and manifests and will call this through a thin `t6` CLI.
"""

from t6.bays.fleet.bays import EDITABLE, EditResult, FactChange, Fleet, FleetSafetyError, MachineEdit, MachineFacts, SyncResult
from t6.bays.fleet.rules import (
    MAX_OBSERVATION_AGE,
    RINGS,
    ROLE_GROUPS,
    SITE_MANIFESTS,
    ManifestChainError,
    age_seconds,
    exact_key,
    is_stale,
    manifest_chain,
    match_key,
    role_group,
)

__all__ = [
    "EDITABLE",
    "MAX_OBSERVATION_AGE",
    "RINGS",
    "ROLE_GROUPS",
    "SITE_MANIFESTS",
    "EditResult",
    "FactChange",
    "Fleet",
    "FleetSafetyError",
    "MachineEdit",
    "MachineFacts",
    "ManifestChainError",
    "SyncResult",
    "age_seconds",
    "exact_key",
    "is_stale",
    "manifest_chain",
    "match_key",
    "role_group",
]
