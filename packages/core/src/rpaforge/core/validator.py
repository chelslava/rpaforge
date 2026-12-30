"""
RPAForge Process Diagram Validator.

Validates diagram structure, topology, and edge connections before execution.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from rpaforge.core.validation import ValidationError

__all__ = [
    "ValidationError",
    "ValidationErrorItem",
    "ValidationResult",
    "ProcessValidator",
    "parse_retry_interval_ms",
    "resolve_retry_scope_nodes",
    "retry_scope_member_body_ids",
    "validate_diagram",
    "validate_process",
]


class ValidationErrorItem:
    """A single validation error with node context."""

    def __init__(
        self,
        message: str,
        node_id: str = "",
        edge_id: str = "",
        error_type: str = "",
    ) -> None:
        self.message = message
        self.node_id = node_id
        self.edge_id = edge_id
        self.error_type = error_type

    def __repr__(self) -> str:
        parts = [f"{self.error_type}: {self.message}"]
        if self.node_id:
            parts.append(f"node_id={self.node_id}")
        if self.edge_id:
            parts.append(f"edge_id={self.edge_id}")
        return " ".join(parts)


@dataclass
class ValidationResult:
    """Result of diagram validation."""

    is_valid: bool = True
    errors: list[ValidationErrorItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def add_error(
        self,
        message: str,
        node_id: str = "",
        edge_id: str = "",
        error_type: str = "",
    ) -> None:
        """Add a validation error."""
        self.is_valid = False
        self.errors.append(
            ValidationErrorItem(
                message=message,
                node_id=node_id,
                edge_id=edge_id,
                error_type=error_type,
            )
        )

    def add_warning(self, message: str) -> None:
        """Add a validation warning."""
        self.warnings.append(message)

    def summary(self) -> str:
        """Get a summary of validation results."""
        lines = []
        if self.is_valid:
            lines.append("Validation passed")
            if self.warnings:
                lines.append(f"Warnings: {len(self.warnings)}")
        else:
            lines.append(f"Validation failed with {len(self.errors)} error(s)")
            if self.warnings:
                lines.append(f"Warnings: {len(self.warnings)}")
        return "\n".join(lines)


@dataclass
class DiagramIndexes:
    """Indexes shared by every structural validation pass."""

    nodes: dict[str, dict[str, Any]]
    edge_map: dict[str, list[tuple[str, str | None, str]]]
    in_degree: dict[str, int]
    edge_errors: list[tuple[str, str, str, str]] = field(default_factory=list)
    node_errors: list[tuple[str, str, str]] = field(default_factory=list)


VALID_BLOCK_TYPES = {
    "start",
    "end",
    "activity",
    "if",
    "switch",
    "while",
    "for-each",
    "parallel",
    "retry-scope",
    "try-catch",
    "throw",
    "assign",
    "subdiagram",
    "sub-diagram-call",
    "llm-decision",
    "agentic-loop",
    "approval",
    "comment",
    "frame",
}


def _block_data(node: dict[str, Any]) -> dict[str, Any]:
    """Return block metadata without trusting malformed payload types."""
    data = node.get("data")
    if not isinstance(data, dict):
        return {}
    block_data = data.get("blockData")
    return block_data if isinstance(block_data, dict) else {}


RETRY_SCOPE_DEFAULT_COUNT = 3
RETRY_SCOPE_DEFAULT_INTERVAL_MS = 2000
RETRY_SCOPE_MAX_COUNT = 100

_RETRY_INTERVAL_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m)?\s*$", re.IGNORECASE)


def parse_retry_interval_ms(value: Any) -> int:
    """Parse a retry interval ('500ms', '2s', '1m', numeric seconds) to ms.

    Raises ``ValueError`` for malformed or negative values; ``0`` is allowed
    (the executor clamps sleeps to >=1ms).
    """
    if isinstance(value, bool):
        raise ValueError(f"retryInterval must be a duration, got {value!r}")
    if isinstance(value, (int, float)):
        seconds = float(value)
        if (
            seconds != seconds
            or seconds in (float("inf"), float("-inf"))
            or seconds < 0
        ):
            raise ValueError(
                f"retryInterval must be a non-negative duration, got {value!r}"
            )
        return int(round(seconds * 1000))
    if not isinstance(value, str):
        raise ValueError(
            f"retryInterval must be a duration string, got {type(value).__name__}"
        )
    match = _RETRY_INTERVAL_RE.match(value)
    if not match:
        raise ValueError(
            f"invalid retryInterval {value!r} (expected e.g. '500ms', '2s', '1m')"
        )
    number = float(match.group(1))
    unit = (match.group(2) or "s").lower()
    multiplier = {"ms": 1.0, "s": 1000.0, "m": 60000.0}[unit]
    return int(round(number * multiplier))


def retry_scope_member_body_ids(
    node_id: str,
    nodes: dict[str, Any],
    graph: dict[str, list[tuple[str, str | None]]],
) -> list[str]:
    """Raw member node ids of a retry-scope: explicit ``body`` list or direct successors."""
    block_data = _block_data(nodes.get(node_id, {}))
    raw_body = block_data.get("body")
    if isinstance(raw_body, list):
        explicit = [entry for entry in raw_body if isinstance(entry, str) and entry]
        if explicit:
            seen: set[str] = set()
            ordered: list[str] = []
            for entry in explicit:
                if entry not in seen:
                    seen.add(entry)
                    ordered.append(entry)
            return ordered
    direct: list[str] = []
    for target, _handle in graph.get(node_id, []):
        if target not in direct:
            direct.append(target)
    return direct


def resolve_retry_scope_nodes(
    node_id: str,
    nodes: dict[str, Any],
    graph: dict[str, list[tuple[str, str | None]]],
) -> tuple[list[str], list[str]]:
    """Resolve ``(body_node_ids, continuation_target_ids)`` for a retry-scope (#898).

    Explicit ``blockData.body`` lists members by id; without it, direct output
    successors form the scope body. Continuation nodes are every neighbor of
    the wrapper or its body that lies outside the body set, in deterministic
    edge order, so downstream flow neither duplicates nor stays trapped inside.
    """
    body_ids = retry_scope_member_body_ids(node_id, nodes, graph)
    body_set = set(body_ids)
    continuation: list[str] = []
    for target, _handle in graph.get(node_id, []):
        if target not in body_set and target != node_id and target not in continuation:
            continuation.append(target)
    for member_id in body_ids:
        for target, _handle in graph.get(member_id, []):
            if (
                target not in body_set
                and target != node_id
                and target not in continuation
            ):
                continuation.append(target)
    return body_ids, continuation


class ProcessValidator:
    """Validates process diagrams before execution."""

    def __init__(self) -> None:
        self._result = ValidationResult()

    def validate_diagram(self, diagram: dict[str, Any]) -> ValidationResult:
        """Validate a complete diagram.

        Args:
            diagram: Diagram dictionary with 'nodes' and 'edges' keys

        Returns:
            ValidationResult with is_valid, errors, and warnings
        """
        self._result = ValidationResult()

        if not isinstance(diagram, dict):
            self._result.add_error(
                "Diagram must be an object", error_type="INVALID_DIAGRAM"
            )
            return self._result

        nodes = diagram.get("nodes", [])
        edges = diagram.get("edges", [])
        if not isinstance(nodes, list) or not isinstance(edges, list):
            self._result.add_error(
                "Diagram must contain nodes and edges arrays",
                error_type="INVALID_DIAGRAM",
            )
            return self._result

        indexes = self._build_indexes(nodes, edges)

        self._check_start_and_end(indexes)
        self._validate_topology(indexes)
        self._check_circular_references(indexes)

        return self._result

    def _build_indexes(self, nodes: list[Any], edges: list[Any]) -> DiagramIndexes:
        """Build node, adjacency, and degree indexes in one linear pass."""
        nodes_dict: dict[str, dict[str, Any]] = {}
        node_errors: list[tuple[str, str, str]] = []
        for index, node in enumerate(nodes):
            node_id = node.get("id") if isinstance(node, dict) else None
            if not isinstance(node_id, str) or not node_id:
                node_errors.append(
                    (f"Node at index {index} has no id", "", "MISSING_NODE_ID")
                )
                continue
            if node_id in nodes_dict:
                node_errors.append(
                    (f"Duplicate node id '{node_id}'", node_id, "DUPLICATE_NODE_ID")
                )
                continue
            nodes_dict[node_id] = node

        edge_map: dict[str, list[tuple[str, str | None, str]]] = {
            node_id: [] for node_id in nodes_dict
        }
        in_degree: dict[str, int] = dict.fromkeys(nodes_dict, 0)
        edge_errors: list[tuple[str, str, str, str]] = []
        for index, edge in enumerate(edges):
            edge_id = f"edge_{index}"
            if not isinstance(edge, dict):
                edge_errors.append(
                    ("Edge must be an object", "", edge_id, "INVALID_EDGE")
                )
                continue
            source = edge.get("source", "")
            target = edge.get("target", "")
            handle = edge.get("sourceHandle")
            if not isinstance(source, str) or source not in nodes_dict:
                edge_errors.append(
                    (
                        f"Edge references non-existent source node '{source}'",
                        "",
                        edge_id,
                        "INVALID_SOURCE",
                    )
                )
                continue
            if not isinstance(target, str) or target not in nodes_dict:
                edge_errors.append(
                    (
                        f"Edge references non-existent target node '{target}'",
                        target,
                        edge_id,
                        "INVALID_TARGET",
                    )
                )
                continue
            edge_map[source].append((target, handle, edge_id))
            in_degree[target] += 1

        return DiagramIndexes(
            nodes=nodes_dict,
            edge_map=edge_map,
            in_degree=in_degree,
            edge_errors=edge_errors,
            node_errors=node_errors,
        )

    def _check_start_and_end(self, indexes: DiagramIndexes) -> None:
        """Check for exactly one start node and at least one end node."""
        start_nodes = []
        end_nodes = []

        for node in indexes.nodes.values():
            block_data = _block_data(node)
            block_type = block_data.get("type", "")

            if block_type == "start":
                start_nodes.append(node.get("id", ""))
            elif block_type == "end":
                end_nodes.append(node.get("id", ""))

        if len(start_nodes) == 0:
            self._result.add_error(
                "Diagram must have exactly one start node",
                error_type="MISSING_START",
            )
        elif len(start_nodes) > 1:
            for node_id in start_nodes[1:]:
                self._result.add_error(
                    "Diagram has multiple start nodes (only one allowed)",
                    node_id=node_id,
                    error_type="MULTIPLE_STARTS",
                )

        if len(end_nodes) == 0:
            self._result.add_warning(
                "Diagram has no end node - execution may not terminate properly"
            )

    def _validate_topology(self, indexes: DiagramIndexes) -> None:
        """Validate diagram topology including connections and node types."""
        for message, node_id, edge_id, error_type in indexes.edge_errors:
            self._result.add_error(
                message, node_id=node_id, edge_id=edge_id, error_type=error_type
            )
        for message, node_id, error_type in indexes.node_errors:
            self._result.add_error(message, node_id=node_id, error_type=error_type)

        self._check_node_types(indexes.nodes, indexes.edge_map)
        self._check_block_connections(indexes.nodes, indexes.edge_map)
        self._check_orphaned_nodes(indexes.nodes, indexes.edge_map, indexes.in_degree)

    def _check_node_types(
        self,
        nodes_dict: dict[str, dict],
        edge_map: dict[str, list[tuple[str, str | None, str]]],
    ) -> None:
        """Validate that each node has a valid type and connections."""
        for node_id, node in nodes_dict.items():
            block_data = _block_data(node)
            block_type = block_data.get("type", "")

            if not block_type:
                self._result.add_error(
                    f"Node '{node_id}' has no block type",
                    node_id=node_id,
                    error_type="MISSING_TYPE",
                )
                continue

            if block_type not in VALID_BLOCK_TYPES:
                self._result.add_error(
                    f"Node '{node_id}' has invalid block type '{block_type}'",
                    node_id=node_id,
                    error_type="INVALID_TYPE",
                )
                continue

            if block_type == "start" and edge_map.get(node_id, []):
                successors = [t for t, _, _ in edge_map[node_id]]
                if len(successors) > 1:
                    self._result.add_error(
                        f"Start node '{node_id}' has multiple outgoing edges (should have exactly one)",
                        node_id=node_id,
                        error_type="INVALID_START_CONNECTIONS",
                    )

            if block_type == "end" and edge_map.get(node_id, []):
                self._result.add_error(
                    f"End node '{node_id}' should not have outgoing edges",
                    node_id=node_id,
                    error_type="INVALID_END_CONNECTIONS",
                )

    def _check_block_connections(
        self,
        nodes_dict: dict[str, dict],
        edge_map: dict[str, list[tuple[str, str | None, str]]],
    ) -> None:
        """Validate that block-specific connection requirements are met."""
        graph = {
            nid: [(target, handle) for target, handle, _eid in edges]
            for nid, edges in edge_map.items()
        }
        for node_id, node in nodes_dict.items():
            block_data = _block_data(node)
            block_type = block_data.get("type", "")

            successors = edge_map.get(node_id, [])
            if not successors and block_type not in (
                "while",
                "for-each",
                "parallel",
                "retry-scope",
            ):
                continue

            if block_type == "if":
                has_true = any(h == "true" for _, h, _ in successors)
                has_false = any(h == "false" for _, h, _ in successors)

                if not has_true:
                    self._result.add_error(
                        f"If node '{node_id}' missing 'true' branch connection",
                        node_id=node_id,
                        error_type="MISSING_TRUE_BRANCH",
                    )
                if not has_false:
                    self._result.add_error(
                        f"If node '{node_id}' missing 'false' branch connection",
                        node_id=node_id,
                        error_type="MISSING_FALSE_BRANCH",
                    )

            elif block_type == "while":
                if not successors:
                    self._result.add_warning(
                        f"While node '{node_id}' has no body connection"
                    )

            elif block_type == "for-each":
                if not successors:
                    self._result.add_warning(
                        f"ForEach node '{node_id}' has no body connection"
                    )

            elif block_type == "try-catch":
                has_output = any(h == "output" for _, h, _ in successors)
                has_error = any(h == "error" for _, h, _ in successors)

                if not has_output:
                    self._result.add_warning(
                        f"Try-Catch node '{node_id}' missing 'output' connection"
                    )
                if not has_error:
                    self._result.add_warning(
                        f"Try-Catch node '{node_id}' missing 'error' connection"
                    )

            elif block_type == "parallel":
                self._check_parallel_node(node_id, block_data, successors)

            elif block_type == "retry-scope":
                self._check_retry_scope_node(node_id, block_data, nodes_dict, graph)

            elif block_type == "llm-decision":
                self._check_llm_decision_node(node_id, block_data, successors)

            elif block_type == "agentic-loop":
                self._check_agentic_loop_node(node_id, block_data)

            elif block_type == "approval":
                self._check_approval_node(node_id, block_data)

    def _check_retry_scope_node(
        self,
        node_id: str,
        block_data: dict[str, Any],
        nodes_dict: dict[str, dict],
        graph: dict[str, list[tuple[str, str | None]]],
    ) -> None:
        """Fail loudly when a retry-scope cannot map to executor retry settings (#898)."""
        retry_count = block_data.get("retryCount")
        if retry_count is None:
            retry_count = RETRY_SCOPE_DEFAULT_COUNT
        if (
            isinstance(retry_count, bool)
            or not isinstance(retry_count, int)
            or not (0 <= retry_count <= RETRY_SCOPE_MAX_COUNT)
        ):
            self._result.add_error(
                f"Retry scope '{node_id}' retryCount must be an integer between "
                f"0 and {RETRY_SCOPE_MAX_COUNT}",
                node_id=node_id,
                error_type="INVALID_RETRY_SCOPE",
            )

        raw_interval = block_data.get("retryInterval")
        if raw_interval is not None and raw_interval != "":
            try:
                parse_retry_interval_ms(raw_interval)
            except ValueError as exc:
                self._result.add_error(
                    f"Retry scope '{node_id}' has invalid retryInterval: {exc}",
                    node_id=node_id,
                    error_type="INVALID_RETRY_INTERVAL",
                )

        condition = block_data.get("condition")
        if condition is not None and (
            not isinstance(condition, str) or condition.strip()
        ):
            self._result.add_error(
                f"Retry scope '{node_id}' stop 'condition' is not supported by "
                "executor retry settings; remove the condition so activities "
                "retry on failure",
                node_id=node_id,
                error_type="UNSUPPORTED_RETRY_SCOPE",
            )

        for key in ("continue_on_error", "continueOnError"):
            if (
                key in block_data
                and block_data[key] is not None
                and not isinstance(block_data[key], bool)
            ):
                self._result.add_error(
                    f"Retry scope '{node_id}' {key} must be a boolean",
                    node_id=node_id,
                    error_type="INVALID_RETRY_SCOPE",
                )

        raw_body = block_data.get("body")
        if raw_body is not None and not isinstance(raw_body, list):
            self._result.add_error(
                f"Retry scope '{node_id}' body must be a list of node ids",
                node_id=node_id,
                error_type="INVALID_RETRY_SCOPE",
            )
            return
        if isinstance(raw_body, list):
            for entry in raw_body:
                if not isinstance(entry, str) or not entry:
                    self._result.add_error(
                        f"Retry scope '{node_id}' body entries must be non-empty node ids",
                        node_id=node_id,
                        error_type="INVALID_RETRY_SCOPE",
                    )
                    return
                if entry not in nodes_dict:
                    self._result.add_error(
                        f"Retry scope '{node_id}' body references unknown node '{entry}'",
                        node_id=node_id,
                        error_type="INVALID_RETRY_SCOPE",
                    )
                elif entry == node_id:
                    self._result.add_error(
                        f"Retry scope '{node_id}' cannot list itself in body",
                        node_id=node_id,
                        error_type="INVALID_RETRY_SCOPE",
                    )

        body_ids, _ = resolve_retry_scope_nodes(node_id, nodes_dict, graph)
        if not body_ids:
            self._result.add_error(
                f"Retry scope '{node_id}' has an empty body (nothing to retry)",
                node_id=node_id,
                error_type="EMPTY_RETRY_SCOPE",
            )
            return

        allowed_body_types = {"activity", "throw"}
        for member_id in body_ids:
            member = nodes_dict.get(member_id)
            if member is None:
                continue  # already reported above
            member_type = _block_data(member).get("type", "")
            if member_type not in allowed_body_types:
                self._result.add_error(
                    f"Retry scope '{node_id}' body member '{member_id}' has block type "
                    f"'{member_type}'; executor retry settings can only wrap "
                    "individual 'activity' (or 'throw') blocks — nested control-flow "
                    "blocks cannot be retried as one unit",
                    node_id=node_id,
                    error_type="UNSUPPORTED_RETRY_SCOPE",
                )

    def _check_parallel_node(
        self,
        node_id: str,
        block_data: dict[str, Any],
        successors: list[tuple[str, str | None, str]],
    ) -> None:
        """Validate parallel branch wiring (issue #856).

        Warnings only: a degenerate parallel block still executes (an empty
        or single-branch group is a no-op for the executor), so hard errors
        would break existing diagrams.
        """
        branch_edges = [
            handle
            for _, handle, _ in successors
            if isinstance(handle, str) and handle.startswith("branch")
        ]

        if not branch_edges:
            self._result.add_warning(
                f"Parallel node '{node_id}' has no branches connected"
            )
            return
        if len(branch_edges) < 2:
            self._result.add_warning(
                f"Parallel node '{node_id}' has only {len(branch_edges)} branch; "
                "parallel execution requires at least 2"
            )

        raw_branches = block_data.get("branches")
        if isinstance(raw_branches, list):
            for branch in raw_branches:
                if not isinstance(branch, dict):
                    continue
                branch_id = branch.get("id")
                if branch_id and branch_id not in branch_edges:
                    self._result.add_warning(
                        f"Parallel node '{node_id}' branch "
                        f"'{branch_id}' has no connection"
                    )

    def _check_llm_decision_node(
        self,
        node_id: str,
        block_data: dict[str, Any],
        successors: list[tuple[str, str | None, str]],
    ) -> None:
        """Validate llm-decision options and fallback wiring (issue #735)."""
        raw_options = block_data.get("options")
        option_ids = (
            [
                str(option.get("id", ""))
                for option in raw_options
                if isinstance(option, dict) and option.get("id")
            ]
            if isinstance(raw_options, list)
            else []
        )

        if len(option_ids) < 2:
            self._result.add_error(
                f"LLM Decision node '{node_id}' requires at least 2 options "
                f"(found {len(option_ids)})",
                node_id=node_id,
                error_type="INVALID_LLM_DECISION_OPTIONS",
            )
            return

        fallback = str(
            block_data.get("fallback_option", block_data.get("fallbackOption", ""))
        )
        if not fallback:
            self._result.add_error(
                f"LLM Decision node '{node_id}' has no fallback_option configured",
                node_id=node_id,
                error_type="MISSING_FALLBACK_OPTION",
            )
        elif fallback not in option_ids:
            self._result.add_error(
                f"LLM Decision node '{node_id}' fallback_option '{fallback}' "
                "is not one of the option ids",
                node_id=node_id,
                error_type="UNKNOWN_FALLBACK_OPTION",
            )

        known_handles = {f"option:{option_id}" for option_id in option_ids}
        for _target, handle, _edge in successors:
            if (
                isinstance(handle, str)
                and handle.startswith("option:")
                and handle not in known_handles
            ):
                self._result.add_warning(
                    f"LLM Decision node '{node_id}' has an edge with unknown "
                    f"handle '{handle}'"
                )

    def _check_agentic_loop_node(
        self, node_id: str, block_data: dict[str, Any]
    ) -> None:
        """Validate agentic-loop configuration (issue #736)."""
        goal = str(block_data.get("goal", "") or "").strip()
        if not goal:
            self._result.add_error(
                f"Agentic Loop node '{node_id}' has no goal",
                node_id=node_id,
                error_type="MISSING_GOAL",
            )

        allowed = block_data.get("allowed_activities")
        entries = (
            [str(entry) for entry in allowed if str(entry).strip()]
            if isinstance(allowed, list)
            else []
        )
        if not entries:
            self._result.add_error(
                f"Agentic Loop node '{node_id}' requires at least one allowed activity",
                node_id=node_id,
                error_type="INVALID_AGENTIC_WHITELIST",
            )
        else:
            pattern = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*$")
            invalid = [entry for entry in entries if not pattern.match(entry)]
            if invalid:
                self._result.add_error(
                    f"Agentic Loop node '{node_id}' has malformed activity "
                    f"ids {invalid}; expected 'Library.activity_id'",
                    node_id=node_id,
                    error_type="INVALID_AGENTIC_ACTIVITY_ID",
                )

        max_iterations = block_data.get("max_iterations")
        if max_iterations is not None and (
            not isinstance(max_iterations, int) or max_iterations < 1
        ):
            self._result.add_error(
                f"Agentic Loop node '{node_id}' max_iterations must be a "
                "positive integer",
                node_id=node_id,
                error_type="INVALID_MAX_ITERATIONS",
            )

    def _check_approval_node(self, node_id: str, block_data: dict[str, Any]) -> None:
        """Validate approval block configuration (issue #748)."""
        question = str(block_data.get("question", "") or "").strip()
        if not question:
            self._result.add_error(
                f"Approval node '{node_id}' has no question",
                node_id=node_id,
                error_type="MISSING_QUESTION",
            )
        on_reject = str(block_data.get("on_reject", block_data.get("onReject", "fail")))
        if on_reject not in ("fail", "fallback"):
            self._result.add_error(
                f"Approval node '{node_id}' on_reject must be "
                f"'fail' or 'fallback' (got '{on_reject}')",
                node_id=node_id,
                error_type="INVALID_ON_REJECT",
            )

    def _check_orphaned_nodes(
        self,
        nodes_dict: dict[str, dict],
        edge_map: dict[str, list[tuple[str, str | None, str]]],
        in_degree: dict[str, int],
    ) -> None:
        """Check for orphaned nodes (no connections)."""
        referenced_body_ids: set[str] = set()
        for node in nodes_dict.values():
            block_data = _block_data(node)
            if block_data.get("type") == "retry-scope":
                raw_body = block_data.get("body")
                if isinstance(raw_body, list):
                    referenced_body_ids.update(
                        entry for entry in raw_body if isinstance(entry, str) and entry
                    )

        for node_id, node in nodes_dict.items():
            block_data = _block_data(node)
            block_type = block_data.get("type", "")

            if block_type in ("start", "end", "comment", "frame"):
                continue
            if node_id in referenced_body_ids:
                continue

            has_outgoing = bool(edge_map.get(node_id, []))
            has_incoming = in_degree.get(node_id, 0) > 0

            if not has_outgoing and not has_incoming:
                self._result.add_error(
                    f"Node '{node_id}' is orphaned (no incoming or outgoing edges)",
                    node_id=node_id,
                    error_type="ORPHANED_NODE",
                )

    def _check_circular_references(self, indexes: DiagramIndexes) -> None:
        """Detect circular references with an iterative O(V + E) traversal."""
        state: dict[str, int] = dict.fromkeys(indexes.nodes, 0)
        for start in indexes.nodes:
            if state[start] != 0:
                continue

            path: list[str] = [start]
            path_positions = {start: 0}
            state[start] = 1
            stack: list[tuple[str, int]] = [(start, 0)]
            while stack:
                node, next_index = stack[-1]
                successors = indexes.edge_map[node]
                if next_index >= len(successors):
                    state[node] = 2
                    stack.pop()
                    path_positions.pop(node, None)
                    path.pop()
                    continue

                target = successors[next_index][0]
                stack[-1] = (node, next_index + 1)
                if state[target] == 0:
                    state[target] = 1
                    path_positions[target] = len(path)
                    path.append(target)
                    stack.append((target, 0))
                elif state[target] == 1:
                    cycle = path[path_positions[target] :] + [target]
                    self._result.add_error(
                        f"Circular reference detected: {' -> '.join(cycle)}",
                        error_type="CIRCULAR_REFERENCE",
                    )
                    return

    def validate_topology(
        self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]]
    ) -> ValidationResult:
        """Validate topology of nodes and edges.

        Args:
            nodes: List of node dictionaries
            edges: List of edge dictionaries

        Returns:
            ValidationResult with validation status
        """
        diagram = {"nodes": nodes, "edges": edges}
        return self.validate_diagram(diagram)

    def check_circular_references(self, diagram: dict[str, Any]) -> list[list[str]]:
        """Check for circular references in a diagram.

        Args:
            diagram: Diagram dictionary with 'nodes' and 'edges' keys

        Returns:
            List of cycles found (each cycle is a list of node IDs)
        """
        if not isinstance(diagram, dict):
            return []
        nodes = diagram.get("nodes", [])
        edges = diagram.get("edges", [])
        if not isinstance(nodes, list) or not isinstance(edges, list):
            return []
        indexes = self._build_indexes(nodes, edges)
        state: dict[str, int] = dict.fromkeys(indexes.nodes, 0)
        cycles: list[list[str]] = []
        seen_cycles: set[tuple[str, ...]] = set()
        for start in indexes.nodes:
            if state[start] != 0:
                continue
            path: list[str] = [start]
            path_positions = {start: 0}
            state[start] = 1
            stack: list[tuple[str, int]] = [(start, 0)]
            while stack:
                node, next_index = stack[-1]
                successors = indexes.edge_map[node]
                if next_index >= len(successors):
                    state[node] = 2
                    stack.pop()
                    path_positions.pop(node, None)
                    path.pop()
                    continue
                target = successors[next_index][0]
                stack[-1] = (node, next_index + 1)
                if state[target] == 0:
                    state[target] = 1
                    path_positions[target] = len(path)
                    path.append(target)
                    stack.append((target, 0))
                elif state[target] == 1:
                    cycle = path[path_positions[target] :] + [target]
                    cycle_key = tuple(cycle)
                    if cycle_key not in seen_cycles:
                        seen_cycles.add(cycle_key)
                        cycles.append(cycle)
        return cycles


def validate_diagram(diagram: dict[str, Any]) -> ValidationResult:
    """Convenience function to validate a diagram.

    Args:
        diagram: Diagram dictionary with 'nodes' and 'edges' keys

    Returns:
        ValidationResult with validation status
    """
    validator = ProcessValidator()
    return validator.validate_diagram(diagram)


def validate_process(process: Any, allow_empty: bool = False) -> ValidationResult:
    """Validate a process object.

    Args:
        process: Process object to validate
        allow_empty: Whether to allow empty processes (no tasks/activities)

    Returns:
        ValidationResult with validation status
    """
    result = ValidationResult()

    if not process:
        result.add_error("Process is None", error_type="NULL_PROCESS")
        return result

    if hasattr(process, "name") and not process.name:
        result.add_warning("Process has no name")

    if hasattr(process, "tasks"):
        if not process.tasks:
            if not allow_empty:
                result.add_error("Process has no tasks", error_type="NO_TASKS")
        else:
            for idx, task in enumerate(process.tasks):
                if not task:
                    result.add_error(
                        f"Task at index {idx} is None",
                        error_type="NULL_TASK",
                    )
                    continue

                if hasattr(task, "name") and not task.name:
                    result.add_warning(f"Task at index {idx} has no name")

                if hasattr(task, "activities"):
                    for act_idx, activity in enumerate(task.activities):
                        if activity is None:
                            result.add_error(
                                f"Activity at task {idx}, index {act_idx} is None",
                                error_type="NULL_ACTIVITY",
                            )

    return result
