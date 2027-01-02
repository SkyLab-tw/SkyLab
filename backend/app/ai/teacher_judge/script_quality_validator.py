"""Quality validator for Teacher Judge managed scripts."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from typing import TYPE_CHECKING

from app.ai.teacher_judge.ast_utils import (
    ParsedScript,
    call_name,
    literal_str,
    parse_script,
)
from app.ai.teacher_judge.script_policy import ALLOWED_RESULT_STATUSES

if TYPE_CHECKING:
    from app.ai.teacher_judge._types import CheckResult, FixHint

# Helpers every managed script needs regardless of how evidence is collected.
REQUIRED_HELPERS = {
    "truncate_output",
    "record_check",
}
# Helpers that only make sense when the script actually invokes external
# commands; requiring them unconditionally rejected valid stdlib-only checks.
COMMAND_REQUIRED_HELPERS = {
    "command_available",
    "run_command",
}
KNOWN_HELPERS = REQUIRED_HELPERS | COMMAND_REQUIRED_HELPERS

UNKNOWN_ONLY_EXCEPTIONS = {
    "subprocess.TimeoutExpired",
    "TimeoutExpired",
    "FileNotFoundError",
    "PermissionError",
}

def _import_aliases(nodes: Iterable[ast.AST]) -> dict[str, str]:
    aliases: dict[str, str] = {}

    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                local_name = alias.asname or alias.name.split(".", 1)[0]
                aliases[local_name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.name == "*":
                    continue
                local_name = alias.asname or alias.name
                if alias.name in KNOWN_HELPERS:
                    aliases[local_name] = alias.name
                else:
                    aliases[local_name] = f"{node.module}.{alias.name}"

    return aliases


def _call_status_literal(node: ast.Call) -> str | None:
    for arg in node.args:
        literal = literal_str(arg)
        if literal in ALLOWED_RESULT_STATUSES:
            return literal
    for keyword in node.keywords:
        if keyword.arg == "status":
            literal = literal_str(keyword.value)
            if literal in ALLOWED_RESULT_STATUSES:
                return literal
    return None


def _call_has_pass_status(node: ast.Call) -> bool:
    return _call_status_literal(node) == "pass"


def _body_marks_pass(body: list[ast.stmt], aliases: dict[str, str]) -> bool:
    for statement in body:
        for node in ast.walk(statement):
            if isinstance(node, ast.Assign) and literal_str(node.value) == "pass":
                return True
            if isinstance(node, ast.Call):
                if call_name(node.func, aliases) == "record_check" and _call_has_pass_status(node):
                    return True
    return False


def _except_name(handler: ast.ExceptHandler, aliases: dict[str, str]) -> str | None:
    # Only a plain or dotted name identifies one exception type; a tuple or a
    # call (``except make_exc():``) is treated like a generic except.
    if isinstance(handler.type, (ast.Name, ast.Attribute)):
        return call_name(handler.type, aliases)
    return None


def _literal_command_from_arg(arg: ast.expr) -> str | None:
    """Return the tool name from a literal argv / command argument."""

    if isinstance(arg, (ast.List, ast.Tuple)) and arg.elts:
        return literal_str(arg.elts[0])
    command = literal_str(arg)
    if command:
        # ``subprocess.run("nginx -v")`` / ``run_command("nginx")``: only the
        # first word identifies the tool.
        return command.split(maxsplit=1)[0]
    return None


def _first_call_arg(
    node: ast.Call,
    keyword_names: tuple[str, ...],
) -> ast.expr | None:
    if node.args:
        return node.args[0]
    for keyword in node.keywords:
        if keyword.arg in keyword_names:
            return keyword.value
    return None


def _scan_calls_once(
    nodes: list[ast.AST],
    aliases: dict[str, str],
) -> tuple[list[ast.Call], set[str], set[str], set[str], bool]:
    """Collect call-derived facts (json.dumps calls, subprocess commands,
    shutil.which commands, helper calls) in a single pass over the nodes.

    All calls are inspected, including those inside helper definitions.
    ``uses_external_command`` is True for any ``subprocess.run`` call outside
    the ``run_command`` helper definition and for any ``run_command`` call,
    regardless of whether the argv is a literal list or a variable such as
    ``run_command(argv, 30)``.  The standard generated pattern passes a
    variable, so a literal-only scan would leave the command checks dead.
    """
    json_dumps_calls: list[ast.Call] = []
    subprocess_commands: set[str] = set()
    which_commands: set[str] = set()
    helper_calls: set[str] = set()
    uses_external_command = False
    run_command_definition_nodes: set[int] = set()
    for definition in nodes:
        if isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef)) and definition.name == "run_command":
            run_command_definition_nodes.update(id(descendant) for descendant in ast.walk(definition))
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        name = call_name(node.func, aliases)
        if name == "json.dumps":
            json_dumps_calls.append(node)
        elif name == "subprocess.run":
            if id(node) not in run_command_definition_nodes:
                uses_external_command = True
            first_arg = _first_call_arg(node, ("args", "command"))
            if first_arg is not None:
                command = _literal_command_from_arg(first_arg)
                if command:
                    subprocess_commands.add(command)
        elif name == "run_command":
            uses_external_command = True
            first_arg = _first_call_arg(node, ("argv", "args", "command"))
            if first_arg is not None:
                command = _literal_command_from_arg(first_arg)
                if command:
                    subprocess_commands.add(command)
        elif name == "shutil.which":
            if node.args:
                command = literal_str(node.args[0])
                if command:
                    which_commands.add(command)
        elif name == "command_available":
            # ``command_available("nginx")`` is an availability check for that
            # tool, just as ``shutil.which("nginx")`` is; the helper itself is
            # required to delegate to ``shutil.which`` (checked separately).
            if node.args:
                command = literal_str(node.args[0])
                if command:
                    which_commands.add(command)
        if name in ("record_check", "run_command", "command_available"):
            helper_calls.add(name)
    return json_dumps_calls, subprocess_commands, which_commands, helper_calls, uses_external_command


def _function_definitions(
    nodes: Iterable[ast.AST],
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    return {
        node.name: node
        for node in nodes
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _function_uses_helper(
    function_def: ast.FunctionDef | ast.AsyncFunctionDef,
    helper_name: str,
    aliases: dict[str, str],
) -> bool:
    return any(
        isinstance(node, ast.Call) and call_name(node.func, aliases) == helper_name
        for node in ast.walk(function_def)
    )


def _function_mentions_returncode(
    function_def: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    for node in ast.walk(function_def):
        if isinstance(node, ast.Constant) and node.value == "returncode":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "returncode":
            return True
    return False


def _record_check_has_raw_parameter(
    function_def: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    """Return whether ``record_check`` takes the canonical ``raw`` parameter.

    ``record_check`` has one stable contract.  Supporting split payload
    parameters here made the repair hint ambiguous and allowed a helper that
    could never be reconciled with the coverage/ID call contract.
    """

    parameters = [
        argument.arg
        for argument in (
            *function_def.args.posonlyargs,
            *function_def.args.args,
            *function_def.args.kwonlyargs,
        )
    ]
    return "raw" in parameters


def _record_check_has_result_return(
    function_def: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    """Return whether ``record_check`` returns a result mapping.

    A side-effect helper such as ``checks.append({...})`` is deliberately not
    canonical: the caller must own list assembly so static coverage can use
    the same positional contract as every other check.
    """

    returned_names: set[str] = set()
    saw_return = False
    for node in ast.walk(function_def):
        if not isinstance(node, ast.Return):
            continue
        saw_return = True
        if node.value is None:
            return False
        if isinstance(node.value, ast.Dict):
            continue
        if isinstance(node.value, ast.Name):
            returned_names.add(node.value.id)
            continue
        return False

    if not saw_return or any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "append"
        for node in ast.walk(function_def)
    ):
        return False

    if not returned_names:
        return True
    return any(
        isinstance(node, (ast.Assign, ast.AnnAssign))
        and isinstance(node.value, ast.Dict)
        and any(
            isinstance(target, ast.Name) and target.id in returned_names
            for target in (
                node.targets if isinstance(node, ast.Assign) else [node.target]
            )
        )
        for node in ast.walk(function_def)
    )


def _record_check_has_bounded_raw(
    function_def: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: dict[str, str],
) -> bool:
    """Return whether record_check's returned raw field is bounded.

    The quality contract belongs to the ``record_check`` helper definition,
    not to each call site.  Looking only for any ``truncate_output`` call in
    the function lets an unrelated call satisfy the contract while the
    returned ``raw`` value remains unbounded.  Keep this intentionally small
    and predictable: generated scripts may use a local alias for the bounded
    value, but the returned mapping must be statically visible.
    """

    if not _record_check_has_raw_parameter(function_def):
        return False

    derived_raw_names = {"raw"}

    def mentions_raw(node: ast.AST) -> bool:
        return any(
            isinstance(child, ast.Name) and child.id in derived_raw_names
            for child in ast.walk(node)
        )

    # Permit a short local alias such as ``raw_payload = json.dumps(...)``
    # before the final truncate call, while keeping the data-flow source-bound.
    for _ in range(len(list(ast.walk(function_def))) + 1):
        changed = False
        for node in ast.walk(function_def):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            if node.value is None:
                continue
            if not mentions_raw(node.value):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in derived_raw_names:
                    derived_raw_names.add(target.id)
                    changed = True
        if not changed:
            break

    bounded_names: set[str] = set()
    for node in ast.walk(function_def):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        if not isinstance(value, ast.Call):
            continue
        if call_name(value.func, aliases) != "truncate_output":
            continue
        if not value.args and not any(keyword.arg == "text" for keyword in value.keywords):
            continue
        source = value.args[0] if value.args else next(
            keyword.value for keyword in value.keywords if keyword.arg == "text"
        )
        if not mentions_raw(source):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        bounded_names.update(
            target.id for target in targets if isinstance(target, ast.Name)
        )

    def is_bounded_raw(node: ast.AST) -> bool:
        if isinstance(node, ast.Call) and call_name(node.func, aliases) == "truncate_output":
            if node.args:
                return mentions_raw(node.args[0])
            return any(
                keyword.arg == "text" and mentions_raw(keyword.value)
                for keyword in node.keywords
            )
        return isinstance(node, ast.Name) and node.id in bounded_names

    returned_mappings: list[ast.Dict] = []
    returned_names: set[str] = set()
    for node in ast.walk(function_def):
        if not isinstance(node, ast.Return) or node.value is None:
            continue
        if isinstance(node.value, ast.Dict):
            returned_mappings.append(node.value)
        elif isinstance(node.value, ast.Name):
            returned_names.add(node.value.id)

    for node in ast.walk(function_def):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        if not isinstance(value, ast.Dict):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if any(
            isinstance(target, ast.Name) and target.id in returned_names
            for target in targets
        ):
            returned_mappings.append(value)

    if not returned_mappings:
        return False

    saw_raw_field = False
    for mapping in returned_mappings:
        raw_values = [
            value
            for key, value in zip(mapping.keys, mapping.values, strict=True)
            if literal_str(key) == "raw"
        ]
        if not raw_values or any(not is_bounded_raw(value) for value in raw_values):
            return False
        saw_raw_field = True
    return saw_raw_field


def _body_record_check_statuses(
    body: list[ast.stmt],
    aliases: dict[str, str],
) -> set[str]:
    statuses: set[str] = set()
    for statement in body:
        for node in ast.walk(statement):
            if isinstance(node, ast.Call) and call_name(node.func, aliases) == "record_check":
                status = _call_status_literal(node)
                if status:
                    statuses.add(status)
    return statuses


def _condition_checks_availability(node: ast.AST, aliases: dict[str, str]) -> bool:
    return any(
        isinstance(child, ast.Call)
        and call_name(child.func, aliases) in {"command_available", "shutil.which"}
        for child in ast.walk(node)
    )


def _json_dumps_has_ensure_ascii_false(node: ast.Call) -> bool:
    for keyword in node.keywords:
        if keyword.arg != "ensure_ascii":
            continue
        return (
            isinstance(keyword.value, ast.Constant)
            and keyword.value.value is False
        )
    return False


def _record_check_literal_arg(
    call: ast.Call,
    position: int,
    keyword_name: str,
) -> str | None:
    if len(call.args) > position:
        return literal_str(call.args[position])
    for keyword in call.keywords:
        if keyword.arg == keyword_name:
            return literal_str(keyword.value)
    return None


def _except_handler_appends_errors(handler: ast.ExceptHandler, aliases: dict[str, str]) -> bool:
    return any(
        isinstance(node, ast.Call)
        and (
            call_name(node.func, aliases) == "errors.append"
            or (
                isinstance(node.func, ast.Attribute)
                and call_name(node.func.value, aliases) == "errors"
            )
        )
        for node in ast.walk(handler)
    )


def _enclosing_function_name(
    node: ast.AST,
    parents: dict[ast.AST, ast.AST],
) -> str | None:
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current.name
        current = parents.get(current)
    return None


def _handler_returns_structured_command_error(handler: ast.ExceptHandler) -> bool:
    for node in ast.walk(handler):
        if not isinstance(node, ast.Return) or not isinstance(node.value, ast.Dict):
            continue
        keys = {literal_str(key) for key in node.value.keys}
        if {"stdout", "stderr", "returncode"}.issubset(keys):
            return True
    return False


def _allows_helper_scoped_generic_except(
    handler: ast.ExceptHandler,
    parents: dict[ast.AST, ast.AST],
) -> bool:
    return (
        _enclosing_function_name(handler, parents) == "run_command"
        and _handler_returns_structured_command_error(handler)
    )


def _line_span_snippet(
    lines: list[str],
    node: ast.AST,
    *,
    max_lines: int = 8,
) -> str:
    lineno = getattr(node, "lineno", None)
    end_lineno = getattr(node, "end_lineno", None) or lineno
    if not isinstance(lineno, int) or not isinstance(end_lineno, int):
        return ""
    start = max(lineno, 1)
    end = min(end_lineno, len(lines), start + max_lines - 1)
    return "\n".join(
        f"{line_number:04d}|{lines[line_number - 1]}"
        for line_number in range(start, end + 1)
    )


def _exception_fix_hint(
    handler: ast.ExceptHandler,
    exception_name: str | None,
    lines: list[str],
    *,
    target: str,
    function_name: str | None = None,
) -> FixHint:
    lineno = getattr(handler, "lineno", None)
    end_lineno = getattr(handler, "end_lineno", None)
    is_run_command = function_name == "run_command"
    if is_run_command:
        hint_type = "normalize_run_command_error_contract"
        description = (
            "run_command 捕捉未預期例外時應回傳結構化錯誤，"
            "不要在 helper 內操作 errors 或 checks"
        )
        required_pattern = (
            'except Exception as exc:\n'
            '    return {"stdout": "", "stderr": str(exc), "returncode": None}'
        )
        target = "run_command_exception_handler"
    else:
        hint_type = "add_errors_append_in_except"
        description = "bare except / except Exception 應追加 errors 條目"
        required_pattern = (
            'except Exception as exc:\n'
            '    errors.append(f"<check_id>: 未預期錯誤: {str(exc)[:200]}")\n'
            '    checks.append(record_check("<check_id>", "收集 ...", "unknown", "未預期錯誤"))'
        )
    hint: FixHint = {
        "type": hint_type,
        "exception": exception_name or "bare except",
        "description": description,
        "target": target,
        "snippet": _line_span_snippet(lines, handler),
        "required_pattern": required_pattern,
    }
    if is_run_command:
        hint["function"] = "run_command"
    if isinstance(lineno, int):
        hint["lineno"] = lineno
    if isinstance(end_lineno, int):
        hint["end_lineno"] = end_lineno
    return hint


def _is_generic_check_id(check_id: str) -> bool:
    normalized = check_id.strip().lower()
    return (
        normalized in {"check", "check-1", "item", "item-1", "stable_check_id"}
        or normalized.startswith("check-")
        or normalized.startswith("item-")
    )


def check_script_quality(
    script_content: str, *, parsed: ParsedScript | None = None
) -> CheckResult:
    """Return quality validation results for a generated managed script.

    ``parsed`` is the same script already parsed by the caller (optional).
    """
    issues: list[str] = []
    fix_hints: list[FixHint] = []
    warnings: list[str] = []

    try:
        parsed = parsed or parse_script(script_content)
    except SyntaxError as exc:
        return {
            "approved": False,
            "blocked": True,
            "risk_level": "high",
            "issues": [f"Python 語法錯誤：{exc.msg}"],
            "fix_hints": [{"type": "fix_syntax_error", "description": f"Python 語法錯誤：{exc.msg}"}],
        }

    script_lines = script_content.splitlines()
    nodes, parents = parsed.nodes, parsed.parents
    aliases = _import_aliases(nodes)
    helper_defs = _function_definitions(nodes)

    # Single-pass call scan (json.dumps / subprocess commands / which commands / helper calls).
    json_dumps_calls, commands, which_commands, helper_calls, uses_external_command = (
        _scan_calls_once(nodes, aliases)
    )

    # Command helpers are only required when the script actually invokes
    # external commands; a stdlib-only check must not be rejected for missing
    # run_command/command_available.  ``uses_external_command`` covers the
    # standard ``run_command(argv, ...)`` pattern, whose argv is a variable
    # and therefore never appears in the literal ``commands`` set.
    required_helpers = set(REQUIRED_HELPERS)
    if uses_external_command:
        required_helpers |= COMMAND_REQUIRED_HELPERS
    missing_helpers = sorted(required_helpers - set(helper_defs))
    if missing_helpers:
        issues.append("腳本缺少必要 helper：" + ", ".join(missing_helpers))
        for helper_name in missing_helpers:
            fix_hints.append({"type": "add_helper_function", "name": helper_name, "description": f"腳本缺少必要 helper：{helper_name}"})

    record_check_def = helper_defs.get("record_check")
    if record_check_def:
        lineno = getattr(record_check_def, "lineno", None)
        end_lineno = getattr(record_check_def, "end_lineno", None)
        snippet = _line_span_snippet(script_lines, record_check_def)
        if not _record_check_has_result_return(record_check_def) or not _record_check_has_raw_parameter(record_check_def):
            issues.append(
                "record_check 必須使用單一 raw 參數回傳結果物件；呼叫端以 checks.append(record_check(...)) 收集"
            )
            hint: FixHint = {
                "type": "normalize_record_check_contract",
                "function": "record_check",
                "target": "record_check_contract",
                "description": (
                    "record_check 必須使用 check_id、title、status、evidence、raw 參數，"
                    "回傳單一結果 dict；不得接收 checks_list 後直接 append"
                ),
                "required_pattern": (
                    'def record_check(check_id, title, status, evidence, raw="") -> dict: '
                    '... return {"raw": truncate_output(raw_text)}; '
                    "呼叫端使用 checks.append(record_check(...))"
                ),
                "snippet": snippet,
            }
            if isinstance(lineno, int):
                hint["lineno"] = lineno
            if isinstance(end_lineno, int):
                hint["end_lineno"] = end_lineno
            fix_hints.append(hint)
        elif not _record_check_has_bounded_raw(record_check_def, aliases):
            issue = "record_check 必須統一透過 truncate_output 控制 raw 大小"
            issues.append(issue)
            hint = {
                "type": "add_truncate_in_record_check",
                "function": "record_check",
                "field": "raw",
                "target": "record_check_definition",
                "description": (
                    "record_check 的 raw 欄位必須在函式定義內先轉成單一字串，"
                    "再由一次 truncate_output 控制大小；呼叫端只傳入原始 raw payload"
                ),
                "required_pattern": (
                    'raw_text = raw if isinstance(raw, str) else '
                    'json.dumps(raw, ensure_ascii=False, default=str); '
                    '"raw": truncate_output(raw_text)'
                ),
                "snippet": snippet,
            }
            if isinstance(lineno, int):
                hint["lineno"] = lineno
            if isinstance(end_lineno, int):
                hint["end_lineno"] = end_lineno
            fix_hints.append(hint)

    command_available_def = helper_defs.get("command_available")
    if command_available_def and not _function_uses_helper(
        command_available_def, "shutil.which", aliases
    ):
        issues.append("command_available 必須使用 shutil.which 檢查工具可用性")
        fix_hints.append({"type": "use_shutil_which", "function": "command_available", "description": "command_available 必須使用 shutil.which 檢查工具可用性"})

    run_command_def = helper_defs.get("run_command")
    if run_command_def and not _function_mentions_returncode(run_command_def):
        issues.append("run_command 必須回傳 returncode")
        fix_hints.append({"type": "add_returncode_to_run_command", "description": "run_command 必須回傳 returncode"})

    if "record_check" not in helper_calls:
        issues.append("腳本必須透過 record_check 建立檢查結果")
        fix_hints.append({"type": "add_record_check_calls", "description": "腳本必須透過 record_check 建立檢查結果"})

    if uses_external_command and "run_command" not in helper_calls:
        issues.append("腳本必須透過 run_command 執行收集指令")
        fix_hints.append({"type": "add_run_command_calls", "description": "腳本必須透過 run_command 執行收集指令"})

    if not json_dumps_calls:
        issues.append("腳本必須使用 json.dumps 輸出 JSON")
        fix_hints.append({"type": "add_json_param", "function": "json.dumps", "param": "ensure_ascii", "value": False, "description": "腳本必須使用 json.dumps 輸出 JSON"})
    elif any(not _json_dumps_has_ensure_ascii_false(call) for call in json_dumps_calls):
        issues.append("json.dumps 必須設定 ensure_ascii=False")
        fix_hints.append({"type": "add_json_param", "function": "json.dumps", "param": "ensure_ascii", "value": False, "description": "json.dumps 必須設定 ensure_ascii=False"})

    if (
        '"metadata"' not in script_content
        and "'metadata'" not in script_content
        or '"timestamp"' not in script_content
        and "'timestamp'" not in script_content
        or '"platform"' not in script_content
        and "'platform'" not in script_content
    ):
        issues.append("輸出 JSON metadata 必須包含 timestamp 與 platform")
        fix_hints.append({"type": "add_output_field", "field": "metadata", "description": "輸出 JSON metadata 必須包含 timestamp 與 platform"})

    for command in sorted(commands - which_commands):
        issues.append(f"外部工具 `{command}` 缺少 shutil.which 可用性檢查")
        fix_hints.append({"type": "add_command_availability_check", "command": command, "description": f"外部工具 `{command}` 缺少 shutil.which 可用性檢查"})

    if uses_external_command and "command_available" not in helper_calls:
        issues.append("腳本必須透過 command_available 檢查外部工具可用性")
        fix_hints.append({"type": "add_command_availability_check", "description": "腳本必須透過 command_available 檢查外部工具可用性"})

    # Collect ExceptHandler nodes during the main walk below and reuse them for
    # the errors-completeness check, instead of a second full-tree walk. Order
    # matches `ast.walk` BFS in both cases, and the first-hit `break` is kept.
    except_handlers: list[ast.ExceptHandler] = []
    for node in nodes:
        if isinstance(node, ast.Call) and call_name(node.func, aliases) == "record_check":
            check_id = _record_check_literal_arg(node, 0, "check_id")
            if check_id and _is_generic_check_id(check_id):
                # 文案類建議：不阻斷審查，僅作為非阻斷提示回傳。
                warning = f"record_check id `{check_id}` 建議使用語意化穩定 ID"
                if warning not in warnings:
                    warnings.append(warning)
            title = _record_check_literal_arg(node, 1, "title")
            if title and "檢查" in title:
                warning = f"record_check title `{title}` 建議使用收集語意，不要使用檢查"
                if warning not in warnings:
                    warnings.append(warning)
        if isinstance(node, ast.If):
            if _condition_checks_availability(node.test, aliases):
                statuses = _body_record_check_statuses(node.body, aliases)
                if "warning" in statuses:
                    issues.append("工具缺失時應回傳 unknown，不可使用 warning")
                    fix_hints.append({"type": "fix_status_semantics", "description": "工具缺失時應回傳 unknown，不可使用 warning"})
        elif isinstance(node, ast.ExceptHandler):
            except_handlers.append(node)
            exception_name = _except_name(node, aliases)
            statuses = _body_record_check_statuses(node.body, aliases)
            if _body_marks_pass(node.body, aliases):
                if exception_name in {
                    None,
                    "Exception",
                    "FileNotFoundError",
                    "PermissionError",
                }:
                    issues.append("例外處理不可吞錯後直接標成 pass")
                    fix_hints.append({"type": "fix_exception_handling", "exception": exception_name or "bare except", "description": "例外處理不可吞錯後直接標成 pass"})
                elif exception_name in {"subprocess.TimeoutExpired", "TimeoutExpired"}:
                    issues.append("timeout 例外不可標成 pass")
                    fix_hints.append({"type": "fix_timeout_status", "description": "timeout 例外不可標成 pass"})
            if exception_name in {None, "Exception"}:
                if any(isinstance(stmt, ast.Pass) for stmt in node.body):
                    issues.append("不可使用 except Exception/bare except 後直接 swallow/pass")
                    fix_hints.append({"type": "fix_exception_handling", "description": "不可使用 except Exception/bare except 後直接 swallow/pass"})
            if exception_name in UNKNOWN_ONLY_EXCEPTIONS and "warning" in statuses:
                issues.append(f"{exception_name} 應回傳 unknown，不可使用 warning")
                fix_hints.append({"type": "fix_status_semantics", "exception": exception_name, "description": f"{exception_name} 應回傳 unknown，不可使用 warning"})

    # ── errors 記錄完整性檢查 ──
    # 收集項目的 bare except / except Exception 必須有 errors.append。
    # run_command helper 可以把錯誤轉成結構化回傳值，再由呼叫點寫入 errors。
    # Reuses handlers collected in the main walk above (same BFS order).
    for handler in except_handlers:
        except_name = _except_name(handler, aliases)
        if (
            except_name in {None, "Exception"}
            and not _except_handler_appends_errors(handler, aliases)
            and not _allows_helper_scoped_generic_except(handler, parents)
        ):
            issues.append("bare except / except Exception 後未將錯誤記錄到 errors")
            function_name = _enclosing_function_name(handler, parents)
            target = (
                "helper_exception_handler"
                if function_name
                else "collection_exception_handler"
            )
            fix_hints.append(
                _exception_fix_hint(
                    handler,
                    except_name,
                    script_lines,
                    target=target,
                    function_name=function_name,
                )
            )
            break

    deduped = list(dict.fromkeys(issues))
    approved = not deduped
    return {
        "approved": approved,
        "blocked": bool(deduped),
        "risk_level": "low" if approved else "high",
        "issues": deduped,
        "fix_hints": fix_hints,
        "warnings": warnings,
    }

