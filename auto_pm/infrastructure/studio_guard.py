"""Bind controlled writes to the registered project's operating state."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Concatenate, ParamSpec, TypeVar

_Args = ParamSpec("_Args")
_Service = TypeVar("_Service")
_Result = TypeVar("_Result")


@contextmanager
def studio_write(
    root: str | Path, operation: str, error_type: type[Exception], *, private_draft: bool = False,
) -> Iterator[None]:
    # State health inspection can itself use the ledger's read-only API.
    from auto_pm.application.core.studio_state_service import (
        StudioStateError,
        business_operation,
        draft_operation,
    )

    permission = draft_operation if private_draft else business_operation
    try:
        with permission(root, operation):
            yield
    except StudioStateError as error:
        raise error_type(str(error)) from error


def studio_action(
    root: Callable[[_Service], str | Path], error_type: type[Exception],
) -> Callable[[Callable[Concatenate[_Service, _Args], _Result]], Callable[Concatenate[_Service, _Args], _Result]]:
    """Serialize one side-effecting service operation with pause and maintenance."""
    def decorate(
        method: Callable[Concatenate[_Service, _Args], _Result],
    ) -> Callable[Concatenate[_Service, _Args], _Result]:
        @wraps(method)
        def wrapped(service: _Service, /, *args: _Args.args, **kwargs: _Args.kwargs) -> _Result:
            with studio_write(root(service), method.__name__, error_type):
                return method(service, *args, **kwargs)
        return wrapped
    return decorate
