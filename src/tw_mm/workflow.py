"""Declared scientific-workflow capabilities, shared by admission and reports.

Native analysis does not authorize a shell or Python console. The declaration
is an admission contract; enforcement belongs to the task's runtime.
"""
from __future__ import annotations

from typing import Any
from pathlib import PurePosixPath

WORKFLOW_OPERATIONS = frozenset({
    "browse", "filter", "sort", "join", "aggregate", "plot", "arithmetic", "export",
})


def workflow_policy(manifest: dict[str, Any]) -> dict[str, Any] | None:
    value = manifest.get("workflow")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("workflow must be a table")
    if value.get("policy") != "native_tui_analysis":
        raise ValueError("workflow.policy must be native_tui_analysis")
    if not isinstance(value.get("family"), str) or not value["family"].strip():
        raise ValueError("workflow.family must be a nonempty string")
    tools = value.get("tools")
    if not isinstance(tools, list) or not all(isinstance(t, str) and t for t in tools) or len(set(tools)) < 2:
        raise ValueError("workflow.tools must name at least two distinct applications")
    operations = value.get("permitted_operations")
    if not isinstance(operations, list) or not operations or not all(isinstance(op, str) and op in WORKFLOW_OPERATIONS for op in operations):
        raise ValueError("workflow.permitted_operations contains an unsupported operation")
    if value.get("arbitrary_execution") is not False:
        raise ValueError("workflow.arbitrary_execution must be false")
    artifacts = value.get("expected_artifacts")
    if not isinstance(artifacts, list) or not artifacts or not all(
        isinstance(a, str) and a.startswith("/workspace/artifacts/")
        and ".." not in PurePosixPath(a).parts and str(PurePosixPath(a)) == a
        for a in artifacts
    ):
        raise ValueError("workflow.expected_artifacts must name workspace files")
    if len(set(artifacts)) != len(artifacts):
        raise ValueError("workflow.expected_artifacts contains duplicates")
    return dict(value)
