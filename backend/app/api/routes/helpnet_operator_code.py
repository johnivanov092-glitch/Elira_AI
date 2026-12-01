"""Operator-only: does the Helpnet operator run the working tree's backend code, and its restart button.

Desktop Elira mounts the same router list, but only the operator process puts its OperatorCode on
app.state (helpnet_runtime.operator_app); everywhere else these routes answer 404.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from app.infrastructure.it_ops import operator_code

router = APIRouter(prefix="/api/helpnet/runtime", tags=["helpnet-runtime"])


def _code(request: Request) -> operator_code.OperatorCode:
    code = getattr(request.app.state, "helpnet_operator_code", None)
    if code is None:
        raise HTTPException(status_code=404)
    return code


@router.get("/code")
def runtime_code(request: Request):
    return _code(request).status()


@router.post("/restart", status_code=202)
def runtime_restart(request: Request):
    code = _code(request)
    try:
        return code.request_restart()
    except operator_code.RestartRefused as refused:
        raise HTTPException(status_code=409, detail=str(refused)) from refused
