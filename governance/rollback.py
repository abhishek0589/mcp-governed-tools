"""Rollback as compensation, stored as data.

A state-changing tool returns an `Undo`: the name of a registered compensating
action, its arguments, and the state it expects to find. If the world has moved
on since the change (someone else edited the same record), the compensation
refuses instead of silently overwriting newer work.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


class PolicyViolation(Exception):
    """A hard no: the call breaks a business rule. Nobody can approve it."""


class DriftError(PolicyViolation):
    """The record changed after the original call, so automatic undo is unsafe."""


@dataclass
class Undo:
    action: str                                   # registered compensation name
    args: dict[str, Any]
    expect: dict[str, Any] = field(default_factory=dict)  # state that must still hold


Compensation = Callable[..., None]


class CompensationRegistry:
    def __init__(self) -> None:
        self._actions: dict[str, Compensation] = {}

    def register(self, name: str, fn: Compensation) -> None:
        self._actions[name] = fn

    def apply(self, undo: Undo) -> None:
        if undo.action not in self._actions:
            raise PolicyViolation(f"no compensation registered for {undo.action}")
        self._actions[undo.action](**undo.args, expect=undo.expect)
