"""Tests for workflow template creation error handling.

The local endpoint generates the draft with the organization's configured
LLM (``model_services.workflow_generation``) instead of calling the MPS
workflow API, so generation failures map to local errors: invalid drafts
are 422, provider failures are 502, and HTTP errors pass through.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.routes.workflow import router
from api.services.auth.depends import get_user


def _make_test_app() -> FastAPI:
    """Create a test app with the workflow router and mocked auth."""
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_user] = lambda: SimpleNamespace(
        id=1,
        provider_id="provider-1",
        selected_organization_id=11,
    )
    return app


def _post_template(client: TestClient):
    return client.post(
        "/workflow/create/template",
        json={
            "call_type": "inbound",
            "use_case": "customer support",
            "activity_description": "Answer customer questions about billing",
        },
    )


def test_create_workflow_from_template_provider_failure_returns_502():
    """Provider failures from local generation return 502 with a clear message."""
    app = _make_test_app()
    client = TestClient(app)

    with patch(
        "api.routes.workflow.generate_workflow",
        AsyncMock(side_effect=RuntimeError("provider unavailable")),
    ):
        response = _post_template(client)

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert "proveedor de IA" in detail


def test_create_workflow_from_template_invalid_draft_returns_422():
    """An invalid generated draft returns 422 telling the user to adjust."""
    app = _make_test_app()
    client = TestClient(app)

    with patch(
        "api.routes.workflow.generate_workflow",
        AsyncMock(side_effect=ValueError("invalid draft")),
    ):
        response = _post_template(client)

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert "borrador válido" in detail


def test_create_workflow_from_template_http_error_preserves_status():
    """HTTP errors from generation (e.g. rate limits) keep their status."""
    app = _make_test_app()
    client = TestClient(app)

    with patch(
        "api.routes.workflow.generate_workflow",
        AsyncMock(
            side_effect=HTTPException(status_code=429, detail="Rate limit exceeded")
        ),
    ):
        response = _post_template(client)

    assert response.status_code == 429
    assert response.json()["detail"] == "Rate limit exceeded"
