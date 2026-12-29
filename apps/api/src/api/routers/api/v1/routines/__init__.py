"""The owner's routines under /api/v1/routines (browser only; agent callers are refused).

Every GET here is in ``BROWSER_ONLY_GET_OPERATIONS`` and every other operation is a mutation, so
the ``/api/v1`` caller gate refuses agent callers on all of them, and ``/api/mcp`` serves none.
"""

from fastapi import params

segment = "routines"
dependencies: tuple[params.Depends, ...] = ()
