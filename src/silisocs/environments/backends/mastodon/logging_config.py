"""Logger for the Mastodon ops.

A plain stdlib logger: importing this module configures no handlers (the
application decides where logs go), and stdlib tracebacks never print local
variables such as client secrets or access tokens.
"""

import logging

logger = logging.getLogger("silisocs.mastodon")

__all__ = ["logger"]
