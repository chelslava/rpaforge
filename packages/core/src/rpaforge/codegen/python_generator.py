"""
RPAForge Python Code Generator.

Converts visual diagram JSON to native Python code.
"""

from __future__ import annotations

import ast
import functools
import hashlib
import json
import keyword
import re
from typing import Any

from rpaforge.core.validator import (
    parse_retry_interval_ms,
    resolve_retry_scope_nodes,
)

_SURROGATE_PATTERN = re.compile(r"[\ud800-\udfff]")

MAX_STRING_LENGTH = 10240
MAX_FILE_PATH_LENGTH = 4096
MAX_EXPRESSION_LENGTH = 1024
MAX_VARIABLE_NAME_LENGTH = 100
MAX_DIAGRAM_NODES = 10000


@functools.lru_cache(maxsize=1024)
def _sanitize_string(s: str) -> str:
    """Sanitize string for safe Python code generation.

    This function prevents code injection by:
    - Removing invalid UTF-16 surrogate characters
    - Limiting string length to prevent memory exhaustion
    - Escaping special characters that could break Python syntax
    - Checking for unicode control characters

    Args:
        s: Input string to sanitize

    Returns:
        Sanitized string safe for code generation

    Raises:
        ValueError: If string contains invalid characters or exceeds length limits
    """
    if not isinstance(s, str):
        raise TypeError(f"Expected str, got {type(s).__name__}")

    if len(s) > MAX_STRING_LENGTH:
        raise ValueError(
            f"String length ({len(s)}) exceeds maximum allowed ({MAX_STRING_LENGTH})"
        )

    result = _SURROGATE_PATTERN.sub("", s)

    for char in result:
        code = ord(char)
        if code < 32 and char not in "\t\n\r":
            raise ValueError(f"Control character U+{code:04X} not allowed in string")
        if 127 <= code < 160:
            raise ValueError(f"C1 control character U+{code:04X} not allowed in string")

    result = result.replace("\\", "\\\\")
    result = result.replace('"', '\\"')
    result = result.replace("'", "\\'")

    return result


_INVALID_IDENTIFIER_CHARS = re.compile(r"[^a-zA-Z0-9_]")


@functools.lru_cache(maxsize=512)
def _sanitize_identifier_impl(name: str) -> str:
    safe = _INVALID_IDENTIFIER_CHARS.sub("_", name)
    if safe and safe[0].isdigit():
        safe = "_" + safe
    return safe or "process"


def _validate_variable_name(name: str) -> None:
    """Validate variable name against format limits and Python reserved keywords.

    Args:
        name: Variable name to validate

    Raises:
        ValueError: If name is a Python reserved keyword or format is invalid
    """
    try:
        from rpaforge.core.validation import ValidationError, validate_variable_name

        validate_variable_name(name, limit=MAX_VARIABLE_NAME_LENGTH)
    except ValidationError as e:
        msg = str(e)
        if "exceeds maximum" in msg:
            raise ValueError(msg) from None
        raise ValueError(f"Invalid variable name format: {name}") from None

    if keyword.iskeyword(name):
        raise ValueError(f"Variable name '{name}' is a Python reserved keyword")

    if keyword.iskeyword(name.lower()):
        raise ValueError(
            f"Variable name '{name}' matches Python reserved keyword (case-insensitive)"
        )


def _validate_expression(expr: str) -> None:
    """Validate that *expr* is a single Python expression, not arbitrary statements.

    Raises:
        ValueError: If expr exceeds length limit or is not a valid Python expression.
    """
    if len(expr) > MAX_EXPRESSION_LENGTH:
        raise ValueError(
            f"Expression length ({len(expr)}) exceeds maximum allowed ({MAX_EXPRESSION_LENGTH})"
        )
    try:
        ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"Invalid expression {expr!r}: {exc}") from exc


class DiagramValidationError(Exception):
    """Raised when diagram validation fails."""

    def __init__(
        self, error_type: str, message: str, node_ids: list[str] | None = None
    ):
        self.error_type = error_type
        self.message = message
        self.node_ids = node_ids or []
        super().__init__(message)


class PythonCodeGenerator:
    """Converts visual diagram JSON to native Python code.

    Attributes:
        _indent: Indentation string (4 spaces)
        _libraries: Set of used library names
        _variables: Mapping of variable names to values
        _sourcemap: Line number to source mapping
        _node_lines: List of (node_id, [line_strings]) for code generation
        _diagram_metadata_by_id: Metadata by node ID
        _sub_diagram_imports: Set of sub-diagram import names
    """

    def __init__(self):
        self._indent = "    "
        self._libraries: set[str] = set()
        self._variables: dict[str, str] = {}
        self._sourcemap: dict[int, str] = {}
        self._node_line_tracking: list[tuple[int, int, str]] = []
        self._diagram_metadata_by_id: dict[str, dict[str, Any]] = {}
        self._sub_diagram_imports: set[str] = set()
        self._needs_time: bool = False
        self._diagram_hash: str | None = None
        self._cached_output: str | None = None
        self._current_line: int = 0

    def validate_diagram(self, diagram: dict[str, Any]) -> list[DiagramValidationError]:
        errors: list[DiagramValidationError] = []
        nodes = {n["id"]: n for n in diagram.get("nodes", [])}

        start_nodes = [
            nid
            for nid, node in nodes.items()
            if node.get("data", {}).get("blockData", {}).get("type") == "start"
        ]

        if len(start_nodes) == 0:
            errors.append(
                DiagramValidationError(
                    error_type="no_start",
                    message="Diagram must have exactly one Start node",
                )
            )
        elif len(start_nodes) > 1:
            errors.append(
                DiagramValidationError(
                    error_type="multiple_start",
                    message="Diagram must have exactly one Start node",
                    node_ids=start_nodes,
                )
            )

        return errors

    def generate(self, diagram: dict[str, Any]) -> str:
        """Generate Python code from diagram."""
        diagram_hash = self._compute_diagram_hash(diagram)

        if self._cached_output is not None and self._diagram_hash == diagram_hash:
            return self._cached_output

        self._libraries = set()
        self._variables = {}
        self._sourcemap = {}
        self._node_line_tracking = []
        self._diagram_metadata_by_id = {}
        self._sub_diagram_imports = set()
        self._needs_time = False
        self._diagram_hash = diagram_hash
        self._current_line = 0

        errors = self.validate_diagram(diagram)
        if errors:
            raise errors[0]

        nodes = {n["id"]: n for n in diagram.get("nodes", [])}
        edges = diagram.get("edges", [])
        graph = self._build_graph(nodes, edges)
        start_node = self._find_start_node(nodes)

        if not start_node:
            return self._generate_empty()

        start_data = nodes[start_node].get("data", {}).get("blockData", {})
        process_name = _sanitize_string(start_data.get("processName", "Main Process"))

        lines = self._compose_python_file(
            process_name=process_name,
            variables_nodes=nodes,
            task_lines=self._generate_function_body(start_node, nodes, graph),
        )

        self._cached_output = self._finalize_code(lines)
        return self._cached_output

    def generate_with_sourcemap(
        self, diagram: dict[str, Any]
    ) -> tuple[str, dict[int, str]]:
        code = self.generate(diagram)
        return code, self._sourcemap.copy()

    def should_regenerate(self, diagram: dict[str, Any]) -> bool:
        diagram_hash = self._compute_diagram_hash(diagram)
        return self._diagram_hash != diagram_hash

    def _compute_diagram_hash(self, diagram: dict[str, Any]) -> str:
        normalized = json.dumps(diagram, sort_keys=True, default=str)
        return hashlib.sha256(normalized.encode()).hexdigest()[:16]

    def _compose_python_file(
        self,
        process_name: str,
        variables_nodes: dict[str, Any],
        task_lines: list[str],
    ) -> list[str]:
        lines = [
            '"""Auto-generated RPAForge process."""',
            "",
        ]

        libs = sorted(self._libraries)
        if libs:
            from rpaforge.core.activity import get_library_module

            for lib in libs:
                module = get_library_module(lib) or f"rpaforge_libraries.{lib}"
                lines.append(f"from {module} import {lib}")
            lines.append("")
            for lib in libs:
                instance_name = lib.lower()
                lines.append(f"{instance_name} = {lib}()")
            lines.append("")

        imports = sorted(self._sub_diagram_imports)
        if self._needs_time:
            lines.append("import time")
            lines.append("")
        if imports:
            for imp in imports:
                lines.append(imp)
            lines.append("")

        lines.append("")
        vars_lines = self._generate_variables(variables_nodes)
        if vars_lines:
            lines.extend(vars_lines)
            lines.append("")

        lines.append(f"def {self._sanitize_identifier(process_name)}():")
        lines.extend(task_lines or [f"{self._indent}pass"])

        lines.append("")
        lines.append("")
        lines.append('if __name__ == "__main__":')
        lines.append(f"    {self._sanitize_identifier(process_name)}()")
        lines.append("")

        return lines

    def _finalize_code(self, lines: list[str]) -> str:
        for start_line, end_line, node_id in self._node_line_tracking:
            for line_num in range(start_line, end_line + 1):
                if line_num <= len(lines):
                    self._sourcemap[line_num] = node_id
        return "\n".join(lines)

    def _track_node_lines(self, node_id: str, line_count: int) -> None:
        start_line = self._current_line
        end_line = start_line + line_count - 1
        self._node_line_tracking.append((start_line, end_line, node_id))
        self._current_line = end_line + 1

    def _generate_variables(self, nodes: dict[str, Any]) -> list[str]:
        lines: list[str] = []

        for node in nodes.values():
            data = node.get("data", {})
            block_data = data.get("blockData", {})

            if block_data.get("type") == "assign":
                var_name = block_data.get("variableName", "")
                expr = block_data.get("expression", "")
                if var_name:
                    _validate_expression(expr)
                    self._variables[var_name] = expr

        if self._variables:
            for var_name, value in self._variables.items():
                lines.append(f"{var_name} = {value}")

        return lines

    def _generate_function_body(
        self,
        start_node: str,
        nodes: dict[str, Any],
        graph: dict[str, list[tuple[str, str | None]]],
    ) -> list[str]:
        lines: list[str] = []

        visited: set[str] = set()
        body_lines = self._generate_node(start_node, nodes, graph, visited, indent=1)
        lines.extend(body_lines)

        return lines

    def _build_graph(
        self, nodes: dict[str, Any], edges: list[dict]
    ) -> dict[str, list[tuple[str, str | None]]]:
        graph: dict[str, list[tuple[str, str | None]]] = {nid: [] for nid in nodes}

        for edge in edges:
            source = edge.get("source")
            target = edge.get("target")
            handle = edge.get("sourceHandle")

            if source and target and source in graph:
                graph[source].append((target, handle))

        return graph

    def _find_start_node(self, nodes: dict[str, Any]) -> str | None:
        for nid, node in nodes.items():
            block_type = node.get("data", {}).get("blockData", {}).get("type")
            if block_type == "start":
                return nid
        return None

    def _generate_empty(self) -> str:
        return '''"""Auto-generated RPAForge process."""\n\ndef main():\n    pass\n\nif __name__ == "__main__":\n    main()\n'''

    def _generate_node(
        self,
        node_id: str,
        nodes: dict[str, Any],
        graph: dict[str, list[tuple[str, str | None]]],
        visited: set[str],
        indent: int = 1,
        stop_node: str | None = None,
    ) -> list[str]:
        if node_id == stop_node:
            return []

        if node_id in visited:
            return []

        visited.add(node_id)

        node = nodes.get(node_id)
        if not node:
            return []

        data = node.get("data", {})
        block_data = data.get("blockData", {})
        block_type = block_data.get("type", "activity")

        lines: list[str] = []
        prefix = self._indent * indent

        if block_type == "if":
            return self._generate_if_node(
                node_id=node_id,
                block_data=block_data,
                nodes=nodes,
                graph=graph,
                visited=visited,
                indent=indent,
                stop_node=stop_node,
            )
        if block_type == "while":
            return self._generate_while_node(
                node_id=node_id,
                block_data=block_data,
                nodes=nodes,
                graph=graph,
                visited=visited,
                indent=indent,
                _stop_node=stop_node,
            )
        if block_type == "for-each":
            return self._generate_for_each_node(
                node_id=node_id,
                block_data=block_data,
                nodes=nodes,
                graph=graph,
                visited=visited,
                indent=indent,
                _stop_node=stop_node,
            )
        if block_type == "try-catch":
            return self._generate_try_catch_node(
                node_id=node_id,
                block_data=block_data,
                nodes=nodes,
                graph=graph,
                visited=visited,
                indent=indent,
                stop_node=stop_node,
            )
        if block_type == "parallel":
            return self._generate_parallel_node(
                node_id=node_id,
                block_data=block_data,
                nodes=nodes,
                graph=graph,
                visited=visited,
                indent=indent,
                stop_node=stop_node,
            )

        if block_type == "retry-scope":
            return self._generate_retry_scope_node(
                node_id=node_id,
                block_data=block_data,
                nodes=nodes,
                graph=graph,
                visited=visited,
                indent=indent,
                stop_node=stop_node,
            )

        handler = self._get_block_handler(block_type)
        if block_type == "activity":
            node_lines = handler(
                self._enrich_activity_block_data(data, block_data), prefix, indent
            )
        else:
            node_lines = handler(block_data, prefix, indent)

        lines.extend(node_lines)
        self._track_node_lines(node_id, len(node_lines))

        successors = graph.get(node_id, [])

        if block_type != "end":
            for next_id, _ in successors:
                lines.extend(
                    self._generate_node(
                        next_id,
                        nodes,
                        graph,
                        visited,
                        indent,
                        stop_node=stop_node,
                    )
                )

        return lines

    @staticmethod
    def _enrich_activity_block_data(
        data: dict[str, Any], block_data: dict[str, Any]
    ) -> dict[str, Any]:
        activity_data = data.get("activity", block_data.get("activity", "Log"))
        activity_values = data.get("activityValues", {})
        params = block_data.get("params", {})
        block_args = block_data.get("args", [])
        if block_args:
            args = block_args
        elif activity_values:
            activity_def = data.get("activity") or {}
            if isinstance(activity_def, dict):
                params_meta = {p["name"]: p for p in activity_def.get("params", [])}
            else:
                params_meta = {}
            args = []
            for param_name, value in activity_values.items():
                if params_meta.get(param_name, {}).get("variadic") and isinstance(
                    value, list
                ):
                    args.extend(value)
                else:
                    args.append(value)
        elif params:
            args = list(params.values())
        else:
            args = []
        return {
            **block_data,
            "activity": activity_data,
            "args": args,
            "output_variable": data.get(
                "outputVariable", block_data.get("output_variable", "")
            ),
        }

    def _generate_retry_scope_member_lines(
        self,
        member_id: str,
        nodes: dict[str, Any],
        visited: set[str],
        indent_level: int,
    ) -> list[str]:
        """Emit code for one retry-scope body member without walking its successors."""
        visited.add(member_id)
        member = nodes.get(member_id) or {}
        data = member.get("data", {})
        block_data = data.get("blockData", {})
        block_type = block_data.get("type", "activity")
        prefix = self._indent * indent_level
        if block_type == "activity":
            return self._handle_activity(
                self._enrich_activity_block_data(data, block_data), prefix, indent_level
            )
        if block_type == "throw":
            return self._handle_throw(block_data, prefix, indent_level)
        return []

    def _generate_retry_scope_node(
        self,
        node_id: str,
        block_data: dict[str, Any],
        nodes: dict[str, Any],
        graph: dict[str, list[tuple[str, str | None]]],
        visited: set[str],
        indent: int,
        stop_node: str | None = None,
    ) -> list[str]:
        """Emit a Python retry loop for a ``retry-scope`` block (issue #898)."""
        self._needs_time = True
        retry_count = block_data.get("retryCount")
        retry_count = 3 if retry_count is None else max(0, int(retry_count))
        attempts = retry_count + 1
        raw_interval = block_data.get("retryInterval")
        interval_ms = parse_retry_interval_ms(
            "2s" if raw_interval is None or raw_interval == "" else raw_interval
        )
        interval_s = interval_ms / 1000.0

        body_ids, cont_ids = resolve_retry_scope_nodes(node_id, nodes, graph)
        prefix = self._indent * indent
        inner1 = self._indent * (indent + 1)
        inner2 = self._indent * (indent + 2)
        inner3 = self._indent * (indent + 3)
        loop_var = f"_retry_attempt_{_sanitize_identifier_impl(node_id).lower()}"

        lines = [
            f"{prefix}# Retry scope: {retry_count} retries, interval {interval_ms}ms",
            f"{prefix}for {loop_var} in range({attempts}):",
            f"{inner1}try:",
        ]
        body_lines: list[str] = []
        for member_id in body_ids:
            body_lines.extend(
                self._generate_retry_scope_member_lines(
                    member_id, nodes, visited, indent + 2
                )
            )
        lines.extend(body_lines or [f"{inner2}pass"])
        lines.append(f"{inner2}break")
        lines.append(f"{inner1}except Exception:")
        lines.append(f"{inner2}if {loop_var} == {attempts - 1}:")
        lines.append(f"{inner3}raise")
        lines.append(f"{inner2}time.sleep({interval_s!r})")

        for next_id in cont_ids:
            lines.extend(
                self._generate_node(
                    next_id,
                    nodes,
                    graph,
                    visited,
                    indent,
                    stop_node=stop_node,
                )
            )
        return lines

    def _generate_if_node(
        self,
        node_id: str,
        block_data: dict[str, Any],
        nodes: dict[str, Any],
        graph: dict[str, list[tuple[str, str | None]]],
        visited: set[str],
        indent: int,
        stop_node: str | None = None,
    ) -> list[str]:
        prefix = self._indent * indent
        condition = _sanitize_string(block_data.get("condition", "True"))
        successors = graph.get(node_id, [])

        true_target = next(
            (target for target, handle in successors if handle == "true"), None
        )
        false_target = next(
            (target for target, handle in successors if handle == "false"), None
        )

        lines = [f"{prefix}if {condition}:"]

        true_lines = (
            self._generate_node(
                true_target,
                nodes,
                graph,
                visited,
                indent + 1,
                stop_node=stop_node,
            )
            if true_target
            else []
        )
        lines.extend(true_lines or [f"{prefix}{self._indent}pass"])

        if false_target:
            lines.append(f"{prefix}else:")
            false_lines = self._generate_node(
                false_target,
                nodes,
                graph,
                visited,
                indent + 1,
                stop_node=stop_node,
            )
            lines.extend(false_lines or [f"{prefix}{self._indent}pass"])

        return lines

    def _generate_while_node(
        self,
        node_id: str,
        block_data: dict[str, Any],
        nodes: dict[str, Any],
        graph: dict[str, list[tuple[str, str | None]]],
        visited: set[str],
        indent: int,
        _stop_node: str | None = None,
    ) -> list[str]:
        prefix = self._indent * indent
        condition = _sanitize_string(block_data.get("condition", "True"))
        successors = graph.get(node_id, [])
        body_target = next((target for target, _ in successors), None)

        lines = [f"{prefix}while {condition}:"]

        body_lines = (
            self._generate_node(
                body_target,
                nodes,
                graph,
                visited,
                indent + 1,
                stop_node=node_id,
            )
            if body_target
            else []
        )
        lines.extend(body_lines or [f"{prefix}{self._indent}pass"])

        return lines

    def _generate_for_each_node(
        self,
        node_id: str,
        block_data: dict[str, Any],
        nodes: dict[str, Any],
        graph: dict[str, list[tuple[str, str | None]]],
        visited: set[str],
        indent: int,
        _stop_node: str | None = None,
    ) -> list[str]:
        prefix = self._indent * indent
        item_var = _sanitize_string(block_data.get("itemVariable", "item"))
        collection = _sanitize_string(block_data.get("collection", "items"))
        successors = graph.get(node_id, [])
        body_target = next((target for target, _ in successors), None)

        lines = [f"{prefix}for {item_var} in {collection}:"]

        body_lines = (
            self._generate_node(
                body_target,
                nodes,
                graph,
                visited,
                indent + 1,
                stop_node=node_id,
            )
            if body_target
            else []
        )
        lines.extend(body_lines or [f"{prefix}{self._indent}pass"])

        return lines

    def _generate_try_catch_node(
        self,
        node_id: str,
        block_data: dict[str, Any],
        nodes: dict[str, Any],
        graph: dict[str, list[tuple[str, str | None]]],
        visited: set[str],
        indent: int,
        stop_node: str | None = None,
    ) -> list[str]:
        prefix = self._indent * indent
        successors = graph.get(node_id, [])
        target_by_handle = {
            handle: target for target, handle in successors if isinstance(handle, str)
        }

        try_target = target_by_handle.get("output")
        error_target = target_by_handle.get("error")
        finally_target = target_by_handle.get("finally")

        except_blocks = block_data.get("exceptBlocks", [])

        lines = [f"{prefix}try:"]

        try_lines = (
            self._generate_node(
                try_target,
                nodes,
                graph,
                visited,
                indent + 1,
                stop_node=stop_node,
            )
            if try_target
            else []
        )
        lines.extend(try_lines or [f"{prefix}{self._indent}pass"])

        valid_exceptions = {
            "Exception": "Exception",
            "ValueError": "ValueError",
            "TypeError": "TypeError",
            "RuntimeError": "RuntimeError",
            "KeyError": "KeyError",
            "IndexError": "IndexError",
            "AttributeError": "AttributeError",
            "ImportError": "ImportError",
            "OSError": "OSError",
            "TimeoutError": "TimeoutError",
            "StopIteration": "StopIteration",
            "FileNotFoundError": "FileNotFoundError",
            "PermissionError": "PermissionError",
            "ConnectionError": "ConnectionError",
        }

        if except_blocks:
            for except_block in except_blocks:
                exc_type = except_block.get("exceptionType", "Exception")
                var_name = except_block.get("variable", "e")
                exc_class = valid_exceptions.get(exc_type, "Exception")

                lines.append(f"{prefix}except {exc_class} as {var_name}:")
                lines.append(f"{prefix}{self._indent}pass")
        elif error_target:
            lines.append(f"{prefix}except Exception as e:")
            error_lines = self._generate_node(
                error_target,
                nodes,
                graph,
                visited,
                indent + 1,
                stop_node=stop_node,
            )
            lines.extend(error_lines or [f"{prefix}{self._indent}pass"])

        if finally_target:
            lines.append(f"{prefix}finally:")
            finally_lines = self._generate_node(
                finally_target,
                nodes,
                graph,
                visited,
                indent + 1,
                stop_node=stop_node,
            )
            lines.extend(finally_lines or [f"{prefix}{self._indent}pass"])

        return lines

    def _generate_parallel_node(
        self,
        node_id: str,
        block_data: dict[str, Any],
        nodes: dict[str, Any],
        graph: dict[str, list[tuple[str, str | None]]],
        visited: set[str],
        indent: int,
        stop_node: str | None = None,
    ) -> list[str]:
        """Emit a readable representation of a parallel block (issue #856).

        The generated script is a linear preview: branches are emitted
        sequentially with explicit markers; the runtime executor runs them
        concurrently as a ``ParallelGroup``.
        """
        prefix = self._indent * indent
        branch_targets = self._parallel_branch_targets(node_id, block_data, graph)
        fail_fast = block_data.get("fail_fast", block_data.get("failFast", True))
        merge = self._find_branch_merge(branch_targets, graph)

        branch_stop = merge if merge else stop_node
        lines = [
            f"{prefix}# Parallel block: {len(branch_targets)} branch(es), "
            f"fail_fast={bool(fail_fast)} — branches run concurrently at runtime"
        ]
        for index, target in enumerate(branch_targets, start=1):
            lines.append(f"{prefix}# --- Branch {index} ---")
            branch_lines = (
                self._generate_node(
                    target,
                    nodes,
                    graph,
                    visited,
                    indent,
                    stop_node=branch_stop,
                )
                if target
                else []
            )
            if not branch_lines:
                lines.append(f"{prefix}pass  # empty branch")
            else:
                lines.extend(branch_lines)

        if merge:
            lines.extend(
                self._generate_node(
                    merge,
                    nodes,
                    graph,
                    visited,
                    indent,
                    stop_node=stop_node,
                )
            )

        return lines

    def _parallel_branch_targets(
        self,
        node_id: str,
        block_data: dict[str, Any],
        graph: dict[str, list[tuple[str, str | None]]],
    ) -> list[str]:
        """Resolve branch entry nodes of a parallel block, numerically sorted."""
        raw_branches = block_data.get("branches")
        branch_ids = [
            str(branch.get("id", ""))
            for branch in (raw_branches or [])
            if isinstance(branch, dict) and branch.get("id")
        ]
        if not branch_ids:
            branch_ids = ["branch-1", "branch-2"]

        target_by_handle = {
            handle: target
            for target, handle in graph.get(node_id, [])
            if isinstance(handle, str) and handle.startswith("branch")
        }
        for handle in target_by_handle:
            if handle not in branch_ids:
                branch_ids.append(handle)

        def sort_key(handle: str) -> tuple[int, str]:
            _, _, suffix = handle.rpartition("-")
            if suffix.isdigit():
                return (0, suffix.zfill(8))
            return (1, handle)

        targets: list[str] = []
        for handle in sorted(branch_ids, key=sort_key):
            target = target_by_handle.get(handle)
            if target and target not in targets:
                targets.append(target)
        return targets

    def _find_branch_merge(
        self,
        targets: list[str],
        graph: dict[str, list[tuple[str, str | None]]],
    ) -> str | None:
        """Find the first node where all targets' branches converge."""
        valid_targets = [target for target in targets if target]
        if len(valid_targets) < 2:
            return None

        def reachable_set(start: str) -> set[str]:
            reached: set[str] = set()
            queue = [start]
            while queue:
                current = queue.pop(0)
                if current in reached:
                    continue
                reached.add(current)
                for nxt, _handle in graph.get(current, []):
                    queue.append(nxt)
            return reached

        common: set[str] | None = None
        for target in valid_targets:
            reach = reachable_set(target)
            common = reach if common is None else (common & reach)
            if not common:
                return None

        if not common:
            return None

        first_target = valid_targets[0]
        queue = [first_target]
        seen: set[str] = set()
        while queue:
            current = queue.pop(0)
            if current in seen:
                continue
            seen.add(current)
            if current != first_target and current in common:
                return current
            for nxt, _handle in graph.get(current, []):
                queue.append(nxt)
        return None

    def _get_block_handler(self, block_type: str):
        handlers = {
            "start": self._handle_start,
            "end": self._handle_end,
            "assign": self._handle_assign,
            "activity": self._handle_activity,
            "sub-diagram-call": self._handle_sub_diagram_call,
            "throw": self._handle_throw,
            "comment": self._handle_comment,
            "frame": self._handle_comment,
        }
        return handlers.get(block_type, self._handle_unknown)

    def _handle_start(self, _block_data: dict, _prefix: str, _indent: int) -> list[str]:
        return []

    def _handle_comment(
        self, _block_data: dict, _prefix: str, _indent: int
    ) -> list[str]:
        """Canvas comments are Studio-only annotations (issue #865)."""
        return []

    def _handle_end(self, _block_data: dict, prefix: str, _indent: int) -> list[str]:
        return [f"{prefix}# End"]

    def _handle_throw(self, block_data: dict, prefix: str, _indent: int) -> list[str]:
        message = _sanitize_string(block_data.get("message", "Error occurred"))
        exception_type = block_data.get("exceptionType", "Exception")

        valid_exceptions = {
            "Exception": "Exception",
            "ValueError": "ValueError",
            "TypeError": "TypeError",
            "RuntimeError": "RuntimeError",
            "KeyError": "KeyError",
            "IndexError": "IndexError",
            "AttributeError": "AttributeError",
            "ImportError": "ImportError",
            "OSError": "OSError",
            "TimeoutError": "TimeoutError",
            "StopIteration": "StopIteration",
        }

        exc_class = valid_exceptions.get(exception_type, "Exception")
        return [f'{prefix}raise {exc_class}("{message}")']

    def _handle_assign(self, block_data: dict, prefix: str, _indent: int) -> list[str]:
        var_name = _sanitize_string(block_data.get("variableName", "result"))
        expr = block_data.get("expression", "")
        _validate_expression(expr)
        return [f"{prefix}{var_name} = {expr}"]

    def _handle_activity(
        self, block_data: dict, prefix: str, _indent: int
    ) -> list[str]:
        library = block_data.get("library", "DesktopUI")
        activity_data = block_data.get("activity", "Log")

        if isinstance(activity_data, dict):
            activity_name = activity_data.get("name", "Log")
            library = activity_data.get("library", library)
        else:
            activity_name = activity_data

        args = block_data.get("args", [])
        output_variable = block_data.get("output_variable", "")

        self._libraries.add(library)

        method_name = activity_name.lower().replace(" ", "_")

        if args:
            args_str = ", ".join(self._format_argument(a) for a in args)
            call = f"{library.lower()}.{method_name}({args_str})"
        else:
            call = f"{library.lower()}.{method_name}()"

        if output_variable:
            return [f"{prefix}{output_variable} = {call}"]

        return [f"{prefix}{call}"]

    def _handle_sub_diagram_call(
        self, block_data: dict, prefix: str, _indent: int
    ) -> list[str]:
        diagram_name = block_data.get("diagramName", "unnamed")
        parameters = block_data.get("parameters", {})
        returns = block_data.get("returns", {})

        module_name = self._sanitize_identifier(diagram_name)
        self._sub_diagram_imports.add(
            f"from processes.{module_name} import {module_name}"
        )

        lines = []

        if parameters:
            params_parts = []
            for k, v in parameters.items():
                sanitized_value = _sanitize_string(str(v))
                if sanitized_value and sanitized_value[0].isalpha():
                    params_parts.append(f"{k}={sanitized_value}")
                else:
                    params_parts.append(f"{k}={repr(sanitized_value)}")
            params_str = ", ".join(params_parts)
            lines.append(f"{prefix}# Call sub-diagram: {diagram_name}")
            lines.append(f"{prefix}_result = {module_name}({params_str})")
        else:
            lines.append(f"{prefix}# Call sub-diagram: {diagram_name}")
            lines.append(f"{prefix}_result = {module_name}()")

        if returns:
            for output_var, result_key in returns.items():
                sanitized_var = _sanitize_string(str(output_var))
                lines.append(
                    f"{prefix}{sanitized_var} = _result.get({repr(result_key)})"
                )

        return lines

    def _handle_unknown(
        self, _block_data: dict, prefix: str, _indent: int
    ) -> list[str]:
        return [f"{prefix}# Unknown block type"]

    def _sanitize_identifier(self, name: str) -> str:
        return _sanitize_identifier_impl(name)

    def _format_argument(self, value: Any) -> str:
        """Format an argument for Python code generation.

        Uses Python syntax: variable references are not quoted,
        string literals must be explicitly quoted by the user.
        """
        if not isinstance(value, str):
            return repr(value)

        # If the value is already a quoted string, use it as-is
        if (value.startswith('"') and value.endswith('"')) or (
            value.startswith("'") and value.endswith("'")
        ):
            return value

        # Check if it looks like a variable reference
        if self._is_variable_reference(value):
            return value

        # Otherwise, treat as a string literal
        return repr(value)

    def _is_variable_reference(self, value: str) -> bool:
        """Check if a string value should be treated as a variable reference.

        Returns True if the value looks like a Python variable name.
        """
        if not value or not isinstance(value, str):
            return False

        # Exclude paths (contain / or \ or :)
        if value.startswith(("'", '"', "/", "\\")) or ":" in value[:3]:
            return False

        # Exclude numeric literals
        if value.isdigit():
            return False

        # Exclude boolean/None literals
        if value in ("True", "False", "None"):
            return False

        # Check if it's a valid Python identifier
        if value.isidentifier():
            return True

        # Check for attribute access (e.g., "obj.attr")
        if "." in value:
            parts = value.split(".")
            return all(part.isidentifier() for part in parts)

        # Check for indexing (e.g., "list[0]")
        if "[" in value and "]" in value:
            base = value.split("[")[0]
            return base.isidentifier()

        return False

    def generate_project(
        self,
        main_diagram: dict[str, Any],
        sub_diagrams: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, str]:
        """Generate Python files for main diagram and all sub-diagrams.

        Args:
            main_diagram: The main diagram data
            sub_diagrams: Dictionary of diagram_id -> diagram data for sub-diagrams

        Returns:
            Dictionary mapping file paths to Python code
        """
        files = {}

        main_code = self.generate(main_diagram)
        files["main.py"] = main_code

        if sub_diagrams:
            for diag_id, diag_data in sub_diagrams.items():
                diag_metadata = diag_data.get("metadata", {})
                diag_name = diag_metadata.get("name", f"diagram_{diag_id}")
                module_name = self._sanitize_identifier(diag_name)

                diag_code = self.generate(diag_data)
                files[f"processes/{module_name}.py"] = diag_code

        return files
