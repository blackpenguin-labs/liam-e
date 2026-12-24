"""The owner's in-app notifications under /api/v1/notifications (browser only; agent callers are refused)."""

from fastapi import params

segment = "notifications"
dependencies: tuple[params.Depends, ...] = ()
