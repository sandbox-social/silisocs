"""Silisocs exception hierarchy.

All framework-specific exceptions inherit from :class:`SilisocError` so
callers can catch a single base class when needed.
"""


class SilisocError(Exception):
    """Base exception for all Silisocs errors."""


class ConfigurationError(SilisocError, ValueError):
    """Raised when configuration is invalid or incomplete.

    A ``ValueError`` too, so callers catching bad-input ``ValueError`` keep working;
    the CLI reports it as one actionable line instead of a traceback.
    """


class ComponentError(SilisocError):
    """Raised when a GM component fails during execution."""


class BackendError(SilisocError):
    """Raised when a backend action fails."""


class ActionError(BackendError):
    """Expected, user-facing action failure (bad target, invalid argument, ...).

    Raising this or a plain ``ValueError`` (exactly that type) rejects the call:
    the runtime returns the message to the agent and logs nothing as committed.
    ``ValueError`` is the idiom backend authors reach for first; this subclass is
    optional. Any other exception escaping a backend action — including
    ``ValueError`` *subclasses* such as ``JSONDecodeError``, which come from
    library code and signal bugs — is an unexpected error: it is logged with a
    traceback and counted in run health metrics.
    """


class ActionParseError(SilisocError):
    """Raised when agent output cannot be parsed into a valid action."""


class CheckpointError(SilisocError):
    """Raised for checkpoint save/restore failures."""
