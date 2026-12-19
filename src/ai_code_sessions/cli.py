import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import click
from click_default_group import DefaultGroup
import httpx
import questionary

from .core import (
    CSS,
    JS,
    _JSONL_IO_LOCK,
    _append_jsonl,
    _append_log_line,
    _backfill_log_path,
    _build_changelog_digest,
    _choose_copied_jsonl_for_session_dir,
    _claude_session_times,
    _canonicalize_iso8601_utc,
    _codex_rollout_session_times,
    _changelog_paths,
    _collect_repo_sessions,
    _config_get,
    _derive_label_from_session_dir,
    _detect_actor,
    _discover_native_sessions,
    _ensure_gitignore_ignores,
    _entry_transcript_source_jsonl,
    _env_first,
    _env_truthy,
    _format_changelog_entries,
    _format_local_dt,
    _find_existing_entry_by_run_id,
    _generate_and_append_changelog_entry,
    _git_toplevel,
    _is_sync_owned_changelog_entry,
    _load_changelog_entries,
    _global_config_path,
    _group_native_sync_duplicates_for_repair,
    _group_subagent_sync_rows_for_repair,
    _legacy_ctx_metadata,
    _load_config,
    _maybe_copy_native_jsonl_into_legacy_session_dir,
    _hermes_candidates_from_export,
    _native_session_candidate_from_source,
    _now_iso8601,
    _packaged_skill_path,
    _preview_changelog_append_status,
    _read_jsonl_objects,
    _read_last_jsonl_object,
    _render_config_toml,
    _repo_config_path,
    _resolve_changelog_since_ref,
    _resolve_native_session_project,
    _run_codex_changelog_evaluator,
    _sanitize_changelog_text,
    _slugify_actor,
    _validate_changelog_entry,
    configure_logging,
    create_gist,
    fetch_session,
    fetch_sessions,
    fetch_url_to_tempfile,
    find_all_sessions,
    find_best_source_file,
    find_local_sessions,
    filter_sessions_by_repo,
    format_session_for_display,
    enrich_sessions_with_repos,
    generate_batch_html,
    generate_html,
    generate_html_from_session_data,
    get_template,
    inject_gist_preview_js,
    is_url,
    prepare_output_dir,
    resolve_config_with_provenance,
    resolve_credentials,
)


@click.group(cls=DefaultGroup, default="local", default_if_no_args=True)
@click.version_option(None, "--version", package_name="ai-code-sessions")
@click.option(
    "-v",
    "--verbose",
    count=True,
    help="Increase log verbosity (repeatable).",
)
@click.option(
    "--log-file",
    type=click.Path(),
    help="Write logs to a file (or set AI_CODE_SESSIONS_LOG_DIR).",
)
def cli(verbose, log_file):
    """Convert Codex and Claude Code session logs to mobile-friendly HTML pages."""
    log_path = Path(log_file) if log_file else None
    if log_path is None:
        log_dir = os.environ.get("AI_CODE_SESSIONS_LOG_DIR")
        if log_dir:
            log_path = Path(log_dir) / "ai-code-sessions.log"
    configure_logging(verbosity=verbose, log_file=log_path)


def _setup_tool_command(*, tool: str, cfg: dict) -> str:
    if tool == "codex":
        cfg_cmd = _config_get(cfg, "ctx.codex_cmd")
        cfg_value = cfg_cmd.strip() if isinstance(cfg_cmd, str) else ""
        return os.environ.get("CTX_CODEX_CMD") or cfg_value or "codex"
    cfg_cmd = _config_get(cfg, "ctx.claude_cmd")
    cfg_value = cfg_cmd.strip() if isinstance(cfg_cmd, str) else ""
    return os.environ.get("CTX_CLAUDE_CMD") or cfg_value or "claude"


def _default_setup_wrapped_cli_choice(cfg: dict) -> str:
    codex_cmd = _setup_tool_command(tool="codex", cfg=cfg)
    claude_cmd = _setup_tool_command(tool="claude", cfg=cfg)
    has_codex = shutil.which(codex_cmd) is not None
    has_claude = shutil.which(claude_cmd) is not None
    if has_codex and has_claude:
        return "both"
    if has_claude:
        return "claude"
    return "codex"


def _expanded_setup_wrapped_tools(choice: str) -> tuple[str, ...]:
    normalized = (choice or "").strip().lower()
    if normalized == "both":
        return ("codex", "claude")
    if normalized in {"codex", "claude"}:
        return (normalized,)
    raise click.ClickException(f"Unsupported wrapped CLI choice: {choice!r}")


def _probe_cli_command(command: str) -> tuple[bool, str]:
    resolved = shutil.which(command)
    if not resolved:
        return False, f"{command!r} not found on PATH"
    for flag in ("--version", "--help"):
        try:
            proc = subprocess.run(
                [resolved, flag],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            last_error = str(exc)
            continue
        if proc.returncode == 0:
            return True, resolved
        last_error = proc.stderr.strip() or proc.stdout.strip() or f"non-zero exit for {flag}"
    return False, f"{resolved} found but did not respond cleanly ({last_error})"


def _setup_status(level: str, subject: str, detail: str) -> dict[str, str]:
    return {"level": level, "subject": subject, "detail": detail}


def _powershell_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _collect_setup_preflight_results(
    *,
    cfg: dict,
    root: Path,
    wrapped_tools: tuple[str, ...],
    changelog_enabled: bool,
    evaluator: str | None,
    actor: str,
    write_repo: bool,
) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []

    if write_repo:
        if root.exists() and root.is_dir():
            results.append(_setup_status("PASS", "repo root", f"using {root}"))
        else:
            results.append(_setup_status("FAIL", "repo root", f"{root} does not exist or is not a directory"))

    tools_to_check = list(wrapped_tools)
    if changelog_enabled and evaluator and evaluator not in tools_to_check:
        tools_to_check.append(evaluator)

    for tool in ("codex", "claude"):
        if tool not in tools_to_check:
            continue
        command = _setup_tool_command(tool=tool, cfg=cfg)
        ok, detail = _probe_cli_command(command)
        label = f"{tool} CLI"
        if ok:
            results.append(_setup_status("PASS", label, f"available at {detail}"))
        else:
            results.append(_setup_status("FAIL", label, f"{detail}. This blocks the selected setup workflow."))

    actor = (
        actor.strip()
        or _config_get(cfg, "changelog.actor")
        or os.environ.get("CTX_ACTOR")
        or _detect_actor(project_root=root)
    )
    if changelog_enabled:
        if actor:
            results.append(_setup_status("PASS", "changelog actor", f"resolved to {actor}"))
        else:
            results.append(
                _setup_status("WARN", "changelog actor", "not auto-detected; you will need to provide it manually")
            )

    tool_requirements = {
        "jq": "packaged changelog skill helper scripts will be limited without jq",
        "rg": "packaged changelog skill helper scripts will be limited without rg",
        "fd": "optional helper for faster changelog file discovery",
        "gh": "optional helper for gist-related workflows",
    }
    for tool_name in ("jq", "rg", "fd", "gh"):
        resolved = shutil.which(tool_name)
        if resolved:
            results.append(_setup_status("PASS", tool_name, f"available at {resolved}"))
            continue

        detail = tool_requirements[tool_name]
        results.append(_setup_status("WARN", tool_name, f"missing; {detail}"))

    return results


def _print_setup_preflight(results: list[dict[str, str]]) -> None:
    click.echo("")
    click.echo("Readiness Summary")
    for result in results:
        click.echo(f"{result['level']} {result['subject']}: {result['detail']}")


def _setup_install_targets(
    *, root: Path, wrapped_tools: tuple[str, ...], evaluator: str | None
) -> list[tuple[str, Path]]:
    targets: list[tuple[str, Path]] = []
    tools = list(wrapped_tools)
    if evaluator and evaluator not in tools:
        tools.append(evaluator)

    for tool in tools:
        if tool == "codex":
            targets.extend(
                [
                    ("user-wide Codex", Path.home() / ".codex" / "skills" / "changelog"),
                    ("project-local Codex", root / ".codex" / "skills" / "changelog"),
                ]
            )
        elif tool == "claude":
            targets.extend(
                [
                    ("user-wide Claude", Path.home() / ".claude" / "skills" / "changelog"),
                    ("project-local Claude", root / ".claude" / "skills" / "changelog"),
                ]
            )
    return targets


def _print_setup_skill_install_guidance(
    *,
    skill_path: Path,
    root: Path,
    wrapped_tools: tuple[str, ...],
    evaluator: str | None,
) -> None:
    click.echo("")
    is_windows = sys.platform.startswith("win")
    click.echo("Manual skill install (PowerShell)" if is_windows else "Manual skill install (POSIX shell)")
    click.echo(f"Packaged changelog skill: {skill_path}")
    if is_windows:
        click.echo(
            "Note: prime-session.sh is a POSIX shell helper. Use a POSIX shell environment if you want to run it."
        )

    for label, destination in _setup_install_targets(root=root, wrapped_tools=wrapped_tools, evaluator=evaluator):
        click.echo("")
        click.echo(label)
        if is_windows:
            source_dir = _powershell_quote(str(skill_path))
            target_dir = _powershell_quote(str(destination))
            skill_file = _powershell_quote(str(destination / "SKILL.md"))
            click.echo(f"  New-Item -ItemType Directory -Force -Path {target_dir} | Out-Null")
            click.echo(f"  Copy-Item -Recurse -Force (Join-Path {source_dir} '*') {target_dir}")
            click.echo(f"  Test-Path {skill_file}")
        else:
            src = shlex.quote(str(skill_path))
            target = shlex.quote(str(destination))
            click.echo(f"  mkdir -p {target}")
            click.echo(f"  cp -R {src}/. {target}")
            click.echo(f"  test -f {target}/SKILL.md")


@cli.command("setup")
@click.option(
    "--project-root",
    help="Target git repo root to write per-repo config (defaults to git toplevel of CWD).",
)
@click.option(
    "--global/--no-global",
    "write_global",
    default=True,
    help="Write a global config file for this user.",
)
@click.option(
    "--repo/--no-repo",
    "write_repo",
    default=True,
    help="Write a per-repo config file inside the target project root.",
)
@click.option("--force", is_flag=True, help="Overwrite existing config files.")
def setup_cmd(project_root, write_global, write_repo, force):
    """Interactive onboarding wizard for config, checks, and manual skill install guidance."""
    root = Path(project_root).resolve() if project_root else (_git_toplevel(Path.cwd()) or Path.cwd().resolve())

    global_path = _global_config_path()
    repo_path = _repo_config_path(root)

    existing_cfg = _load_config(project_root=root)
    default_actor = (
        _config_get(existing_cfg, "changelog.actor") or os.environ.get("CTX_ACTOR") or _detect_actor(project_root=root)
    )
    default_tz = _config_get(existing_cfg, "ctx.tz") or os.environ.get("CTX_TZ") or "America/Los_Angeles"
    default_changelog_enabled = bool(_config_get(existing_cfg, "changelog.enabled", False))
    default_evaluator = (
        _config_get(existing_cfg, "changelog.evaluator") or os.environ.get("CTX_CHANGELOG_EVALUATOR") or "codex"
    )
    default_model = _config_get(existing_cfg, "changelog.model") or ""
    default_claude_tokens = _config_get(existing_cfg, "changelog.claude_thinking_tokens") or 8192
    default_wrapped_choice = _default_setup_wrapped_cli_choice(existing_cfg)

    click.echo("ai-code-sessions setup")
    click.echo(
        "This onboarding flow configures ais ctx, changelog evaluation, readiness checks, and manual skill installation guidance."
    )

    wrapped_choice = questionary.select(
        "Which CLI(s) should ais ctx wrap?",
        choices=["codex", "claude", "both"],
        default=default_wrapped_choice,
    ).ask()
    if wrapped_choice is None:
        return
    wrapped_tools = _expanded_setup_wrapped_tools(wrapped_choice)

    changelog_enabled = questionary.confirm(
        "Enable changelog generation by default?",
        default=default_changelog_enabled,
    ).ask()
    if changelog_enabled is None:
        return

    evaluator = None
    model = None
    claude_tokens = None
    if changelog_enabled:
        evaluator = questionary.select(
            "Which evaluator should be used for changelog generation?",
            choices=["codex", "claude"],
            default=default_evaluator,
        ).ask()
        if evaluator is None:
            return
        evaluator = evaluator.strip().lower()
        model = questionary.text(
            "Optional model override; leave blank for the CLI default:",
            default=default_model,
        ).ask()
        if model is None:
            return
        model = model.strip() or None
        if evaluator == "claude":
            raw = questionary.text(
                "Optional Claude thinking token budget (default: 8192):",
                default=str(default_claude_tokens),
            ).ask()
            if raw is None:
                return
            raw = raw.strip()
            if raw:
                try:
                    claude_tokens = int(raw)
                except ValueError:
                    raise click.ClickException("Claude thinking tokens must be an integer")
                if claude_tokens <= 0:
                    raise click.ClickException("Claude thinking tokens must be a positive integer")

    actor = questionary.text("Changelog actor (e.g. GitHub username):", default=str(default_actor)).ask()
    if actor is None:
        return

    tz = questionary.text("Time zone for session folder names (IANA TZ):", default=str(default_tz)).ask()
    if tz is None:
        return

    ctx = click.get_current_context()
    if ctx.get_parameter_source("write_global") == click.core.ParameterSource.DEFAULT:
        write_global_choice = questionary.confirm(
            "Write a global config file for this user?",
            default=bool(write_global),
        ).ask()
        if write_global_choice is None:
            return
        write_global = bool(write_global_choice)

    if ctx.get_parameter_source("write_repo") == click.core.ParameterSource.DEFAULT:
        write_repo_choice = questionary.confirm(
            "Write a repo config file inside this project?",
            default=bool(write_repo),
        ).ask()
        if write_repo_choice is None:
            return
        write_repo = bool(write_repo_choice)

    commit_changelog = questionary.confirm(
        "Do you want .changelog entries to be committable in this repo?",
        default=False,
    ).ask()
    if commit_changelog is None:
        return

    cfg_out: dict = {
        "ctx": {"tz": tz},
        "changelog": {"enabled": bool(changelog_enabled), "actor": actor},
    }
    if changelog_enabled:
        cfg_out["changelog"]["evaluator"] = evaluator
        if model:
            cfg_out["changelog"]["model"] = model
        if claude_tokens:
            cfg_out["changelog"]["claude_thinking_tokens"] = claude_tokens

    preflight_results = _collect_setup_preflight_results(
        cfg=existing_cfg,
        root=root,
        wrapped_tools=wrapped_tools,
        changelog_enabled=bool(changelog_enabled),
        evaluator=evaluator,
        actor=actor,
        write_repo=bool(write_repo),
    )
    _print_setup_preflight(preflight_results)

    cfg_text = _render_config_toml(cfg_out)

    if write_global:
        global_path.parent.mkdir(parents=True, exist_ok=True)
        if global_path.exists() and not force:
            overwrite = questionary.confirm(
                f"Global config already exists at {global_path}. Overwrite?",
                default=False,
            ).ask()
            if overwrite is None or not overwrite:
                write_global = False
        if write_global:
            global_path.write_text(cfg_text, encoding="utf-8")
            click.echo(f"Wrote global config: {global_path}")

    if write_repo:
        repo_path.parent.mkdir(parents=True, exist_ok=True)
        if repo_path.exists() and not force:
            overwrite = questionary.confirm(
                f"Repo config already exists at {repo_path}. Overwrite?",
                default=False,
            ).ask()
            if overwrite is None or not overwrite:
                write_repo = False
        if write_repo:
            repo_path.write_text(cfg_text, encoding="utf-8")
            click.echo(f"Wrote repo config: {repo_path}")

    if not commit_changelog:
        _ensure_gitignore_ignores(root, ".changelog/")
        click.echo("Updated .gitignore to ignore .changelog/")
    else:
        click.echo("Note: ensure your repo does not ignore .changelog/ if you want to commit entries.")

    _print_setup_skill_install_guidance(
        skill_path=_packaged_skill_path("changelog"),
        root=root,
        wrapped_tools=wrapped_tools,
        evaluator=evaluator if changelog_enabled else None,
    )

    click.echo("")
    click.echo("Next steps")
    click.echo("  ais config show")
    for tool in wrapped_tools:
        click.echo(f'  ais ctx "My first session" --{tool}')


@cli.command("local")
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help="Output directory. If not specified, writes to temp dir and opens in browser.",
)
@click.option(
    "-a",
    "--output-auto",
    is_flag=True,
    help="Auto-name output subdirectory based on filename (uses -o as parent, or current dir).",
)
@click.option(
    "--repo",
    help="GitHub repo (owner/name) for commit links. Auto-detected from git push output if not specified.",
)
@click.option(
    "--gist",
    is_flag=True,
    help="Upload to GitHub Gist and output a gisthost.github.io URL.",
)
@click.option(
    "--json",
    "include_json",
    is_flag=True,
    help="Include the original JSON session file in the output directory.",
)
@click.option(
    "--open",
    "open_browser",
    is_flag=True,
    help="Open the generated index.html in your default browser (default if no -o specified).",
)
@click.option(
    "--limit",
    default=10,
    help="Maximum number of sessions to show (default: 10)",
)
def local_cmd(output, output_auto, repo, gist, include_json, open_browser, limit):
    """Select and convert a local Claude Code session to HTML."""
    projects_folder = Path.home() / ".claude" / "projects"

    if not projects_folder.exists():
        click.echo(f"Projects folder not found: {projects_folder}")
        click.echo("No local Claude Code sessions available.")
        return

    click.echo("Loading local sessions...")
    results = find_local_sessions(projects_folder, limit=limit)

    if not results:
        click.echo("No local sessions found.")
        return

    # Build choices for questionary
    choices = []
    for filepath, summary in results:
        stat = filepath.stat()
        mod_time = datetime.fromtimestamp(stat.st_mtime)
        size_kb = stat.st_size / 1024
        date_str = mod_time.strftime("%Y-%m-%d %H:%M")
        # Truncate summary if too long
        if len(summary) > 50:
            summary = summary[:47] + "..."
        display = f"{date_str}  {size_kb:5.0f} KB  {summary}"
        choices.append(questionary.Choice(title=display, value=filepath))

    selected = questionary.select(
        "Select a session to convert:",
        choices=choices,
    ).ask()

    if selected is None:
        click.echo("No session selected.")
        return

    session_file = selected

    # Determine output directory and whether to open browser
    # If no -o specified, use temp dir and open browser by default
    auto_open = output is None and not gist and not output_auto
    if output_auto:
        # Use -o as parent dir (or current dir), with auto-named subdirectory
        parent_dir = Path(output) if output else Path(".")
        output = parent_dir / session_file.stem
    elif output is None:
        output = Path(tempfile.gettempdir()) / f"claude-session-{session_file.stem}"

    output = Path(output)
    generate_html(session_file, output, github_repo=repo)

    # Show output directory
    click.echo(f"Output: {output.resolve()}")

    # Copy JSONL file to output directory if requested
    if include_json:
        output.mkdir(exist_ok=True)
        json_dest = output / session_file.name
        shutil.copy(session_file, json_dest)
        json_size_kb = json_dest.stat().st_size / 1024
        click.echo(f"JSONL: {json_dest} ({json_size_kb:.1f} KB)")

    if gist:
        # Inject gist preview JS and create gist
        inject_gist_preview_js(output)
        click.echo("Creating GitHub gist...")
        gist_id, gist_url = create_gist(output)
        preview_url = f"https://gisthost.github.io/?{gist_id}/index.html"
        click.echo(f"Gist: {gist_url}")
        click.echo(f"Preview: {preview_url}")

    if open_browser or auto_open:
        index_url = (output / "index.html").resolve().as_uri()
        webbrowser.open(index_url)


@cli.command("json")
@click.argument("json_file", type=click.Path())
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help="Output directory. If not specified, writes to temp dir and opens in browser.",
)
@click.option(
    "-a",
    "--output-auto",
    is_flag=True,
    help="Auto-name output subdirectory based on filename (uses -o as parent, or current dir).",
)
@click.option(
    "--repo",
    help="GitHub repo (owner/name) for commit links. Auto-detected from git push output if not specified.",
)
@click.option(
    "--gist",
    is_flag=True,
    help="Upload to GitHub Gist and output a gisthost.github.io URL.",
)
@click.option(
    "--json",
    "include_json",
    is_flag=True,
    help="Include the original JSON session file in the output directory.",
)
@click.option(
    "--open",
    "open_browser",
    is_flag=True,
    help="Open the generated index.html in your default browser (default if no -o specified).",
)
@click.option(
    "--output-mode",
    type=click.Choice(["merge", "overwrite", "clean"], case_sensitive=False),
    default="merge",
    show_default=True,
    help="How to handle existing output directories.",
)
@click.option(
    "--prune-pages/--no-prune-pages",
    default=False,
    show_default=True,
    help="Remove stale page-*.html files beyond the new page count.",
)
@click.option("--label", help="Optional human-friendly label to display in the transcript header.")
def json_cmd(
    json_file,
    output,
    output_auto,
    repo,
    gist,
    include_json,
    open_browser,
    output_mode,
    prune_pages,
    label,
):
    """Convert a session JSON/JSONL file (Codex or Claude) or URL to HTML."""
    # Handle URL input
    if is_url(json_file):
        click.echo(f"Fetching {json_file}...")
        temp_file = fetch_url_to_tempfile(json_file)
        json_file_path = temp_file
        # Use URL path for naming
        url_name = Path(json_file.split("?")[0]).stem or "session"
    else:
        # Validate that local file exists
        json_file_path = Path(json_file)
        if not json_file_path.exists():
            raise click.ClickException(f"File not found: {json_file}")
        url_name = None

    # Determine output directory and whether to open browser
    # If no -o specified, use temp dir and open browser by default
    auto_open = output is None and not gist and not output_auto
    if output_auto:
        # Use -o as parent dir (or current dir), with auto-named subdirectory
        parent_dir = Path(output) if output else Path(".")
        output = parent_dir / (url_name or json_file_path.stem)
    elif output is None:
        output = Path(tempfile.gettempdir()) / f"ai-session-{url_name or json_file_path.stem}"

    output = Path(output)
    generate_html(
        json_file_path,
        output,
        github_repo=repo,
        session_label=label,
        output_mode=output_mode,
        prune_pages=prune_pages,
    )

    # Show output directory
    click.echo(f"Output: {output.resolve()}")

    # Copy JSON file to output directory if requested
    if include_json:
        output.mkdir(exist_ok=True)
        json_dest = output / json_file_path.name
        shutil.copy(json_file_path, json_dest)
        json_size_kb = json_dest.stat().st_size / 1024
        click.echo(f"JSON: {json_dest} ({json_size_kb:.1f} KB)")

    if gist:
        # Inject gist preview JS and create gist
        inject_gist_preview_js(output)
        click.echo("Creating GitHub gist...")
        gist_id, gist_url = create_gist(output)
        preview_url = f"https://gisthost.github.io/?{gist_id}/index.html"
        click.echo(f"Gist: {gist_url}")
        click.echo(f"Preview: {preview_url}")

    if open_browser or auto_open:
        index_url = (output / "index.html").resolve().as_uri()
        webbrowser.open(index_url)


@cli.command("find-source")
@click.option(
    "--tool",
    required=True,
    type=click.Choice(["codex", "claude"], case_sensitive=False),
    help="Which CLI session source to search for.",
)
@click.option("--cwd", required=True, help="Working directory used to start the CLI session.")
@click.option("--project-root", required=True, help="Git project root for the session (used for Claude lookup).")
@click.option("--start", required=True, help="Session start timestamp (ISO 8601).")
@click.option("--end", required=True, help="Session end timestamp (ISO 8601).")
@click.option(
    "--debug-json",
    type=click.Path(),
    help="Optional path to write debug candidate data as JSON.",
)
def find_source_cmd(tool, cwd, project_root, start, end, debug_json):
    """Find the native session log file that best matches the given time window."""
    result = find_best_source_file(
        tool=tool,
        cwd=cwd,
        project_root=project_root,
        start=start,
        end=end,
    )
    if debug_json:
        Path(debug_json).write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    click.echo(result["best"]["path"])


@cli.command("export-latest")
@click.option(
    "--tool",
    required=True,
    type=click.Choice(["codex", "claude"], case_sensitive=False),
    help="Which CLI session source to export.",
)
@click.option("--cwd", required=True, help="Working directory used to start the CLI session.")
@click.option("--project-root", required=True, help="Git project root for the session (used for Claude lookup).")
@click.option("--start", required=True, help="Session start timestamp (ISO 8601).")
@click.option("--end", required=True, help="Session end timestamp (ISO 8601).")
@click.option("-o", "--output", required=True, type=click.Path(), help="Output directory for HTML transcript.")
@click.option("--label", help="Optional human-friendly label to display in the transcript header.")
@click.option(
    "--repo",
    help="GitHub repo (owner/name) for commit links. Auto-detected from git push output if not specified.",
)
@click.option(
    "--json",
    "include_json",
    is_flag=True,
    help="Copy the original JSON/JSONL session file into the output directory.",
)
@click.option(
    "--open",
    "open_browser",
    is_flag=True,
    help="Open the generated index.html in your default browser.",
)
@click.option(
    "--output-mode",
    type=click.Choice(["merge", "overwrite", "clean"], case_sensitive=False),
    default="merge",
    show_default=True,
    help="How to handle existing output directories.",
)
@click.option(
    "--prune-pages/--no-prune-pages",
    default=True,
    show_default=True,
    help="Remove stale page-*.html files beyond the new page count.",
)
@click.option(
    "--changelog/--no-changelog",
    default=_env_truthy("AI_CODE_SESSIONS_CHANGELOG") or _env_truthy("CTX_CHANGELOG"),
    help="Append a .changelog/<actor>/entries.jsonl entry for this run (best-effort).",
)
@click.option(
    "--changelog-evaluator",
    type=click.Choice(["codex", "claude"], case_sensitive=False),
    default=None,
    show_default="codex",
    help="Changelog evaluator to use (defaults to env CTX_CHANGELOG_EVALUATOR / AI_CODE_SESSIONS_CHANGELOG_EVALUATOR).",
)
@click.option("--changelog-actor", help="Override actor recorded in the changelog entry.")
@click.option(
    "--changelog-model",
    help="Override model for changelog evaluation (defaults to env CTX_CHANGELOG_MODEL / AI_CODE_SESSIONS_CHANGELOG_MODEL).",
)
def export_latest_cmd(
    tool,
    cwd,
    project_root,
    start,
    end,
    output,
    label,
    repo,
    include_json,
    open_browser,
    output_mode,
    prune_pages,
    changelog,
    changelog_evaluator,
    changelog_actor,
    changelog_model,
):
    """Export the session that ran in the given time window to HTML."""
    output_dir = Path(output)
    project_root_path = Path(project_root).resolve()
    cfg = _load_config(project_root=project_root_path)

    click_ctx = click.get_current_context(silent=True)
    if click_ctx and click_ctx.get_parameter_source("changelog") == click.core.ParameterSource.DEFAULT:
        env_present = (
            os.environ.get("AI_CODE_SESSIONS_CHANGELOG") is not None or os.environ.get("CTX_CHANGELOG") is not None
        )
        if not env_present:
            cfg_enabled = _config_get(cfg, "changelog.enabled")
            if isinstance(cfg_enabled, bool):
                changelog = cfg_enabled

    match = find_best_source_file(
        tool=tool,
        cwd=cwd,
        project_root=project_root,
        start=start,
        end=end,
    )
    source_path = Path(match["best"]["path"])

    generate_html(
        source_path,
        output_dir,
        github_repo=repo,
        session_label=label,
        output_mode=output_mode,
        prune_pages=prune_pages,
        project_root=project_root_path,
    )

    # Write matching debug info into the output directory for traceability.
    source_match_path = output_dir / "source_match.json"
    source_match_path.write_text(
        json.dumps(match, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    json_dest = None
    if include_json:
        json_dest = output_dir / source_path.name
        shutil.copy(source_path, json_dest)
        click.echo(f"JSON: {json_dest}")

    click.echo(f"Output: {output_dir.resolve()}")

    export_runs_path = output_dir / "export_runs.jsonl"
    previous_run = _read_last_jsonl_object(export_runs_path)
    previous_run_id = (
        previous_run.get("changelog_run_id")
        if isinstance(previous_run, dict) and isinstance(previous_run.get("changelog_run_id"), str)
        else None
    )

    changelog_run_id = None
    changelog_appended = None
    changelog_evaluator_used = None
    changelog_model_used = None
    changelog_claude_thinking_tokens_used = None
    if changelog:
        source_jsonl_for_digest = json_dest or source_path
        cfg_actor = _config_get(cfg, "changelog.actor")
        cfg_actor_value = cfg_actor.strip() if isinstance(cfg_actor, str) and cfg_actor.strip() else None
        actor_value = changelog_actor or cfg_actor_value or _detect_actor(project_root=project_root_path)
        actor_slug = _slugify_actor(actor_value)
        entries_rel = f".changelog/{actor_slug}/entries.jsonl"
        failures_rel = f".changelog/{actor_slug}/failures.jsonl"
        try:
            env_evaluator = (
                _env_first("CTX_CHANGELOG_EVALUATOR", "AI_CODE_SESSIONS_CHANGELOG_EVALUATOR") or ""
            ).strip()
            cfg_evaluator = _config_get(cfg, "changelog.evaluator")
            cfg_evaluator_value = (
                cfg_evaluator.strip() if isinstance(cfg_evaluator, str) and cfg_evaluator.strip() else ""
            )
            evaluator_value = (
                (changelog_evaluator or "").strip() or env_evaluator or cfg_evaluator_value or "codex"
            ).lower()
            env_model = (_env_first("CTX_CHANGELOG_MODEL", "AI_CODE_SESSIONS_CHANGELOG_MODEL") or "").strip()
            cfg_model = _config_get(cfg, "changelog.model")
            cfg_model_value = cfg_model.strip() if isinstance(cfg_model, str) and cfg_model.strip() else ""
            model_value = (changelog_model or "").strip() or env_model or cfg_model_value or None
            claude_tokens = None
            if evaluator_value == "claude":
                raw_tokens = _env_first(
                    "CTX_CHANGELOG_CLAUDE_THINKING_TOKENS",
                    "AI_CODE_SESSIONS_CHANGELOG_CLAUDE_THINKING_TOKENS",
                )
                if not raw_tokens:
                    cfg_tokens = _config_get(cfg, "changelog.claude_thinking_tokens")
                    if isinstance(cfg_tokens, int):
                        raw_tokens = str(cfg_tokens)
                if raw_tokens:
                    try:
                        claude_tokens = int(raw_tokens)
                    except ValueError:
                        raise click.ClickException("CTX_CHANGELOG_CLAUDE_THINKING_TOKENS must be an integer (or unset)")
                    if claude_tokens <= 0:
                        raise click.ClickException("CTX_CHANGELOG_CLAUDE_THINKING_TOKENS must be a positive integer")

            changelog_evaluator_used = evaluator_value
            changelog_model_used = model_value
            changelog_claude_thinking_tokens_used = claude_tokens

            changelog_appended, changelog_run_id, changelog_status = _generate_and_append_changelog_entry(
                tool=(tool or "unknown").lower(),
                label=label,
                cwd=cwd,
                project_root=project_root_path,
                session_dir=output_dir,
                start=start,
                end=end,
                source_jsonl=Path(source_jsonl_for_digest).resolve(),
                source_match_json=source_match_path.resolve(),
                prior_prompts=3,
                actor=actor_value,
                evaluator=evaluator_value,
                evaluator_model=model_value,
                claude_max_thinking_tokens=claude_tokens,
                continuation_of_run_id=previous_run_id,
            )
            if changelog_appended and changelog_status == "appended":
                click.echo(f"Changelog: appended ({entries_rel}, run_id={changelog_run_id})")
            else:
                click.echo(f"Changelog: not updated (run_id={changelog_run_id}; see {failures_rel})")
        except Exception as e:
            click.echo(f"Changelog: FAILED ({e})")

    # Always record the export run metadata for later backfills/debugging.
    _append_jsonl(
        export_runs_path,
        {
            "schema_version": 1,
            "created_at": _now_iso8601(),
            "tool": (tool or "unknown").lower(),
            "label": label,
            "start": start,
            "end": end,
            "cwd": cwd,
            "project_root": str(project_root_path),
            "output_dir": str(output_dir.resolve()),
            "source_path": str(source_path.resolve()),
            "copied_jsonl": str(json_dest.resolve()) if json_dest else None,
            "source_match_json": str(source_match_path.resolve()),
            "changelog_enabled": bool(changelog),
            "changelog_run_id": changelog_run_id,
            "changelog_appended": changelog_appended,
            "changelog_evaluator": changelog_evaluator_used,
            "changelog_model": changelog_model_used,
            "changelog_claude_thinking_tokens": changelog_claude_thinking_tokens_used,
        },
    )

    if open_browser:
        index_url = (output_dir / "index.html").resolve().as_uri()
        webbrowser.open(index_url)


def _sanitize_ctx_label(label: str) -> str:
    value = (label or "").strip()
    if not value:
        return ""
    value = value.replace(" ", "_")
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value)
    value = re.sub(r"_+", "_", value)
    value = value.strip("_")
    return value


def _ctx_stamp(tz_name: str) -> str:
    tz = ZoneInfo(tz_name)
    return datetime.now(tz).strftime("%Y-%m-%d-%H%M")


def _session_dir_session_id(session_dir: Path) -> str | None:
    match_path = session_dir / "source_match.json"
    if not match_path.exists():
        return None
    try:
        data = json.loads(match_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    best = data.get("best") if isinstance(data, dict) else None
    session_id = best.get("session_id") if isinstance(best, dict) else None
    return session_id if isinstance(session_id, str) and session_id else None


def _session_dir_matches_label(session_dir: Path, san_label: str) -> bool:
    if not san_label:
        return False
    base = session_dir.name
    if base.endswith(f"_{san_label}"):
        return True
    return bool(re.search(rf"_{re.escape(san_label)}_\\d+$", base))


def _find_resume_session_dir(
    base_dir: Path,
    san_label: str,
    session_id: str | None,
) -> Path | None:
    if not base_dir.exists():
        return None

    all_dirs = [p for p in base_dir.iterdir() if p.is_dir()]
    if not all_dirs:
        return None

    if san_label:
        candidates = [d for d in all_dirs if _session_dir_matches_label(d, san_label)]
        if candidates:
            candidates_sorted = sorted(candidates, key=lambda p: p.name)
            if session_id:
                for d in candidates_sorted[-25:]:
                    sid = _session_dir_session_id(d)
                    if sid and sid == session_id:
                        return d
            return candidates_sorted[-1]

    if session_id:
        recent = sorted(all_dirs, key=lambda p: p.name)[-50:]
        for d in recent:
            sid = _session_dir_session_id(d)
            if sid and sid == session_id:
                return d

    return None


def _is_resume_run(tool: str, args: list[str]) -> tuple[bool, str | None]:
    tool = (tool or "").lower()
    if not args:
        return False, None

    if tool == "codex":
        if args[0] != "resume":
            return False, None
        resume_id = None
        if len(args) > 1 and not str(args[1]).startswith("-"):
            resume_id = str(args[1])
        return True, resume_id

    if tool == "claude":
        if "--fork-session" in args:
            return False, None
        if "--continue" in args or "-c" in args:
            return True, None
        for i, a in enumerate(args):
            if a in ("--resume", "-r", "--session-id"):
                resume_id = None
                if i + 1 < len(args) and not str(args[i + 1]).startswith("-"):
                    resume_id = str(args[i + 1])
                return True, resume_id
        return False, None

    return False, None


def _resolve_ctx_tool(*, tool: str, cfg: dict, project_root: Path) -> tuple[Path, str]:
    if tool == "codex":
        base_dir = project_root / ".codex" / "sessions"
        cfg_cmd = _config_get(cfg, "ctx.codex_cmd")
        cfg_cmd_value = cfg_cmd.strip() if isinstance(cfg_cmd, str) and cfg_cmd.strip() else None
        tool_cmd = os.environ.get("CTX_CODEX_CMD") or cfg_cmd_value or "codex"
        return base_dir, tool_cmd
    base_dir = project_root / ".claude" / "sessions"
    cfg_cmd = _config_get(cfg, "ctx.claude_cmd")
    cfg_cmd_value = cfg_cmd.strip() if isinstance(cfg_cmd, str) and cfg_cmd.strip() else None
    tool_cmd = os.environ.get("CTX_CLAUDE_CMD") or cfg_cmd_value or "claude"
    return base_dir, tool_cmd


def _resolve_ctx_tz(*, cfg: dict, tz: str | None) -> str:
    if tz:
        return tz
    cfg_tz = _config_get(cfg, "ctx.tz")
    if isinstance(cfg_tz, str) and cfg_tz.strip():
        return cfg_tz.strip()
    return os.environ.get("CTX_TZ") or "America/Los_Angeles"


def _resolve_ctx_changelog(*, cfg: dict) -> bool:
    if os.environ.get("AI_CODE_SESSIONS_CHANGELOG") is not None or os.environ.get("CTX_CHANGELOG") is not None:
        return _env_truthy("AI_CODE_SESSIONS_CHANGELOG") or _env_truthy("CTX_CHANGELOG")
    cfg_enabled = _config_get(cfg, "changelog.enabled")
    if isinstance(cfg_enabled, bool):
        return cfg_enabled
    return False


def _run_ctx_session(
    *,
    ctx: click.Context,
    tool: str,
    label_value: str | None,
    tz: str,
    repo: str | None,
    open_browser: bool,
    changelog: bool,
    changelog_evaluator: str | None,
    changelog_actor: str | None,
    changelog_model: str | None,
    project_root: Path,
    base_dir: Path,
    tool_cmd: str,
    extra_args: list[str],
    session_path_override: Path | None = None,
) -> None:
    san_label = _sanitize_ctx_label(label_value or "")

    session_path: Path | None = None
    if session_path_override is not None:
        session_path = Path(session_path_override)
        if not session_path.exists():
            raise click.ClickException(f"Session directory not found: {session_path}")
    else:
        is_resume, resume_session_id = _is_resume_run(tool, extra_args)
        if is_resume:
            session_path = _find_resume_session_dir(base_dir, san_label, resume_session_id)

    if session_path is None:
        try:
            stamp = _ctx_stamp(tz)
        except Exception as e:
            raise click.ClickException(f"Invalid --tz {tz!r}: {e}")

        if san_label:
            session_path = base_dir / f"{stamp}_{san_label}"
        else:
            session_path = base_dir / stamp

        base_path = session_path
        i = 0
        while session_path.exists():
            i += 1
            session_path = Path(f"{base_path}_{i}")
        session_path.mkdir(parents=True, exist_ok=True)

    base_dir.mkdir(parents=True, exist_ok=True)
    cwd_value = str(Path.cwd().resolve())
    start_ts = datetime.now(timezone.utc).isoformat()

    cmd = [tool_cmd, *extra_args]
    try:
        completed = subprocess.run(cmd)
        rc = int(completed.returncode)
    except FileNotFoundError:
        raise click.ClickException(f"Command not found: {tool_cmd!r} (set CTX_CODEX_CMD/CTX_CLAUDE_CMD to override)")
    except KeyboardInterrupt:
        rc = 130
    except Exception as e:
        raise click.ClickException(f"Failed to run {tool_cmd!r}: {e}")

    end_ts = datetime.now(timezone.utc).isoformat()

    try:
        ctx.invoke(
            export_latest_cmd,
            tool=tool,
            cwd=cwd_value,
            project_root=str(project_root),
            start=start_ts,
            end=end_ts,
            output=str(session_path),
            label=label_value or None,
            repo=repo,
            include_json=True,
            open_browser=open_browser,
            changelog=changelog,
            changelog_evaluator=changelog_evaluator,
            changelog_actor=changelog_actor,
            changelog_model=changelog_model,
        )
    except Exception as e:
        click.echo(
            f"ctx: warning: transcript export failed ({e}); output dir: {session_path}",
            err=True,
        )

    raise SystemExit(rc)


@cli.command(
    "ctx",
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.argument("label", required=False)
@click.option(
    "--tool",
    type=click.Choice(["codex", "claude"], case_sensitive=False),
    help="Which CLI to run under the wrapper.",
)
@click.option("--codex", "tool_codex", is_flag=True, help="Shortcut for --tool codex.")
@click.option("--claude", "tool_claude", is_flag=True, help="Shortcut for --tool claude.")
@click.option(
    "--tz",
    default=lambda: os.environ.get("CTX_TZ") or "America/Los_Angeles",
    show_default="America/Los_Angeles (or env CTX_TZ)",
    help="Time zone used for naming the session output directory.",
)
@click.option("--repo", help="GitHub repo (owner/name) for commit links (optional).")
@click.option("--open", "open_browser", is_flag=True, help="Open index.html after export.")
@click.option(
    "--changelog/--no-changelog",
    default=_env_truthy("AI_CODE_SESSIONS_CHANGELOG") or _env_truthy("CTX_CHANGELOG"),
    help="Append a .changelog/<actor>/entries.jsonl entry after export (best-effort).",
)
@click.option(
    "--changelog-evaluator",
    type=click.Choice(["codex", "claude"], case_sensitive=False),
    default=None,
    show_default="codex",
    help="Changelog evaluator to use (defaults to env CTX_CHANGELOG_EVALUATOR / AI_CODE_SESSIONS_CHANGELOG_EVALUATOR).",
)
@click.option("--changelog-actor", help="Override actor recorded in the changelog entry.")
@click.option(
    "--changelog-model",
    help="Override model for changelog evaluation (defaults to env CTX_CHANGELOG_MODEL / AI_CODE_SESSIONS_CHANGELOG_MODEL).",
)
@click.pass_context
def ctx_cmd(
    ctx: click.Context,
    label: str | None,
    tool: str | None,
    tool_codex: bool,
    tool_claude: bool,
    tz: str,
    repo: str | None,
    open_browser: bool,
    changelog: bool,
    changelog_evaluator: str | None,
    changelog_actor: str | None,
    changelog_model: str | None,
):
    """Run Codex or Claude, then export the matching session transcript on exit."""
    if tool_codex:
        tool = "codex"
    if tool_claude:
        tool = "claude"
    tool = (tool or "").strip().lower() or None
    if tool not in ("codex", "claude"):
        raise click.ClickException("Missing or invalid --tool (use --codex or --claude)")

    project_root = _git_toplevel(Path.cwd()) or Path.cwd().resolve()
    cfg = _load_config(project_root=project_root)

    if ctx.get_parameter_source("tz") == click.core.ParameterSource.DEFAULT and os.environ.get("CTX_TZ") is None:
        tz = _resolve_ctx_tz(cfg=cfg, tz=None)

    if ctx.get_parameter_source("changelog") == click.core.ParameterSource.DEFAULT:
        changelog = _resolve_ctx_changelog(cfg=cfg)

    base_dir, tool_cmd = _resolve_ctx_tool(tool=tool, cfg=cfg, project_root=project_root)
    label_value = (label or "").strip()
    extra_args = [str(a) for a in (ctx.args or [])]

    _run_ctx_session(
        ctx=ctx,
        tool=tool,
        label_value=label_value,
        tz=tz,
        repo=repo,
        open_browser=open_browser,
        changelog=changelog,
        changelog_evaluator=changelog_evaluator,
        changelog_actor=changelog_actor,
        changelog_model=changelog_model,
        project_root=project_root,
        base_dir=base_dir,
        tool_cmd=tool_cmd,
        extra_args=extra_args,
    )


@cli.command("resume")
@click.argument("tool", type=click.Choice(["codex", "claude"], case_sensitive=False))
@click.option("--limit", default=50, show_default=True, help="Maximum sessions to show.")
@click.option("--latest", is_flag=True, help="Resume the newest session without prompting.")
@click.option("--repo", help="GitHub repo (owner/name) for commit links (optional).")
@click.option("--open", "open_browser", is_flag=True, help="Open index.html after export.")
@click.option(
    "--changelog/--no-changelog",
    default=_env_truthy("AI_CODE_SESSIONS_CHANGELOG") or _env_truthy("CTX_CHANGELOG"),
    help="Append a .changelog/<actor>/entries.jsonl entry after export (best-effort).",
)
@click.option(
    "--changelog-evaluator",
    type=click.Choice(["codex", "claude"], case_sensitive=False),
    default=None,
    show_default="codex",
    help="Changelog evaluator to use (defaults to env CTX_CHANGELOG_EVALUATOR / AI_CODE_SESSIONS_CHANGELOG_EVALUATOR).",
)
@click.option("--changelog-actor", help="Override actor recorded in the changelog entry.")
@click.option(
    "--changelog-model",
    help="Override model for changelog evaluation (defaults to env CTX_CHANGELOG_MODEL / AI_CODE_SESSIONS_CHANGELOG_MODEL).",
)
@click.pass_context
def resume_cmd(
    ctx: click.Context,
    tool: str,
    limit: int,
    latest: bool,
    repo: str | None,
    open_browser: bool,
    changelog: bool,
    changelog_evaluator: str | None,
    changelog_actor: str | None,
    changelog_model: str | None,
):
    """Pick a previous session to resume with a friendly picker."""
    tool = (tool or "").strip().lower()
    project_root = _git_toplevel(Path.cwd()) or Path.cwd().resolve()
    cfg = _load_config(project_root=project_root)
    tz = _resolve_ctx_tz(cfg=cfg, tz=None)
    if ctx.get_parameter_source("changelog") == click.core.ParameterSource.DEFAULT:
        changelog = _resolve_ctx_changelog(cfg=cfg)
    base_dir, tool_cmd = _resolve_ctx_tool(tool=tool, cfg=cfg, project_root=project_root)

    sessions = _collect_repo_sessions(base_dir=base_dir, tool=tool, limit=limit, tz_name=tz)
    if not sessions:
        click.echo(f"No {tool} sessions found under {base_dir}")
        return

    if latest:
        selected = next((s for s in sessions if s.get("resume_id")), None)
        if selected is None:
            click.echo("No resumable sessions found.")
            return
    else:
        choices = []
        header = "DATE (TZ)          DUR    PG  PR  MSG  LABEL"
        choices.append(questionary.Choice(title=header, value=None, disabled=" "))
        for session in sessions:
            label = session.get("label") or session["session_dir"].name
            display_label = label
            if len(display_label) > 60:
                display_label = display_label[:57] + "..."
            display_ts = _format_local_dt(session.get("start_dt"), tz)
            duration = session.get("duration") or "--"
            pages = session.get("pages") or 0
            prompts = session.get("prompts")
            messages = session.get("messages")
            prompts_str = f"{prompts:>3}pr" if isinstance(prompts, int) else " --pr"
            messages_str = f"{messages:>4}msg" if isinstance(messages, int) else " ---msg"
            resume_id = session.get("resume_id")
            title = f"{display_ts:19}  {duration:>6}  {pages:>3}p  {prompts_str}  {messages_str}  {display_label}"
            if resume_id:
                choices.append(questionary.Choice(title=title, value=session))
            else:
                choices.append(questionary.Choice(title=title, value=None, disabled="missing resume id"))

        selected = questionary.autocomplete(
            f"Select a {tool} session to resume:",
            choices=choices,
            match_middle=True,
        ).ask()

    if selected is None:
        click.echo("No session selected.")
        return

    resume_id = selected.get("resume_id")
    if not resume_id:
        click.echo("Selected session is missing a resume id.")
        return

    if tool == "codex":
        extra_args = ["resume", resume_id]
    else:
        extra_args = ["--resume", resume_id]

    label_value = selected.get("label") or _derive_label_from_session_dir(selected["session_dir"])
    _run_ctx_session(
        ctx=ctx,
        tool=tool,
        label_value=label_value,
        tz=tz,
        repo=repo,
        open_browser=open_browser,
        changelog=changelog,
        changelog_evaluator=changelog_evaluator,
        changelog_actor=changelog_actor,
        changelog_model=changelog_model,
        project_root=project_root,
        base_dir=base_dir,
        tool_cmd=tool_cmd,
        extra_args=extra_args,
        session_path_override=selected["session_dir"],
    )


cli.add_command(resume_cmd, "ctx-resume")


@cli.group("skill")
def skill_cli():
    """Inspect packaged skills."""
    pass


@skill_cli.command("path")
@click.argument("skill_name")
def skill_path_cmd(skill_name):
    """Print the packaged path for a shipped skill."""
    click.echo(str(_packaged_skill_path(skill_name)))


@cli.group("config")
def config_cli():
    """Inspect resolved configuration."""
    pass


@config_cli.command("show")
@click.option(
    "--project-root",
    help="Target git repo root to resolve per-repo config (defaults to git toplevel of CWD).",
)
@click.option("--json", "as_json", is_flag=True, help="Output resolved config as JSON.")
def config_show_cmd(project_root, as_json):
    """Show resolved configuration values and their provenance."""
    root = Path(project_root).resolve() if project_root else (_git_toplevel(Path.cwd()) or Path.cwd().resolve())
    resolved, provenance = resolve_config_with_provenance(project_root=root)
    if as_json:
        click.echo(
            json.dumps(
                {"resolved": resolved, "provenance": provenance},
                indent=2,
                ensure_ascii=False,
            )
        )
        return
    click.echo(f"Config (project_root={root}):")
    for key in sorted(provenance.keys()):
        value = _config_get(resolved, key)
        click.echo(f"  {key} = {value!r}  [{provenance[key]}]")


@cli.command("archive")
@click.option(
    "--project-root",
    help="Target git repo root to scan for .codex/.claude sessions (defaults to git toplevel of CWD).",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help="Output directory for the archive (default: <project_root>/.ais-archive).",
)
@click.option("--open", "open_browser", is_flag=True, help="Open the archive in your default browser.")
def archive_cmd(project_root, output, open_browser):
    """Generate a repo-level archive for .codex/.claude sessions."""
    root = Path(project_root).resolve() if project_root else (_git_toplevel(Path.cwd()) or Path.cwd().resolve())
    cfg = _load_config(project_root=root)
    tz = _resolve_ctx_tz(cfg=cfg, tz=None)
    output_dir = Path(output) if output else (root / ".ais-archive")
    prepare_output_dir(output_dir=output_dir, mode="merge", project_root=root)

    sessions_data: list[dict] = []
    for tool in ("codex", "claude"):
        base_dir = root / f".{tool}" / "sessions"
        for session in _collect_repo_sessions(base_dir=base_dir, tool=tool, limit=None, tz_name=tz):
            session_dir = session["session_dir"]
            index_path = session_dir / "index.html"
            if not index_path.exists():
                continue
            rel_link = os.path.relpath(index_path, output_dir)
            sort_dt = session.get("start_dt")
            sessions_data.append(
                {
                    "label": session.get("label") or session_dir.name,
                    "tool": tool,
                    "date": _format_local_dt(session.get("start_dt"), tz),
                    "duration": session.get("duration") or "--",
                    "pages": session.get("pages") or 0,
                    "link": rel_link,
                    "sort_dt": sort_dt,
                }
            )

    sessions_data.sort(
        key=lambda s: s.get("sort_dt") or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    for session in sessions_data:
        session.pop("sort_dt", None)

    template = get_template("repo_archive.html")
    html_content = template.render(
        transcript_title="Session Archive",
        session_label=None,
        sessions=sessions_data,
        session_count=len(sessions_data),
        css=CSS,
        js=JS,
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    index_path = output_dir / "index.html"
    index_path.write_text(html_content, encoding="utf-8")
    click.echo(f"Archive: {index_path.resolve()}")

    if open_browser:
        webbrowser.open(index_path.resolve().as_uri())


@cli.group("changelog")
def changelog_cli():
    """Generate and manage per-repo changelog entries."""
    pass


def _resolve_changelog_sync_tools(
    *,
    tool_codex: bool,
    tool_claude: bool,
    tool_omp: bool,
    tool_hermes: bool,
    tool_all: bool,
) -> tuple[str, ...]:
    if tool_all:
        tools = ["codex", "claude", "omp"]
    elif not tool_codex and not tool_claude and not tool_omp and not tool_hermes:
        tools = ["codex", "claude", "omp"]
    else:
        tools = []
        if tool_codex:
            tools.append("codex")
        if tool_claude:
            tools.append("claude")
        if tool_omp:
            tools.append("omp")
    if tool_hermes:
        tools.append("hermes")
    return tuple(tools)


def _resolve_changelog_sync_window(
    *,
    since_ref: str | None,
    until_ref: str | None,
    ref_root: Path,
) -> tuple[datetime, datetime]:
    until_dt = (
        _resolve_changelog_since_ref(until_ref, project_root=ref_root) if until_ref else datetime.now(timezone.utc)
    )
    if since_ref:
        since_dt = _resolve_changelog_since_ref(since_ref, project_root=ref_root)
    else:
        since_dt = until_dt - timedelta(hours=48)
    return since_dt, until_dt


def _changelog_sync_prompt_message(*, candidate: dict, roots: list[str]) -> str:
    source_name = Path(str(candidate.get("source_jsonl", "session"))).name
    prompt_summary = (candidate.get("prompt_summary") or "").strip()
    summary_suffix = f" | {prompt_summary}" if prompt_summary else ""
    return (
        f"Select repo for {candidate.get('tool', 'unknown')} {source_name}"
        f"{summary_suffix} ({len(roots)} plausible roots):"
    )


def _prompt_for_changelog_sync_root(*, candidate: dict, roots: list[str]) -> Path | None:
    choices = [
        questionary.Choice(title=f"{Path(root).name}  {root}", value=root)
        for root in roots
        if isinstance(root, str) and root.strip()
    ]
    if not choices:
        return None
    selected = questionary.select(
        _changelog_sync_prompt_message(candidate=candidate, roots=roots), choices=choices
    ).ask()
    if selected is None:
        return None
    return Path(selected).expanduser().resolve()


def _candidate_cwd_within_scope_root(*, candidate: dict, scope_root: Path) -> bool | None:
    cwd_value = candidate.get("cwd") if isinstance(candidate, dict) else None
    if not isinstance(cwd_value, str) or not cwd_value.strip():
        return None
    try:
        candidate_cwd = Path(cwd_value).expanduser().resolve()
    except OSError:
        return None
    return candidate_cwd == scope_root or candidate_cwd.is_relative_to(scope_root)


def _can_prompt_for_changelog_sync_root() -> bool:
    stdin = click.get_text_stream("stdin")
    stdout = click.get_text_stream("stdout")
    stdin_isatty = getattr(stdin, "isatty", lambda: False)
    stdout_isatty = getattr(stdout, "isatty", lambda: False)
    return bool(stdin_isatty() and stdout_isatty())


def _echo_changelog_sync_auth_failure_help(*, evaluator: str, project_root: Path, actor: str | None) -> None:
    evaluator_value = (evaluator or "evaluator").strip().lower() or "evaluator"
    click.echo(f"Sync: halting after {evaluator_value} evaluator authentication failure.")
    if evaluator_value == "claude":
        click.echo(
            "Claude Code is configured as the changelog evaluator, but the headless model request could not "
            "authenticate."
        )
        click.echo("Fix Claude authentication, then rerun this sync:")
        click.echo("  claude auth logout")
        click.echo("  claude auth login")
        click.echo(
            "  claude --print 'Return exactly OK.' --output-format json --no-session-persistence "
            "--strict-mcp-config --mcp-config '{\"mcpServers\":{}}'"
        )
        click.echo("Alternative: rerun with `--evaluator codex` to use Codex as the changelog evaluator.")
    else:
        click.echo(f"Authenticate the {evaluator_value} evaluator CLI, then rerun this sync.")
    actor_value = actor or _detect_actor(project_root=project_root)
    failures_rel = f".changelog/{_slugify_actor(actor_value)}/failures.jsonl"
    click.echo(f"Failure details were recorded in {failures_rel}.")


@changelog_cli.command("sync")
@click.option("--codex", "tool_codex", is_flag=True, help="Sync native Codex sessions only.")
@click.option("--claude", "tool_claude", is_flag=True, help="Sync native Claude sessions only.")
@click.option("--omp", "tool_omp", is_flag=True, help="Sync native OMP (oh-my-pi) sessions only.")
@click.option("--all", "tool_all", is_flag=True, help="Sync Codex, Claude, and OMP; add Hermes with --hermes.")
@click.option("--hermes", "tool_hermes", is_flag=True, help="Sync native Hermes sessions (opt-in).")
@click.option("--hermes-profile", help="Select a Hermes runtime profile (requires --hermes).")
@click.option(
    "--hermes-project-root",
    type=click.Path(file_okay=False, path_type=Path),
    help="Bind Hermes sessions with no native project evidence to this Git repo (requires --hermes-profile).",
)
@click.option(
    "--source-jsonl",
    "source_jsonl",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Sync exactly one source export (requires exactly one source flag).",
)
@click.option(
    "--since",
    default=None,
    help="Start of the scan window (defaults to 48 hours before --until/now; accepts ISO dates, relative dates, or git refs).",
)
@click.option(
    "--until",
    default=None,
    help="End of the scan window (defaults to now; accepts ISO dates, relative dates, or git refs).",
)
@click.option("--limit", type=int, help="Maximum number of native sessions to consider after discovery.")
@click.option(
    "--project-root",
    help="Optional target repo root filter. Only sessions resolved to this repo will be processed.",
)
@click.option("--dry-run", is_flag=True, help="Show what would be appended without writing changelog entries.")
@click.option("--actor", help="Override actor recorded in appended changelog entries.")
@click.option(
    "--evaluator",
    type=click.Choice(["codex", "claude"], case_sensitive=False),
    default=None,
    show_default="env/config/codex",
    help=(
        "Which evaluator to use for changelog generation "
        "(defaults to env CTX_CHANGELOG_EVALUATOR / AI_CODE_SESSIONS_CHANGELOG_EVALUATOR, "
        "then config changelog.evaluator, then codex)."
    ),
)
@click.option("--model", help="Override model for the selected evaluator.")
def changelog_sync_cmd(
    tool_codex,
    tool_claude,
    tool_omp,
    tool_all,
    tool_hermes,
    hermes_profile,
    hermes_project_root,
    source_jsonl,
    since,
    until,
    limit,
    project_root,
    dry_run,
    actor,
    evaluator,
    model,
):
    """Sync recent native Codex/Claude/OMP sessions and optionally Hermes into per-repo changelogs."""
    if limit is not None and limit <= 0:
        raise click.ClickException("--limit must be a positive integer")

    hermes_profile_value = (hermes_profile or "").strip().casefold() or None
    if (hermes_profile is not None or hermes_project_root is not None) and not tool_hermes:
        raise click.ClickException("--hermes-profile and --hermes-project-root require --hermes")
    if hermes_profile is not None and hermes_profile_value is None:
        raise click.ClickException("--hermes-profile must not be empty")
    if hermes_project_root is not None and hermes_profile_value is None:
        raise click.ClickException("--hermes-project-root requires an explicit --hermes-profile")

    binding_root = None
    if hermes_project_root is not None:
        binding_root = _git_toplevel(Path(hermes_project_root).expanduser())
        if binding_root is None:
            raise click.ClickException(f"--hermes-project-root {hermes_project_root} must resolve to a Git repository")

    tool_flag_count = sum((bool(tool_codex), bool(tool_claude), bool(tool_omp), bool(tool_hermes)))
    if source_jsonl is not None:
        if tool_all or tool_flag_count != 1:
            raise click.ClickException(
                "--source-jsonl requires exactly one of --codex, --claude, or --omp (or --hermes)"
            )
        if since is not None or until is not None:
            raise click.ClickException("--source-jsonl cannot be combined with --since/--until")

    requested_tools = _resolve_changelog_sync_tools(
        tool_codex=tool_codex,
        tool_claude=tool_claude,
        tool_omp=tool_omp,
        tool_hermes=tool_hermes,
        tool_all=tool_all,
    )
    scope_root = Path(project_root).resolve() if project_root else None

    if source_jsonl is None:
        ref_root = scope_root or (_git_toplevel(Path.cwd()) or Path.cwd().resolve())
        since_dt, until_dt = _resolve_changelog_sync_window(since_ref=since, until_ref=until, ref_root=ref_root)
        discovery_kwargs = {"tools": requested_tools, "since": since_dt, "until": until_dt}
        if tool_hermes:
            discovery_kwargs["hermes_profile"] = hermes_profile_value or "default"
        try:
            candidates = _discover_native_sessions(**discovery_kwargs)
        except ValueError as exc:
            if tool_hermes:
                raise click.ClickException(f"Hermes native discovery failed: {exc}") from exc
            raise
    else:
        source_tool = requested_tools[0]
        try:
            if source_tool == "hermes":
                candidates = _hermes_candidates_from_export(source_jsonl, profile=hermes_profile_value)
            else:
                candidate = _native_session_candidate_from_source(tool=source_tool, source_jsonl=source_jsonl)
                candidates = [candidate]
        except ValueError as exc:
            raise click.ClickException(f"--source-jsonl {source_jsonl}: {exc}") from exc

    if limit is not None and scope_root is None:
        candidates = candidates[:limit]

    if binding_root is not None:
        for candidate in candidates:
            if candidate.get("tool") != "hermes":
                continue
            candidate["hermes_project_root"] = str(binding_root)

    explicit_evaluator = (evaluator or "").strip().lower()
    env_evaluator = (
        (_env_first("CTX_CHANGELOG_EVALUATOR", "AI_CODE_SESSIONS_CHANGELOG_EVALUATOR") or "").strip()
    ).lower()
    explicit_model_provided = model is not None
    explicit_model = (model.strip() or None) if model is not None else None
    env_model_present = False
    env_model: str | None = None
    for env_name in ("CTX_CHANGELOG_MODEL", "AI_CODE_SESSIONS_CHANGELOG_MODEL"):
        if env_name in os.environ:
            env_model_present = True
            env_model = os.environ.get(env_name, "").strip() or None
            break
    config_cache: dict[Path, dict] = {}
    evaluator_cache: dict[Path, str] = {}
    model_cache: dict[Path, str | None] = {}
    claude_tokens_loaded = False
    claude_tokens_value: int | None = None

    def _load_sync_config(target_root: Path) -> dict:
        cached = config_cache.get(target_root)
        if cached is not None:
            return cached
        loaded = _load_config(project_root=target_root)
        config_cache[target_root] = loaded
        return loaded

    def _resolve_sync_evaluator(target_root: Path) -> str:
        if explicit_evaluator:
            return explicit_evaluator
        if env_evaluator:
            return env_evaluator
        cached = evaluator_cache.get(target_root)
        if cached is not None:
            return cached
        cfg = _load_sync_config(target_root)
        cfg_evaluator = _config_get(cfg, "changelog.evaluator")
        resolved = (
            cfg_evaluator.strip().lower() if isinstance(cfg_evaluator, str) and cfg_evaluator.strip() else "codex"
        )
        evaluator_cache[target_root] = resolved
        return resolved

    def _resolve_sync_model(target_root: Path) -> str | None:
        if explicit_model_provided:
            return explicit_model
        if env_model_present:
            return env_model
        if target_root in model_cache:
            return model_cache[target_root]
        cfg = _load_sync_config(target_root)
        cfg_model = _config_get(cfg, "changelog.model")
        resolved = cfg_model.strip() if isinstance(cfg_model, str) and cfg_model.strip() else None
        model_cache[target_root] = resolved
        return resolved

    def _resolve_claude_tokens() -> int | None:
        nonlocal claude_tokens_loaded, claude_tokens_value
        if claude_tokens_loaded:
            return claude_tokens_value
        claude_tokens_loaded = True
        raw_tokens = _env_first(
            "CTX_CHANGELOG_CLAUDE_THINKING_TOKENS",
            "AI_CODE_SESSIONS_CHANGELOG_CLAUDE_THINKING_TOKENS",
        )
        if raw_tokens:
            try:
                claude_tokens_value = int(raw_tokens)
            except ValueError:
                raise click.ClickException("CTX_CHANGELOG_CLAUDE_THINKING_TOKENS must be an integer (or unset)")
            if claude_tokens_value <= 0:
                raise click.ClickException("CTX_CHANGELOG_CLAUDE_THINKING_TOKENS must be a positive integer")
        return claude_tokens_value

    processed = 0
    skipped = 0
    unresolved = 0
    failed = 0
    scoped_candidates = 0

    for candidate in candidates:
        resolution = _resolve_native_session_project(candidate)
        selected_root_value = resolution.get("project_root")
        selected_root = (
            Path(selected_root_value).expanduser().resolve()
            if isinstance(selected_root_value, str) and selected_root_value.strip()
            else None
        )
        confidence = str(resolution.get("confidence") or "low").strip().lower()
        evidence = resolution.get("evidence") if isinstance(resolution.get("evidence"), dict) else {}
        plausible_roots = [
            root for root in evidence.get("plausible_project_roots", []) if isinstance(root, str) and root.strip()
        ]
        normalized_plausible_roots = {str(Path(root).expanduser().resolve()) for root in plausible_roots}
        source_jsonl = Path(str(candidate["source_jsonl"])).expanduser().resolve()
        source_name = source_jsonl.name

        if confidence == "medium" and selected_root is not None:
            normalized_selected_root = str(selected_root)
            if normalized_selected_root not in normalized_plausible_roots:
                plausible_roots.append(normalized_selected_root)
                normalized_plausible_roots.add(normalized_selected_root)
            selected_root = None

        if scope_root is not None and confidence == "medium" and selected_root is None:
            if str(scope_root) in normalized_plausible_roots:
                selected_root = scope_root
            else:
                skipped += 1
                click.echo(
                    f"Sync: skipped {candidate.get('tool', 'unknown')} {source_name} "
                    f"(explicit --project-root {scope_root} does not match plausible repos)"
                )
                continue

        if confidence == "medium" and selected_root is None and plausible_roots:
            if not _can_prompt_for_changelog_sync_root():
                unresolved += 1
                click.echo(
                    f"Sync: unresolved {candidate.get('tool', 'unknown')} {source_name} "
                    "(interactive repo selection required)"
                )
                continue
            selected_root = _prompt_for_changelog_sync_root(candidate=candidate, roots=plausible_roots)

        if scope_root is not None and confidence == "low" and selected_root is None:
            candidate_within_scope = _candidate_cwd_within_scope_root(candidate=candidate, scope_root=scope_root)
            if candidate_within_scope is False:
                skipped += 1
                candidate_cwd = candidate.get("cwd")
                candidate_cwd_suffix = f" {candidate_cwd}" if isinstance(candidate_cwd, str) and candidate_cwd else ""
                click.echo(
                    f"Sync: skipped {candidate.get('tool', 'unknown')} {source_name} "
                    f"(explicit --project-root {scope_root} does not match candidate cwd{candidate_cwd_suffix})"
                )
                continue

        if selected_root is None:
            unresolved += 1
            click.echo(
                f"Sync: unresolved {candidate.get('tool', 'unknown')} {source_name} ({resolution.get('reason') or 'no repo'})"
            )
            continue

        if scope_root is not None and selected_root != scope_root:
            skipped += 1
            click.echo(f"Sync: skipped {candidate.get('tool', 'unknown')} {source_name} (resolved to {selected_root})")
            continue

        if scope_root is not None and limit is not None:
            if scoped_candidates >= limit:
                break
            scoped_candidates += 1

        label = (candidate.get("prompt_summary") or "").strip() or source_jsonl.stem
        sync_run_id, sync_action = _sync_preview_action(
            tool=str(candidate.get("tool") or "unknown").strip().lower(),
            project_root=selected_root,
            session_dir=source_jsonl.parent.resolve(),
            start=str(candidate.get("start") or ""),
            end=str(candidate.get("end") or ""),
            source_jsonl=source_jsonl,
            source_match_json=None,
            actor=actor,
        )
        if dry_run:
            if sync_action == "exists":
                skipped += 1
                click.echo(
                    f"[DRY RUN] Sync: would skip existing run_id={sync_run_id} "
                    f"({candidate.get('tool', 'unknown')} {source_name})"
                )
                continue
            if sync_action == "updated":
                processed += 1
                click.echo(
                    f"[DRY RUN] Sync: would update existing run_id={sync_run_id} "
                    f"({candidate.get('tool', 'unknown')} {source_name}) -> {selected_root}"
                )
                continue
            processed += 1
            click.echo(
                f"[DRY RUN] Sync: would append run_id={sync_run_id} "
                f"({candidate.get('tool', 'unknown')} {source_name}) -> {selected_root}"
            )
            continue

        if sync_action == "exists":
            skipped += 1
            click.echo(
                f"Sync: skipped existing run_id={sync_run_id} ({candidate.get('tool', 'unknown')} {source_name})"
            )
            continue

        evaluator_value = _resolve_sync_evaluator(selected_root)
        model_value = _resolve_sync_model(selected_root)
        claude_tokens = _resolve_claude_tokens() if evaluator_value == "claude" else None
        model_suffix = f", model={model_value}" if model_value else ""
        click.echo(
            f"Sync: evaluating {candidate.get('tool', 'unknown')} {source_name} -> {selected_root} "
            f"(run_id={sync_run_id}, evaluator={evaluator_value}{model_suffix})"
        )
        appended, run_id, status = _generate_and_append_changelog_entry(
            tool=str(candidate.get("tool") or "unknown").strip().lower(),
            label=label,
            cwd=str(selected_root),
            project_root=selected_root,
            session_dir=source_jsonl.parent.resolve(),
            start=str(candidate.get("start") or ""),
            end=str(candidate.get("end") or ""),
            source_jsonl=source_jsonl,
            source_match_json=None,
            actor=actor,
            evaluator=evaluator_value,
            evaluator_model=model_value,
            claude_max_thinking_tokens=claude_tokens,
            transcript_output_dir=None,
            transcript_index_html=None,
        )
        if appended and status == "appended":
            processed += 1
            click.echo(f"Sync: appended run_id={run_id} ({candidate.get('tool', 'unknown')} {source_name})")
            continue
        if appended and status == "updated":
            processed += 1
            click.echo(f"Sync: updated existing run_id={run_id} ({candidate.get('tool', 'unknown')} {source_name})")
            continue
        if status == "exists":
            skipped += 1
            click.echo(f"Sync: skipped existing run_id={run_id} ({candidate.get('tool', 'unknown')} {source_name})")
            continue

        failed += 1
        click.echo(f"Sync: failed run_id={run_id} ({candidate.get('tool', 'unknown')} {source_name})")
        if status == "auth_failed":
            _echo_changelog_sync_auth_failure_help(
                evaluator=evaluator_value,
                project_root=selected_root,
                actor=actor,
            )
            break

    if not candidates:
        click.echo("Sync: no native sessions matched the requested window.")

    prefix = "[DRY RUN] " if dry_run else ""
    click.echo()
    click.echo(
        f"{prefix}Summary: processed={processed} skipped={skipped} unresolved={unresolved}"
        + (f" failed={failed}" if failed else "")
    )


@changelog_cli.command("backfill")
@click.option(
    "--project-root",
    help="Target git repo root that contains .codex/.claude session outputs (defaults to git toplevel of CWD).",
)
@click.option(
    "--sessions-dir",
    multiple=True,
    help="One or more session parent dirs to scan (defaults to <project-root>/.codex/sessions and <project-root>/.claude/sessions).",
)
@click.option("--actor", help="Override actor recorded in each changelog entry.")
@click.option(
    "--evaluator",
    type=click.Choice(["codex", "claude"], case_sensitive=False),
    default="codex",
    show_default=True,
    help="Which CLI to use for changelog evaluation.",
)
@click.option("--model", help="Override model for the selected evaluator.")
@click.option("--dry-run", is_flag=True, help="Print what would be done without writing entries.")
@click.option(
    "--max-concurrency",
    type=int,
    help="Maximum number of concurrent evaluator runs (Claude evaluator only). Defaults to 5 for --evaluator claude.",
)
@click.option("--limit", type=int, help="Maximum number of runs to process.")
def changelog_backfill_cmd(project_root, sessions_dir, actor, evaluator, model, dry_run, max_concurrency, limit):
    """Backfill .changelog entries from existing ctx session output directories."""
    root = Path(project_root).resolve() if project_root else (_git_toplevel(Path.cwd()) or Path.cwd().resolve())

    claude_tokens = None
    raw_tokens = _env_first(
        "CTX_CHANGELOG_CLAUDE_THINKING_TOKENS",
        "AI_CODE_SESSIONS_CHANGELOG_CLAUDE_THINKING_TOKENS",
    )
    if raw_tokens:
        try:
            claude_tokens = int(raw_tokens)
        except ValueError:
            raise click.ClickException("CTX_CHANGELOG_CLAUDE_THINKING_TOKENS must be an integer (or unset)")
        if claude_tokens <= 0:
            raise click.ClickException("CTX_CHANGELOG_CLAUDE_THINKING_TOKENS must be a positive integer")

    evaluator_value = (evaluator or "codex").strip().lower()
    if evaluator_value not in ("codex", "claude"):
        raise click.ClickException(f"Unknown evaluator: {evaluator}")

    backfill_log = _backfill_log_path(project_root=root, actor=actor, evaluator=evaluator_value)
    if backfill_log is not None and not dry_run:
        click.echo(f"Backfill log: {backfill_log}", err=True)

    max_concurrency_value = max_concurrency
    if max_concurrency_value is None:
        max_concurrency_value = 5 if evaluator_value == "claude" else 1
    if max_concurrency_value <= 0:
        raise click.ClickException("--max-concurrency must be a positive integer")
    if evaluator_value != "claude" and max_concurrency_value != 1:
        raise click.ClickException("--max-concurrency is only supported with --evaluator claude")
    if limit is not None and max_concurrency_value > 1:
        raise click.ClickException("--limit is only supported with --max-concurrency 1")

    halted = False
    if sessions_dir:
        bases = [Path(p).expanduser() for p in sessions_dir]
        bases = [b if b.is_absolute() else (root / b) for b in bases]
    else:
        bases = [root / ".codex" / "sessions", root / ".claude" / "sessions"]

    _append_log_line(
        backfill_log if not dry_run else None,
        f"backfill_start project_root={root} evaluator={evaluator_value} model={model or ''} "
        f"actor={actor or ''} sessions_dir={[str(b) for b in bases]} max_concurrency={max_concurrency_value}",
    )

    if evaluator_value == "claude" and max_concurrency_value > 1 and not dry_run:
        stop_event = threading.Event()

        progress_enabled = os.environ.get("CTX_CHANGELOG_PROGRESS") != "0"
        progress_tty = sys.stderr.isatty()
        progress_lock = threading.Lock()
        completed_sessions = 0
        processed_runs = 0
        progress_started = time.monotonic()
        progress_stop = threading.Event()
        last_progress_len = 0

        def _progress_clear() -> None:
            nonlocal last_progress_len
            if not progress_enabled or not progress_tty:
                return
            sys.stderr.write("\r" + " " * last_progress_len + "\r")
            sys.stderr.flush()
            last_progress_len = 0

        def _progress_worker(total: int) -> None:
            nonlocal last_progress_len
            while not progress_stop.is_set():
                if stop_event.wait(timeout=0.5):
                    break
                if not progress_enabled or not progress_tty:
                    continue
                with progress_lock:
                    done = completed_sessions
                    runs = processed_runs
                    elapsed = max(time.monotonic() - progress_started, 0.1)
                per_min = runs / (elapsed / 60)
                msg = f"Evaluating candidate directories ({done}/{total}) - {per_min:.1f} runs/min"
                sys.stderr.write("\r" + msg)
                sys.stderr.flush()
                last_progress_len = len(msg)

        progress_thread: threading.Thread | None = None
        progress_stop.clear()
        progress_started = time.monotonic()
        progress_thread = threading.Thread(target=_progress_worker, args=(len(bases),), daemon=True)
        progress_thread.start()

    def _progress_cleanup() -> None:
        if evaluator_value == "claude" and max_concurrency_value > 1 and not dry_run:
            progress_stop.set()
            if progress_thread is not None:
                progress_thread.join(timeout=2)
            stop_event.set()

    def _progress_clear_line() -> None:
        if evaluator_value == "claude" and max_concurrency_value > 1 and not dry_run:
            sys.stderr.write("\r" + " " * 80 + "\r")
            sys.stderr.flush()

    if evaluator_value == "claude" and max_concurrency_value > 1 and not dry_run:
        _progress_clear()

    def _maybe_write_progress() -> None:
        nonlocal last_progress_len
        if evaluator_value != "claude" or max_concurrency_value <= 1 or dry_run:
            return
        if not progress_enabled or not progress_tty:
            return
        with progress_lock:
            done = completed_sessions
            runs = processed_runs
            elapsed = max(time.monotonic() - progress_started, 0.1)
        per_min = runs / (elapsed / 60)
        msg = f"Evaluating candidate directories ({done}/{len(bases)}) - {per_min:.1f} runs/min"
        sys.stderr.write("\r" + msg)
        sys.stderr.flush()
        last_progress_len = len(msg)

    def _print_errors(lines: list[str]) -> None:
        _progress_clear_line()
        for line in lines:
            click.echo(line)
        _maybe_write_progress()

    def _run_one_session(tool_guess: str, session_dir: Path):
        nonlocal processed_runs
        output_lines = []
        halted_local = False
        processed_local = 0

        export_runs_path = session_dir / "export_runs.jsonl"
        source_match_path = session_dir / "source_match.json"
        legacy_meta = _legacy_ctx_metadata(session_dir)

        runs = []
        if export_runs_path.exists():
            runs = _read_jsonl_objects(export_runs_path)
        else:
            synthetic = {}
            if source_match_path.exists():
                try:
                    synthetic_match = json.loads(source_match_path.read_text(encoding="utf-8"))
                    best = synthetic_match.get("best") if isinstance(synthetic_match, dict) else {}
                    if isinstance(best, dict):
                        synthetic["start"] = best.get("start")
                        synthetic["end"] = best.get("end")
                        synthetic["tool"] = tool_guess
                except Exception:
                    pass

            # Legacy PTY sessions: infer timestamps and matching hints.
            if legacy_meta:
                synthetic.setdefault("start", legacy_meta.get("start"))
                synthetic.setdefault("end", legacy_meta.get("end"))
                synthetic.setdefault("tool", legacy_meta.get("tool") or tool_guess)
                synthetic.setdefault("label", legacy_meta.get("label"))
                synthetic.setdefault("cwd", legacy_meta.get("cwd"))
                synthetic.setdefault("project_root", legacy_meta.get("project_root"))
                synthetic.setdefault("codex_resume_id", legacy_meta.get("codex_resume_id"))
            runs = [synthetic]

        prev_run_id = None
        label_guess = _derive_label_from_session_dir(session_dir)

        for run in runs:
            if limit is not None and processed_runs >= limit:
                halted_local = True
                break
            start = run.get("start") if isinstance(run, dict) else None
            end = run.get("end") if isinstance(run, dict) else None
            tool = (run.get("tool") if isinstance(run, dict) else None) or tool_guess
            label = (run.get("label") if isinstance(run, dict) else None) or label_guess
            run_cwd = run.get("cwd") if isinstance(run, dict) else None
            codex_resume_id = run.get("codex_resume_id") if isinstance(run, dict) else None

            copied_jsonl = (
                Path(run.get("copied_jsonl")).expanduser()
                if isinstance(run, dict) and run.get("copied_jsonl")
                else None
            )
            if copied_jsonl and not copied_jsonl.is_absolute():
                copied_jsonl = (root / copied_jsonl).resolve()
            if copied_jsonl is None or not copied_jsonl.exists():
                # Prefer the copied file that matches source_match.json, if present.
                if source_match_path.exists():
                    try:
                        match_obj = json.loads(source_match_path.read_text(encoding="utf-8"))
                        best = match_obj.get("best") if isinstance(match_obj, dict) else None
                        best_path = best.get("path") if isinstance(best, dict) else None
                        if isinstance(best_path, str) and best_path:
                            candidate = session_dir / Path(best_path).name
                            if candidate.exists():
                                copied_jsonl = candidate
                    except Exception:
                        pass
            if copied_jsonl is None or not copied_jsonl.exists():
                copied_jsonl = _choose_copied_jsonl_for_session_dir(session_dir)

            if copied_jsonl is None or not copied_jsonl.exists():
                copied_jsonl = _maybe_copy_native_jsonl_into_legacy_session_dir(
                    tool=(tool or "unknown").lower(),
                    session_dir=session_dir,
                    start=start,
                    end=end,
                    cwd=run_cwd or (legacy_meta.get("cwd") if legacy_meta else None),
                    codex_resume_id=codex_resume_id or (legacy_meta.get("codex_resume_id") if legacy_meta else None),
                )

            if (not start or not end) and copied_jsonl and copied_jsonl.exists():
                # Last-resort: infer run bounds from copied JSONL boundaries.
                if tool == "codex":
                    sdt, edt, _, _ = _codex_rollout_session_times(copied_jsonl)
                else:
                    sdt, edt, _, _ = _claude_session_times(copied_jsonl)
                if sdt and edt:
                    start = start or sdt.isoformat()
                    end = end or edt.isoformat()

            if not start or not end or copied_jsonl is None or not copied_jsonl.exists():
                output_lines.append(f"Backfill: skipping {session_dir} (missing timestamps or JSONL)")
                continue

            if dry_run:
                output_lines.append(
                    f"Backfill: would process {tool} {session_dir.name} ({start} → {end}) using {copied_jsonl.name}"
                )
                processed_runs += 1
                processed_local += 1
                continue

            appended, run_id, status = _generate_and_append_changelog_entry(
                tool=(tool or "unknown").lower(),
                label=label,
                cwd=str(root),
                project_root=root,
                session_dir=session_dir,
                start=start,
                end=end,
                source_jsonl=copied_jsonl.resolve(),
                source_match_json=source_match_path.resolve(),
                prior_prompts=3,
                actor=actor,
                evaluator=evaluator_value,
                evaluator_model=model,
                claude_max_thinking_tokens=claude_tokens,
                continuation_of_run_id=prev_run_id,
            )
            processed_runs += 1
            processed_local += 1
            if not appended:
                output_lines.append(f"Backfill: failed run_id={run_id} ({session_dir.name})")
            else:
                output_lines.append(f"Backfill: appended run_id={run_id} ({session_dir.name})")
            prev_run_id = run_id

        return processed_local, halted_local, output_lines

    if max_concurrency_value > 1:
        session_jobs: list[tuple[str, Path]] = []
        for base in bases:
            if not base.exists():
                continue

            tool_guess = "unknown"
            if base.parent.name == ".codex":
                tool_guess = "codex"
            elif base.parent.name == ".claude":
                tool_guess = "claude"

            session_dirs = [p for p in base.iterdir() if p.is_dir()]
            session_dirs.sort(key=lambda p: p.name)
            for session_dir in session_dirs:
                session_jobs.append((tool_guess, session_dir))

        processed = 0
        completed_sessions = 0
        processed_runs = 0
        progress_started = time.monotonic()
        progress_stop = threading.Event()
        progress_thread: threading.Thread | None = None
        stop_event.clear()

        futures = []
        with ThreadPoolExecutor(max_workers=max_concurrency_value) as ex:
            futures = [ex.submit(_run_one_session, tool_guess, session_dir) for tool_guess, session_dir in session_jobs]
            if progress_enabled and session_jobs:
                progress_thread = threading.Thread(target=_progress_worker, args=(len(session_jobs),), daemon=True)
                progress_thread.start()
            for fut in as_completed(futures):
                proc_count, halted_local, lines = fut.result()
                with progress_lock:
                    completed_sessions += 1
                    processed_runs += proc_count
                processed += proc_count
                _progress_clear()
                for line in lines:
                    click.echo(line)
                if halted_local:
                    halted = True
                    for f in futures:
                        if not f.done():
                            f.cancel()
                    break

        if progress_thread is not None:
            progress_stop.set()
            progress_thread.join(timeout=2)
        _progress_clear()

        if halted:
            click.echo(f"Backfill halted: processed {processed} run(s).")
        else:
            click.echo(f"Backfill complete: processed {processed} run(s).")
        return

    processed = 0
    for base in bases:
        if limit is not None and processed >= limit:
            break
        if not base.exists():
            continue

        tool_guess = "unknown"
        if base.parent.name == ".codex":
            tool_guess = "codex"
        elif base.parent.name == ".claude":
            tool_guess = "claude"

        session_dirs = [p for p in base.iterdir() if p.is_dir()]
        session_dirs.sort(key=lambda p: p.name)

        for session_dir in session_dirs:
            if limit is not None and processed >= limit:
                break

            export_runs_path = session_dir / "export_runs.jsonl"
            source_match_path = session_dir / "source_match.json"
            legacy_meta = _legacy_ctx_metadata(session_dir)

            runs = []
            if export_runs_path.exists():
                runs = _read_jsonl_objects(export_runs_path)
            else:
                synthetic = {}
                if source_match_path.exists():
                    try:
                        synthetic_match = json.loads(source_match_path.read_text(encoding="utf-8"))
                        best = synthetic_match.get("best") if isinstance(synthetic_match, dict) else {}
                        if isinstance(best, dict):
                            synthetic["start"] = best.get("start")
                            synthetic["end"] = best.get("end")
                            synthetic["tool"] = tool_guess
                    except Exception:
                        pass

                # Legacy PTY sessions: infer timestamps and matching hints.
                if legacy_meta:
                    synthetic.setdefault("start", legacy_meta.get("start"))
                    synthetic.setdefault("end", legacy_meta.get("end"))
                    synthetic.setdefault("tool", legacy_meta.get("tool") or tool_guess)
                    synthetic.setdefault("label", legacy_meta.get("label"))
                    synthetic.setdefault("cwd", legacy_meta.get("cwd"))
                    synthetic.setdefault("project_root", legacy_meta.get("project_root"))
                    synthetic.setdefault("codex_resume_id", legacy_meta.get("codex_resume_id"))
                runs = [synthetic]

            prev_run_id = None
            label_guess = _derive_label_from_session_dir(session_dir)

            for run in runs:
                if limit is not None and processed >= limit:
                    break
                start = run.get("start") if isinstance(run, dict) else None
                end = run.get("end") if isinstance(run, dict) else None
                tool = (run.get("tool") if isinstance(run, dict) else None) or tool_guess
                label = (run.get("label") if isinstance(run, dict) else None) or label_guess
                run_cwd = run.get("cwd") if isinstance(run, dict) else None
                codex_resume_id = run.get("codex_resume_id") if isinstance(run, dict) else None

                copied_jsonl = (
                    Path(run.get("copied_jsonl")).expanduser()
                    if isinstance(run, dict) and run.get("copied_jsonl")
                    else None
                )
                if copied_jsonl and not copied_jsonl.is_absolute():
                    copied_jsonl = (root / copied_jsonl).resolve()
                if copied_jsonl is None or not copied_jsonl.exists():
                    # Prefer the copied file that matches source_match.json, if present.
                    if source_match_path.exists():
                        try:
                            match_obj = json.loads(source_match_path.read_text(encoding="utf-8"))
                            best = match_obj.get("best") if isinstance(match_obj, dict) else None
                            best_path = best.get("path") if isinstance(best, dict) else None
                            if isinstance(best_path, str) and best_path:
                                candidate = session_dir / Path(best_path).name
                                if candidate.exists():
                                    copied_jsonl = candidate
                        except Exception:
                            pass
                if copied_jsonl is None or not copied_jsonl.exists():
                    copied_jsonl = _choose_copied_jsonl_for_session_dir(session_dir)

                if copied_jsonl is None or not copied_jsonl.exists():
                    copied_jsonl = _maybe_copy_native_jsonl_into_legacy_session_dir(
                        tool=(tool or "unknown").lower(),
                        session_dir=session_dir,
                        start=start,
                        end=end,
                        cwd=run_cwd or (legacy_meta.get("cwd") if legacy_meta else None),
                        codex_resume_id=codex_resume_id
                        or (legacy_meta.get("codex_resume_id") if legacy_meta else None),
                    )

                if (not start or not end) and copied_jsonl and copied_jsonl.exists():
                    # Last-resort: infer run bounds from copied JSONL boundaries.
                    if tool == "codex":
                        sdt, edt, _, _ = _codex_rollout_session_times(copied_jsonl)
                    else:
                        sdt, edt, _, _ = _claude_session_times(copied_jsonl)
                    if sdt and edt:
                        start = start or sdt.isoformat()
                        end = end or edt.isoformat()

                if not start or not end or copied_jsonl is None or not copied_jsonl.exists():
                    click.echo(f"Backfill: skipping {session_dir} (missing timestamps or JSONL)")
                    continue

                if dry_run:
                    click.echo(
                        f"Backfill: would process {tool} {session_dir.name} ({start} → {end}) using {copied_jsonl.name}"
                    )
                    processed += 1
                    continue

                appended, run_id, status = _generate_and_append_changelog_entry(
                    tool=(tool or "unknown").lower(),
                    label=label,
                    cwd=str(root),
                    project_root=root,
                    session_dir=session_dir,
                    start=start,
                    end=end,
                    source_jsonl=copied_jsonl.resolve(),
                    source_match_json=source_match_path.resolve(),
                    prior_prompts=3,
                    actor=actor,
                    evaluator=evaluator_value,
                    evaluator_model=model,
                    claude_max_thinking_tokens=claude_tokens,
                    continuation_of_run_id=prev_run_id,
                )
                processed += 1

                if appended and status == "appended":
                    click.echo(f"Backfill: appended run_id={run_id} ({session_dir.name})")
                else:
                    click.echo(f"Backfill: failed run_id={run_id} ({session_dir.name})")

                prev_run_id = run_id

        if limit is not None and processed >= limit:
            break

    if halted:
        click.echo(f"Backfill halted: processed {processed} run(s).")
    else:
        click.echo(f"Backfill complete: processed {processed} run(s).")


@changelog_cli.command("since")
@click.argument("ref")
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["summary", "json", "bullets", "table"]),
    default="summary",
    show_default=True,
    help="Output format.",
)
@click.option(
    "--project-root",
    help="Target git repo root (defaults to git toplevel of CWD).",
)
@click.option("--actor", help="Filter by actor.")
@click.option(
    "--tool",
    type=click.Choice(["codex", "claude", "omp", "hermes"], case_sensitive=False),
    help="Filter by tool.",
)
@click.option(
    "--tag",
    "tags",
    multiple=True,
    help="Filter by tag (can be repeated; entries matching any tag are included).",
)
def changelog_since_cmd(ref, output_format, project_root, actor, tags, tool):
    """Show changelog entries since a date or git commit.

    REF can be:

    \b
    - ISO date: 2026-01-06
    - Relative: yesterday, today, "2 days ago", "last week"
    - Git ref: abc1234, HEAD~5, main, v1.0.0

    \b
    Examples:
      ais changelog since 2026-01-06
      ais changelog since yesterday
      ais changelog since "3 days ago"
      ais changelog since HEAD~5
      ais changelog since main --format json
    """
    root = Path(project_root).resolve() if project_root else (_git_toplevel(Path.cwd()) or Path.cwd().resolve())

    # Resolve the reference to a datetime
    since_dt = _resolve_changelog_since_ref(ref, project_root=root)

    # Find changelog entries
    changelog_dir = root / ".changelog"
    if not changelog_dir.exists():
        click.echo("No .changelog directory found.", err=True)
        return

    # Collect entries from all actor directories
    all_entries: list[dict] = []
    for actor_dir in changelog_dir.iterdir():
        if not actor_dir.is_dir():
            continue
        entries_path = actor_dir / "entries.jsonl"
        if entries_path.exists():
            entries = _load_changelog_entries(
                entries_path,
                since=since_dt,
                actor=actor if actor else None,
                tool=tool.lower() if tool else None,
                tags=list(tags) if tags else None,
            )
            all_entries.extend(entries)

    # Also check legacy entries.jsonl at changelog root
    legacy_entries = changelog_dir / "entries.jsonl"
    if legacy_entries.exists():
        entries = _load_changelog_entries(
            legacy_entries,
            since=since_dt,
            actor=actor if actor else None,
            tool=tool.lower() if tool else None,
            tags=list(tags) if tags else None,
        )
        all_entries.extend(entries)

    # Sort by created_at descending and dedupe by run_id
    seen_run_ids: set[str] = set()
    unique_entries = []
    for e in sorted(all_entries, key=lambda x: x.get("created_at", ""), reverse=True):
        run_id = e.get("run_id")
        if run_id and run_id in seen_run_ids:
            continue
        if run_id:
            seen_run_ids.add(run_id)
        unique_entries.append(e)

    # Format and output
    output = _format_changelog_entries(unique_entries, output_format)
    click.echo(output)


def _touched_files_is_empty(touched_files: object) -> bool:
    if not isinstance(touched_files, dict):
        return True
    for key in ("created", "modified", "deleted", "moved"):
        value = touched_files.get(key)
        if isinstance(value, list) and value:
            return False
    return True


def _sync_preview_action(
    *,
    tool: str,
    project_root: Path,
    session_dir: Path,
    start: str,
    end: str,
    source_jsonl: Path,
    source_match_json: Path | None,
    actor: str | None = None,
) -> tuple[str | None, str]:
    run_id, preview_status = _preview_changelog_append_status(
        tool=tool,
        project_root=project_root,
        session_dir=session_dir,
        start=start,
        end=end,
        source_jsonl=source_jsonl,
        source_match_json=source_match_json,
        actor=actor,
    )
    if preview_status != "exists":
        return run_id, preview_status

    actor_value = actor or _detect_actor(project_root=project_root)
    changelog_dir = project_root / ".changelog"
    entries_path, _ = _changelog_paths(changelog_dir=changelog_dir, actor=actor_value)
    existing_entry = _find_existing_entry_by_run_id((entries_path,), run_id)
    if not _is_sync_owned_changelog_entry(existing_entry):
        return run_id, "exists"

    existing_end = _canonicalize_iso8601_utc(existing_entry.get("end")) if isinstance(existing_entry, dict) else None
    incoming_end = _canonicalize_iso8601_utc(end)
    if (
        isinstance(existing_end, str)
        and existing_end.strip()
        and isinstance(incoming_end, str)
        and incoming_end.strip()
        and existing_end != incoming_end
    ):
        return run_id, "updated"
    return run_id, "exists"


def _rewrite_entries_file_removing_lines(*, entries_path: Path, remove_line_indexes: set[int]) -> bool:
    if not remove_line_indexes:
        return False
    if not entries_path.exists():
        return False

    with _JSONL_IO_LOCK:
        raw_lines = entries_path.read_text(encoding="utf-8").splitlines(keepends=True)
        rewritten_lines = [line for idx, line in enumerate(raw_lines) if idx not in remove_line_indexes]
        if rewritten_lines == raw_lines:
            return False

        entries_path.write_text("".join(rewritten_lines), encoding="utf-8")
        return True


def _repair_native_sync_record_line(label: str, record: dict | None) -> str | None:
    if not isinstance(record, dict):
        return None
    return (
        f"  {label} "
        f"run_id={record.get('run_id')} "
        f"ownership={record.get('ownership')} "
        f"actor={record.get('actor')} "
        f"end={record.get('end')} "
        f"created_at={record.get('created_at')} "
        f"file={record.get('entries_path')} "
        f"line={record.get('line_index')}"
    )


def _echo_repair_native_sync_record_lines(*, label: str, records: object) -> None:
    if not isinstance(records, list):
        return
    for record in records:
        line = _repair_native_sync_record_line(label, record)
        if line:
            click.echo(line)


def _repair_subagent_sync_record_line(label: str, record: dict | None) -> str | None:
    if not isinstance(record, dict):
        return None
    return (
        f"  {label} "
        f"run_id={record.get('run_id')} "
        f"ownership={record.get('ownership')} "
        f"actor={record.get('actor')} "
        f"end={record.get('end')} "
        f"created_at={record.get('created_at')} "
        f"file={record.get('entries_path')} "
        f"line={record.get('line_index')} "
        f"source_jsonl={record.get('source_jsonl')} "
        f"parent_thread_id={record.get('parent_thread_id')} "
        f"agent_role={record.get('agent_role')} "
        f"agent_nickname={record.get('agent_nickname')}"
    )


def _echo_repair_subagent_sync_record_lines(*, label: str, records: object) -> None:
    if not isinstance(records, list):
        return
    for record in records:
        line = _repair_subagent_sync_record_line(label, record)
        if line:
            click.echo(line)


@changelog_cli.command("repair-hermes-exports")
@click.option(
    "--project-root",
    "projects",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    multiple=True,
    required=True,
    help="Repeat for every project and worktree sharing this private Hermes store.",
)
@click.option(
    "--apply", is_flag=True, help="Relink and remove redundant copies after verifying a backup and pausing sync."
)
def changelog_repair_hermes_exports_cmd(projects, apply):
    """Measure Hermes export duplication without running sync. No writes unless --apply."""
    from .hermes_repair import repair_hermes_exports

    try:
        report = repair_hermes_exports(projects, apply=apply)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise click.ClickException(f"Hermes repair stopped: {exc}") from exc
    click.echo("Applied Hermes export repair" if apply else "Hermes export inventory (read-only)")
    for key, value in report.items():
        click.echo(f"{key}: {value}")


@changelog_cli.command("repair-native-sync")
@click.option(
    "--project-root",
    help="Target git repo root (defaults to git toplevel of CWD).",
)
@click.option(
    "--actor",
    help="Filter by actor. If not specified, inspects all actors.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Report duplicate groups without writing files.",
)
@click.option(
    "--apply",
    is_flag=True,
    help="Apply safe repairs by removing duplicate loser rows from entries.jsonl files.",
)
def changelog_repair_native_sync_cmd(project_root, actor, dry_run, apply):
    """Repair high-confidence duplicate native-sync changelog entries."""
    root = Path(project_root).resolve() if project_root else (_git_toplevel(Path.cwd()) or Path.cwd().resolve())
    report = _group_native_sync_duplicates_for_repair(project_root=root, actor=actor)

    auto_repair_groups = report.get("auto_repair_groups", [])
    manual_review_groups = report.get("manual_review_groups", [])
    skipped_groups = report.get("skipped_groups", [])

    for group in auto_repair_groups:
        group_key = group.get("group_key") if isinstance(group, dict) else {}
        winner = group.get("winner") if isinstance(group, dict) else {}
        losers = group.get("losers") if isinstance(group, dict) else []
        click.echo(
            "AUTO "
            f"tool={group_key.get('tool')} "
            f"path={group_key.get('native_source_path')} "
            f"start={group_key.get('start')} "
            f"winner={winner.get('run_id')} "
            f"losers={len(losers)}"
        )
        winner_line = _repair_native_sync_record_line("winner", winner)
        if winner_line:
            click.echo(winner_line)
        _echo_repair_native_sync_record_lines(label="loser", records=losers)

    for group in manual_review_groups:
        group_key = group.get("group_key") if isinstance(group, dict) else {}
        entries = group.get("entries") if isinstance(group, dict) else []
        click.echo(
            "MANUAL "
            f"reason={group.get('reason')} "
            f"tool={group_key.get('tool')} "
            f"path={group_key.get('native_source_path')} "
            f"start={group_key.get('start')} "
            f"entries={len(entries)}"
        )
        _echo_repair_native_sync_record_lines(label="entry", records=entries)

    for group in skipped_groups:
        group_key = group.get("group_key") if isinstance(group, dict) else {}
        entries = group.get("entries") if isinstance(group, dict) else []
        click.echo(
            "SKIP "
            f"reason={group.get('reason')} "
            f"tool={group_key.get('tool')} "
            f"path={group_key.get('native_source_path')} "
            f"start={group_key.get('start')} "
            f"entries={len(entries)}"
        )
        _echo_repair_native_sync_record_lines(label="entry", records=entries)

    should_apply = bool(apply and not dry_run)
    rewritten_files = 0
    rewritten_entries = 0

    if should_apply:
        removals_by_file: dict[Path, set[int]] = {}
        for group in auto_repair_groups:
            loser_records = group.get("loser_records") if isinstance(group, dict) else []
            for record in loser_records:
                if not isinstance(record, dict):
                    continue
                entries_path = record.get("entries_path")
                line_index = record.get("line_index")
                if not isinstance(entries_path, Path):
                    continue
                if not isinstance(line_index, int):
                    continue
                removals_by_file.setdefault(entries_path, set()).add(line_index)

        for entries_path in sorted(removals_by_file):
            line_indexes = removals_by_file[entries_path]
            if not line_indexes:
                continue
            backup_path = entries_path.with_suffix(".jsonl.bak")
            shutil.copy2(entries_path, backup_path)
            rewritten = _rewrite_entries_file_removing_lines(
                entries_path=entries_path,
                remove_line_indexes=line_indexes,
            )
            if rewritten:
                rewritten_files += 1
                rewritten_entries += len(line_indexes)

    click.echo()
    click.echo(
        f"Summary: auto_repair_groups={len(auto_repair_groups)} "
        f"manual_review_groups={len(manual_review_groups)} "
        f"skipped_groups={len(skipped_groups)} "
        f"rewritten_files={rewritten_files} "
        f"rewritten_entries={rewritten_entries}"
    )


@changelog_cli.command("repair-subagent-sync")
@click.option(
    "--project-root",
    help="Target git repo root (defaults to git toplevel of CWD).",
)
@click.option(
    "--actor",
    help="Filter by actor. If not specified, inspects all actors.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Report duplicate groups without writing files.",
)
@click.option(
    "--apply",
    is_flag=True,
    help="Apply safe repairs by removing explicit subagent-sync rows from entries.jsonl files.",
)
def changelog_repair_subagent_sync_cmd(project_root, actor, dry_run, apply):
    """Repair explicit subagent-sync changelog rows with report-first output."""
    root = Path(project_root).resolve() if project_root else (_git_toplevel(Path.cwd()) or Path.cwd().resolve())
    report = _group_subagent_sync_rows_for_repair(project_root=root, actor=actor)

    auto_repair_groups = report.get("auto_repair_groups", [])
    manual_review_groups = report.get("manual_review_groups", [])
    skipped_groups = report.get("skipped_groups", [])

    for group in auto_repair_groups:
        entries = group.get("entries") if isinstance(group, dict) else []
        click.echo(f"AUTO reason={group.get('reason')} entries={len(entries)}")
        _echo_repair_subagent_sync_record_lines(label="entry", records=entries)

    for group in manual_review_groups:
        entries = group.get("entries") if isinstance(group, dict) else []
        click.echo(f"MANUAL reason={group.get('reason')} entries={len(entries)}")
        _echo_repair_subagent_sync_record_lines(label="entry", records=entries)

    for group in skipped_groups:
        entries = group.get("entries") if isinstance(group, dict) else []
        click.echo(f"SKIP reason={group.get('reason')} entries={len(entries)}")
        _echo_repair_subagent_sync_record_lines(label="entry", records=entries)

    should_apply = bool(apply and not dry_run)
    rewritten_files = 0
    rewritten_entries = 0

    if should_apply:
        removals_by_file: dict[Path, set[int]] = {}
        for group in auto_repair_groups:
            entry_records = group.get("entry_records") if isinstance(group, dict) else []
            for record in entry_records:
                if not isinstance(record, dict):
                    continue
                entries_path = record.get("entries_path")
                line_index = record.get("line_index")
                if not isinstance(entries_path, Path):
                    continue
                if not isinstance(line_index, int):
                    continue
                removals_by_file.setdefault(entries_path, set()).add(line_index)

        for entries_path in sorted(removals_by_file):
            line_indexes = removals_by_file[entries_path]
            if not line_indexes:
                continue
            backup_path = entries_path.with_suffix(".jsonl.bak")
            shutil.copy2(entries_path, backup_path)
            rewritten = _rewrite_entries_file_removing_lines(
                entries_path=entries_path,
                remove_line_indexes=line_indexes,
            )
            if rewritten:
                rewritten_files += 1
                rewritten_entries += len(line_indexes)

    click.echo()
    click.echo(
        f"Summary: auto_repair_groups={len(auto_repair_groups)} "
        f"manual_review_groups={len(manual_review_groups)} "
        f"skipped_groups={len(skipped_groups)} "
        f"rewritten_files={rewritten_files} "
        f"rewritten_entries={rewritten_entries}"
    )


@changelog_cli.command("refresh-metadata")
@click.option(
    "--project-root",
    help="Target git repo root (defaults to git toplevel of CWD).",
)
@click.option(
    "--actor",
    help="Filter by actor. If not specified, refreshes all actors.",
)
@click.option(
    "--only-empty/--all",
    default=True,
    show_default=True,
    help="Only refresh metadata for entries with empty touched_files (default). "
    "Use --all to recompute metadata for every entry.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be refreshed without writing any files.",
)
def changelog_refresh_metadata_cmd(project_root, actor, only_empty, dry_run):
    """Recompute entry metadata (touched_files/tests/commits) from transcripts.

    This command does not run the changelog evaluator (Codex/Claude); it only
    rebuilds metadata derived from the session JSONL transcript.
    """
    root = Path(project_root).resolve() if project_root else (_git_toplevel(Path.cwd()) or Path.cwd().resolve())

    changelog_dir = root / ".changelog"
    if not changelog_dir.exists():
        click.echo("No .changelog directory found.", err=True)
        return

    actor_dirs: list[Path] = []
    if actor:
        specific_dir = changelog_dir / _slugify_actor(actor)
        if specific_dir.exists():
            actor_dirs.append(specific_dir)
        else:
            click.echo(f"No changelog directory for actor '{actor}'.", err=True)
            return
    else:
        actor_dirs = [d for d in changelog_dir.iterdir() if d.is_dir()]

    total_entries = 0
    refreshed_entries = 0
    skipped_entries = 0
    failed_entries = 0
    touched_changed = 0

    for actor_dir in sorted(actor_dirs):
        entries_path = actor_dir / "entries.jsonl"
        if not entries_path.exists():
            continue

        raw_lines = entries_path.read_text(encoding="utf-8").splitlines(keepends=True)
        changed = False
        actor_refreshed = 0
        actor_failed = 0

        for idx, raw_line in enumerate(raw_lines):
            line = raw_line.strip()
            if not line:
                continue
            total_entries += 1

            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                skipped_entries += 1
                continue

            if only_empty and not _touched_files_is_empty(entry.get("touched_files")):
                skipped_entries += 1
                continue

            source_path = _entry_transcript_source_jsonl(entry)
            if source_path is None:
                failed_entries += 1
                actor_failed += 1
                continue

            if not source_path.exists():
                failed_entries += 1
                actor_failed += 1
                continue

            try:
                digest = _build_changelog_digest(
                    source_jsonl=source_path,
                    start=entry.get("start"),
                    end=entry.get("end"),
                )
            except Exception:
                failed_entries += 1
                actor_failed += 1
                continue

            delta = digest.get("delta") if isinstance(digest.get("delta"), dict) else {}
            new_touched = delta.get("touched_files", {"created": [], "modified": [], "deleted": [], "moved": []})
            new_tests = delta.get("tests", [])
            new_commits = delta.get("commits", [])

            if new_touched != entry.get("touched_files"):
                touched_changed += 1

            new_entry = {**entry, "touched_files": new_touched, "tests": new_tests, "commits": new_commits}
            serialized = json.dumps(new_entry, ensure_ascii=False)
            raw_lines[idx] = f"{serialized}\n" if raw_line.endswith("\n") else serialized
            changed = True
            refreshed_entries += 1
            actor_refreshed += 1

        if actor_refreshed and dry_run:
            click.echo(f"[DRY RUN] {actor_dir.name}: would refresh {actor_refreshed} entr(y/ies)")

        if changed and not dry_run:
            backup_path = entries_path.with_suffix(".jsonl.bak")
            shutil.copy2(entries_path, backup_path)
            entries_path.write_text("".join(raw_lines), encoding="utf-8")
            click.echo(
                f"{actor_dir.name}: refreshed {actor_refreshed} entr(y/ies)"
                + (f", {actor_failed} failed" if actor_failed else "")
            )

    click.echo()
    click.echo(
        f"Entries: {total_entries} total, {refreshed_entries} refreshed, {skipped_entries} skipped, {failed_entries} failed"
    )
    click.echo(f"touched_files changed: {touched_changed}")


@changelog_cli.command("lint")
@click.option(
    "--project-root",
    help="Target git repo root (defaults to git toplevel of CWD).",
)
@click.option(
    "--actor",
    help="Filter by actor. If not specified, lints all actors.",
)
@click.option(
    "--fix",
    is_flag=True,
    help="Re-evaluate entries with validation errors and replace them.",
)
@click.option(
    "--evaluator",
    type=click.Choice(["codex", "claude"], case_sensitive=False),
    default="codex",
    help="Evaluator to use for --fix mode (default: codex).",
)
@click.option(
    "--model",
    "evaluator_model",
    help="Model override for the evaluator.",
)
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Show details for all entries, not just those with issues.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="With --fix, show what would be fixed without making changes.",
)
def changelog_lint_cmd(project_root, actor, fix, evaluator, evaluator_model, verbose, dry_run):
    """Validate changelog entries for quality issues.

    Scans existing changelog entries for:

    \b
    - Truncated content (incomplete words/sentences)
    - Unicode garbage (e.g., Devanagari from ANSI issues)
    - Empty or very short bullets
    - Path-only bullets (likely incomplete)

    \b
    Examples:
      ais changelog lint
      ais changelog lint --actor myusername
      ais changelog lint --verbose
      ais changelog lint --fix --evaluator codex
      ais changelog lint --fix --dry-run
    """
    root = Path(project_root).resolve() if project_root else (_git_toplevel(Path.cwd()) or Path.cwd().resolve())

    changelog_dir = root / ".changelog"
    if not changelog_dir.exists():
        click.echo("No .changelog directory found.", err=True)
        return

    # Collect all actor directories (or filter by specific actor)
    actor_dirs: list[Path] = []
    if actor:
        specific_dir = changelog_dir / _slugify_actor(actor)
        if specific_dir.exists():
            actor_dirs.append(specific_dir)
        else:
            click.echo(f"No changelog directory for actor '{actor}'.", err=True)
            return
    else:
        actor_dirs = [d for d in changelog_dir.iterdir() if d.is_dir()]

    total_entries = 0
    entries_with_issues = 0
    # (actor, line, label, warnings, errors, entry_dict)
    all_issues: list[tuple[str, int, str, list[str], list[str], dict | None]] = []

    for actor_dir in sorted(actor_dirs):
        entries_path = actor_dir / "entries.jsonl"
        if not entries_path.exists():
            continue

        actor_name = actor_dir.name
        with open(entries_path, encoding="utf-8") as f:
            for line_num, line in enumerate(f, start=1):
                line = line.strip()
                if not line:
                    continue
                total_entries += 1

                try:
                    entry = json.loads(line)
                except json.JSONDecodeError as e:
                    all_issues.append((actor_name, line_num, "(parse error)", [], [f"Invalid JSON: {e}"], None))
                    entries_with_issues += 1
                    continue

                summary = entry.get("summary")
                if isinstance(summary, str):
                    summary_text = summary
                elif summary is None:
                    summary_text = "(untitled)"
                else:
                    summary_text = str(summary)
                label = entry.get("label") or summary_text[:40]
                validation = _validate_changelog_entry(entry)

                if validation.warnings or validation.errors:
                    entries_with_issues += 1
                    all_issues.append((actor_name, line_num, label, validation.warnings, validation.errors, entry))
                elif verbose:
                    click.echo(f"  ✓ {actor_name}:{line_num} — {label}")

    # Output results
    if not all_issues:
        click.echo(click.style(f"✓ All {total_entries} entries valid!", fg="green"))
        return

    click.echo(f"\nFound issues in {entries_with_issues}/{total_entries} entries:\n")

    for actor_name, line_num, label, warnings, errors, _ in all_issues:
        click.echo(click.style(f"[{actor_name}:{line_num}] {label}", bold=True))
        for err in errors:
            click.echo(click.style(f"  ✗ {err}", fg="red"))
        for warn in warnings:
            click.echo(click.style(f"  ⚠ {warn}", fg="yellow"))
        click.echo()

    if not fix:
        click.echo(click.style("Use --fix to re-evaluate entries with issues.", fg="cyan"))
        return

    # --fix mode: Re-evaluate entries with issues
    fixable_entries = [(a, ln, lbl, w, e, entry) for a, ln, lbl, w, e, entry in all_issues if entry is not None]
    if not fixable_entries:
        click.echo(click.style("No fixable entries (all issues are parse errors).", fg="yellow"))
        return

    click.echo(
        click.style(
            f"\n{'[DRY RUN] ' if dry_run else ''}Attempting to fix {len(fixable_entries)} entries...\n", bold=True
        )
    )

    # Group by actor for processing
    by_actor: dict[str, list[tuple[int, dict]]] = {}
    for actor_name, line_num, _, _, _, entry in fixable_entries:
        if actor_name not in by_actor:
            by_actor[actor_name] = []
        by_actor[actor_name].append((line_num, entry))

    fixed_count = 0
    failed_count = 0
    cfg = _load_config(project_root=root)
    claude_tokens = None
    if fix and evaluator.lower() == "claude":
        raw_tokens = _env_first(
            "CTX_CHANGELOG_CLAUDE_THINKING_TOKENS",
            "AI_CODE_SESSIONS_CHANGELOG_CLAUDE_THINKING_TOKENS",
        )
        if not raw_tokens:
            cfg_tokens = _config_get(cfg, "changelog.claude_thinking_tokens")
            if isinstance(cfg_tokens, int):
                raw_tokens = str(cfg_tokens)
        if raw_tokens:
            try:
                claude_tokens = int(raw_tokens)
            except ValueError:
                raise click.ClickException("CTX_CHANGELOG_CLAUDE_THINKING_TOKENS must be an integer (or unset)")
            if claude_tokens <= 0:
                raise click.ClickException("CTX_CHANGELOG_CLAUDE_THINKING_TOKENS must be a positive integer")

    for actor_name, entries_to_fix in by_actor.items():
        entries_path = changelog_dir / actor_name / "entries.jsonl"
        if not entries_path.exists():
            continue

        raw_lines = entries_path.read_text(encoding="utf-8").splitlines(keepends=True)
        actor_fixed = 0

        # Process each entry to fix
        for line_num, original_entry in entries_to_fix:
            idx = line_num - 1
            if idx < 0 or idx >= len(raw_lines):
                click.echo(click.style(f"  ✗ Could not locate entry at line {line_num}", fg="red"))
                failed_count += 1
                continue
            raw_line = raw_lines[idx]
            keep_newline = raw_line.endswith("\n")

            # Check if source transcript exists
            source_path = _entry_transcript_source_jsonl(original_entry)
            if source_path is None or not source_path.exists():
                click.echo(
                    click.style(
                        f"  ✗ [{actor_name}:{line_num}] Source transcript not found: "
                        f"{source_path if source_path is not None else None}",
                        fg="red",
                    )
                )
                failed_count += 1
                continue

            label = original_entry.get("label", "(untitled)")
            click.echo(f"  {'[DRY RUN] ' if dry_run else ''}Re-evaluating: {label}")

            if dry_run:
                fixed_count += 1
                actor_fixed += 1
                continue

            # Re-evaluate the entry
            try:
                # Build digest from session
                digest = _build_changelog_digest(
                    source_jsonl=source_path,
                    start=original_entry.get("start"),
                    end=original_entry.get("end"),
                )

                # Run evaluator
                eval_result = _run_codex_changelog_evaluator(
                    digest=digest,
                    project_root=Path(original_entry.get("project_root", root)),
                    evaluator=evaluator.lower(),
                    evaluator_model=evaluator_model,
                    claude_max_thinking_tokens=claude_tokens if evaluator.lower() == "claude" else None,
                )

                # Extract and sanitize results
                new_summary = _sanitize_changelog_text(eval_result.get("summary", "").strip())
                new_bullets = [
                    _sanitize_changelog_text(str(b).strip()) for b in eval_result.get("bullets", []) if str(b).strip()
                ][:12]
                new_tags = [str(t).strip().lower() for t in eval_result.get("tags", []) if str(t).strip()][:24]
                raw_notes = eval_result.get("notes")
                new_notes = (
                    _sanitize_changelog_text(raw_notes.strip())
                    if isinstance(raw_notes, str) and raw_notes.strip()
                    else None
                )

                # Validate new entry
                new_entry = {**original_entry}
                new_entry["summary"] = new_summary
                new_entry["bullets"] = new_bullets
                new_entry["tags"] = new_tags
                new_entry["notes"] = new_notes

                new_validation = _validate_changelog_entry(new_entry)
                if new_validation.errors:
                    click.echo(click.style(f"    ✗ Re-evaluation still has errors: {new_validation.errors}", fg="red"))
                    failed_count += 1
                    continue

                if new_validation.warnings:
                    click.echo(click.style(f"    ⚠ Re-evaluation has warnings: {new_validation.warnings}", fg="yellow"))

                # Update the raw line in place, preserving the newline if present
                serialized = json.dumps(new_entry, ensure_ascii=False)
                raw_lines[idx] = f"{serialized}\n" if keep_newline else serialized
                fixed_count += 1
                actor_fixed += 1
                click.echo(click.style("    ✓ Fixed", fg="green"))

            except Exception as e:
                click.echo(click.style(f"    ✗ Re-evaluation failed: {e}", fg="red"))
                failed_count += 1
                continue

        # Write back all entries (with backup)
        if not dry_run and actor_fixed > 0:
            # Create backup
            backup_path = entries_path.with_suffix(".jsonl.bak")
            shutil.copy2(entries_path, backup_path)
            click.echo(f"  Backup created: {backup_path}")

            # Write new lines, preserving invalid/blank lines
            entries_path.write_text("".join(raw_lines), encoding="utf-8")

    click.echo()
    if dry_run:
        click.echo(click.style(f"[DRY RUN] Would fix {fixed_count} entries.", fg="cyan"))
    else:
        click.echo(
            click.style(
                f"Fixed {fixed_count} entries, {failed_count} failed.", fg="green" if failed_count == 0 else "yellow"
            )
        )


@cli.command("web")
@click.argument("session_id", required=False)
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    help="Output directory. If not specified, writes to temp dir and opens in browser.",
)
@click.option(
    "-a",
    "--output-auto",
    is_flag=True,
    help="Auto-name output subdirectory based on session ID (uses -o as parent, or current dir).",
)
@click.option("--token", help="API access token (auto-detected from keychain on macOS)")
@click.option("--org-uuid", help="Organization UUID (auto-detected from ~/.claude.json)")
@click.option(
    "--repo",
    help="GitHub repo (owner/name) for commit links. Auto-detected from git push output if not specified.",
)
@click.option(
    "--gist",
    is_flag=True,
    help="Upload to GitHub Gist and output a gisthost.github.io URL.",
)
@click.option(
    "--json",
    "include_json",
    is_flag=True,
    help="Include the JSON session data in the output directory.",
)
@click.option(
    "--open",
    "open_browser",
    is_flag=True,
    help="Open the generated index.html in your default browser (default if no -o specified).",
)
def web_cmd(
    session_id,
    output,
    output_auto,
    token,
    org_uuid,
    repo,
    gist,
    include_json,
    open_browser,
):
    """Select and convert a web session from the Claude API to HTML.

    If SESSION_ID is not provided, displays an interactive picker to select a session.
    """
    try:
        token, org_uuid = resolve_credentials(token, org_uuid)
    except click.ClickException:
        raise

    # If no session ID provided, show interactive picker
    if session_id is None:
        try:
            sessions_data = fetch_sessions(token, org_uuid)
        except httpx.HTTPStatusError as e:
            raise click.ClickException(f"API request failed: {e.response.status_code} {e.response.text}")
        except httpx.RequestError as e:
            raise click.ClickException(f"Request failed: {e}")

        sessions = []
        if isinstance(sessions_data, dict):
            sessions = sessions_data.get("data", [])
        elif isinstance(sessions_data, list):
            sessions = sessions_data

        if not sessions:
            click.echo("No sessions found.")
            return

        sessions = enrich_sessions_with_repos(sessions)

        if repo:
            sessions = filter_sessions_by_repo(sessions, repo)
            if not sessions:
                raise click.ClickException(f"No sessions found for repo: {repo}")

        # Build choices for questionary
        choices = []
        for sess in sessions:
            display = format_session_for_display(sess)
            sid = sess.get("id")
            if sid:
                choices.append(questionary.Choice(title=display, value=sid))

        selected = questionary.select(
            "Select a session to convert:",
            choices=choices,
        ).ask()

        if selected is None:
            click.echo("No session selected.")
            return

        session_id = selected

    click.echo(f"Fetching session {session_id}...")
    session_data = fetch_session(token, org_uuid, session_id)

    # Determine output directory and whether to open browser
    auto_open = output is None and not gist and not output_auto
    if output_auto:
        parent_dir = Path(output) if output else Path(".")
        output = parent_dir / session_id
    elif output is None:
        output = Path(tempfile.gettempdir()) / f"claude-session-{session_id}"

    output = Path(output)
    generate_html_from_session_data(session_data, output, github_repo=repo)

    # Show output directory
    click.echo(f"Output: {output.resolve()}")

    # Copy JSON file to output directory if requested
    if include_json:
        output.mkdir(exist_ok=True)
        json_dest = output / f"{session_id}.json"
        json_dest.write_text(json.dumps(session_data, indent=2, ensure_ascii=False), encoding="utf-8")
        json_size_kb = json_dest.stat().st_size / 1024
        click.echo(f"JSON: {json_dest} ({json_size_kb:.1f} KB)")

    if gist:
        # Inject gist preview JS and create gist
        inject_gist_preview_js(output)
        click.echo("Creating GitHub gist...")
        gist_id, gist_url = create_gist(output)
        preview_url = f"https://gisthost.github.io/?{gist_id}/index.html"
        click.echo(f"Gist: {gist_url}")
        click.echo(f"Preview: {preview_url}")

    if open_browser or auto_open:
        index_url = (output / "index.html").resolve().as_uri()
        webbrowser.open(index_url)


@cli.command("all")
@click.option(
    "--source",
    type=click.Path(),
    help="Claude Code projects directory (defaults to ~/.claude/projects).",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(),
    required=True,
    help="Output directory for the archive.",
)
@click.option(
    "--include-agents",
    is_flag=True,
    help="Include agent-* session files (excluded by default).",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be converted without creating files.",
)
@click.option(
    "--open",
    "open_browser",
    is_flag=True,
    help="Open the generated archive in your default browser.",
)
@click.option(
    "-q",
    "--quiet",
    is_flag=True,
    help="Suppress all output except errors.",
)
def all_cmd(source, output, include_agents, dry_run, open_browser, quiet):
    """Convert all local Claude Code sessions to a browsable HTML archive.

    Creates a directory structure with:
    - Master index listing all projects
    - Per-project pages listing sessions
    - Individual session transcripts
    """
    # Default source folder
    if source is None:
        source = Path.home() / ".claude" / "projects"
    else:
        source = Path(source)

    if not source.exists():
        raise click.ClickException(f"Source directory not found: {source}")

    output = Path(output)

    if not quiet:
        click.echo(f"Scanning {source}...")

    projects = find_all_sessions(source, include_agents=include_agents)

    if not projects:
        if not quiet:
            click.echo("No sessions found.")
        return

    # Calculate totals
    total_sessions = sum(len(p["sessions"]) for p in projects)

    if not quiet:
        click.echo(f"Found {len(projects)} projects with {total_sessions} sessions")

    if dry_run:
        # Dry-run always outputs (it's the point of dry-run), but respects --quiet
        if not quiet:
            click.echo("\nDry run - would convert:")
            for project in projects:
                click.echo(f"\n  {project['name']} ({len(project['sessions'])} sessions)")
                for session in project["sessions"][:3]:  # Show first 3
                    mod_time = datetime.fromtimestamp(session["mtime"])
                    click.echo(f"    - {session['path'].stem} ({mod_time.strftime('%Y-%m-%d')})")
                if len(project["sessions"]) > 3:
                    click.echo(f"    ... and {len(project['sessions']) - 3} more")
        return

    if not quiet:
        click.echo(f"\nGenerating archive in {output}...")

    # Progress callback for non-quiet mode
    def on_progress(project_name, session_name, current, total):
        if not quiet and current % 10 == 0:
            click.echo(f"  Processed {current}/{total} sessions...")

    # Generate the archive using the library function
    stats = generate_batch_html(
        source,
        output,
        include_agents=include_agents,
        progress_callback=on_progress,
    )

    if stats["failed_sessions"]:
        click.echo(f"\nWarning: {len(stats['failed_sessions'])} session(s) failed:")
        for failure in stats["failed_sessions"]:
            click.echo(f"  {failure['project']}/{failure['session']}: {failure['error']}")

    if not quiet:
        click.echo(f"\nGenerated archive with {stats['total_projects']} projects, {stats['total_sessions']} sessions")
        click.echo(f"Output: {output.resolve()}")

    if open_browser:
        index_url = (output / "index.html").resolve().as_uri()
        webbrowser.open(index_url)


def main():
    cli()
