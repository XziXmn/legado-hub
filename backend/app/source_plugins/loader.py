"""Discover and validate Python source plugins from plugins/sources."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from app.config import PLUGINS_DIR
from app.source_plugins.models import PluginMetadata, LoadedPlugin
from app.source_plugins.errors import PluginValidationError

# Local runtime state never participates in the plugin's source digest: cookies
# and local config are per-deployment, and caches are reproducible.
DIGEST_IGNORED_NAMES = frozenset({"Cookie.json", "cookie.json", "config.json"})
DIGEST_IGNORED_DIRS = frozenset({"__pycache__", "cache", ".cache", ".pytest_cache"})
DIGEST_IGNORED_SUFFIXES = frozenset({".pyc", ".pyo", ".tmp", ".log"})
PRESERVED_LOCAL_FILES = ("Cookie.json", "cookie.json", "config.json")

PLUGIN_STATE_LOCAL_ONLY = "local_only"
PLUGIN_STATE_BUNDLED = "bundled"
PLUGIN_STATE_LOCAL_OVERRIDE = "local_override"
PLUGIN_STATE_PENDING_DIFF = "pending_diff"
PLUGIN_STATE_DISABLED = "disabled"


def _relative_posix(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _digest_ignored(path: Path, root: Path) -> bool:
    relative_parts = path.relative_to(root).parts
    if any(part in DIGEST_IGNORED_DIRS for part in relative_parts[:-1]):
        return True
    if path.name in DIGEST_IGNORED_NAMES:
        return True
    return path.suffix.lower() in DIGEST_IGNORED_SUFFIXES


def compute_plugin_digest(plugin_dir: Path) -> dict[str, Any]:
    """Return a deterministic digest of a plugin directory's source files.

    Cookies, local config and caches are excluded so that a per-deployment
    login state never looks like a source change.
    """
    root = Path(plugin_dir)
    files: list[dict[str, str]] = []
    combined = hashlib.sha256()
    if root.exists():
        candidates = sorted(
            (path for path in root.rglob("*") if path.is_file()),
            key=lambda path: _relative_posix(path, root),
        )
        for path in candidates:
            if _digest_ignored(path, root):
                continue
            relative = _relative_posix(path, root)
            file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
            files.append({"path": relative, "sha256": file_hash})
            combined.update(relative.encode("utf-8"))
            combined.update(b"\0")
            combined.update(file_hash.encode("ascii"))
            combined.update(b"\n")

    plugin_id = ""
    version = ""
    metadata_path = root / "metadata.yaml"
    if metadata_path.exists():
        try:
            raw = yaml.safe_load(metadata_path.read_text(encoding="utf-8")) or {}
        except Exception:
            raw = {}
        if isinstance(raw, dict):
            plugin_id = str(raw.get("id") or "").strip()
            version = str(raw.get("version") or "").strip()

    return {
        "pluginId": plugin_id,
        "version": version,
        "digest": combined.hexdigest(),
        "files": files,
        "fileCount": len(files),
    }


def _parse_version_tuple(version: str) -> tuple[int, ...]:
    parts: list[int] = []
    cleaned = str(version or "").strip().lstrip("vV")
    for chunk in cleaned.replace("-", ".").replace("_", ".").split("."):
        digits = "".join(character for character in chunk if character.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) if parts else (0,)


def _compare_versions(left: str, right: str) -> int:
    a = _parse_version_tuple(left)
    b = _parse_version_tuple(right)
    size = max(len(a), len(b))
    a = a + (0,) * (size - len(a))
    b = b + (0,) * (size - len(b))
    return (a > b) - (a < b)


def _changed_files(
    active_files: list[dict[str, str]],
    bundled_files: list[dict[str, str]],
) -> list[str]:
    active = {str(item.get("path")): str(item.get("sha256")) for item in active_files}
    bundled = {str(item.get("path")): str(item.get("sha256")) for item in bundled_files}
    changed = [path for path, digest in active.items() if bundled.get(path) != digest]
    changed.extend(path for path in bundled if path not in active)
    return sorted(set(changed))


def _scan_plugin_dirs(root: Path | None) -> dict[str, Path]:
    result: dict[str, Path] = {}
    if root is None:
        return result
    base = Path(root)
    if not base.exists():
        return result
    for metadata_path in sorted(base.rglob("metadata.yaml")):
        plugin_dir = metadata_path.parent
        if plugin_dir.name == "source_plugin" and "templates" in str(plugin_dir):
            continue
        try:
            raw = yaml.safe_load(metadata_path.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        plugin_id = str(raw.get("id") or "").strip()
        if not plugin_id or plugin_id in result:
            continue
        result[plugin_id] = plugin_dir
    return result


class PluginLoader:
    def __init__(self, plugins_dir: Path | None = None):
        self.plugins_dir = plugins_dir or PLUGINS_DIR
        self._plugins: dict[str, LoadedPlugin] = {}

    def load_all(self) -> dict[str, LoadedPlugin]:
        self._plugins = {}
        if not self.plugins_dir.exists():
            return self._plugins

        # Recursively scan for plugin directories (supports official/ thirdparty/ etc.)
        for metadata_path in sorted(self.plugins_dir.rglob("metadata.yaml")):
            plugin_dir = metadata_path.parent
            source_path = plugin_dir / "source.py"
            # Skip template scaffolding
            if plugin_dir.name == "source_plugin" and "templates" in str(plugin_dir):
                continue
            try:
                plugin = self._load_one(plugin_dir.name, metadata_path, source_path)
            except PluginValidationError:
                raise
            except Exception as exc:
                raise PluginValidationError(
                    f"Failed to load plugin from {plugin_dir}: {exc}"
                ) from exc
            if plugin.metadata.id in self._plugins:
                raise PluginValidationError(
                    f"Duplicate plugin ID: {plugin.metadata.id}"
                )
            self._plugins[plugin.metadata.id] = plugin
        return self._plugins

    def _load_one(
        self,
        dir_name: str,
        metadata_path: Path,
        source_path: Path,
    ) -> LoadedPlugin:
        raw_meta = yaml.safe_load(metadata_path.read_text(encoding="utf-8"))
        if not isinstance(raw_meta, dict):
            raise PluginValidationError(f"metadata.yaml must be a mapping: {dir_name}")
        metadata = PluginMetadata.from_dict(raw_meta)
        errors = metadata.validate()
        if errors:
            raise PluginValidationError(
                f"Plugin {metadata.id} validation failed: {'; '.join(errors)}"
            )

        if not source_path.exists():
            raise PluginValidationError(
                f"Plugin {metadata.id} missing source.py"
            )

        module = self._import_module(dir_name, source_path)
        source_cls = getattr(module, "Source", None)
        if source_cls is None:
            raise PluginValidationError(
                f"Plugin {metadata.id} source.py must export a Source class"
            )

        source_instance = source_cls()
        for cap in metadata.capabilities:
            method_names = ["auth_status"] if cap == "auth" else [cap]
            if cap == "explore":
                method_names = ["explore_groups", "explore"]
            for method_name in method_names:
                if not hasattr(source_instance, method_name) or not callable(
                    getattr(source_instance, method_name, None)
                ):
                    raise PluginValidationError(
                        f"Plugin {metadata.id} declares capability '{cap}' but Source has no async method '{method_name}'"
                    )

        return LoadedPlugin(
            metadata=metadata,
            module=module,
            source=source_instance,
            capabilities=metadata.capabilities,
            plugin_dir=source_path.parent,
        )

    def _import_module(self, dir_name: str, source_path: Path) -> Any:
        path_key = hashlib.sha256(str(source_path.resolve()).encode("utf-8")).hexdigest()[:12]
        spec = importlib.util.spec_from_file_location(
            f"legadohub_plugin_{dir_name}_{path_key}", source_path
        )
        if spec is None or spec.loader is None:
            raise PluginValidationError(f"Cannot import {source_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    def get(self, plugin_id: str) -> LoadedPlugin | None:
        return self._plugins.get(plugin_id)

    def list_plugins(self) -> list[LoadedPlugin]:
        return list(self._plugins.values())

    # ------------------------------------------------------------------
    # Mount-vs-bundled inspection and the validate/backup/rollback loop
    # ------------------------------------------------------------------

    def inspect_plugin_states(
        self,
        *,
        bundled_dir: Path | None = None,
        enabled_overrides: dict[str, bool] | None = None,
    ) -> list[dict[str, Any]]:
        """Compare the authoritative mount against the optional bundled set.

        The host mount always wins: a plugin directory present there is what the
        runtime loads. ``pending_diff`` means the image ships a newer version
        than the mount, which an operator may adopt deliberately; it is never
        applied silently.
        """
        if bundled_dir is None:
            env_value = str(os.environ.get("LEGADOHUB_BUNDLED_PLUGINS_DIR") or "").strip()
            bundled_dir = Path(env_value) if env_value else None

        active_dirs = _scan_plugin_dirs(self.plugins_dir)
        bundled_dirs = _scan_plugin_dirs(bundled_dir)
        overrides = enabled_overrides or {}

        records: list[dict[str, Any]] = []
        for plugin_id in sorted(set(active_dirs) | set(bundled_dirs)):
            active_dir = active_dirs.get(plugin_id)
            bundled_dir_path = bundled_dirs.get(plugin_id)
            active_digest = compute_plugin_digest(active_dir) if active_dir else {}
            bundled_digest = compute_plugin_digest(bundled_dir_path) if bundled_dir_path else {}

            if active_dir is None:
                base_status = PLUGIN_STATE_BUNDLED
            elif bundled_dir_path is None:
                base_status = PLUGIN_STATE_LOCAL_ONLY
            elif active_digest.get("digest") == bundled_digest.get("digest"):
                base_status = PLUGIN_STATE_BUNDLED
            elif _compare_versions(
                str(active_digest.get("version") or ""),
                str(bundled_digest.get("version") or ""),
            ) >= 0:
                base_status = PLUGIN_STATE_LOCAL_OVERRIDE
            else:
                base_status = PLUGIN_STATE_PENDING_DIFF

            enabled = self._plugin_enabled(plugin_id, active_dirs, overrides)
            status = base_status if enabled else PLUGIN_STATE_DISABLED
            changed: list[str] = []
            if base_status in {PLUGIN_STATE_LOCAL_OVERRIDE, PLUGIN_STATE_PENDING_DIFF}:
                changed = _changed_files(
                    list(active_digest.get("files") or []),
                    list(bundled_digest.get("files") or []),
                )

            records.append(
                {
                    "pluginId": plugin_id,
                    "status": status,
                    "baseStatus": base_status,
                    "enabled": enabled,
                    "mountAuthoritative": True,
                    "activeDir": str(active_dir) if active_dir else "",
                    "activeVersion": str(active_digest.get("version") or ""),
                    "activeDigest": str(active_digest.get("digest") or ""),
                    "bundledVersion": str(bundled_digest.get("version") or ""),
                    "bundledDigest": str(bundled_digest.get("digest") or ""),
                    "bundledDir": str(bundled_dir_path) if bundled_dir_path else "",
                    "changedFiles": changed,
                }
            )
        return records

    def _plugin_enabled(
        self,
        plugin_id: str,
        active_dirs: dict[str, Path],
        overrides: dict[str, bool],
    ) -> bool:
        if plugin_id in overrides:
            return bool(overrides[plugin_id])
        plugin = self._plugins.get(plugin_id)
        if plugin is not None:
            return bool(plugin.metadata.enabled)
        active_dir = active_dirs.get(plugin_id)
        if active_dir is not None:
            try:
                raw = yaml.safe_load(
                    (active_dir / "metadata.yaml").read_text(encoding="utf-8")
                ) or {}
            except Exception:
                raw = {}
            if isinstance(raw, dict) and "enabled" in raw:
                return bool(raw.get("enabled"))
        try:
            from app.core.app_config import AppConfig

            return bool(AppConfig.get().is_plugin_enabled(plugin_id, default=True))
        except Exception:
            return True

    def validate_plugin_dir(self, plugin_dir: Path) -> dict[str, Any]:
        """Statically validate one plugin directory without loading it."""
        root = Path(plugin_dir)
        errors: list[str] = []
        plugin_id = ""
        version = ""
        metadata: PluginMetadata | None = None

        metadata_path = root / "metadata.yaml"
        source_path = root / "source.py"
        if not root.exists():
            return {
                "valid": False,
                "pluginId": "",
                "version": "",
                "errors": [f"plugin directory not found: {root}"],
            }
        if not metadata_path.exists():
            errors.append("metadata.yaml missing")
        if not source_path.exists():
            errors.append("source.py missing")

        if metadata_path.exists():
            try:
                raw = yaml.safe_load(metadata_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raw = None
                errors.append(f"metadata.yaml unreadable: {exc}")
            if raw is not None and not isinstance(raw, dict):
                errors.append("metadata.yaml must be a mapping")
            elif isinstance(raw, dict):
                try:
                    metadata = PluginMetadata.from_dict(raw)
                except Exception as exc:
                    errors.append(f"metadata.yaml invalid: {exc}")
                else:
                    plugin_id = metadata.id
                    version = metadata.version
                    errors.extend(metadata.validate())

        if source_path.exists():
            try:
                tree = ast.parse(source_path.read_text(encoding="utf-8"))
            except SyntaxError as exc:
                tree = None
                errors.append(f"source.py syntax error: {exc}")
            if tree is not None:
                source_class = next(
                    (
                        node
                        for node in tree.body
                        if isinstance(node, ast.ClassDef) and node.name == "Source"
                    ),
                    None,
                )
                if source_class is None:
                    errors.append("source.py must declare a Source class")
                elif metadata is not None:
                    methods = {
                        node.name: node
                        for node in source_class.body
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    }
                    for cap in metadata.capabilities:
                        if cap == "auth":
                            names = ["auth_status"]
                        elif cap == "explore":
                            names = ["explore_groups", "explore"]
                        else:
                            names = [cap]
                        for name in names:
                            node = methods.get(name)
                            if node is None:
                                errors.append(
                                    f"capability '{cap}' requires method '{name}'"
                                )
                                continue
                            if not isinstance(node, ast.AsyncFunctionDef):
                                errors.append(f"method '{name}' must be async")

        return {
            "valid": not errors,
            "pluginId": plugin_id,
            "version": version,
            "errors": errors,
        }

    def backup_plugin_dir(self, plugin_dir: Path, backup_root: Path) -> Path:
        """Copy one plugin directory under ``backup_root`` and return the copy."""
        root = Path(plugin_dir)
        digest = compute_plugin_digest(root)
        plugin_id = str(digest.get("pluginId") or root.name)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        short = str(digest.get("digest") or "")[:12]
        destination = Path(backup_root) / plugin_id / f"{stamp}-{short}"
        if destination.exists():
            suffix = 1
            while destination.with_name(f"{destination.name}-{suffix}").exists():
                suffix += 1
            destination = destination.with_name(f"{destination.name}-{suffix}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(root, destination)
        return destination

    def rollback_plugin_dir(self, backup_dir: Path, target_dir: Path) -> dict[str, Any]:
        """Restore a backup over ``target_dir`` while keeping local state files."""
        source = Path(backup_dir)
        target = Path(target_dir)
        validation = self.validate_plugin_dir(source)
        if not validation["valid"]:
            return {
                "restored": False,
                "reason": "invalid_backup",
                "files": 0,
                "preservedFiles": [],
                "validation": validation,
            }

        preserved: dict[Path, bytes] = {}
        for name in PRESERVED_LOCAL_FILES:
            candidate = target / name
            if candidate.exists() and candidate.is_file():
                preserved[candidate] = candidate.read_bytes()

        target.mkdir(parents=True, exist_ok=True)
        # Remove files that only exist in the (bad) active tree so the restored
        # directory digests exactly like the backup. Preserved local state files
        # are skipped by the same ignore rule used for the digest.
        for path in sorted(target.rglob("*")):
            if not path.is_file() or _digest_ignored(path, target):
                continue
            relative = path.relative_to(target)
            if not (source / relative).exists():
                path.unlink()

        restored = 0
        for path in sorted(source.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(source)
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)
            restored += 1

        for path, payload in preserved.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)

        return {
            "restored": True,
            "reason": "ok",
            "files": restored,
            "preservedFiles": sorted(path.name for path in preserved),
            "validation": validation,
        }
