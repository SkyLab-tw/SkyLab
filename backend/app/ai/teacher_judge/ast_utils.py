"""script_policy 與 script_quality_validator 共用的 AST 小工具。"""

from __future__ import annotations

import ast
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ParsedScript:
    """解析一次、走訪一次的腳本語法樹，讓各項檢查共用，不必各自重走。

    ``nodes`` 的順序和 ``ast.walk`` 相同（逐層由上而下），檢查結果的訊息
    順序因此不變；``parents`` 是每個節點的上一層節點。
    """

    nodes: list[ast.AST]
    parents: dict[ast.AST, ast.AST]


def parse_script(source: str) -> ParsedScript:
    """解析腳本；語法錯誤時拋 ``SyntaxError``。"""
    nodes: list[ast.AST] = [ast.parse(source)]
    parents: dict[ast.AST, ast.AST] = {}
    for node in nodes:  # 一邊走一邊把子節點接到後面，走完就是逐層順序
        for child in ast.iter_child_nodes(node):
            parents[child] = node
            nodes.append(child)
    return ParsedScript(nodes=nodes, parents=parents)


def call_name(node: ast.AST, aliases: dict[str, str] | None = None) -> str | None:
    """把呼叫目標還原成 ``module.attr`` 形式的名稱（依 import 別名表展開）。"""
    aliases = aliases or {}
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        parent = call_name(node.value, aliases)
        return f"{parent}.{node.attr}" if parent else node.attr
    if isinstance(node, ast.Call):
        return call_name(node.func, aliases)
    return None


def literal_str(node: ast.AST | None) -> str | None:
    """節點是字串常數時回傳其值，否則 None。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None
