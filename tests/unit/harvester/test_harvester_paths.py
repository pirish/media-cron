"""Unit tests for bidirectional longest-prefix path translation and mount safety."""

from __future__ import annotations

from pathlib import Path

import pytest

from media_cron.harvester.models import PathPrefixMapping, PathTraversalError
from media_cron.harvester.paths import PathTranslator


def test_longest_prefix_bidirectional_translation():
    translator = PathTranslator(
        [
            PathPrefixMapping("/data", "/mnt/nas"),
            PathPrefixMapping("/data/downloads/complete", "/fast/downloads"),
            PathPrefixMapping("/media", "/library"),
        ]
    )

    assert translator.to_local("/data/downloads/complete/Movie.mkv") == Path(
        "/fast/downloads/Movie.mkv"
    )
    assert translator.to_local("/data/other/file.txt") == Path("/mnt/nas/other/file.txt")
    assert translator.to_local("/media/Movies/Dune (2021)") == Path("/library/Movies/Dune (2021)")
    assert translator.to_local("/unmapped/path.mkv") == Path("/unmapped/path.mkv")

    # Exact prefix match
    assert translator.to_local("/media") == Path("/library")
    # Prefix boundary safety: /media2 must NOT match /media
    assert translator.to_local("/media2/Movie.mkv") == Path("/media2/Movie.mkv")

    # Outbound translation (local -> harvester)
    assert translator.to_harvester(Path("/fast/downloads/Movie.mkv")) == (
        "/data/downloads/complete/Movie.mkv"
    )
    assert translator.to_harvester(Path("/library/Movies/Dune (2021)/Dune.mkv")) == (
        "/media/Movies/Dune (2021)/Dune.mkv"
    )
    assert translator.to_harvester(Path("/unmapped/file.mkv")) == "/unmapped/file.mkv"


def test_traversal_rejection():
    translator = PathTranslator([PathPrefixMapping("/downloads", "/data/downloads")])

    with pytest.raises(PathTraversalError):
        translator.to_local("/downloads/../../etc/passwd")

    with pytest.raises(PathTraversalError):
        translator.resolve_relative(Path("/data/library"), "../escape.mkv")

    with pytest.raises(PathTraversalError):
        translator.resolve_relative(Path("/data/library"), "/absolute/escape.mkv")

    safe = translator.resolve_relative(Path("/data/library"), "Movies/Dune (2021)/Dune.mkv")
    assert safe == Path("/data/library/Movies/Dune (2021)/Dune.mkv")


def test_mount_safety_validation(tmp_path: Path):
    existing = tmp_path / "mounted"
    existing.mkdir()
    missing = tmp_path / "unmounted"

    translator = PathTranslator(
        [
            PathPrefixMapping("/media", str(existing)),
            PathPrefixMapping("/missing", str(missing)),
        ]
    )

    assert translator.is_root_mounted(existing) is True
    assert translator.is_root_mounted(missing) is False

    issues = translator.validate_mapping_mounts()
    assert len(issues) == 1
    assert str(missing) in issues[0]
