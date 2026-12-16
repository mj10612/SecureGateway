"""Explicit xAI API setup; never changes browser login or subscription settings."""

import os
from pathlib import Path
import secrets

import tomlkit

from secure_gateway.encrypted_session import session_file_lock
from secure_gateway.gateway import validate_api_options
from secure_gateway.gateway_install import (
    apply_settings,
    _ensure_state_directory,
    installation_path,
    load_config,
    load_installation_manifest,
    _recover_install,
)


def default_api_config():
    """Handle default api config."""
    return Path.home() / ".secure-gateway" / "xai-api" / "config.json"


def load_api_config(path):
    """Return load api config.

    Returns the validated xAI API configuration dict; never returns ``None``.
    """
    config = load_config(path)
    if config.get("mode") != "api" or config.get("provider") != "xai":
        raise ValueError("Expected an isolated xAI API configuration.")
    return config


def install_api(path: Path, model: str, port=38118, grok_dir=None):
    """Handle install api."""
    if not model.strip() or any(ord(character) < 32 for character in model):
        raise ValueError("A nonempty xAI model ID is required.")
    validate_api_options({"model": model}, "responses")
    if not 1024 <= port <= 65535:
        raise ValueError("Invalid API gateway port.")
    path = path.resolve()
    manifest = installation_path(path)
    if manifest.exists():
        load_installation_manifest(manifest)
    _ensure_state_directory(path)
    with session_file_lock(path):
        _recover_install(path)
        config = (
            load_api_config(path)
            if path.exists()
            else {
                "port": port,
                "token": secrets.token_urlsafe(32),
                "mode": "api",
                "provider": "xai",
            }
        )
        records = (
            load_installation_manifest(manifest)["files"] if manifest.exists() else {}
        )
        if manifest.exists() and config["port"] != port:
            raise ValueError("Uninstall API mode before changing its port.")
        config["port"] = port
        settings = (
            grok_dir or Path(os.environ.get("GROK_HOME", str(Path.home() / ".grok")))
        ) / "config.toml"
        value = (
            tomlkit.parse(settings.read_text(encoding="utf-8-sig"))
            if settings.exists()
            else tomlkit.document()
        )
        models = value.setdefault("model", {})
        if "secure_gateway_xai" in models and str(settings.resolve()) not in records:
            raise ValueError(
                "The secure_gateway_xai model already exists; choose a clean configuration."
            )
        models["secure_gateway_xai"] = {
            "name": "SecureGateway xAI API (separate API billing)",
            "model": model,
            "base_url": f"http://127.0.0.1:{port}/xai/v1",
            "api_backend": "responses",
            "env_key": "XAI_API_KEY",
            "extra_headers": {"X-SecureGateway-Token": config["token"],
                              "X-SecureGateway-Agent": "Grok Build"},
            "supports_backend_search": False,
        }
        # Add an explicitly selectable model; do not change the user's default.
        return apply_settings(path, config, {settings: tomlkit.dumps(value).encode()})
