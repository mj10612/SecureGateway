"""Trusted local CLI with opt-in encrypted session transfer."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from pathlib import Path
import json
import os
import sqlite3
import sys
import time

import click
from secure_gateway import __version__
from secure_gateway.logging_config import configure_logging
from secure_gateway.exceptions import SecureGatewayError
from secure_gateway.evaluation_cli import evaluate
from rich.console import Console
from rich.panel import Panel
from rich.text import Text

from secure_gateway.encrypted_session import load_session, save_session, session_file_lock
from secure_gateway.engine.masking_engine import MaskingEngine
from secure_gateway.models import MaskMode, SurrogateStrategy
from secure_gateway.server import app, engine, vault
from secure_gateway.session import PrivacySession
from secure_gateway.hooks import (
    agent_state_dir,
    configure,
    default_state_dir,
    handle_hook,
    installation_status,
)

if sys.platform == "win32":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
console = Console(legacy_windows=False)


class LiteralArgumentGroup(click.Group):
    """Click group that formats completion tokens literally in help output."""
    def main(self, *args, **kwargs):
        """Handle main."""
        kwargs["windows_expand_args"] = False
        return super().main(*args, **kwargs)

    def invoke(self, ctx):
        """Invoke a command and sanitize gateway failures."""
        try:
            return super().invoke(ctx)
        except SecureGatewayError:
            raise click.ClickException("SecureGateway operation failed.") from None


def _file_options(command):
    command = click.option(
        "--session-file", type=click.Path(dir_okay=False, path_type=Path)
    )(command)
    return click.option(
        "--session-password", envvar="SECURE_GATEWAY_SESSION_PASSWORD", hide_input=True
    )(command)


def _read_input_bytes(stream, limit):
    parts = []
    remaining = limit + 1
    while remaining:
        chunk = stream.read(min(remaining, 64 * 1024))
        if not chunk:
            break
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        chunk = chunk[:remaining]
        parts.append(chunk)
        remaining -= len(chunk)
    return b"".join(parts)


def _text_input(text, input_file, *, max_input_bytes=None):
    limit = engine.max_input_bytes if max_input_bytes is None else max_input_bytes
    if text is not None and input_file is not None:
        raise click.UsageError("Choose text, --input-file, or stdin, not multiple inputs.")
    if text is not None:
        return text
    try:
        if input_file is not None:
            with input_file.open("rb") as stream:
                raw = _read_input_bytes(stream, limit)
        else:
            if sys.stdin.isatty():
                raise click.UsageError("Provide text, --input-file, or UTF-8 stdin.")
            raw = _read_input_bytes(sys.stdin.buffer if hasattr(sys.stdin, "buffer") else sys.stdin, limit)
        if len(raw) > limit:
            raise click.ClickException("Input size limit reached.")
        return raw.decode("utf-8")
    except UnicodeError:
        raise click.ClickException("Input must be valid UTF-8.") from None
    except OSError:
        raise click.ClickException("Could not read the input file.") from None
def _check_strategy(session, strategy):
    if session.strategy != strategy:
        raise ValueError(
            f"Session uses strategy '{session.strategy.value}'; use a new session ID/file to switch to '{strategy.value}'."
        )


@contextmanager
def _session(sid, path, password, mode=None, strategy=None, max_mapping_bytes=None, max_snapshot_bytes=None):
    try:
        session: PrivacySession | None
        with session_file_lock(path) if path else nullcontext():
            if path:
                password = password or click.prompt(
                    "Session file password", hide_input=True
                )
                if path.exists():
                    session = load_session(path, password, sid)
                elif mode is not None:
                    session = PrivacySession(sid, mode, strategy)
                else:
                    raise ValueError("Encrypted session file does not exist.")
            else:
                session = (
                    vault.get_or_create(sid, mode, strategy)
                    if mode is not None
                    else vault.get_session(sid)
                )
            if session is None:
                raise ValueError(
                    f"Session '{sid}' not found. For separate CLI invocations, pass the same --session-file to both mask and unmask."
                )
            if strategy is not None:
                _check_strategy(session, strategy)
            try:
                with session.operation():
                    if max_mapping_bytes is not None:
                        effective = min(session.generator.max_mapping_bytes, max_mapping_bytes)
                        if session.forward_store.mapping_bytes > effective:
                            raise ValueError("Session exceeds mapping byte limit; use a new session.")
                        session.generator.max_mapping_bytes = effective
                    if max_snapshot_bytes is not None:
                        session.max_snapshot_bytes = min(session.max_snapshot_bytes, max_snapshot_bytes)
                    yield session
                    if path:
                        save_session(path, session, password)
            finally:
                if path:
                    session.clear()
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from None


@click.group(cls=LiteralArgumentGroup)
@click.version_option(version=__version__)
def main():
    """SecureGateway: local multilingual masking. Mask BEFORE sending data to a provider."""


@main.command()
@click.option("--transport", type=click.Choice(["stdio"]), default="stdio")
@click.option("--max-sessions", type=click.IntRange(1), default=1000,
              envvar="SECURE_GATEWAY_MAX_SESSIONS")
@click.option("--mapping-limit", type=click.IntRange(1), default=100_000,
              envvar="SECURE_GATEWAY_MAPPING_LIMIT")
@click.option("--input-limit", type=click.IntRange(1), default=16 * 1024 * 1024,
              envvar="SECURE_GATEWAY_INPUT_LIMIT")
@click.option("--max-mapping-bytes", type=click.IntRange(1), default=64 * 1024 * 1024,
              envvar="SECURE_GATEWAY_MAX_MAPPING_BYTES")
@click.option("--max-snapshot-bytes", type=click.IntRange(1, 128 * 1024 * 1024), default=128 * 1024 * 1024,
              envvar="SECURE_GATEWAY_MAX_SNAPSHOT_BYTES")
def serve(transport, max_sessions, mapping_limit, input_limit, max_mapping_bytes, max_snapshot_bytes):
    """Run local MCP utilities. Network transports are disabled without authentication."""
    try:
        vault.max_sessions = max_sessions
        vault.mapping_limit = mapping_limit
        vault.max_mapping_bytes = max_mapping_bytes
        vault.max_snapshot_bytes = max_snapshot_bytes
        engine.max_input_bytes = input_limit
        app.run(transport=transport)
    finally:
        vault.close()


def _hook_options(command):
    command = click.option(
        "--agent", type=click.Choice(["claude", "codex", "antigravity", "agy"]), default="claude"
    )(command)
    command = click.option("--global", "global_scope", is_flag=True)(command)
    return click.option(
        "--state-dir", type=click.Path(path_type=Path), default=default_state_dir
    )(command)


def _hook_settings(global_scope, agent="claude"):
    if agent in {"antigravity", "agy"}:
        return Path.home() / ".gemini" / "config" / "mcp_config.json"
    if agent == "codex":
        home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
        return (home if global_scope else Path.cwd() / ".codex") / "hooks.json"
    return (
        Path.home() / ".claude" / "settings.json"
        if global_scope
        else Path.cwd() / ".claude" / "settings.local.json"
    )


@main.command("init")
@_hook_options
def init_hooks(agent, global_scope, state_dir):
    """Install local agent tool hooks. Prompts/attachments are not intercepted."""
    try:
        if agent in {"antigravity", "agy"}:
            from secure_gateway.antigravity_install import configure_antigravity

            backup = configure_antigravity(_hook_settings(global_scope, agent))
            click.echo("Antigravity stdio MCP registered. Restart agy; run secure-gateway doctor --agent antigravity.")
            click.echo("Scope: MCP utilities only; prompts and inference are not intercepted.")
            if backup:
                click.echo(f"Settings backup: {backup}")
            return
        backup = configure(
            _hook_settings(global_scope, agent),
            agent_state_dir(state_dir, agent),
            install=True,
            agent=agent,
        )
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(
        f"{agent} tool hooks installed. Restart the agent; run secure-gateway doctor --agent {agent}."
    )
    click.echo(
        "Scope: tool text only. Direct prompts, attachments and telemetry are not covered."
    )
    if backup:
        click.echo(f"Settings backup: {backup}")
    if agent == "codex":
        click.echo(
            "Codex: review/trust these hooks using /hooks. Screen restoration is not available."
        )


@main.command("uninstall")
@_hook_options
def uninstall_hooks(agent, global_scope, state_dir):
    """Remove only SecureGateway hooks; preserve other settings and encrypted state."""
    try:
        if agent in {"antigravity", "agy"}:
            from secure_gateway.antigravity_install import configure_antigravity

            configure_antigravity(_hook_settings(global_scope, agent), install=False)
            click.echo("Antigravity SecureGateway registration restored. Restart agy.")
            return
        configure(
            _hook_settings(global_scope, agent),
            agent_state_dir(state_dir, agent),
            install=False,
            agent=agent,
        )
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(
        "SecureGateway hooks removed. Restart the agent. Encrypted state is retained."
    )


@main.command()
@_hook_options
def doctor(agent, global_scope, state_dir):
    """Inspect hook registration. Host-version compatibility needs a real smoke test."""
    try:
        if agent in {"antigravity", "agy"}:
            from secure_gateway.antigravity_install import antigravity_status

            status = antigravity_status(_hook_settings(global_scope, agent))
        else:
            status = installation_status(
                _hook_settings(global_scope, agent),
                agent_state_dir(state_dir, agent),
                agent,
            )
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(json.dumps(status, ensure_ascii=False))
    if not status["ready"]:
        raise click.ClickException("Incomplete hook installation.")


@main.command()
@click.option("--agent", type=click.Choice(["claude", "codex"]), default="claude")
@click.option("--state-dir", type=click.Path(path_type=Path), default=default_state_dir)
@click.option("--session-id", required=True)
def stats(agent, state_dir, session_id):
    """Show local hook session counters, without original values or mappings."""
    from secure_gateway.hooks import HookStore

    try:
        with HookStore(agent_state_dir(state_dir, agent)).session(
            session_id
        ) as session:
            click.echo(session.get_stats().model_dump_json() if session else "{}")
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from None


@main.group("state")
def state():
    """Inspect local encrypted Hook snapshots and retire expired conversations."""


@state.command("status")
@click.option("--agent", type=click.Choice(["claude", "codex"]), default="claude")
@click.option("--state-dir", type=click.Path(path_type=Path), default=default_state_dir)
def state_status(agent, state_dir):
    """Handle state status."""
    from secure_gateway.hooks import HookStore
    click.echo(json.dumps(HookStore(agent_state_dir(state_dir, agent)).snapshot_diagnostics()))


@state.command("gc")
@click.option("--agent", type=click.Choice(["claude", "codex"]), default="claude")
@click.option("--state-dir", type=click.Path(path_type=Path), default=default_state_dir)
@click.option("--apply", "apply_cleanup", is_flag=True,
              help="Retire expired snapshots; default is a read-only preview.")
def state_gc(agent, state_dir, apply_cleanup):
    """Handle state gc."""
    from secure_gateway.hooks import HookStore
    click.echo(json.dumps(HookStore(agent_state_dir(state_dir, agent)).gc(dry_run=not apply_cleanup)))


@main.group("corrections")
def corrections():
    """Preview and explicitly save experimental local protection rules."""


@corrections.command("preview")
@click.option("--project", required=True)
@click.option("--language", type=click.Choice(["en", "ko"]), required=True)
def corrections_preview(project, language):
    """Preview one correction in an isolated experimental session."""
    from secure_gateway import gateway
    from secure_gateway.experiment_profiles import candidate_profile

    term = click.prompt("Phrase to protect", hide_input=True)
    sample = click.prompt("Preview text", hide_input=True)
    policy = {"trusted_project": project, "workspace": project, "language": language,
              "policyrecords": [{"term": term, "project": project, "language": language,
                                 "source": "explicit-local-correction", "expires_at": time.time() + 3600,
                                 "revoked": False}]}
    try:
        with candidate_profile(316, policy):
            masked = gateway.GatewaySession(natural_language=language).mask(sample)
        click.echo("Protected" if term and term in sample and term not in masked else "Not protected")
    except (ValueError, OSError) as exc:
        raise click.ClickException("Correction preview failed: " + type(exc).__name__) from None


@corrections.command("save")
@click.option("--file", "path", type=click.Path(dir_okay=False, path_type=Path), required=True)
@click.option("--project", required=True)
@click.option("--language", type=click.Choice(["en", "ko"]), required=True)
@click.option("--yes", is_flag=True, help="Explicitly save the correction.")
def corrections_save(path, project, language, yes):
    """Encrypt and save one explicitly confirmed local correction."""
    if not yes:
        raise click.ClickException("Explicit confirmation required (--yes).")
    from secure_gateway.experiment_corrections import save_record

    term = click.prompt("Phrase to protect", hide_input=True)
    password = click.prompt("Encryption password", hide_input=True)
    now = time.time()
    record = {"term": term, "project": project, "language": language,
              "source": "explicit-local-correction", "policy_version": 1, "created_at": now,
              "expires_at": now + 30 * 86400, "revoked": False}
    try:
        save_record(path, password, record)
    except (ValueError, OSError) as exc:
        raise click.ClickException("Correction save failed: " + type(exc).__name__) from None
    click.echo("Correction saved")


@main.command(hidden=True)
@click.option("--agent", type=click.Choice(["claude", "codex"]), default="claude")
@click.option("--state-dir", type=click.Path(path_type=Path), required=True)
def hook(agent, state_dir):
    """JSON stdin/stdout entry point invoked by the local agent, never by an MCP model."""
    payload = None
    try:
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8")
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("Expected a hook object.")
        result = handle_hook(payload, state_dir, agent)
        click.echo(json.dumps(result, ensure_ascii=False))
    except (ValueError, OSError, TypeError, AssertionError, RecursionError):
        # Do not echo raw payloads or exception messages containing secret candidates.
        if isinstance(payload, dict) and payload.get("hook_event_name") == "PreToolUse":
            click.echo(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": "SecureGateway restoration failed; check local state.",
                        }
                    }
                )
            )
        elif (
            agent == "codex"
            and isinstance(payload, dict)
            and payload.get("hook_event_name") == "PostToolUse"
        ):
            # Codex can replace a failed transformation with sanitized feedback.
            click.echo(
                json.dumps(
                    {
                        "continue": False,
                        "stopReason": "SecureGateway could not mask this tool result; original output withheld.",
                    }
                )
            )
        else:
            click.echo(
                "SecureGateway hook failed; original host output may be used.", err=True
            )
            raise click.exceptions.Exit(1)


@main.command("exec", context_settings={"ignore_unknown_options": True})
@click.option("--agent", type=click.Choice(["claude", "codex"]), default="claude")
@click.option("--state-dir", type=click.Path(path_type=Path), default=default_state_dir)
@click.option("--session-id", required=True)
@click.option("--timeout", type=click.FloatRange(min=0.01), default=180.0)
@click.option("--max-output-bytes", type=click.IntRange(1), default=16 * 1024 * 1024)
@click.argument("command", nargs=-1, type=click.UNPROCESSED, required=True)
def exec_masked(agent, state_dir, session_id, timeout, max_output_bytes, command):
    """Run executable + arguments locally; return only masked stdout/stderr (no implicit shell)."""
    from secure_gateway.hooks import HookStore
    from secure_gateway.command_capture import capture_command

    store = HookStore(agent_state_dir(state_dir, agent))
    try:
        with store.session(session_id) as session:
            restored = [store.restore(arg, session) for arg in command]
        completed = capture_command(restored, timeout=timeout, max_output_bytes=max_output_bytes)
        with store.session(session_id, create=True) as session:
            if session is None:
                raise ValueError("Session could not be initialized.")
            stdout = store.mask(completed.stdout.decode("utf-8"), session)
            stderr = store.mask(completed.stderr.decode("utf-8"), session)
    except (ValueError, OSError, AssertionError):
        raise click.ClickException(
            "Local execution/masking failed; no raw output was returned."
        ) from None
    click.echo(stdout, nl=False)
    click.echo(stderr, nl=False, err=True)
    raise click.exceptions.Exit(
        completed.returncode
        if completed.returncode >= 0
        else 128 - completed.returncode
    )


@main.command("restore")
@click.option("--agent", type=click.Choice(["claude", "codex"]), default="claude")
@click.option("--state-dir", type=click.Path(path_type=Path), default=default_state_dir)
@click.option("--session-id", required=True)
def restore_hook_text(agent, state_dir, session_id):
    """Restore UTF-8 stdin using a local hook session, for user display only."""
    from secure_gateway.hooks import HookStore

    store = HookStore(agent_state_dir(state_dir, agent))
    try:
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8")
        text = sys.stdin.read()
        with store.session(session_id) as session:
            restored = store.restore(text, session)
    except (ValueError, OSError):
        raise click.ClickException(
            "Local restoration failed; check the session and placeholders."
        ) from None
    click.echo(restored, nl=False)


@main.command()
@click.argument("text", required=False)
@click.option("--input-file", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--session-id", default="cli_session")
@click.option(
    "--mode", type=click.Choice([m.value for m in MaskMode]), default="content_words"
)
@click.option(
    "--strategy",
    type=click.Choice([s.value for s in SurrogateStrategy]),
    default="bracket",
)
@click.option("--language", default="auto", help="Natural language tag (for example en, ko, es, zh-Hant, pt-BR).")
@click.option("--code-language", default="auto")
@click.option("--sql-dialect", type=click.Choice(["standard", "postgresql", "sqlite"]), default="sqlite")
@click.option("--mask-numbers", is_flag=True, help="Mask numbers and dates in text and code (default: preserve; sensitive numbers stay masked).")
@click.option("--max-mapping-bytes", type=click.IntRange(1), default=None,
              help="Lower the session logical mapping byte budget.")
@click.option("--max-snapshot-bytes", type=click.IntRange(1, 128 * 1024 * 1024), default=None,
              help="Lower the encrypted session plaintext snapshot budget.")
@click.option("--common-word", multiple=True, help="Additional ordinary vocabulary for uncommon_words mode.")
@click.option("--sensitive-term", multiple=True)
@click.option("--preserve", multiple=True)
@click.option("--explain", is_flag=True, help="Explain masking offsets as isolated JSON without saving a session.")
@click.option("--json-output", is_flag=True)
@_file_options
def mask(
    text,
    input_file,
    session_id,
    mode,
    strategy,
    language,
    code_language,
    sql_dialect,
    mask_numbers,
    sensitive_term,
    common_word,
    max_mapping_bytes,
    max_snapshot_bytes,
    preserve,
    json_output,
    explain,
    session_file,
    session_password,
):
    """Mask locally; --json-output emits the masked payload without displaying raw input."""
    if explain:
        from secure_gateway.mask_explanation import MAX_EXPLAIN_BYTES, explain_mask
        if session_file is not None or session_password is not None or max_snapshot_bytes is not None:
            raise click.UsageError("--explain uses an isolated session; session file/password/snapshot options are unsupported.")
        text = _text_input(text, input_file, max_input_bytes=MAX_EXPLAIN_BYTES)
        try:
            report = explain_mask(text, mode=mode, strategy=strategy, language=language,
                                  code_language=code_language, sql_dialect=sql_dialect,
                                  mask_numbers=mask_numbers, sensitive_terms=set(sensitive_term),
                                  common_vocabulary=set(common_word), custom_preserve=set(preserve),
                                  max_mapping_bytes=max_mapping_bytes)
        except TimeoutError:
            raise click.ClickException("Explanation deadline exceeded.") from None
        except (ValueError, TypeError, OSError):
            raise click.ClickException("Explanation failed; check input size, language and masking options.") from None
        click.echo(json.dumps(report, ensure_ascii=False, allow_nan=False))
        return
    text = _text_input(text, input_file)
    mask_mode, strat = MaskMode(mode), SurrogateStrategy(strategy)
    with _session(
        session_id, session_file, session_password, mask_mode, strat,
        max_mapping_bytes=max_mapping_bytes, max_snapshot_bytes=max_snapshot_bytes,
    ) as session:
        result = engine.mask_text(
            text,
            session.session_id,
            session.generator,
            session.forward_store,
            session.reverse_store,
            mode=mask_mode,
            language=language,
            code_language=code_language,
            sql_dialect=sql_dialect,
            mask_numbers=mask_numbers,
            sensitive_terms=set(sensitive_term),
            common_vocabulary=set(common_word),
            custom_preserve=set(preserve),
        )
        session.mode = mask_mode
        session.total_mask_calls += 1
    if json_output:
        click.echo(result.model_dump_json())
    else:
        console.print(Panel(Text(text), title="Original Input"))
        console.print(Panel(Text(result.masked_text), title="Masked Output"))
        console.print(f"Masked occurrence ratio: {result.masked_ratio:.1%}")


@main.command()
@click.argument("masked_text", required=False)
@click.option("--restore-input-limit", type=click.IntRange(1), default=16 * 1024 * 1024, show_default=True)
@click.option("--restore-output-limit", type=click.IntRange(1), default=16 * 1024 * 1024, show_default=True)
@click.option("--input-file", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--session-id", default="cli_session")
@click.option(
    "--strategy", type=click.Choice([s.value for s in SurrogateStrategy]), default=None
)
@click.option(
    "--normalize-particles",
    is_flag=True,
    help="Adjust Korean particles in generated responses; off for exact roundtrips.",
)
@click.option("--strict", is_flag=True)
@click.option("--json-output", is_flag=True)
@_file_options
def unmask(
    masked_text,
    restore_input_limit,
    restore_output_limit,
    input_file,
    session_id,
    strategy,
    normalize_particles,
    strict,
    json_output,
    session_file,
    session_password,
):
    """Restore for local display. Never send this output back into the model context."""
    masked_text = _text_input(masked_text, input_file, max_input_bytes=restore_input_limit)
    strat = SurrogateStrategy(strategy) if strategy is not None else None
    with _session(
        session_id, session_file, session_password, strategy=strat
    ) as session:
        restore_engine = MaskingEngine(max_restore_input_bytes=restore_input_limit,
                                       max_restore_output_bytes=restore_output_limit)
        result = restore_engine.unmask(
            masked_text,
            session.session_id,
            session.reverse_store,
            strat or session.strategy,
            normalize_particles,
            strict,
        )
        session.total_unmask_calls += 1
    if json_output:
        click.echo(result.model_dump_json())
    else:
        console.print(Panel(Text(result.unmasked_text), title="Restored Original Text"))
        console.print(
            f"Restored occurrences: {result.restored_occurrences}; unique tokens: {result.restored_unique_tokens}"
        )
        if result.unmatched_surrogates:
            console.print(
                Text(
                    "Unrecognized placeholders: "
                    + ", ".join(result.unmatched_surrogates)
                )
            )


@main.command()
def demo():
    """Show exact local roundtrips using actual allocations, with no invented response IDs."""
    samples = [
        (
            "Patient John Doe received 50mg at St. Jude Hospital.",
            MaskMode.CONTENT_WORDS,
        ),
        (
            "삼성전자가 카카오와 150억원의 보안 인프라를 구축합니다.",
            MaskMode.CONTENT_WORDS,
        ),
        ("def 고객조회(고객번호):\n    return 고객번호 + 50", MaskMode.CODE_AWARE),
    ]
    for i, (text, mode) in enumerate(samples):
        session = vault.create(f"demo_{time.time_ns()}_{i}", mode)
        try:
            masked = engine.mask_text(
                text,
                session.session_id,
                session.generator,
                session.forward_store,
                session.reverse_store,
                mode=mode,
            )
            restored = engine.unmask(
                masked.masked_text, session.session_id, session.reverse_store
            )
            if restored.unmasked_text != text:
                raise click.ClickException(
                    "Demo restoration mismatch: roundtrip text does not match original."
                )
            console.print(Panel(Text(masked.masked_text), title="Masked payload"))
            console.print(
                Panel(Text(restored.unmasked_text), title="Local restoration")
            )
        finally:
            vault.clear_session(session.session_id)


@main.command()
def benchmark():
    """Measure this machine's throughput; masking ratio is not a privacy guarantee."""
    text = "The engineers at Microsoft protect patient records with SecureGateway. " * 50
    session = vault.create(f"bench_{time.time_ns()}")
    try:
        started = time.perf_counter()
        masked = engine.mask_text(
            text,
            session.session_id,
            session.generator,
            session.forward_store,
            session.reverse_store,
        )
        elapsed = time.perf_counter() - started
        restored = engine.unmask(
            masked.masked_text, session.session_id, session.reverse_store
        )
        console.print(
            f"Benchmark Results: {len(text.split()) / max(elapsed, 0.0001):,.0f} words/sec"
        )
        console.print(
            "100.0% (Zero Divergence)"
            if restored.unmasked_text == text
            else "Discrepancy Detected"
        )
    finally:
        vault.clear_session(session.session_id)


@main.group()
def gateway():
    """Automatic masking/restoration using existing CLI subscription logins."""


@gateway.command("model-install")
@click.option("--directory", type=click.Path(path_type=Path))
def gateway_model_install(directory):
    """Download the optional pinned CPU context model (about 136 MB)."""
    from secure_gateway.context_assets import default_model_directory, install_model
    path = (directory or default_model_directory()).resolve()
    try:
        install_model(path)
    except (ValueError, OSError):
        raise click.ClickException("Context model installation failed. Check the directory and network, then retry.") from None
    click.echo("Verified local context model. Install secure-gateway[context], then set this gateway JSON option and restart:")
    click.echo(json.dumps({"context_model_path": str(path)}, ensure_ascii=False))


@gateway.command("model-remove")
@click.option("--directory", type=click.Path(path_type=Path))
def gateway_model_remove(directory):
    """Remove unchanged downloaded model files; preserve other user files."""
    from secure_gateway.context_assets import default_model_directory, remove_model
    try:
        remove_model((directory or default_model_directory()).resolve())
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from None
    click.echo("Model data removed. Remove context_model_path from gateway JSON and restart to disable the helper.")


@gateway.command("install")
@click.option("--agent", type=click.Choice(["claude", "codex", "both"]), default="both")
@click.option("--config", type=click.Path(path_type=Path))
@click.option("--port", type=click.IntRange(1024, 65535), default=38117)
def gateway_install(agent, config, port):
    """One-time user-wide setup. Keeps auth caches; installs automatic startup."""
    from secure_gateway.gateway_install import (
        default_config,
        install_gateway,
    )

    path = config or default_config()
    try:
        changed = install_gateway(path, agent, port, start=True)
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(
        "Subscription gateway configured with user-login auto-start. Restart your CLI; no agent hooks were installed."
    )
    for file in changed:
        click.echo(str(file))


@gateway.command("ensure", hidden=True)
@click.option("--config", type=click.Path(path_type=Path), required=True)
def gateway_ensure(config):
    """Handle gateway ensure."""
    from secure_gateway.gateway_install import ensure_gateway

    try:
        ensure_gateway(config)
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from None


def _feature_options(function):
    """Shared feature flags (#354); defaults are SETTING_DEFAULTS (2.17.0)."""
    function = click.option("--features-off", is_flag=True,
                            help="Disable every masking feature (including default-on ones) regardless of "
                                 "config or environment; restores the 2.15 masking path.")(function)
    return click.option("--feature", "feature_flags", multiple=True, metavar="NAME=on|off",
                        help="Enable or disable one masking feature for this run (repeatable).")(function)


def _resolve_features(settings, feature_flags, features_off):
    from secure_gateway.gateway_features import FEATURES, _parse_bool, resolve_settings

    cli = {}
    for item in feature_flags:
        name, separator, value = item.partition("=")
        if not separator or name not in FEATURES:
            raise ValueError("Use --feature NAME=on|off with a known feature name.")
        cli[name] = _parse_bool(value, name)
    return resolve_settings(settings, cli=cli, all_off=features_off)


@gateway.command("features")
@click.option("--config", type=click.Path(path_type=Path))
@_feature_options
def gateway_features(config, feature_flags, features_off):
    """Show masking feature defaults, sources and the state the next start would use."""
    from secure_gateway.gateway_install import default_config, load_config

    try:
        settings = load_config(config or default_config())
        _, report = _resolve_features(settings, feature_flags, features_off)
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(json.dumps({"configured": report, "change_requires": "gateway restart",
                           "running": "see gateway diagnostics"}))


@gateway.command("run")
@click.option("--config", type=click.Path(path_type=Path))
@click.option("--mapping-limit", type=click.IntRange(1), default=None)
@click.option("--mask-numbers/--preserve-numbers", default=None, help="Number policy for text and code; defaults to preserving numbers and dates.")
@_feature_options
def gateway_run(config, mapping_limit, mask_numbers, feature_flags, features_off):
    """Run the subscription gateway in the foreground (normally auto-started)."""
    from secure_gateway.gateway import PrivacyGateway, diagnostic_logging
    from secure_gateway.gateway_install import default_config, load_config, runtime_directory

    try:
        settings = load_config(config or default_config())
        if settings.get("mode", "subscription") != "subscription":
            raise ValueError("Use gateway api-run for API configuration.")
        state = runtime_directory((config or default_config()).resolve()) / "sessions"
        features, feature_report = _resolve_features(settings, feature_flags, features_off)
        with PrivacyGateway(
            ("127.0.0.1", settings["port"]),
            settings["token"],
            state_dir=state,
            audit_path=state.parent / "logs.sqlite3",
            mapping_limit=mapping_limit or settings.get("mapping_limit", 100_000),
            mask_numbers=settings.get("mask_numbers", False) if mask_numbers is None else mask_numbers,
            max_mapping_bytes=settings.get("max_mapping_bytes", 64 * 1024 * 1024),
            max_snapshot_bytes=settings.get("max_snapshot_bytes", 128 * 1024 * 1024),
            max_restore_input_bytes=settings.get("max_restore_input_bytes", 16 * 1024 * 1024),
            max_restore_output_bytes=settings.get("max_restore_output_bytes", 16 * 1024 * 1024),
            audit_max_records=settings.get("audit_max_records", 100_000),
            audit_max_age_days=settings.get("audit_max_age_days"),
            natural_language=settings.get("natural_language", "auto"),
            prose_mode=settings.get("prose_mode", "content_words"),
            common_words=settings.get("common_words", []),
            context_model_path=settings.get("context_model_path"),
            sql_dialect=settings.get("sql_dialect", "sqlite"),
            max_active_requests=settings.get("max_active_requests", 32),
            max_provider_requests=settings.get("max_provider_requests", 8),
            features=features,
            feature_report=feature_report,
        ) as server:
            # Only this dedicated CLI process can safely self-terminate.
            main_spec = getattr(sys.modules.get("__main__"), "__spec__", None)
            command_name = Path(sys.argv[0]).name.casefold()
            server._allow_forced_exit = sys.argv[1:3] == ["gateway", "run"] and (
                getattr(main_spec, "name", None) == "secure_gateway.__main__"
                or command_name in {"secure-gateway", "secure-gateway.exe", "secure-gateway-script.py"}
            )
            configure_logging()
            with diagnostic_logging():
                server.serve_forever()
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from None


@gateway.command("audit-gc")
@click.option("--config", type=click.Path(path_type=Path))
@click.option("--apply", "apply_cleanup", is_flag=True, help="Delete completed candidates; default is dry-run.")
@click.option("--recover-incomplete", is_flag=True, help="Inspect interrupted requests from terminated gateway owners; --apply recovers them.")
@click.option("--include-legacy-incomplete", is_flag=True, help="With --recover-incomplete, include ownerless records after stopping older gateway processes.")
@click.option("--cleanup-owners", is_flag=True, help="Inspect unlocked, unreferenced owner UUID files; --apply removes them.")
def gateway_audit_gc(config, apply_cleanup, recover_incomplete, include_legacy_incomplete, cleanup_owners):
    """Inspect or apply local audit retention without exposing log contents."""
    from secure_gateway.gateway_install import default_config, load_config, runtime_directory
    from secure_gateway.gateway_audit import AuditStore
    path = config or default_config()
    try:
        if include_legacy_incomplete and not recover_incomplete:
            raise ValueError("--include-legacy-incomplete requires --recover-incomplete.")
        settings = load_config(path)
        store = AuditStore(runtime_directory(path.resolve()) / "logs.sqlite3",
                           max_records=settings.get("audit_max_records", 100_000),
                           max_age_days=settings.get("audit_max_age_days"), read_only=not apply_cleanup)
        try:
            recovery = store.recover_incomplete(apply=apply_cleanup, include_legacy=include_legacy_incomplete) if recover_incomplete else None
            result = store.retention(apply=apply_cleanup)
            if recovery is not None:
                result["recovery"] = recovery
            if cleanup_owners:
                result["owners"] = store.cleanup_owners(apply=apply_cleanup)
            click.echo(json.dumps(result))
        finally:
            store.close()
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from None


@gateway.command("audit-export")
@click.option("--config", type=click.Path(path_type=Path))
@click.option("--since", required=True, help="ISO timestamp including timezone.")
@click.option("--until", required=True, help="ISO timestamp including timezone; at most 31 days after --since.")
@click.option("--output", required=True, type=click.Path(dir_okay=False, path_type=Path))
@click.option("--agent")
@click.option("--provider")
@click.option("--subscription")
@click.option("--account-ref")
@click.option("--credential-ref")
@click.option("--result", type=click.Choice(["success", "error", "incomplete", "interrupted"]))
@click.option("--max-rows", type=click.IntRange(1, 1_000_000), default=100_000, show_default=True)
@click.option("--max-bytes", type=click.IntRange(1, 1024**3), default=64 * 1024**2, show_default=True)
def gateway_audit_export(config, since, until, output, agent, provider, subscription,
                         account_ref, credential_ref, result, max_rows, max_bytes):
    """Export metadata from a stopped or running gateway without starting it.

    Writes one bounded JSON file atomically; existing files are never replaced.
    Errors before publication leave no output file.
    """
    import tempfile
    from secure_gateway.gateway_install import default_config, load_config, runtime_directory
    from secure_gateway.gateway_audit import AuditStore
    from secure_gateway.gateway_admin import validate_export_dates

    temporary = None
    store = None
    try:
        filters = {key: value for key, value in {
            "since": since, "until": until, "agent": agent, "provider": provider,
            "subscription": subscription, "account_ref": account_ref,
            "credential_ref": credential_ref, "result": result,
        }.items() if value is not None}
        if any(len(value) > 2048 for value in filters.values()):
            raise ValueError("Export filter too long.")
        validate_export_dates(filters)
        path = config or default_config()
        load_config(path)
        if output.exists() or output.is_symlink():
            raise ValueError("Output already exists; choose a new file.")
        database = runtime_directory(path.resolve()) / "logs.sqlite3"
        if not database.is_file():
            raise ValueError("Audit database does not exist.")
        store = AuditStore(database, read_only=True)
        fd, name = tempfile.mkstemp(prefix=".securegateway-export-", suffix=".tmp", dir=output.parent)
        temporary = Path(name)
        count = written = 0
        with os.fdopen(fd, "wb") as handle:
            def write(data):
                nonlocal written
                encoded = data.encode("utf-8")
                if written + len(encoded) > max_bytes:
                    raise ValueError("Export exceeds --max-bytes; narrow the date range or increase the limit.")
                handle.write(encoded)
                written += len(encoded)

            write('{"rows":[')
            cursor = None
            while True:
                page = store.export_metadata(filters, cursor=cursor)
                for row in page["rows"]:
                    if count == max_rows:
                        raise ValueError("Export exceeds --max-rows; narrow the date range or increase the limit.")
                    write(("," if count else "") + json.dumps(row, ensure_ascii=False, allow_nan=False))
                    count += 1
                cursor = page["next_cursor"]
                if cursor is None:
                    break
            write('],"count":' + str(count) + '}\n')
            handle.flush()
            os.fsync(handle.fileno())
        # Link publishes a complete file exclusively, including against races.
        os.link(temporary, output)
        click.echo(json.dumps({"output": str(output), "count": count, "bytes": written}))
    except (ValueError, OverflowError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from None
    finally:
        if store is not None:
            store.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@gateway.command("admin")
@click.option("--config", type=click.Path(path_type=Path))
@click.option("--no-open", is_flag=True, help="Print the local URL without opening a browser.")
def gateway_admin(config, no_open):
    """Open the local processing-log dashboard. Sign in with the config token."""
    from secure_gateway.gateway_install import default_config, healthy, load_config

    path = config or default_config()
    try:
        settings = load_config(path)
        if not healthy(settings):
            raise ValueError("Start the gateway before opening the admin dashboard.")
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from None
    url = f"http://127.0.0.1:{settings['port']}/admin"
    click.echo(url)
    click.echo(f"Sign in with the token from {path.resolve()} (never put it in the URL).")
    if not no_open:
        click.launch(url)


@gateway.command("uninstall")
@click.option("--config", type=click.Path(path_type=Path))
@click.option("--force-clean", is_flag=True, help="Remove recognizable gateway settings even without an installation record.")
def gateway_uninstall(config, force_clean):
    """Remove gateway settings while preserving subsequent host edits."""
    from secure_gateway.gateway_install import default_config, uninstall_gateway

    try:
        changed = uninstall_gateway(config or default_config(), force_clean=force_clean)
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from None
    click.echo("Gateway settings removed; unrelated host edits preserved. Restart the CLI." if changed else "No active gateway installation found.")
    if force_clean and changed:
        click.echo("Settings without backups were cleaned by ownership; unknown previous values could not be restored.")


@gateway.command("status")
@click.option("--config", type=click.Path(path_type=Path))
def gateway_status(config):
    """Check the authenticated local gateway without contacting a provider."""
    from secure_gateway.gateway_install import (
        changed_installation_files, default_config, healthy, load_config,
    )

    try:
        path = config or default_config()
        ready = healthy(load_config(path))
        changed = changed_installation_files(path) if ready else None
    except (ValueError, OSError):
        ready = False
    if not ready:
        click.echo("Subscription gateway stopped or unconfigured")
        raise click.exceptions.Exit(1)
    if changed:
        click.echo("Gateway running, but installed settings changed or are missing; agent routing is unverified.")
        for name in changed:
            click.echo(name)
        raise click.exceptions.Exit(1)
    click.echo(
        "Subscription gateway ready; installed settings verified. Restart existing agent sessions to apply routing."
        if changed is not None
        else "Gateway running; no installation record available to verify agent routing."
    )
    click.echo("Server health does not prove inference requests are using the gateway.")


@gateway.command("reset")
@click.option("--config", type=click.Path(path_type=Path))
@click.option(
    "--agent", type=click.Choice(["claude", "codex", "xai", "all"]), default="all"
)
def gateway_reset(config, agent):
    """Clear idle provider mappings. Start a new conversation after reset."""
    import urllib.request
    from secure_gateway.gateway_install import default_config, load_config
    from secure_gateway.gateway import NoRedirect

    try:
        settings = load_config(config or default_config())
        request = urllib.request.Request(
            f"http://127.0.0.1:{settings['port']}/reset",
            data=json.dumps({"agent": agent}).encode(),
            headers={
                "X-SecureGateway-Token": settings["token"],
                "Content-Type": "application/json",
            },
        )
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )
        with opener.open(request, timeout=10) as response:
            if response.status != 200:
                raise ValueError("Reset was refused.")
    except (ValueError, OSError):
        raise click.ClickException(
            "Reset failed; check configuration and wait for active requests to finish."
        ) from None
    click.echo("Mappings cleared. Start a new conversation before continuing.")


@gateway.command("diagnostics")
@click.option("--config", type=click.Path(path_type=Path))
def gateway_diagnostics(config):
    """Show authenticated aggregate usage and lifetimes without private mappings."""
    import urllib.request
    from secure_gateway.gateway_install import default_config, load_config
    from secure_gateway.gateway import NoRedirect
    try:
        settings = load_config(config or default_config())
        request = urllib.request.Request(
            f"http://127.0.0.1:{settings['port']}/admin/api/sessions",
            headers={"X-SecureGateway-Token": settings["token"]},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=5) as response:
            result = json.loads(response.read(64 * 1024))
    except (ValueError, OSError):
        raise click.ClickException("Gateway diagnostics unavailable.") from None
    click.echo(json.dumps(result))


@gateway.command("stop")
@click.option("--config", type=click.Path(path_type=Path))
def gateway_stop(config):
    """Stop the local daemon and release mappings; login startup can restart it."""
    from secure_gateway.gateway_install import default_config, stop_gateway

    try:
        changed = stop_gateway(config or default_config())
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from None
    click.echo("Gateway stopped." if changed else "No active gateway installation found.")


@gateway.command("api-install")
@click.option("--provider", type=click.Choice(["xai"]), required=True)
@click.option("--model", required=True, help="xAI model ID; API charges apply.")
@click.option("--config", type=click.Path(path_type=Path))
@click.option("--grok-home", type=click.Path(file_okay=False, path_type=Path))
@click.option("--port", type=click.IntRange(1024, 65535), default=38118)
def gateway_api_install(provider, model, config, grok_home, port):
    """Opt into separately billed xAI API mode and add a Grok custom model."""
    from secure_gateway.xai_install import default_api_config, install_api

    try:
        install_api(config or default_api_config(), model, port, grok_home)
    except (ValueError, OSError, TypeError) as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(
        "xAI API mode configured. API charges apply; browser subscription login is not used."
    )
    click.echo(
        "Run gateway api-run, then select grok -m secure_gateway_xai with XAI_API_KEY in its environment."
    )


@gateway.command("api-run")
@click.option("--config", type=click.Path(path_type=Path))
@click.option("--mask-numbers/--preserve-numbers", default=None, help="Number policy for text and code; defaults to preserving numbers and dates.")
@_feature_options
def gateway_api_run(config, mask_numbers, feature_flags, features_off):
    """Run the isolated xAI API gateway in the foreground; Ctrl+C stops it."""
    from secure_gateway.gateway import API_UPSTREAMS, PrivacyGateway, diagnostic_logging
    from secure_gateway.gateway_install import runtime_directory
    from secure_gateway.xai_install import default_api_config, load_api_config

    path = config or default_api_config()
    try:
        settings = load_api_config(path)
        features, feature_report = _resolve_features(settings, feature_flags, features_off)
        with PrivacyGateway(
            ("127.0.0.1", settings["port"]),
            settings["token"],
            upstreams={},
            api_upstreams={"xai": API_UPSTREAMS["xai"]},
            mapping_limit=settings.get("mapping_limit", 100_000),
            mask_numbers=settings.get("mask_numbers", False) if mask_numbers is None else mask_numbers,
            max_mapping_bytes=settings.get("max_mapping_bytes", 64 * 1024 * 1024),
            max_snapshot_bytes=settings.get("max_snapshot_bytes", 128 * 1024 * 1024),
            max_restore_input_bytes=settings.get("max_restore_input_bytes", 16 * 1024 * 1024),
            max_restore_output_bytes=settings.get("max_restore_output_bytes", 16 * 1024 * 1024),
            audit_max_records=settings.get("audit_max_records", 100_000),
            audit_max_age_days=settings.get("audit_max_age_days"),
            natural_language=settings.get("natural_language", "auto"),
            prose_mode=settings.get("prose_mode", "content_words"),
            common_words=settings.get("common_words", []),
            context_model_path=settings.get("context_model_path"),
            sql_dialect=settings.get("sql_dialect", "sqlite"),
            max_active_requests=settings.get("max_active_requests", 32),
            max_provider_requests=settings.get("max_provider_requests", 8),
            state_dir=runtime_directory(path.resolve()) / "sessions",
            audit_path=runtime_directory(path.resolve()) / "logs.sqlite3",
            features=features,
            feature_report=feature_report,
        ) as server:
            configure_logging()
            with diagnostic_logging():
                server.serve_forever()
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from None


@gateway.command("api-uninstall")
@click.option("--config", type=click.Path(path_type=Path))
def gateway_api_uninstall(config):
    """Stop API mode and restore the backed-up Grok settings, preserving logins."""
    from secure_gateway.gateway_install import installation_path, uninstall_gateway
    from secure_gateway.xai_install import default_api_config, load_api_config

    try:
        path = (config or default_api_config()).resolve()
        has_config = path.exists()
        valid_config = has_config
        if not has_config and not installation_path(path).exists():
            click.echo("No active gateway installation found.")
            return
        if has_config:
            try:
                load_api_config(path)
            except (ValueError, OSError, UnicodeError):
                if not installation_path(path).exists():
                    raise
                valid_config = False
        changed = uninstall_gateway(path)
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from None
    if not changed:
        click.echo("No active gateway installation found.")
    elif valid_config:
        click.echo("Grok settings restored. API gateway stopped.")
    else:
        click.echo("Grok settings restored. Configuration is missing or invalid; stop any remaining API gateway manually.")


main.add_command(evaluate)


if __name__ == "__main__":
    main()
