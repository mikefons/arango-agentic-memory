"""Errors that the command line shows without a traceback."""


class ScanError(RuntimeError):
    """A checkout cannot be read."""
