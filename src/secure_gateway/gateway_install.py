"""One-time host setup and automatic loopback startup; never changes login caches."""

from __future__ import annotations

from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import secrets
import re
import plistlib
import subprocess
import sys
import time
import tempfile
from threading import Thread
import urllib.error
import urllib.request

import tomlkit

from secure_gateway.logging_config import get_logger, log_failure
from secure_gateway.encrypted_session import session_file_lock
from secure_gateway.hooks import _atomic_json, _remove_owned, _settings

_LOGGER = get_logger(__name__)
_STARTUP_TIMEOUT = 60


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _installed(record, data):
    return data is not None and sha256(data).hexdigest() in {
        record["installed_sha256"],
        *record.get("accepted_sha256", []),
    }


def installation_path(path: Path, pending=False):
    """Keep ownership and recovery records scoped to one configuration file."""
    name = "installation.pending.json" if pending else "installation.json"
    target = path.parent / (name if path.name == "config.json" else path.name + "." + name)
    legacy = path.parent / name
    if path.name != "config.json" and not target.exists() and legacy.exists():
        # Old custom configs shared the conventional manifest. Never forget an
        # old ownership record and silently adopt the installed host settings.
        data = json.loads(legacy.read_text(encoding="utf-8"))
        if str(path.resolve()) in data.get("files", {}):
            raise ValueError("Legacy shared installation record belongs to this configuration; restore it before reinstalling.")
    return target


def runtime_directory(path: Path):
    """Handle runtime directory."""
    return path.parent if path.name == "config.json" else path.parent / (path.name + ".state")


def _recover_install(path):
    """Roll an interrupted prepare/apply transaction back without losing edits."""
    journal = installation_path(path, pending=True)
    if not journal.exists():
        return
    try:
        value = json.loads(journal.read_bytes())
        records = value["files"]
        if not isinstance(records, dict):
            raise ValueError()
        originals = {}
        for name, record in records.items():
            target = Path(name)
            if not target.is_absolute() or not isinstance(record, dict):
                raise ValueError()
            if not isinstance(record.get("after_sha256"), str) or not re.fullmatch(
                r"[0-9a-f]{64}", record["after_sha256"]
            ):
                raise ValueError()
            if record.get("before_hex") is not None and not isinstance(
                record["before_hex"], str
            ):
                raise ValueError()
            original = (
                bytes.fromhex(record["before_hex"])
                if record["before_hex"] is not None
                else None
            )
            current = target.read_bytes() if target.is_file() else None
            if target.is_symlink() or (target.exists() and not target.is_file()) or (
                current != original
                and (
                    current is None
                    or sha256(current).hexdigest() != record["after_sha256"]
                )
            ):
                raise ValueError()
            originals[target] = original
    except (ValueError, KeyError, TypeError):
        raise ValueError(
            "Interrupted installation settings changed; merge installation.pending.json before retrying."
        ) from None
    # Validate all files before restoring any. Retain journal until every restore
    # succeeds, so recovery itself can be interrupted and safely retried.
    for target, original in originals.items():
        if (target.read_bytes() if target.is_file() else None) == original:
            continue
        if original is None:
            target.unlink(missing_ok=True)
        else:
            atomic_bytes(target, original)
    journal.unlink()


def default_config() -> Path:
    """Return the result of default config.

    Never returns ``None``.
    """
    return Path.home() / ".secure-gateway" / "gateway" / "config.json"


def _ensure_state_directory(path: Path) -> None:
    """Create a private state directory without changing an existing directory."""
    existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not existed:
        path.parent.chmod(0o700)


def atomic_bytes(path: Path, data: bytes):
    """Handle atomic bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".secure-gateway-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_config(path: Path):
    """Return load config.

    Returns the parsed gateway configuration dict; never returns ``None``.
    """
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("Gateway configuration must be a JSON object.")
    if not isinstance(config.get("port"), int) or not 1024 <= config["port"] <= 65535:
        raise ValueError("Invalid gateway port.")
    if not isinstance(config.get("token"), str) or len(config["token"]) < 32:
        raise ValueError("Invalid local gateway token.")
    return config


def _parse_installation_manifest(data):
    message = "Invalid installation manifest; restore/merge installation.json before retrying."
    try:
        manifest = json.loads(data)
    except (ValueError, UnicodeError):
        raise ValueError(message) from None
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        raise ValueError(message)
    if "uninstall_started" in manifest and not isinstance(
        manifest["uninstall_started"], bool
    ):
        raise ValueError(message)
    identity = manifest.get("gateway")
    if identity is not None and (
        not isinstance(identity, dict)
        or type(identity.get("port")) is not int
        or not 1024 <= identity["port"] <= 65535
        or not isinstance(identity.get("token"), str)
        or len(identity["token"]) < 32
        or identity.get("mode") not in ("subscription", "api")
    ):
        raise ValueError(message)
    for name, record in manifest["files"].items():
        if (
            not isinstance(name, str)
            or not Path(name).is_absolute()
            or not isinstance(record, dict)
        ):
            raise ValueError(message)
        original = record.get("original_hex")
        digest = record.get("installed_sha256")
        accepted = record.get("accepted_sha256", [])
        if (
            "original_hex" not in record
            or original is not None
            and (
                not isinstance(original, str)
                or len(original) % 2
                or not re.fullmatch(r"[0-9a-fA-F]*", original)
            )
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not isinstance(accepted, list)
            or any(
                not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item)
                for item in accepted
            )
        ):
            raise ValueError(message)
    return manifest


def load_installation_manifest(path: Path):
    """Validate every restore record before any host settings are changed."""
    return _parse_installation_manifest(path.read_bytes())


def _healthy_response(config):
    request = urllib.request.Request(
        f"http://127.0.0.1:{config['port']}/health",
        headers={"X-SecureGateway-Token": config["token"]},
    )
    try:
        with urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()
        ).open(request, timeout=1) as response:
            value = json.load(response)
            return (
                isinstance(value, dict)
                and value.get("service") == "secure-gateway-subscription-gateway"
            )
    except urllib.error.HTTPError as exc:
        exc.close()
        return False
    except (OSError, ValueError, HTTPException):
        return False


def healthy(config):
    """Handle healthy."""
    try:
        return _healthy_response(config)
    except urllib.error.HTTPError as exc:
        exc.close()
        return False


def ensure_gateway(path: Path):
    """Handle ensure gateway."""
    with session_file_lock(path):
        _start_gateway(path, load_config(path))


def _terminate_started_gateway(process):
    """Reap only the child created by this operation, never a port's owner."""
    if process.poll() is None:
        try:
            process.terminate()
        except ProcessLookupError as exc:
            log_failure(_LOGGER, "child_already_exited", exc)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _start_gateway(path, config):
    """Caller owns the config lock. Return a newly started child, or None."""
    if healthy(config):
        return None
    options = (
        {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)
         | getattr(subprocess, "DETACHED_PROCESS", 0)}
        if os.name == "nt" else {"start_new_session": True}
    )
    # Bounded diagnostics never contain the configured local authentication token.
    with tempfile.TemporaryFile() as diagnostics:
        process = subprocess.Popen(
            [sys.executable, "-m", "secure_gateway", "gateway", "run",
             "--config", str(path.resolve())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=diagnostics, **options,
        )
        try:
            deadline = time.monotonic() + _STARTUP_TIMEOUT
            while time.monotonic() < deadline:
                if healthy(config):
                    Thread(target=process.wait, daemon=True).start()
                    return process
                if process.poll() is not None:
                    break
                time.sleep(0.1)
            _terminate_started_gateway(process)
            diagnostics.seek(0)
            captured = diagnostics.read(2001)
            token = config["token"].encode("utf-8")
            detail_bytes = captured[:2000].replace(token, b"[redacted]")
            if len(captured) > 2000:
                # The bounded read may split a token (including UTF-8 bytes).
                for length in range(min(len(token) - 1, len(detail_bytes)), 0, -1):
                    if detail_bytes.endswith(token[:length]):
                        detail_bytes = detail_bytes[:-length] + b"[redacted]"
                        break
            detail = detail_bytes.decode("utf-8", "replace").strip()
            message = "Local gateway could not start; no direct-provider fallback was enabled."
            if detail:
                message += " (" + detail[-1000:] + ")"
            raise ValueError(message)
        except BaseException:
            _terminate_started_gateway(process)
            raise


_SHUTDOWN_GRACE_SECONDS = 30
_SHUTDOWN_EXIT_TIMEOUT_SECONDS = 5


def stop_gateway(path: Path):
    """Handle stop gateway."""
    if not path.exists():
        return False
    config = load_config(path)
    if not healthy(config):
        return False
    request = urllib.request.Request(
        f"http://127.0.0.1:{config['port']}/shutdown",
        data=b"",
        headers={"X-SecureGateway-Token": config["token"],
                 "X-SecureGateway-Shutdown-Grace-Ms": str(int(_SHUTDOWN_GRACE_SECONDS * 1000))},
    )
    started = time.monotonic()
    try:
        with urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()
        ).open(request, timeout=5) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        # An authenticated HTTP rejection is never a successful shutdown.
        exc.close()
        raise
    except (HTTPException, OSError) as exc:
        # Confirm the daemon disappeared after a broken shutdown connection.
        log_failure(_LOGGER, "shutdown_response_failed", exc)
    deadline = started + _SHUTDOWN_GRACE_SECONDS + _SHUTDOWN_EXIT_TIMEOUT_SECONDS
    while healthy(config):
        if time.monotonic() >= deadline:
            error = OSError("Gateway remained active after the shutdown request.")
            log_failure(_LOGGER, "shutdown_timeout", error)
            raise error
        time.sleep(0.05)
    if time.monotonic() - started >= _SHUTDOWN_GRACE_SECONDS:
        try:
            _LOGGER.warning("gateway_shutdown forced=true")
        except Exception:
            # intentional: optional diagnostics must not reverse a successful stop
            pass
    return True


def codex_settings_homes(codex_dir: Path | None = None) -> list[Path]:
    """Orca mirrors canonical user config into its marked account homes."""
    home = codex_dir or Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
    if codex_dir is not None:
        return [home]
    orca_home = os.environ.get("ORCA_CODEX_HOME")
    if (
        orca_home
        and Path(orca_home).resolve() == home.resolve()
        and (home / ".orca-managed-home").is_file()
    ):
        canonical = Path.home() / ".codex"
        if canonical.resolve() != home.resolve():
            return [canonical, home]
    return [home]


def changed_installation_files(path: Path) -> list[str] | None:
    """Check installation ownership without exposing settings or credentials."""
    manifest_path = installation_path(path)
    if not manifest_path.exists():
        return None
    manifest = load_installation_manifest(manifest_path)
    return [
        name
        for name, record in manifest["files"].items()
        if not Path(name).is_file() or not _installed(record, Path(name).read_bytes())
    ]


def install_gateway(
    path: Path,
    agent="both",
    port=38117,
    claude_dir: Path | None = None,
    codex_dir: Path | None = None,
    startup_path: Path | None = None,
    *,
    start: bool = False,
):
    """Handle install gateway."""
    path = path.resolve()
    manifest_path = installation_path(path)
    if manifest_path.exists():
        load_installation_manifest(manifest_path)
    _ensure_state_directory(path)
    with session_file_lock(path):
        _recover_install(path)
        return _install_gateway(path, agent, port, claude_dir, codex_dir, startup_path, start=start)


def startup_registration(arguments, startup_path=None):
    """Use user-login startup, without installing agent hooks or a system service."""
    if any("\n" in argument or "\r" in argument for argument in arguments):
        raise ValueError("Startup arguments must not contain line breaks.")
    if sys.platform == "win32":
        destination = startup_path or (
            Path(os.environ["APPDATA"])
            / "Microsoft/Windows/Start Menu/Programs/Startup/SecureGateway.vbs"
        )
        command = subprocess.list2cmdline(arguments).replace('"', '""')
        data = ('Set shell = CreateObject("WScript.Shell")\r\n'
                + 'shell.Environment("PROCESS")("SECURE_GATEWAY_LITERAL_PERCENT") = "%"\r\n'
                + f'shell.Run "{command.replace("%", "%SECURE_GATEWAY_LITERAL_PERCENT%")}", 0, False\r\n').encode(
            "utf-16"
        )
    elif sys.platform == "darwin":
        destination = (
            startup_path
            or Path.home() / "Library/LaunchAgents/io.securegateway.gateway.plist"
        )
        data = plistlib.dumps(
            {
                "Label": "io.securegateway.gateway",
                "RunAtLoad": True,
                "ProgramArguments": arguments,
            }
        )
    else:
        destination = (
            startup_path
            or Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
            / "autostart/secure-gateway.desktop"
        )

        def quote(value):
            return (
                '"'
                + value.replace("%", "%%")
                .replace("\\", "\\\\")
                .replace('"', '\\"')
                .replace("`", "\\`")
                .replace("$", "\\$")
                + '"'
            )

        # Desktop Entry string escaping is decoded before Exec argument quoting.
        command = " ".join(quote(value) for value in arguments).replace("\\", "\\\\")
        data = f"[Desktop Entry]\nType=Application\nName=SecureGateway\nExec={command}\nTerminal=false\n".encode()
    return destination, data


def _install_gateway(path: Path, agent, port, claude_dir, codex_dir, startup_path, *, start=False):
    path = path.resolve()
    manifest_path = installation_path(path)
    previous_manifest = (
        load_installation_manifest(manifest_path) if manifest_path.exists() else None
    )
    config = (
        load_config(path)
        if path.exists()
        else {"port": port, "token": secrets.token_urlsafe(32)}
    )
    if config.get("mode", "subscription") != "subscription":
        raise ValueError("API configuration cannot be used for subscription setup.")
    if path.exists() and config["port"] != port:
        # After `gateway uninstall` the config file is intentionally retained
        # for recovery (token/state), while installation.json is removed. With
        # no active installation the stored port can be updated instead of
        # leaving users stuck with no supported way to change it.
        if previous_manifest is None:
            config["port"] = port
        else:
            raise ValueError(
                "Existing installation uses another port; uninstall before changing it."
            )
    arguments = [
        sys.executable,
        "-m",
        "secure_gateway",
        "gateway",
        "ensure",
        "--config",
        str(path),
    ]
    startup, startup_data = startup_registration(arguments, startup_path)
    changes = {startup: startup_data}
    if agent in {"claude", "both"}:
        settings = (
            claude_dir
            or Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude")))
        ) / "settings.json"
        value = _settings(settings)
        if not isinstance(value.get("env", {}), dict) or not isinstance(
            value.get("env", {}).get("ANTHROPIC_CUSTOM_HEADERS", ""), str
        ):
            raise ValueError(
                "Invalid Claude environment settings; no settings were overwritten."
            )
        env = value.setdefault("env", {})
        if (
            env.get("ANTHROPIC_AUTH_TOKEN")
            or env.get("ANTHROPIC_API_KEY")
            or value.get("apiKeyHelper")
        ):
            raise ValueError(
                "Remove API/gateway credential overrides before installing subscription mode."
            )
        env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{config['port']}/claude"
        existing = env.get("ANTHROPIC_CUSTOM_HEADERS", "")
        lines = [
            line
            for line in existing.splitlines()
            if not line.lower().startswith("x-securegateway-token:")
        ]
        env["ANTHROPIC_CUSTOM_HEADERS"] = "\n".join(
            lines + ["X-SecureGateway-Token: " + config["token"]]
        )
        _remove_owned(value, "claude")
        changes[settings] = (
            json.dumps(value, ensure_ascii=False, indent=2) + "\n"
        ).encode()
    homes = codex_settings_homes(codex_dir) if agent in {"codex", "both"} else []
    for home in homes:
        settings = home / "config.toml"
        value = (
            tomlkit.parse(settings.read_text(encoding="utf-8-sig"))
            if settings.exists()
            else tomlkit.document()
        )
        value["model_provider"] = "secure_gateway_subscription"
        value["forced_login_method"] = "chatgpt"
        providers = value.setdefault("model_providers", {})
        if not isinstance(providers, dict):
            raise ValueError(
                "Codex model_providers must be a table; no settings were overwritten."
            )
        providers["secure_gateway_subscription"] = {
            "name": "SecureGateway subscription",
            "base_url": f"http://127.0.0.1:{config['port']}/codex",
            "wire_api": "responses",
            "requires_openai_auth": True,
            "supports_websockets": False,
            "http_headers": {"X-SecureGateway-Token": config["token"]},
        }
        changes[settings] = tomlkit.dumps(value).encode()
    mirrors = (
        {homes[1] / "config.toml": homes[0] / "config.toml"} if len(homes) == 2 else {}
    )
    return apply_settings(path, config, changes, mirrors=mirrors, start=start)


def _assert_install_unchanged(path, expected):
    if (path.is_symlink() or (path.exists() and not path.is_file())
            or (path.read_bytes() if path.is_file() else None) != expected):
        raise ValueError("Installation settings changed during setup; merge installation.pending.json before retrying.")


def apply_settings(path: Path, config, changes, *, mirrors=None, start=False):
    """Back up and transactionally apply settings, shared by subscription/API setup."""
    # Replacing a symlink would detach the dotfile while the manifest points
    # to its resolved target. Reject before recovery or any transaction writes.
    for settings in changes:
        if settings.is_symlink():
            raise ValueError("Host settings must not be a symbolic link; use a regular file.")
    manifest_path = installation_path(path)
    _recover_install(path)
    previous_config = path.read_bytes() if path.exists() else None
    previous_manifest = manifest_path.read_bytes() if manifest_path.exists() else None
    manifest = (
        _parse_installation_manifest(previous_manifest)
        if previous_manifest is not None
        else {"files": {}}
    )
    if manifest.get("uninstall_started"):
        raise ValueError(
            "Uninstall recovery is incomplete; retry uninstall before installing."
        )
    # The private ownership record must outlive accidental runtime config loss.
    # Keep only the identity needed to scope selective settings cleanup; never
    # infer another instance's token or port from untracked host files.
    manifest["gateway"] = {"port": config["port"], "token": config["token"],
                           "mode": config.get("mode", "subscription")}
    # Prepare and validate every file before any host settings are changed.
    for settings, data in changes.items():
        name = str(settings.resolve())
        record = manifest["files"].get(name)
        if record and (
            not settings.is_file() or not _installed(record, settings.read_bytes())
        ):
            raise ValueError(
                "Host settings changed after setup; uninstall/merge them before reinstalling."
            )
        if record is None:
            record = {
                "original_hex": settings.read_bytes().hex()
                if settings.exists()
                else None
            }
            manifest["files"][name] = record
        record["installed_sha256"] = sha256(data).hexdigest()
        record.pop("accepted_sha256", None)
        if mirrors and settings in mirrors:
            record["accepted_sha256"] = [sha256(changes[mirrors[settings]]).hexdigest()]
    originals = {
        settings: settings.read_bytes() if settings.exists() else None
        for settings in changes
    }
    journal_path = installation_path(path, pending=True)
    pending = {
        str(settings.resolve()): {
            "before_hex": original.hex() if original is not None else None,
            "after_sha256": sha256(changes[settings]).hexdigest(),
        }
        for settings, original in originals.items()
    }
    config_data = (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode()
    manifest_data = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    for target, previous, data in [
        (path, previous_config, config_data),
        (manifest_path, previous_manifest, manifest_data),
    ]:
        pending[str(target.resolve())] = {
            "before_hex": previous.hex() if previous is not None else None,
            "after_sha256": sha256(data).hexdigest(),
        }
    _atomic_json(journal_path, {"files": pending})
    started = None
    committed = False
    try:
        _atomic_json(path, config)
        path.chmod(0o600)
        if start:
            # Keep the outer transaction lock; ensure_gateway would reacquire it.
            started = _start_gateway(path, config)
        # Activation can take time. Do not overwrite edits made while waiting.
        for target, expected in [(path, config_data), (manifest_path, previous_manifest), *originals.items()]:
            _assert_install_unchanged(target, expected)
        _atomic_json(manifest_path, manifest)
        manifest_path.chmod(0o600)
        for settings, data in changes.items():
            _assert_install_unchanged(settings, originals[settings])
            atomic_bytes(settings, data)
            settings.chmod(0o600)
        journal_path.unlink()
        committed = True
    except (OSError, ValueError):
        if started is not None:
            _terminate_started_gateway(started)
            started = None
        # Validate ownership before restoring. Conflicting edits retain the
        # journal and require merge/retry, rather than destroying user changes.
        _recover_install(path)
        raise
    finally:
        # Also stop an owned child on interruption; leave its journal recoverable.
        if not committed and started is not None:
            _terminate_started_gateway(started)
    return list(changes)


def uninstall_gateway(path: Path, *, force_clean=False):
    """Handle uninstall gateway."""
    path = path.resolve()
    if not path.parent.exists():
        if not force_clean:
            return False
        _ensure_state_directory(path)
    manifest_path = installation_path(path)
    if manifest_path.exists():
        load_installation_manifest(manifest_path)
    with session_file_lock(path):
        _recover_install(path)
        return _uninstall_gateway(path, force_clean=force_clean)


def _uninstall_gateway(path: Path, *, force_clean=False):
    from secure_gateway.gateway_uninstall import merge_subscription_settings, recovery_settings

    manifest_path = installation_path(path)
    exists = manifest_path.exists()
    if not exists and not force_clean:
        return False
    manifest = load_installation_manifest(manifest_path) if exists else {"files": {}}
    invalid_config = False
    try:
        config = load_config(path) if path.exists() else None
    except (ValueError, UnicodeError):
        # Restore ownership comes from the validated manifest, independently
        # of the runtime credentials required for authenticated shutdown.
        config = manifest.get("gateway")
        invalid_config = True
    # Without a config the caller must explicitly opt into ownership discovery;
    # API uninstall also uses this function after config loss.
    subscription = (force_clean and not exists if config is None
                    else config.get("mode", "subscription") == "subscription")
    recovering = manifest.get("uninstall_started") is True
    originals = {}
    for name, record in manifest["files"].items():
        settings = Path(name)
        original = (
            bytes.fromhex(record["original_hex"])
            if record["original_hex"] is not None
            else None
        )
        current = settings.read_bytes() if settings.is_file() else None
        installed = _installed(record, current)
        restored = (
            recovering
            and current == original
            and (current is not None or not settings.exists())
        )
        if settings.is_symlink() or (settings.exists() and not settings.is_file()):
            raise ValueError("Host settings changed; refusing to overwrite a symbolic link or non-file.")
        if not installed and not restored and not recovering:
            if current is None:
                # Already removed by the user in either mode: retire the
                # owned record without resurrecting a backup.
                original = None
                restored = True
            elif subscription:
                merged = merge_subscription_settings(settings, current, original, config)
                if merged is not None:
                    original = merged
                    restored = True
        if not installed and not restored:
            raise ValueError(
                "Host settings changed; refusing to overwrite them. Restore/merge installation.json manually."
            )
        originals[settings] = original
        if current is not None:
            # A pending selective restore must recognize the edited source as
            # well as its merged target when retried after an interruption.
            record["installed_sha256"] = sha256(current).hexdigest()
            record.pop("accepted_sha256", None)
    if subscription and not recovering:
        # Orca can synchronize canonical settings into accounts never recorded
        # by the installer. Only matching gateway routes/tokens are adopted.
        for settings in sorted(recovery_settings() - set(originals)):
            if settings.is_symlink() or not settings.is_file():
                continue
            current = settings.read_bytes()
            if b"secure_gateway_subscription" not in current and b"x-securegateway-token" not in current.lower():
                continue
            merged = merge_subscription_settings(settings, current, None, config)
            if merged is not None and merged != current:
                originals[settings] = merged
                manifest["files"][str(settings.resolve())] = {
                    "original_hex": merged.hex(),
                    "installed_sha256": sha256(current).hexdigest(),
                }
        if force_clean and not exists:
            arguments = [sys.executable, "-m", "secure_gateway", "gateway", "ensure", "--config", str(path)]
            startup, expected = startup_registration(arguments)
            if not startup.is_symlink() and startup.is_file() and startup.read_bytes() == expected:
                originals[startup] = None
                manifest["files"][str(startup.resolve())] = {
                    "original_hex": None, "installed_sha256": sha256(expected).hexdigest(),
                }
    if not exists and not originals:
        return False
    # Persist the recovery boundary before touching any settings. A failed or
    # interrupted uninstall may retry files already restored to exact originals,
    # while any other user edits still prevent overwriting them.
    if not recovering:
        # Persist the selected merge outputs as the retry targets. This keeps
        # partial uninstall recovery as strict as the original transaction.
        for settings, original in originals.items():
            manifest["files"][str(settings.resolve())]["original_hex"] = original.hex() if original is not None else None
        manifest["uninstall_started"] = True
        _atomic_json(manifest_path, manifest)
    if invalid_config:
        _LOGGER.warning("invalid_config_uninstall_daemon_not_stopped")
    else:
        stop_gateway(path)
    for settings, original in originals.items():
        if original is None:
            settings.unlink(missing_ok=True)
        else:
            atomic_bytes(settings, original)
    manifest_path.unlink()
    return True
