"""Bidirectional longest-prefix path translation, traversal guards, and mount safety validation."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from media_cron.harvester.models import PathPrefixMapping, PathTraversalError


class PathTranslator:
    """Translates paths deterministically between Media-Harvester and local mount namespaces."""

    def __init__(self, mappings: list[PathPrefixMapping] | None = None) -> None:
        raw = list(mappings or [])
        self._inbound = sorted(raw, key=lambda m: len(m.harvester_prefix), reverse=True)
        self._outbound = sorted(raw, key=lambda m: len(m.local_prefix), reverse=True)

    @staticmethod
    def _reject_traversal(raw_path: str) -> None:
        parts = PurePosixPath(raw_path.replace("\\", "/")).parts
        if ".." in parts:
            raise PathTraversalError(f"Path traversal component '..' rejected: {raw_path}")

    @staticmethod
    def _match_prefix(path_str: str, prefix: str) -> str | None:
        if prefix == "/":
            return path_str.lstrip("/")
        if path_str == prefix:
            return ""
        if path_str.startswith(prefix + "/"):
            return path_str[len(prefix) + 1 :]
        return None

    def to_local(self, harvester_path: str | Path) -> Path:
        """Translates an incoming Media-Harvester path into a local filesystem path."""
        path_str = str(harvester_path)
        self._reject_traversal(path_str)
        norm = path_str.rstrip("/") if path_str != "/" else "/"

        for rule in self._inbound:
            remainder = self._match_prefix(norm, rule.harvester_prefix)
            if remainder is not None:
                return Path(rule.local_prefix) / remainder if remainder else Path(rule.local_prefix)
        return Path(path_str)

    def to_harvester(self, local_path: str | Path) -> str:
        """Translates an outgoing local filesystem path into Media-Harvester's namespace."""
        path_str = str(local_path)
        norm = path_str.rstrip("/") if path_str != "/" else "/"

        for rule in self._outbound:
            remainder = self._match_prefix(norm, rule.local_prefix)
            if remainder is not None:
                if not remainder:
                    return rule.harvester_prefix
                if rule.harvester_prefix == "/":
                    return "/" + remainder
                return f"{rule.harvester_prefix}/{remainder}"
        return path_str

    def resolve_relative(self, root: Path, rel_path: str) -> Path:
        """Safely resolves a relative path inside root, rejecting absolute or escaping paths."""
        cleaned = str(rel_path).replace("\\", "/")
        if not cleaned or cleaned.startswith("/"):
            raise PathTraversalError(f"Expected relative path under '{root}', got '{rel_path}'")
        self._reject_traversal(cleaned)

        resolved_root = Path(root).resolve()
        candidate = (resolved_root / cleaned).resolve()
        try:
            candidate.relative_to(resolved_root)
        except ValueError as err:
            raise PathTraversalError(
                f"Relative path '{rel_path}' escapes allowed root '{root}'"
            ) from err
        return Path(root) / cleaned

    @staticmethod
    def is_root_mounted(path: Path) -> bool:
        """Verifies a destination root directory exists and is accessible on disk."""
        p = Path(path)
        return p.exists() and p.is_dir()

    def validate_mapping_mounts(self) -> list[str]:
        """Returns diagnostic error strings for any configured local_prefix that does not exist."""
        issues: list[str] = []
        seen: set[str] = set()
        for rule in self._outbound:
            if rule.local_prefix in seen:
                continue
            seen.add(rule.local_prefix)
            if not self.is_root_mounted(Path(rule.local_prefix)):
                issues.append(
                    f"Mapped local path '{rule.local_prefix}' (for '{rule.harvester_prefix}') "
                    "is missing or unmounted"
                )
        return issues
