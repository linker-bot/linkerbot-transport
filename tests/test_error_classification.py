"""Unknown software failures remain distinct from recognized I/O errors."""

import pytest

from linkerbot_transport.errors import ErrorCode, normalize_error


@pytest.mark.parametrize("failure", [KeyError("bug"), RuntimeError("bug")])
def test_unknown_software_failure_is_internal_with_original_cause(failure):
    error = normalize_error(failure)
    assert error.code is ErrorCode.INTERNAL
    assert error.cause is failure
