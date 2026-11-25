"""The ``scripted`` engine: replay a recorded result, $0 (DESIGN §4, §2.8).

Used by ``cloud-check``, CI and ``changeworks replay``: it never calls a
model. It reads a recorded result file and, optionally, applies a
recorded patch to the workspace with ``git apply``, so the rest of the
pipeline (report, Verify, publish) runs on a real change.

Rules decided here (DESIGN is silent):

- **Result file** is JSON with any of ``status`` (required), ``reason``,
  ``usage``, ``list_usd``, ``reset_at``, ``error_code``, ``turns``,
  ``final_text``, ``structured_output``. Unknown keys are refused, so a
  typo cannot silently replay as ``done``. ``engine`` is always
  ``scripted``; ``model``, ``route`` and ``spec_hash`` come from the job.
- **Patch** is applied with ``git apply --check`` first, then
  ``git apply``, with the workspace as the working directory. A patch
  that does not apply gives ``failed`` (``error_code`` ``patch_failed``)
  and leaves the workspace untouched. Path policy is Verify's job, not
  this engine's.
- The patch is applied only when the recorded status is ``done``: a
  replayed throttle or failure leaves the workspace as it was.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from changeworks.engines.base import EngineJob, EngineResult, EngineStatus
from changeworks.state.runs import Usage

Runner = Callable[..., subprocess.CompletedProcess]


class Recorded(BaseModel):
    """The fields a recorded result file may carry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: EngineStatus
    reason: str = ""
    usage: Usage = Usage()
    list_usd: str | int = 0
    reset_at: str | None = None
    error_code: str | None = None
    turns: int = 0
    final_text: str = ""
    structured_output: dict[str, Any] | None = None


class ScriptedEngine:
    """Replays a recorded result; optionally applies a recorded patch."""

    name = "scripted"

    def __init__(
        self,
        result_path: Path,
        patch_path: Path | None = None,
        *,
        runner: Runner = subprocess.run,
    ) -> None:
        self.result_path = Path(result_path)
        self.patch_path = None if patch_path is None else Path(patch_path)
        self.runner = runner

    def run(self, job: EngineJob) -> EngineResult:
        text = self.result_path.read_text(encoding="utf-8")
        recorded = Recorded.model_validate(json.loads(text))
        fields = recorded.model_dump()
        result = EngineResult(
            engine=self.name,
            model=job.model,
            route=job.route,
            spec_hash=job.spec_hash,
            transcript_path=str(self.result_path),
            **fields,
        )
        if self.patch_path is None or result.status != "done":
            return result
        problem = self._apply(job.workspace)
        if problem:
            return result.model_copy(
                update={
                    "status": "failed",
                    "reason": problem,
                    "error_code": "patch_failed",
                }
            )
        return result

    def _apply(self, workspace: Path) -> str:
        """Apply the patch; "" on success, else why it did not apply."""
        patch = str(self.patch_path.resolve())
        for argv in (
            ["git", "apply", "--check", patch],
            ["git", "apply", patch],
        ):
            done = self.runner(
                argv,
                cwd=workspace,
                capture_output=True,
                text=True,
                check=False,
            )
            if done.returncode != 0:
                detail = (done.stderr or done.stdout or "").strip()[-300:]
                return f"recorded patch did not apply: {detail}"
        return ""
