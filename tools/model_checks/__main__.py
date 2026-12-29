"""Disable remote settings lookups before importing any application modules."""

import os

os.environ["MISTRAL_SECRETS_ENABLED"] = "false"

from .runner import main

raise SystemExit(main())
