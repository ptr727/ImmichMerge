"""Find and merge similar people in Immich."""

import os
from importlib.metadata import PackageNotFoundError, version


def get_version() -> str:
    """Return the tool version; the container build overrides it through the environment."""
    override = os.environ.get("IMMICHMERGE_VERSION", "").strip()
    if override:
        return override
    try:
        return version("immich-merge")
    except PackageNotFoundError:
        return "0.0.0-dev"
