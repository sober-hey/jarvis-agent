"""K0 task kinds v2: governed task execution beyond read-only inventory.

Everything in this package is *additive* to the shipped ``inventory.generate``
pipeline; the legacy scheduler, guard and store are untouched. New kinds run
under a stricter contract:

- every task is identified by a caller-supplied idempotent job id;
- every task has a wall-clock ceiling and an output-size ceiling;
- every state change is written to an append-only ledger (submit / start /
  finish / reject / cancel), together with the provenance of whoever asked;
- while a kind is in the ``shadow`` release stage its only outputs are files
  under ``$JARVIS_K0_ROOT/workspace/shadow/<job_id>/``;
- all filesystem access goes through :class:`jarvis.k0.tasks.paths.Workspace`,
  which refuses path escapes, symlinks, hardlinks and non-regular files;
- commands only run through the OS isolation backend (bubblewrap); there is no
  unisolated execution path anywhere in this package;
- an uncertain outcome is never replayed automatically.
"""

from __future__ import annotations

from .errors import Canceled, TaskFailure, TaskRejected
from .journal import Journal
from .kinds import KINDS, KindSpec, get_kind
from .paths import Workspace, WorkspaceError, split_relpath
from .runner import JobContext, Outcome, TaskRunner
from .spec import TaskRequest, job_id_for

__all__ = [
    "Canceled",
    "Journal",
    "JobContext",
    "KINDS",
    "KindSpec",
    "Outcome",
    "TaskFailure",
    "TaskRejected",
    "TaskRequest",
    "TaskRunner",
    "Workspace",
    "WorkspaceError",
    "get_kind",
    "job_id_for",
    "split_relpath",
]
