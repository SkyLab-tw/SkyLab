"""Regression tests for roster CSV parser error contracts."""

from __future__ import annotations

import pytest

from app.exceptions import BadRequestError
from app.services.user.roster_csv import parse_roster_csv


def test_oversized_csv_field_is_a_bad_request_not_a_server_error() -> None:
    # Python's default CSV field limit is 131072 characters. Keep the field
    # below the 1 MiB upload limit so this specifically exercises csv.Error.
    field = "a@" + "x" * 131071
    assert len(field) == 131073
    raw = f'"{field}"\n'.encode("ascii")

    with pytest.raises(BadRequestError) as excinfo:
        parse_roster_csv(raw, student_email_domain=None)

    assert excinfo.value.status_code == 400
