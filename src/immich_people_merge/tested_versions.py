"""The range of Immich versions the Tier 2 suite has passed on, and the verdict for a server version."""

import re
from collections.abc import Callable
from dataclasses import dataclass

Version = tuple[int, int, int]

# Mirrors the lowest and highest `reported` value in tests/tier2/versions.json; a test keeps the two equal.
# Immich 4.0.0 release candidates report 4.0.0, so a release candidate and the final release are the same version here.
TESTED_LOWEST: Version = (3, 4, 2)
TESTED_HIGHEST: Version = (4, 0, 0)
PRE_EDIT_DETECTION_VERSION: Version = (4, 0, 0)

_VERSION = re.compile(r"^\s*v?(\d+)\.(\d+)\.(\d+)\s*$")


def format_version(version: Version) -> str:
    """Return a version as major.minor.patch."""
    return ".".join(str(part) for part in version)


def tested_range_text() -> str:
    """Return the tested range as 'low to high'."""
    return f"{format_version(TESTED_LOWEST)} to {format_version(TESTED_HIGHEST)}"


def parse_version(text: str | None) -> Version | None:
    """Parse major.minor.patch, or None for anything else, including a missing value."""
    if text is None:
        return None
    found = _VERSION.match(text)
    if found is None:
        return None
    return int(found.group(1)), int(found.group(2)), int(found.group(3))


def stores_pre_edit(text: str | None) -> bool | None:
    """Whether a server version stores a box detected after a rotate edit pre-edit, None where it cannot be read.

    Below 4.0.0 such a box stays in that edit's space (docs/DESIGN.md section 5, Images).
    """
    version = parse_version(text)
    return None if version is None else version >= PRE_EDIT_DETECTION_VERSION


def in_tested_range(text: str | None) -> bool:
    """Return whether a server version lies in the tested range, inclusive; an unreadable version is not."""
    version = parse_version(text)
    return version is not None and TESTED_LOWEST <= version <= TESTED_HIGHEST


@dataclass(frozen=True)
class VersionVerdict:
    """Whether the tool may write to Immich at a server version, and the words for why not."""

    version: str | None
    in_range: bool
    override: bool

    @property
    def writes_allowed(self) -> bool:
        """Every write, a merge or a settings change, is allowed in range, or when the override is set."""
        return self.in_range or self.override

    def refusal(self) -> str:
        """Return the plain-words reason writes to Immich are off."""
        if parse_version(self.version) is None:
            subject, problem = "The Immich version", "could not be read, so it cannot be checked against"
        else:
            subject, problem = f"Immich {self.version}", "is outside"
        return (
            f"{subject} {problem} the range this release was tested on ({tested_range_text()}), "
            "so writes to Immich are off, merges and settings changes alike. "
            "Browsing still works, and so does a merge dry run. "
            "Set PEOPLEMERGE_ALLOW_UNTESTED_VERSION=true to write anyway."
        )


def judge(version: str | None, override: bool) -> VersionVerdict:
    """Return the verdict for a server version and the override setting."""
    return VersionVerdict(version=version, in_range=in_tested_range(version), override=override)


def write_refusal(read_version: Callable[[], str | None], override: bool) -> str | None:
    """Why the server version refuses every write, or None. The version is read only while the override is off."""
    if override:
        return None
    verdict = judge(read_version(), override=False)
    return None if verdict.writes_allowed else verdict.refusal()
