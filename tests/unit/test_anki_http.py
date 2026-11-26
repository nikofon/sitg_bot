"""Anki binary transport and safe package failures, without upstream calls."""

import base64

import pytest
from aiohttp.test_utils import TestClient, TestServer
from test_miniapp_http import FakeAuth, FakeGateway

from sitg_bot.application.contracts import ActionCode, ErrorCode, GatewayResponse
from sitg_bot.application.gateway import ApplicationGateway
from sitg_bot.miniapp_http import MiniAppHttpServer
from sitg_bot.services.anki_apkg import AnkiPackageError


async def test_export_is_authenticated_binary_attachment():
    class ExportGateway(FakeGateway):
        async def execute(self, principal, request):
            self.requests.append(request)
            return GatewayResponse(
                action=request.operation.action,
                correlation_id=request.metadata.correlation_id,
                ok=True,
                data={"source_base64": base64.b64encode(b"PK-package").decode(),
                      "filename": "sitg-knowledge-library.apkg",
                      "content_type": "application/octet-stream"},
            )

    gateway = ExportGateway()
    http = MiniAppHttpServer(FakeAuth(), gateway)
    async with TestClient(TestServer(http.application)) as client:
        response = await client.get("/api/miniapp/knowledge/anki_export", headers={
            "Origin": "https://mini.example.test",
            "Cookie": "__Host-sitg_session=test-session",
        })
        assert response.status == 200
        assert await response.read() == b"PK-package"
        assert response.headers["Content-Type"] == "application/octet-stream"
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Content-Disposition"] == (
            'attachment; filename="sitg-knowledge-library.apkg"'
        )
    assert gateway.requests[-1].operation.action == ActionCode.KNOWLEDGE_ANKI_EXPORT


@pytest.mark.parametrize("reason,code,key", [
    ("unsupported", ErrorCode.FEATURE_DISABLED, "error.anki_unsupported"),
    ("invalid_package", ErrorCode.VALIDATION_FAILED, "error.anki_invalid_package"),
])
def test_package_error_is_safe_and_localizable(reason, code, key):
    result = ApplicationGateway._error(
        AnkiPackageError("never expose imported content", reason=reason),
        action=ActionCode.KNOWLEDGE_ANKI_IMPORT,
    )
    assert result.code == code and result.message_key == key
    assert "imported content" not in str(result)
