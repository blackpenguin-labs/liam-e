"""The owner's audio switches; reading and turning off need only the gateway, like agent access."""

from fastapi import params

segment = "audio"
dependencies: tuple[params.Depends, ...] = ()
