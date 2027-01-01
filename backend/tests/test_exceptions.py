"""Tests for app.exceptions — pin status codes & default messages."""

from __future__ import annotations

import pytest

from app.exceptions import (
    AppError,
    AuthenticationError,
    BadRequestError,
    ConflictError,
    GatewayTimeoutError,
    NotFoundError,
    PermissionDeniedError,
    ProvisioningError,
    ProxmoxError,
    UpstreamServiceError,
)


@pytest.mark.parametrize(
    ("cls", "expected_status", "expected_default"),
    [
        (NotFoundError, 404, "Not found"),
        (AuthenticationError, 401, "Could not validate credentials"),
        (PermissionDeniedError, 403, "Permission denied"),
        (ConflictError, 409, "Conflict"),
        (BadRequestError, 400, "Bad request"),
        (ProvisioningError, 500, "Provisioning failed"),
        (ProxmoxError, 502, "Proxmox operation failed"),
        (UpstreamServiceError, 502, "Upstream service failed"),
        (GatewayTimeoutError, 504, "Upstream service timed out"),
    ],
)
def test_subclass_default_status_and_message(
    cls: type[AppError], expected_status: int, expected_default: str
) -> None:
    err = cls()
    assert err.status_code == expected_status
    assert err.message == expected_default


def test_all_subclasses_inherit_app_error() -> None:
    for cls in (
        NotFoundError,
        AuthenticationError,
        PermissionDeniedError,
        ConflictError,
        BadRequestError,
        ProvisioningError,
        ProxmoxError,
        UpstreamServiceError,
        GatewayTimeoutError,
    ):
        assert issubclass(cls, AppError)
