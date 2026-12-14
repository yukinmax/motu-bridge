"""Describing errors in log messages and failure reasons."""

from __future__ import annotations

import os


def describe_error(error: Exception) -> str:
    """Why an attempt failed: the OS message of an OS error, such as
    "Connection refused", or the name of the exception class otherwise.
    asyncio puts its own text, such as "Connect call failed (...)", in the
    message of a refused connection, so the message for the error number is
    used when there is one."""
    if isinstance(error, OSError):
        # A DNS failure has a negative error number, not an OS one.
        if error.errno is not None and error.errno > 0:
            return os.strerror(error.errno)
        if error.strerror:
            return error.strerror
    return type(error).__name__
