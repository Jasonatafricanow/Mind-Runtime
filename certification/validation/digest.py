"""Closed canonical value algebra for D11S evidence hashes."""

from __future__ import annotations

from certification.validation.contracts import ArtifactManifest
from mind_runtime.contracts.digest import canonical_json_bytes, sha256_bytes

__all__ = ["artifact_manifest", "canonical_json_bytes", "sha256_bytes"]


def artifact_manifest(logical_path: str, data: bytes) -> ArtifactManifest:
    """Bind an artifact to its actual bytes, rather than an in-memory value."""
    return ArtifactManifest(logical_path, len(data), sha256_bytes(data))
