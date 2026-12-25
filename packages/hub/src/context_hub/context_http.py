"""Validation common to context reads in the Hub and local Workbench."""

from fastapi import HTTPException, Request


def check_query(request: Request, *allowed: str) -> None:
    """FastAPI otherwise ignores unknown keys and uses the last scalar value."""
    params = request.query_params
    if params.keys() - set(allowed) or len(params.multi_items()) != len(params):
        raise HTTPException(422, "Use only supported filters and supply each once")
