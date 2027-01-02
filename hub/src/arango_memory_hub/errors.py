"""Errors that the command line shows without a traceback."""


class NotFound(LookupError):
    """There is no such thing for this tenant."""


class Conflict(RuntimeError):
    """The request no longer fits the state of the run."""


class HubError(RuntimeError):
    """The hub could not be reached, or it refused."""


class ScanError(RuntimeError):
    """A checkout cannot be read."""
