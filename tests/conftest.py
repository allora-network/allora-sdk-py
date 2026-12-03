"""Shared pytest configuration for allora-sdk-py tests."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Optional

import pytest


@dataclass(frozen=True)
class _Ident:
    name: str


@dataclass(frozen=True)
class _Not:
    operand: "_Expr"


@dataclass(frozen=True)
class _And:
    items: tuple["_Expr", ...]


@dataclass(frozen=True)
class _Or:
    items: tuple["_Expr", ...]


_Expr = _Ident | _Not | _And | _Or

_IDENT_RE = re.compile(r"(?:\w|:|\+|-|\.|\[|\]|\\|/)+")


def _tokenize(expr: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    n = len(expr)
    while pos < n:
        ch = expr[pos]
        if ch in (" ", "\t", "\n", "\r"):
            pos += 1
        elif ch == "(":
            tokens.append(("LPAREN", "("))
            pos += 1
        elif ch == ")":
            tokens.append(("RPAREN", ")"))
            pos += 1
        elif ch in ("'", '"'):
            end = expr.find(ch, pos + 1)
            if end == -1:
                raise SyntaxError("unterminated string in marker expression")
            tokens.append(("STRING", expr[pos : end + 1]))
            pos = end + 1
        elif ch in ("=", ","):
            tokens.append((ch, ch))
            pos += 1
        else:
            m = _IDENT_RE.match(expr, pos)
            if not m:
                raise SyntaxError(f"unexpected character {ch!r} in marker expression")
            val = m.group(0)
            if val in ("or", "and", "not"):
                tokens.append((val.upper(), val))
            else:
                tokens.append(("IDENT", val))
            pos = m.end()
    tokens.append(("EOF", ""))
    return tokens


class _MarkerParser:
    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self._tokens = tokens
        self._pos = 0

    def _peek(self) -> tuple[str, str]:
        return self._tokens[self._pos]

    def _consume(self, kind: Optional[str] = None) -> tuple[str, str]:
        tok = self._tokens[self._pos]
        if kind is not None and tok[0] != kind:
            raise SyntaxError(f"expected {kind}, got {tok[0]}")
        self._pos += 1
        return tok

    def parse(self) -> Optional[_Expr]:
        if self._peek()[0] == "EOF":
            return None
        node = self._or_expr()
        self._consume("EOF")
        return node

    def _or_expr(self) -> _Expr:
        items = [self._and_expr()]
        while self._peek()[0] == "OR":
            self._consume("OR")
            items.append(self._and_expr())
        return items[0] if len(items) == 1 else _Or(tuple(items))

    def _and_expr(self) -> _Expr:
        items = [self._not_expr()]
        while self._peek()[0] == "AND":
            self._consume("AND")
            items.append(self._not_expr())
        return items[0] if len(items) == 1 else _And(tuple(items))

    def _not_expr(self) -> _Expr:
        kind, val = self._peek()
        if kind == "NOT":
            self._consume("NOT")
            return _Not(self._not_expr())
        if kind == "LPAREN":
            self._consume("LPAREN")
            inner = self._or_expr()
            self._consume("RPAREN")
            return inner
        if kind == "IDENT":
            self._consume("IDENT")
            # Consume optional marker kwargs like marker(env="dev")
            if self._peek()[0] == "LPAREN":
                depth = 0
                while True:
                    k, _ = self._consume()
                    if k == "LPAREN":
                        depth += 1
                    elif k == "RPAREN":
                        depth -= 1
                        if depth == 0:
                            break
                    elif k == "EOF":
                        raise SyntaxError("unterminated marker kwargs")
            return _Ident(val)
        raise SyntaxError(f"unexpected token {kind}")


def _has_positive_marker(node: _Expr, target: str, negated: bool = False) -> bool:
    if isinstance(node, _Ident):
        return (not negated) and node.name == target
    if isinstance(node, _Not):
        return _has_positive_marker(node.operand, target, negated=not negated)
    if isinstance(node, (_And, _Or)):
        return any(_has_positive_marker(child, target, negated) for child in node.items)
    return False


def markexpr_selects_marker(markexpr: str, marker: str = "faucet_e2e") -> bool:
    """Return True only if ``markexpr`` parses cleanly and contains ``marker`` in positive position."""
    if not markexpr or not markexpr.strip():
        return False
    try:
        node = _MarkerParser(_tokenize(markexpr)).parse()
    except SyntaxError:
        return False
    if node is None:
        return False
    return _has_positive_marker(node, marker)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip `faucet_e2e` tests unless the -m expression positively selects them.

    Each one spends a real testnet faucet payout, and ALLORA_API_KEY is also set
    for the integration tests, so a key in the environment is not enough to opt in.
    """
    if markexpr_selects_marker(config.option.markexpr or "", "faucet_e2e"):
        return
    skip = pytest.mark.skip(reason="spends a testnet faucet payout; run with -m faucet_e2e")
    for item in items:
        if "faucet_e2e" in item.keywords:
            item.add_marker(skip)
