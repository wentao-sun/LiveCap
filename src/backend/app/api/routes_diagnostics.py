# -*- coding: utf-8 -*-
"""脱敏诊断包导出接口。"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import Response

from app.services.diagnostics import build_diagnostics_bundle

router = APIRouter(prefix="/api/diagnostics", tags=["diagnostics"])


@router.get("/bundle")
def download_diagnostics_bundle() -> Response:
    from app.main import APP_VERSION

    filename, payload = build_diagnostics_bundle(app_version=APP_VERSION)
    return Response(
        content=payload,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )
