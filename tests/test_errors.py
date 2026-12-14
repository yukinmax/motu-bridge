"""describe_error: describing a failed attempt's exception."""

import errno
import socket

import pytest

from errors import describe_error


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        pytest.param(
            ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
            "Connection refused",
            id="os-error-with-strerror",
        ),
        pytest.param(
            ConnectionRefusedError(
                errno.ECONNREFUSED, "Connect call failed ('192.0.2.1', 9923)"
            ),
            "Connection refused",
            id="os-error-with-asyncio-message",
        ),
        pytest.param(
            socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
            "Name or service not known",
            id="dns-error-with-strerror",
        ),
        pytest.param(
            ConnectionRefusedError("no"),
            "ConnectionRefusedError",
            id="os-error-without-strerror",
        ),
        pytest.param(ValueError("bad"), "ValueError", id="non-os-error"),
        pytest.param(TimeoutError(), "TimeoutError", id="timeout"),
    ],
)
def test_describe_error(error, reason):
    """An OS error is described by the OS message for its error number, or by
    its own OS message when it has no OS error number, and any other error by
    the name of its class."""
    assert describe_error(error) == reason
