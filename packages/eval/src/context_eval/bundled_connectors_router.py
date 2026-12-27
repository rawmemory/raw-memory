"""Workbench routes for explicit activation of bundled sources."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool

from .bundled_connectors import BundleError, connect_bundled, list_bundled
from .plugin_manager import PluginManager


class ConnectBundledIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: StrictBool = False
    config: dict[str, Any]


def _error(exc: BundleError) -> HTTPException:
    detail = {"code": exc.code}
    if exc.field:
        detail["field"] = exc.field
    return HTTPException(status_code=exc.status, detail=detail)


def register_bundled_connectors(
    router: APIRouter,
    plugin_mgr: PluginManager,
    *,
    invalidate_doctors: Callable[[], None],
    invalidate_plugins: Callable[..., None],
) -> None:
    """Mount under the same owner-only router as local plugin uploads."""

    @router.get("/api/plugins/bundled")
    def catalog() -> dict[str, Any]:
        try:
            return {"items": list_bundled(plugin_mgr)}
        except BundleError as exc:
            raise _error(exc) from exc
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise _error(BundleError("bundle_invalid", 503)) from exc

    @router.post("/api/plugins/bundled/{plugin_id}/connect")
    def connect(plugin_id: str, body: ConnectBundledIn) -> dict[str, Any]:
        if not body.confirm:
            raise _error(BundleError("confirmation_required", 400))
        try:
            result = connect_bundled(plugin_mgr, plugin_id, body.config)
        except BundleError as exc:
            raise _error(exc) from exc
        except (OSError, TypeError, ValueError, KeyError, RuntimeError) as exc:
            raise _error(BundleError("connector_install_failed", 409)) from exc
        invalidate_doctors()
        invalidate_plugins(invalidate_procs=True)
        return result
