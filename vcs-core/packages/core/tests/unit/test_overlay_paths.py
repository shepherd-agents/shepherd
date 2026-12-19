# under-test: vcs_core._overlay_entries
"""The overlay options separator grammar applies to actual mount paths only."""

from pathlib import Path

import pytest
from vcs_core._overlay_entries import validate_overlay_path


@pytest.mark.parametrize("separator", [":", ",", "\\", "\r", "\n", "\t"])
@pytest.mark.parametrize("directory", ["lowerdir", "upperdir", "workdir"])
def test_invalid_linux_overlay_paths(tmp_path: Path, separator: str, directory: str) -> None:
    with pytest.raises(ValueError, match="mount option"):
        validate_overlay_path(tmp_path / f"root{separator}x" / directory)
    validate_overlay_path(tmp_path / "ordinary name" / directory)
