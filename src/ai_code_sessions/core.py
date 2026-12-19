"""Convert Codex CLI and Claude Code session logs to HTML transcripts."""

import json
import html
import hashlib
import importlib.resources as importlib_resources
import io
import itertools
from dataclasses import dataclass
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import click
import httpx
from jinja2 import Environment, PackageLoader
import markdown

# Set up Jinja2 environment
_jinja_env = Environment(
    loader=PackageLoader("ai_code_sessions", "templates"),
    autoescape=True,
)

# Load macros template and expose macros
_macros_template = _jinja_env.get_template("macros.html")
_macros = _macros_template.module

_JSONL_IO_LOCK = threading.Lock()
_LOG_IO_LOCK = threading.Lock()
_LOGGER = logging.getLogger("ai_code_sessions")
_PACKAGED_SKILLS = frozenset({"changelog"})


def _packaged_skill_cache_dir() -> Path:
    """Return the cache directory used for materialized packaged skills."""
    return Path(tempfile.gettempdir()) / "ai-code-sessions-packaged-skills"


def _filesystem_resource_path(resource) -> Path | None:
    """Return a filesystem path when the resource is directly backed by one."""
    try:
        candidate = Path(os.fspath(resource))
    except TypeError:
        return None
    return candidate if candidate.exists() else None


def _copy_traversable_tree(resource, destination: Path) -> None:
    """Copy a Traversable resource tree onto the filesystem."""
    if resource.is_dir():
        destination.mkdir(parents=True, exist_ok=True)
        for child in resource.iterdir():
            _copy_traversable_tree(child, destination / child.name)
        return

    destination.parent.mkdir(parents=True, exist_ok=True)
    with resource.open("rb") as src, destination.open("wb") as dst:
        shutil.copyfileobj(src, dst)


def _packaged_skill_path(skill_name: str) -> Path:
    """Return a usable filesystem path for a shipped skill bundle."""
    normalized = (skill_name or "").strip().lower()
    if normalized not in _PACKAGED_SKILLS:
        raise click.ClickException(f"Unsupported skill: {skill_name}")

    skill_dir = importlib_resources.files("ai_code_sessions").joinpath("skills", normalized)
    if not skill_dir.is_dir():
        raise click.ClickException(f"Packaged skill not found: {normalized}")

    skill_path = _filesystem_resource_path(skill_dir)
    if skill_path is not None:
        return skill_path

    materialized_dir = _packaged_skill_cache_dir() / normalized
    if materialized_dir.exists():
        shutil.rmtree(materialized_dir)
    _copy_traversable_tree(skill_dir, materialized_dir)
    return materialized_dir


def get_template(name):
    """Get a Jinja2 template by name."""
    return _jinja_env.get_template(name)


def configure_logging(*, verbosity: int, log_file: Path | None = None) -> None:
    """Configure structured logging for CLI usage."""
    level = logging.WARNING
    if verbosity == 1:
        level = logging.INFO
    elif verbosity >= 2:
        level = logging.DEBUG

    handlers: list[logging.Handler] = []
    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(level)
    handlers.append(stream_handler)

    if log_file is not None:
        log_path = Path(log_file).expanduser()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_path, encoding="utf-8")
        file_handler.setLevel(level)
        handlers.append(file_handler)

    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


# Regex to match git commit output: [branch hash] message
COMMIT_PATTERN = re.compile(r"\[[\w\-/]+ ([a-f0-9]{7,})\] (.+?)(?:\n|$)")

# Regex to detect GitHub repo from git push output (e.g., github.com/owner/repo/pull/new/branch)
GITHUB_REPO_PATTERN = re.compile(r"github\.com/([a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+)/pull/new/")

# Regex to detect GitHub repo from a git remote URL (SSH/HTTPS).
# Supports host aliases like `github.com-work` used in SSH config.
GITHUB_REPO_URL_PATTERN = re.compile(
    r"github\.com(?:-[a-zA-Z0-9_.-]+)?[:/](?P<repo>[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)(?:\.git)?(?:$|[/?#])"
)

PROMPTS_PER_PAGE = 5
LONG_TEXT_THRESHOLD = 300  # Characters - text blocks longer than this are shown in index
SEARCH_INDEX_TEXT_MAX_CHARS = 2000
SEARCH_INDEX_SCHEMA_VERSION = 1
_OUTPUT_PRUNE_GLOBS = ("index.html", "page-*.html", "search_index.json")


def _guard_output_dir_for_clean(output_dir: Path, project_root: Path | None = None) -> None:
    resolved = output_dir.resolve()
    dangerous = {Path("/").resolve(), Path.home().resolve()}
    if project_root is not None:
        dangerous.add(project_root.resolve())
    if resolved in dangerous or len(resolved.parts) < 3:
        raise click.ClickException(f"Refusing to clean dangerous output directory: {resolved}")


def prepare_output_dir(*, output_dir: Path, mode: str, project_root: Path | None = None) -> None:
    mode = (mode or "merge").lower()
    if mode not in ("merge", "overwrite", "clean"):
        raise click.ClickException(f"Invalid output mode: {mode!r}")
    if mode == "clean":
        _guard_output_dir_for_clean(output_dir, project_root)
        if output_dir.exists():
            shutil.rmtree(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        return
    output_dir.mkdir(parents=True, exist_ok=True)
    if mode == "overwrite":
        for pattern in _OUTPUT_PRUNE_GLOBS:
            for path in output_dir.glob(pattern):
                if path.is_file():
                    path.unlink()


def prune_stale_pages(*, output_dir: Path, total_pages: int) -> None:
    if total_pages <= 0:
        return
    pattern = re.compile(r"page-(\d+)\.html$")
    for path in output_dir.glob("page-*.html"):
        match = pattern.match(path.name)
        if not match:
            continue
        try:
            page_num = int(match.group(1))
        except ValueError:
            continue
        if page_num > total_pages:
            path.unlink()


def extract_text_from_content(content):
    """Extract plain text from message content.

    Handles both string content (older format) and array content (newer format).

    Args:
        content: Either a string or a list of content blocks like
                 [{"type": "text", "text": "..."}, {"type": "image", ...}]

    Returns:
        The extracted text as a string, or empty string if no text found.
    """
    if isinstance(content, str):
        return content.strip()
    elif isinstance(content, list):
        # Extract text from content blocks across Claude/Codex message formats.
        texts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") in {"text", "input_text", "output_text"}:
                text = block.get("text", "")
                if text:
                    texts.append(text)
        return " ".join(texts).strip()
    return ""


# Module-level variable for GitHub repo (set by generate_html)
_github_repo = None

# API constants
API_BASE_URL = "https://api.anthropic.com/v1"
ANTHROPIC_VERSION = "2023-06-01"


def get_session_summary(filepath, max_length=200):
    """Extract a human-readable summary from a session file.

    Supports both JSON and JSONL formats.
    Returns a summary string or "(no summary)" if none found.
    """
    filepath = Path(filepath)
    try:
        if filepath.suffix == ".jsonl":
            return _get_jsonl_summary(filepath, max_length)
        else:
            # For JSON files, try to get first user message
            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
            loglines = data.get("loglines", [])
            for entry in loglines:
                if entry.get("type") == "user":
                    msg = entry.get("message", {})
                    content = msg.get("content", "")
                    text = extract_text_from_content(content)
                    if text:
                        if len(text) > max_length:
                            return text[: max_length - 3] + "..."
                        return text
            return "(no summary)"
    except Exception:
        return "(no summary)"


def _get_jsonl_summary(filepath, max_length=200):
    """Extract summary from JSONL file."""

    def _truncate_summary(text: str) -> str:
        if len(text) > max_length:
            return text[: max_length - 3] + "..."
        return text

    def _event_user_message_text(obj: dict) -> str:
        if obj.get("type") != "event_msg":
            return ""
        payload = obj.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "user_message":
            return ""
        message = payload.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
        return ""

    def _user_text_from_jsonl_obj(obj: dict) -> str:
        if obj.get("type") == "user" and not obj.get("isMeta"):
            content = (obj.get("message") or {}).get("content")
            text = extract_text_from_content(content)
            if text and not text.startswith("<"):
                return text

        if obj.get("type") == "message":
            message = obj.get("message")
            if isinstance(message, dict) and message.get("role") == "user":
                text = extract_text_from_content(message.get("content"))
                if text and not text.startswith("<"):
                    return text
            return ""

        if obj.get("type") != "response_item":
            return ""

        payload = obj.get("payload")
        if not isinstance(payload, dict):
            return ""
        if payload.get("type") != "message" or payload.get("role") != "user":
            return ""

        text = extract_text_from_content(payload.get("content"))
        if text and not text.startswith("<"):
            return text
        return ""

    try:
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    # First priority: summary type entries
                    if _looks_like_hermes_session_jsonl(obj):
                        title = obj.get("title")
                        if isinstance(title, str) and title.strip():
                            return _truncate_summary(title.strip())
                    if obj.get("type") == "summary" and obj.get("summary"):
                        return _truncate_summary(obj["summary"])
                except json.JSONDecodeError:
                    continue

        # Second pass: find first non-meta user message
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                text = _event_user_message_text(obj)
                if text:
                    return _truncate_summary(text)

        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    text = _user_text_from_jsonl_obj(obj)
                    if text:
                        return _truncate_summary(text)
                except json.JSONDecodeError:
                    continue
    except Exception:
        pass

    return "(no summary)"


def find_local_sessions(folder, limit=10):
    """Find recent JSONL session files in the given folder.

    Returns a list of (Path, summary) tuples sorted by modification time.
    Excludes agent files and warmup/empty sessions.
    """
    folder = Path(folder)
    if not folder.exists():
        return []

    results = []
    for f in folder.glob("**/*.jsonl"):
        if f.name.startswith("agent-"):
            continue
        summary = get_session_summary(f)
        # Skip boring/empty sessions
        if summary.lower() == "warmup" or summary == "(no summary)":
            continue
        results.append((f, summary))

    # Sort by modification time, most recent first
    results.sort(key=lambda x: x[0].stat().st_mtime, reverse=True)
    return results[:limit]


def get_project_display_name(folder_name):
    """Convert encoded folder name to readable project name.

    Claude Code stores projects in folders like:
    - -home-user-projects-myproject -> myproject
    - -mnt-c-Users-name-Projects-app -> app

    For nested paths under common roots (home, projects, code, Users, etc.),
    extracts the meaningful project portion.
    """
    # Common path prefixes to strip
    prefixes_to_strip = [
        "-home-",
        "-mnt-c-Users-",
        "-mnt-c-users-",
        "-Users-",
    ]

    name = folder_name
    for prefix in prefixes_to_strip:
        if name.lower().startswith(prefix.lower()):
            name = name[len(prefix) :]
            break

    # Split on dashes and find meaningful parts
    parts = name.split("-")

    # Common intermediate directories to skip
    skip_dirs = {"projects", "code", "repos", "src", "dev", "work", "documents"}

    # Find the first meaningful part (after skipping username and common dirs)
    meaningful_parts = []
    found_project = False

    for i, part in enumerate(parts):
        if not part:
            continue
        # Skip the first part if it looks like a username (before common dirs)
        if i == 0 and not found_project:
            # Check if next parts contain common dirs
            remaining = [p.lower() for p in parts[i + 1 :]]
            if any(d in remaining for d in skip_dirs):
                continue
        if part.lower() in skip_dirs:
            found_project = True
            continue
        meaningful_parts.append(part)
        found_project = True

    if meaningful_parts:
        return "-".join(meaningful_parts)

    # Fallback: return last non-empty part or original
    for part in reversed(parts):
        if part:
            return part
    return folder_name


def find_all_sessions(folder, include_agents=False):
    """Find all sessions in a Claude projects folder, grouped by project.

    Returns a list of project dicts, each containing:
    - name: display name for the project
    - path: Path to the project folder
    - sessions: list of session dicts with path, summary, mtime, size

    Sessions are sorted by modification time (most recent first) within each project.
    Projects are sorted by their most recent session.
    """
    folder = Path(folder)
    if not folder.exists():
        return []

    projects = {}

    for session_file in folder.glob("**/*.jsonl"):
        # Skip agent files unless requested
        if not include_agents and session_file.name.startswith("agent-"):
            continue

        # Get summary and skip boring sessions
        summary = get_session_summary(session_file)
        if summary.lower() == "warmup" or summary == "(no summary)":
            continue

        # Get project folder
        project_folder = session_file.parent
        project_key = project_folder.name

        if project_key not in projects:
            projects[project_key] = {
                "name": get_project_display_name(project_key),
                "path": project_folder,
                "sessions": [],
            }

        stat = session_file.stat()
        projects[project_key]["sessions"].append(
            {
                "path": session_file,
                "summary": summary,
                "mtime": stat.st_mtime,
                "size": stat.st_size,
            }
        )

    # Sort sessions within each project by mtime (most recent first)
    for project in projects.values():
        project["sessions"].sort(key=lambda s: s["mtime"], reverse=True)

    # Convert to list and sort projects by most recent session
    result = list(projects.values())
    result.sort(key=lambda p: p["sessions"][0]["mtime"] if p["sessions"] else 0, reverse=True)

    return result


def generate_batch_html(source_folder, output_dir, include_agents=False, progress_callback=None):
    """Generate HTML archive for all sessions in a Claude projects folder.

    Creates:
    - Master index.html listing all projects
    - Per-project directories with index.html listing sessions
    - Per-session directories with transcript pages

    Args:
        source_folder: Path to the Claude projects folder
        output_dir: Path for output archive
        include_agents: Whether to include agent-* session files
        progress_callback: Optional callback(project_name, session_name, current, total)
            called after each session is processed

    Returns statistics dict with total_projects, total_sessions, failed_sessions, output_dir.
    """
    source_folder = Path(source_folder)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # Find all sessions
    projects = find_all_sessions(source_folder, include_agents=include_agents)

    # Calculate total for progress tracking
    total_session_count = sum(len(p["sessions"]) for p in projects)
    processed_count = 0
    successful_sessions = 0
    failed_sessions = []

    module_override = sys.modules.get("ai_code_sessions")
    generate_fn = getattr(module_override, "generate_html", generate_html) if module_override else generate_html

    # Process each project
    for project in projects:
        project_dir = output_dir / project["name"]
        project_dir.mkdir(exist_ok=True)

        # Process each session
        for session in project["sessions"]:
            session_name = session["path"].stem
            session_dir = project_dir / session_name

            # Generate transcript HTML with error handling
            try:
                generate_fn(session["path"], session_dir)
                successful_sessions += 1
            except Exception as e:
                failed_sessions.append(
                    {
                        "project": project["name"],
                        "session": session_name,
                        "error": str(e),
                    }
                )

            processed_count += 1

            # Call progress callback if provided
            if progress_callback:
                progress_callback(project["name"], session_name, processed_count, total_session_count)

        # Generate project index
        _generate_project_index(project, project_dir)

    # Generate master index
    _generate_master_index(projects, output_dir)

    return {
        "total_projects": len(projects),
        "total_sessions": successful_sessions,
        "failed_sessions": failed_sessions,
        "output_dir": output_dir,
    }


def _generate_project_index(project, output_dir):
    """Generate index.html for a single project."""
    template = get_template("project_index.html")

    # Format sessions for template
    sessions_data = []
    for session in project["sessions"]:
        mod_time = datetime.fromtimestamp(session["mtime"])
        sessions_data.append(
            {
                "name": session["path"].stem,
                "summary": session["summary"],
                "date": mod_time.strftime("%Y-%m-%d %H:%M"),
                "size_kb": session["size"] / 1024,
            }
        )

    html_content = template.render(
        project_name=project["name"],
        sessions=sessions_data,
        session_count=len(sessions_data),
        css=CSS,
        js=JS,
    )

    output_path = output_dir / "index.html"
    output_path.write_text(html_content, encoding="utf-8")


def _generate_master_index(projects, output_dir):
    """Generate master index.html listing all projects."""
    template = get_template("master_index.html")

    # Format projects for template
    projects_data = []
    total_sessions = 0

    for project in projects:
        session_count = len(project["sessions"])
        total_sessions += session_count

        # Get most recent session date
        if project["sessions"]:
            most_recent = datetime.fromtimestamp(project["sessions"][0]["mtime"])
            recent_date = most_recent.strftime("%Y-%m-%d")
        else:
            recent_date = "N/A"

        projects_data.append(
            {
                "name": project["name"],
                "session_count": session_count,
                "recent_date": recent_date,
            }
        )

    html_content = template.render(
        projects=projects_data,
        total_projects=len(projects),
        total_sessions=total_sessions,
        css=CSS,
        js=JS,
    )

    output_path = output_dir / "index.html"
    output_path.write_text(html_content, encoding="utf-8")


def _peek_first_jsonl_object(filepath: Path):
    """Return the first JSON object (dict) from a JSONL file, or None."""
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                return obj
    return None


def _read_first_codex_session_meta_payload(filepath: Path) -> dict | None:
    """Return the first session_meta payload dict from a Codex rollout JSONL."""
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "session_meta":
                    continue
                payload = obj.get("payload")
                return payload if isinstance(payload, dict) else None
    except OSError:
        return None
    return None


def _is_explicit_codex_subagent_from_session_meta_payload(payload: dict | None) -> bool:
    """Return True only for explicit subagent provenance via source.subagent.thread_spawn."""
    if not isinstance(payload, dict):
        return False
    source = payload.get("source")
    if not isinstance(source, dict):
        return False
    subagent = source.get("subagent")
    if not isinstance(subagent, dict):
        return False
    return isinstance(subagent.get("thread_spawn"), dict)


def _is_non_top_level_codex_source_from_session_meta_payload(payload: dict | None) -> bool:
    """Return True when session_meta marks the rollout as a non-top-level Codex source."""
    if not isinstance(payload, dict):
        return False
    source = payload.get("source")
    if not isinstance(source, dict):
        return False
    subagent = source.get("subagent")
    if isinstance(subagent, str):
        return bool(subagent.strip())
    if isinstance(subagent, dict):
        return bool(subagent)
    return False


def _looks_like_codex_rollout_jsonl(first_obj: dict) -> bool:
    if not isinstance(first_obj, dict):
        return False
    return (
        "payload" in first_obj
        and "timestamp" in first_obj
        and first_obj.get("type") in {"session_meta", "response_item", "event_msg"}
    )


def _looks_like_omp_session_jsonl(first_obj: dict) -> bool:
    if not isinstance(first_obj, dict):
        return False
    obj_type = first_obj.get("type")
    return (obj_type == "title" and "pad" in first_obj) or (
        obj_type == "session" and "cwd" in first_obj and "id" in first_obj
    )


def _looks_like_hermes_session_jsonl(first_obj: dict) -> bool:
    return (
        isinstance(first_obj, dict)
        and isinstance(first_obj.get("id"), str)
        and isinstance(first_obj.get("profile_name"), str)
        and isinstance(first_obj.get("messages"), list)
    )


def _hermes_timestamp(value: object) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return ""
    if isinstance(value, str):
        try:
            numeric = float(value)
        except ValueError:
            numeric = None
        if numeric is not None:
            try:
                return datetime.fromtimestamp(numeric, timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                return ""
        parsed = _parse_iso8601(value)
        return parsed.astimezone(timezone.utc).isoformat() if parsed else ""
    return ""


def _hermes_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else str(value)


def _hermes_tool_result(message: dict) -> dict:
    raw_content = message.get("content")
    payload = _safe_json_loads(raw_content) if isinstance(raw_content, str) else raw_content
    if isinstance(payload, dict):
        output = payload.get("output", payload.get("stdout", raw_content))
        error = payload.get("error") or message.get("error")
        stderr = payload.get("stderr") or message.get("stderr")
        exit_code = payload.get("exit_code", message.get("exit_code"))
    else:
        output = raw_content
        error = message.get("error")
        stderr = message.get("stderr")
        exit_code = message.get("exit_code")
    if isinstance(exit_code, str):
        try:
            exit_code = int(exit_code)
        except ValueError:
            exit_code = None
    if error:
        output = f"{_hermes_text(output)}\nError: {_hermes_text(error)}".strip()
    if stderr:
        output = f"{_hermes_text(output)}\n{_hermes_text(stderr)}".strip()
    failed_exit = isinstance(exit_code, (int, float)) and not isinstance(exit_code, bool) and exit_code != 0
    tool_uid = message.get("tool_call_uid")
    if not isinstance(tool_uid, str) or not tool_uid:
        tool_uid = message.get("tool_call_id") or message.get("toolCallId")
    return {
        "type": "tool_result",
        "tool_use_id": tool_uid,
        "content": _hermes_text(output),
        "is_error": bool(message.get("is_error") or message.get("isError") or error or failed_exit),
    }


def _parse_hermes_session_jsonl(filepath: Path) -> dict:
    """Convert one validated Hermes logical session to the shared logline format."""
    _, sessions = _read_hermes_export(Path(filepath))
    if not sessions:
        raise ValueError("Hermes export contains no session records")

    if sessions[0].get(_HERMES_ARTIFACT_ROOT_KEY) == sessions[0].get("id"):
        _hermes_logical_identity(sessions)
    else:
        groups = _hermes_group_records(sessions)
        if len(sessions) == 1:
            pass
        elif len(groups) != 1 or len(groups[0][1]) != len(sessions):
            raise ValueError("Hermes export contains unrelated sessions; parse one logical chain at a time")
        else:
            sessions = groups[0][1]

    meta = {"session_id": sessions[0]["id"]}
    meta.update(
        {
            key: sessions[0][key]
            for key in ("profile_name", "transport_profile", "source", "parent_session_id", "cwd", "git_repo_root")
            if key in sessions[0]
        }
    )
    loglines = []
    if (
        sessions[0].get("hidden")
        or sessions[0].get("source") == "tool"
        or _hermes_model_config(sessions[0]).get("_delegate_from")
    ):
        return {"loglines": loglines, "meta": meta, "source_format": "hermes_jsonl"}

    latest_by_uid = {}
    for session in sessions:
        if session.get("hidden"):
            continue
        for row in session["messages"]:
            if isinstance(row, dict):
                message_uid = row.get("message_uid")
                if isinstance(message_uid, str) and message_uid:
                    latest_by_uid[message_uid] = row

    for session in sessions:
        if session.get("hidden"):
            continue
        for row in session["messages"]:
            if not isinstance(row, dict) or row.get("hidden") or row.get("is_hidden"):
                continue
            if row.get("display_kind") in {"hidden", "system", "session_meta"}:
                continue
            role = row.get("role")
            if role in {"system", "developer", "session_meta"}:
                continue
            compacted = bool(row.get("compacted"))
            if not row.get("active") and not compacted:
                continue
            message_uid = row.get("message_uid")
            if isinstance(message_uid, str) and message_uid and latest_by_uid[message_uid] is not row:
                continue
            timestamp = _hermes_timestamp(row.get("timestamp"))

            if role == "tool":
                message = {"role": "assistant", "content": [_hermes_tool_result(row)]}
                logline_type = "assistant"
            elif role in {"user", "assistant"}:
                blocks = []
                content = row.get("content")
                if isinstance(content, str) and content:
                    blocks.append({"type": "text", "text": content})
                elif isinstance(content, list):
                    blocks.extend(block for block in content if isinstance(block, dict))
                if role == "assistant":
                    tool_calls = row.get("tool_calls")
                    tool_uids = _safe_json_loads(row.get("tool_call_uids"))
                    tool_uids = tool_uids if isinstance(tool_uids, dict) else {}
                    occurrences = {}
                    for call in tool_calls if isinstance(tool_calls, list) else []:
                        if not isinstance(call, dict):
                            continue
                        call_id = call.get("id") or call.get("call_id") or ""
                        tool_uid = tool_uids.get(call_id) if isinstance(call_id, str) else None
                        if isinstance(tool_uid, list):
                            occurrence = occurrences.get(call_id, 0)
                            occurrences[call_id] = occurrence + 1
                            tool_uid = tool_uid[occurrence] if occurrence < len(tool_uid) else None
                        if not isinstance(tool_uid, str) or not tool_uid:
                            tool_uid = call_id
                        function = call.get("function") if isinstance(call.get("function"), dict) else {}
                        arguments = _safe_json_loads(function.get("arguments"))
                        if not isinstance(arguments, dict):
                            arguments = {"arguments": arguments} if arguments is not None else {}
                        blocks.append(
                            {
                                "type": "tool_use",
                                "name": function.get("name") or call.get("name") or "Unknown tool",
                                "input": arguments,
                                "id": tool_uid,
                            }
                        )
                if not blocks:
                    continue
                message = {"role": role, "content": blocks}
                logline_type = role
            else:
                continue

            logline = {"type": logline_type, "timestamp": timestamp, "message": message}
            if row.get("absorbed_message_uids") is not None or (
                compacted and (row.get("is_summary") or row.get("is_compact_summary") or row.get("summary"))
            ):
                logline["isCompactSummary"] = True
            loglines.append(logline)
    return {"loglines": loglines, "meta": meta, "source_format": "hermes_jsonl"}


def _read_omp_session_header(filepath: Path) -> dict | None:
    """Return the first OMP session header object from a JSONL file."""
    parsed_count = 0
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                parsed_count += 1
                if obj.get("type") == "session":
                    return obj
                if parsed_count >= 5:
                    return None
    except OSError:
        return None
    return None


def parse_session_file(filepath):
    """Parse a session file and return normalized data.

    Supports JSON and JSONL formats from Claude Code, Codex CLI, OMP, and
    Hermes native exports.

    Returns a dict with 'loglines' key containing normalized entries.
    """
    filepath = Path(filepath)

    if filepath.suffix == ".jsonl":
        first = _peek_first_jsonl_object(filepath)
        if first and _looks_like_codex_rollout_jsonl(first):
            return _parse_codex_rollout_jsonl(filepath)
        if first and _looks_like_omp_session_jsonl(first):
            return _parse_omp_session_jsonl(filepath)
        if first and _looks_like_hermes_session_jsonl(first):
            return _parse_hermes_session_jsonl(filepath)
        return _parse_claude_jsonl_file(filepath)

    # Standard JSON format (Claude web JSON export)
    with open(filepath, "r", encoding="utf-8") as f:
        return json.load(f)


def _parse_claude_jsonl_file(filepath: Path):
    """Parse Claude Code JSONL file and convert to standard format."""
    loglines = []

    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                entry_type = obj.get("type")

                # Skip non-message entries
                if entry_type not in ("user", "assistant"):
                    continue

                # Convert to standard format
                entry = {
                    "type": entry_type,
                    "timestamp": obj.get("timestamp", ""),
                    "message": obj.get("message", {}),
                }

                # Preserve isCompactSummary if present
                if obj.get("isCompactSummary"):
                    entry["isCompactSummary"] = True

                loglines.append(entry)
            except json.JSONDecodeError:
                continue

    return {"loglines": loglines, "source_format": "claude_jsonl"}


def _safe_json_loads(value):
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _infer_is_error_from_exec_output(output_text: str) -> bool:
    if not isinstance(output_text, str):
        return False
    m = re.search(r"Process exited with code (\\d+)", output_text)
    if not m:
        return False
    try:
        return int(m.group(1)) != 0
    except ValueError:
        return False


def _infer_exit_code_from_exec_output(output_text: str) -> int | None:
    if not isinstance(output_text, str):
        return None
    m = re.search(r"Process exited with code (\\d+)", output_text)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def _codex_convert_message_content(content):
    """Convert Codex message content blocks to Claude-like content blocks."""
    blocks = []
    if isinstance(content, str):
        if content:
            blocks.append({"type": "text", "text": content})
        return blocks
    if not isinstance(content, list):
        return blocks
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type in ("input_text", "output_text"):
            text = block.get("text", "")
            if text:
                blocks.append({"type": "text", "text": text})
        elif block_type == "output_image":
            # Preserve image blocks if present (Codex may store these in OpenAI-style)
            # Expected shape: {type: "output_image", image_url: {url: "data:..."}} etc.
            # Fall back to JSON rendering if we can't map cleanly.
            blocks.append({"type": "text", "text": json.dumps(block, ensure_ascii=False)})
        else:
            blocks.append({"type": "text", "text": json.dumps(block, ensure_ascii=False)})
    return blocks


def _parse_codex_rollout_jsonl(filepath: Path):
    """Parse Codex CLI rollout JSONL and convert to standard format.

    The Codex rollout format consists of lines with:
    {timestamp, type, payload}
    """
    loglines = []
    meta = {}

    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue

            outer_type = obj.get("type")
            ts = obj.get("timestamp", "")
            payload = obj.get("payload", {}) if isinstance(obj.get("payload"), dict) else {}

            if outer_type == "session_meta":
                meta = {
                    "session_id": payload.get("id"),
                    "timestamp": payload.get("timestamp"),
                    "cwd": payload.get("cwd"),
                    "originator": payload.get("originator"),
                    "cli_version": payload.get("cli_version"),
                }
                git_payload = payload.get("git") if isinstance(payload.get("git"), dict) else {}
                git_meta: dict[str, str] = {}
                for key in ("commit_hash", "branch", "repository_url"):
                    value = git_payload.get(key)
                    if isinstance(value, str) and value.strip():
                        git_meta[key] = value.strip()
                if git_meta:
                    meta["git"] = git_meta
                continue

            if outer_type != "response_item":
                continue

            item_type = payload.get("type")
            if item_type == "message":
                role = payload.get("role")
                if role not in ("user", "assistant"):
                    continue
                content = payload.get("content", [])
                message = {"role": role, "content": _codex_convert_message_content(content)}
                loglines.append({"type": role, "timestamp": ts, "message": message})
                continue

            if item_type == "function_call":
                tool_name = payload.get("name", "Unknown tool")
                call_id = payload.get("call_id", "")
                args = _safe_json_loads(payload.get("arguments", ""))
                tool_input = args if isinstance(args, dict) else {"arguments": args}
                block = {"type": "tool_use", "name": tool_name, "input": tool_input, "id": call_id}
                message = {"role": "assistant", "content": [block]}
                loglines.append({"type": "assistant", "timestamp": ts, "message": message})
                continue

            if item_type == "custom_tool_call":
                tool_name = payload.get("name", "Unknown tool")
                call_id = payload.get("call_id", "")
                status = payload.get("status")
                input_value = payload.get("input")
                tool_input = {}
                if status:
                    tool_input["status"] = status
                if isinstance(input_value, dict):
                    tool_input.update(input_value)
                elif input_value is not None:
                    tool_input["input"] = input_value
                block = {"type": "tool_use", "name": tool_name, "input": tool_input, "id": call_id}
                message = {"role": "assistant", "content": [block]}
                loglines.append({"type": "assistant", "timestamp": ts, "message": message})
                continue

            if item_type == "function_call_output":
                output = payload.get("output", "")
                call_id = payload.get("call_id", "")
                is_error = _infer_is_error_from_exec_output(output)
                block = {
                    "type": "tool_result",
                    "tool_use_id": call_id or None,
                    "content": output,
                    "is_error": is_error,
                }
                message = {"role": "assistant", "content": [block]}
                loglines.append({"type": "assistant", "timestamp": ts, "message": message})
                continue

            if item_type == "reasoning":
                summary = payload.get("summary", [])
                parts = []
                if isinstance(summary, list):
                    for s in summary:
                        if isinstance(s, dict) and s.get("type") == "summary_text":
                            txt = s.get("text")
                            if txt:
                                parts.append(txt)
                thinking_text = "\n\n".join(parts).strip()
                if thinking_text:
                    block = {"type": "thinking", "thinking": thinking_text}
                    message = {"role": "assistant", "content": [block]}
                    loglines.append({"type": "assistant", "timestamp": ts, "message": message})
                continue

    return {"loglines": loglines, "meta": meta, "source_format": "codex_rollout"}


def _omp_user_content_blocks(content) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list):
        return []

    blocks: list[dict] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text = block.get("text")
            if text:
                blocks.append({"type": "text", "text": text})
    return blocks


def _omp_assistant_content_blocks(content) -> list[dict]:
    if not isinstance(content, list):
        return []

    blocks: list[dict] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text":
            text = block.get("text")
            if text:
                blocks.append({"type": "text", "text": text})
        elif block_type == "thinking":
            thinking = block.get("thinking")
            if thinking:
                blocks.append({"type": "thinking", "thinking": thinking})
        elif block_type == "toolCall":
            tool_name = block.get("name") or "Unknown tool"
            call_id = block.get("id") or ""
            arguments = block.get("arguments")
            tool_input = arguments if isinstance(arguments, dict) else {"arguments": arguments}
            blocks.append({"type": "tool_use", "name": tool_name, "input": tool_input, "id": call_id})
    return blocks


def _omp_tool_result_text(content) -> str:
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = block.get("text")
        if text:
            parts.append(text)
    return "\n".join(parts)


def _parse_omp_session_jsonl(filepath: Path):
    """Parse OMP session JSONL and convert to standard format."""
    loglines = []
    header = _read_omp_session_header(filepath) or {}
    meta = {}
    for target_key, source_key in (
        ("session_id", "id"),
        ("timestamp", "timestamp"),
        ("cwd", "cwd"),
        ("title", "title"),
    ):
        value = header.get(source_key)
        if isinstance(value, str) and value.strip():
            meta[target_key] = value.strip()

    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict) or entry.get("type") != "message":
                continue

            ts = entry.get("timestamp", "")
            message_obj = entry.get("message")
            if not isinstance(message_obj, dict):
                continue
            role = message_obj.get("role")

            if role == "user":
                blocks = _omp_user_content_blocks(message_obj.get("content"))
                if blocks:
                    message = {"role": "user", "content": blocks}
                    loglines.append({"type": "user", "timestamp": ts, "message": message})
                continue

            if role == "assistant":
                blocks = _omp_assistant_content_blocks(message_obj.get("content"))
                if blocks:
                    message = {"role": "assistant", "content": blocks}
                    loglines.append({"type": "assistant", "timestamp": ts, "message": message})
                continue

            if role == "toolResult":
                block = {
                    "type": "tool_result",
                    "tool_use_id": message_obj.get("toolCallId"),
                    "content": _omp_tool_result_text(message_obj.get("content")),
                    "is_error": bool(message_obj.get("isError")),
                }
                message = {"role": "assistant", "content": [block]}
                loglines.append({"type": "assistant", "timestamp": ts, "message": message})
                continue

    return {"loglines": loglines, "meta": meta, "source_format": "omp_session"}


def _parse_iso8601(value: str):
    if not value or not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


CHANGELOG_ENTRY_SCHEMA_VERSION = 1
_AUTO_CHANGELOG_TRANSCRIPT_FIELD = object()

_NATIVE_SESSION_IDENTITY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["tool", "native_source_path", "start"],
    "properties": {
        "tool": {"type": "string", "minLength": 1},
        "native_source_path": {"type": "string", "minLength": 1},
        "start": {"type": "string", "minLength": 1},
        "end": {"type": "string", "minLength": 1},
        "profile_name": {"type": "string", "minLength": 1},
        "session_id": {"type": "string", "minLength": 1},
    },
    "allOf": [
        {
            "if": {"properties": {"tool": {"const": "hermes"}}, "required": ["tool"]},
            "then": {"required": ["profile_name", "session_id"]},
        }
    ],
}
_NATIVE_SESSION_PROVENANCE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "profile_name",
        "transport_profile",
        "physical_session_ids",
        "transport_profiles",
        "raw_export_paths",
    ],
    "properties": {
        "profile_name": {"type": "string", "minLength": 1},
        "transport_profile": {"type": ["string", "null"], "minLength": 1},
        "physical_session_ids": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
        "transport_profiles": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "raw_export_paths": {"type": "array", "items": {"type": "string", "minLength": 1}},
    },
}


_CHANGELOG_ENTRY_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "run_id",
        "created_at",
        "tool",
        "actor",
        "project",
        "project_root",
        "label",
        "start",
        "end",
        "session_dir",
        "continuation_of_run_id",
        "transcript",
        "summary",
        "bullets",
        "tags",
        "touched_files",
        "tests",
        "commits",
    ],
    "properties": {
        "schema_version": {"type": "integer", "const": CHANGELOG_ENTRY_SCHEMA_VERSION},
        "run_id": {"type": "string", "minLength": 1},
        "created_at": {"type": "string", "minLength": 1},
        "tool": {"type": "string", "enum": ["codex", "claude", "omp", "hermes", "unknown"]},
        "actor": {"type": "string", "minLength": 1},
        "project": {"type": "string", "minLength": 1},
        "project_root": {"type": "string", "minLength": 1},
        "label": {"type": ["string", "null"]},
        "start": {"type": "string", "minLength": 1},
        "end": {"type": "string", "minLength": 1},
        "session_dir": {"type": "string", "minLength": 1},
        "continuation_of_run_id": {"type": ["string", "null"]},
        "transcript": {
            "type": "object",
            "additionalProperties": False,
            "required": ["output_dir", "index_html", "source_jsonl", "source_match_json"],
            "properties": {
                "output_dir": {"type": ["string", "null"], "minLength": 1},
                "index_html": {"type": ["string", "null"], "minLength": 1},
                "source_jsonl": {"type": "string", "minLength": 1},
                "source_match_json": {"type": ["string", "null"], "minLength": 1},
            },
        },
        "source": {
            "type": "object",
            "additionalProperties": False,
            "required": ["kind", "identity"],
            "properties": {
                "kind": {"type": "string", "const": "native_session"},
                "identity": _NATIVE_SESSION_IDENTITY_SCHEMA,
                "provenance": _NATIVE_SESSION_PROVENANCE_SCHEMA,
            },
            "allOf": [
                {
                    "if": {
                        "properties": {"identity": {"properties": {"tool": {"const": "hermes"}}}},
                        "required": ["identity"],
                    },
                    "then": {"required": ["provenance"]},
                }
            ],
        },
        "summary": {"type": "string", "minLength": 1, "maxLength": 500},
        "bullets": {
            "type": "array",
            "minItems": 1,
            "maxItems": 12,
            "items": {"type": "string", "minLength": 1},
        },
        "tags": {
            "type": "array",
            "minItems": 0,
            "maxItems": 24,
            "items": {"type": "string", "minLength": 1, "maxLength": 64},
        },
        "touched_files": {
            "type": "object",
            "additionalProperties": False,
            "required": ["created", "modified", "deleted", "moved"],
            "properties": {
                "created": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "modified": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "deleted": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "moved": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["from", "to"],
                        "properties": {
                            "from": {"type": "string", "minLength": 1},
                            "to": {"type": "string", "minLength": 1},
                        },
                    },
                },
            },
        },
        "tests": {
            "type": "array",
            "minItems": 0,
            "maxItems": 50,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["cmd", "result"],
                "properties": {
                    "cmd": {"type": "string", "minLength": 1, "maxLength": 500},
                    "result": {"type": "string", "enum": ["pass", "fail", "unknown"]},
                },
            },
        },
        "commits": {
            "type": "array",
            "minItems": 0,
            "maxItems": 50,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["hash", "message"],
                "properties": {
                    "hash": {"type": "string", "minLength": 4, "maxLength": 64},
                    "message": {"type": "string", "minLength": 1, "maxLength": 300},
                },
            },
        },
        "notes": {"type": ["string", "null"], "maxLength": 800},
    },
}

_CHANGELOG_CODEX_OUTPUT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "additionalProperties": False,
    # Codex structured outputs require `required` to include every key in
    # `properties`. Optional fields should still be present (use null).
    "required": ["summary", "bullets", "tags", "notes"],
    "properties": {
        "summary": {"type": "string", "minLength": 1, "maxLength": 500},
        "bullets": {
            "type": "array",
            "minItems": 1,
            "maxItems": 12,
            "items": {"type": "string", "minLength": 1},
        },
        "tags": {
            "type": "array",
            "minItems": 0,
            "maxItems": 24,
            "items": {"type": "string", "minLength": 1, "maxLength": 64},
        },
        "notes": {"type": ["string", "null"], "maxLength": 800},
    },
}


def _sanitize_changelog_text(text: str) -> str:
    """Remove non-printable characters and known garbage ranges.

    Preserves Unicode (including emoji and non-English text) while filtering
    control characters and known corruption ranges.
    """
    if not text:
        return ""
    return "".join(c for c in text if c.isprintable() and not _UNICODE_GARBAGE_RE.search(c))


def _canonicalize_iso8601_utc(value: str) -> str | None:
    """Normalize an ISO-8601 timestamp string to UTC with a canonical offset."""

    dt = _parse_iso8601(value)
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat()


def _canonical_session_identity_for_source(
    *,
    tool: str,
    source_jsonl: Path,
    start: str,
    end: str,
    session_id: str | None = None,
    profile_name: str | None = None,
    logical_root_session_id: str | None = None,
) -> dict:
    """Build the canonical identity for a native session source."""

    tool_value = (tool or "unknown").strip().lower() if isinstance(tool, str) else "unknown"
    start_value = _canonicalize_iso8601_utc(start) or (start.strip() if isinstance(start, str) else "")
    session_id_value = session_id.strip() if isinstance(session_id, str) else ""

    identity = {
        "tool": tool_value,
        "native_source_path": str(Path(source_jsonl).resolve()),
        "start": start_value,
    }
    if tool_value == "hermes":
        profile_value = profile_name.strip() if isinstance(profile_name, str) else ""
        root_id_value = logical_root_session_id.strip() if isinstance(logical_root_session_id, str) else ""
        if not profile_value or not root_id_value:
            raise ValueError("Hermes session identity requires profile_name and logical_root_session_id")
        identity["profile_name"] = profile_value
        identity["session_id"] = root_id_value
    elif session_id_value:
        identity["session_id"] = session_id_value
    return identity


def _entry_session_identity(entry: dict) -> dict | None:
    """Return the canonical native-session identity for a changelog entry."""
    if not isinstance(entry, dict):
        return None

    source = entry.get("source")
    if isinstance(source, dict):
        identity = source.get("identity")
        if isinstance(identity, dict):
            identity_tool = identity.get("tool")
            identity_source_jsonl = identity.get("native_source_path")
            identity_start = identity.get("start")
            identity_end = identity.get("end")
            identity_session_id = identity.get("session_id")
            if isinstance(identity_tool, str) and identity_tool.strip().lower() == "hermes":
                if str(entry.get("tool") or "").strip().lower() != "hermes":
                    raise ValueError("Stored Hermes identity has a mismatched top-level tool")
                profile_name = identity.get("profile_name")
                root_id = identity.get("session_id")
                if not all(
                    isinstance(value, str) and value.strip()
                    for value in (profile_name, root_id, identity_source_jsonl, identity_start)
                ):
                    raise ValueError("Stored Hermes identity is missing profile, session, source, or start fields")
                # Persisted identity must survive moving evidence between hosts.
                return _canonical_session_identity_for_source(
                    tool=identity_tool,
                    source_jsonl=Path(identity_source_jsonl),
                    start=identity_start,
                    end=identity_end if isinstance(identity_end, str) else "",
                    profile_name=profile_name,
                    logical_root_session_id=root_id,
                )

            if (
                isinstance(identity_tool, str)
                and identity_tool.strip()
                and isinstance(identity_source_jsonl, str)
                and identity_source_jsonl.strip()
                and isinstance(identity_start, str)
                and identity_start.strip()
            ):
                canonical_identity = _canonical_session_identity_for_source(
                    tool=identity_tool,
                    source_jsonl=Path(identity_source_jsonl),
                    start=identity_start,
                    end=identity_end if isinstance(identity_end, str) else "",
                    session_id=identity_session_id if isinstance(identity_session_id, str) else None,
                )
                if canonical_identity["start"]:
                    if "session_id" not in canonical_identity:
                        transcript_source_path = _entry_transcript_source_jsonl(entry)
                        discovered_session_id = _native_session_id_for_source(
                            tool=canonical_identity["tool"],
                            source_jsonl=transcript_source_path,
                        )
                        if discovered_session_id is not None:
                            canonical_identity["session_id"] = discovered_session_id
                    return canonical_identity

    if str(entry.get("tool") or "").strip().lower() == "hermes":
        raise ValueError("Stored Hermes entry is missing canonical source identity")

    tool = entry.get("tool")
    start = entry.get("start")
    end = entry.get("end")
    if not isinstance(tool, str) or not tool.strip():
        return None
    if not isinstance(start, str) or not start.strip():
        return None
    if not isinstance(end, str) or not end.strip():
        return None

    transcript = entry.get("transcript")
    source_jsonl = transcript.get("source_jsonl") if isinstance(transcript, dict) else None
    source_match_json = transcript.get("source_match_json") if isinstance(transcript, dict) else None
    return _canonical_session_identity_from_transcript(
        tool=tool,
        start=start,
        end=end,
        source_jsonl=source_jsonl,
        source_match_json=source_match_json,
    )


def _entry_transcript_source_jsonl(entry: dict) -> Path | None:
    """Return the transcript source JSONL path for an entry, if present."""

    if not isinstance(entry, dict):
        return None
    transcript = entry.get("transcript")
    source_jsonl = transcript.get("source_jsonl") if isinstance(transcript, dict) else None
    if not isinstance(source_jsonl, str) or not source_jsonl.strip():
        return None
    return Path(source_jsonl).expanduser()


def _canonical_session_identity_from_transcript(
    *,
    tool: str,
    start: str,
    end: str,
    source_jsonl: str | Path | None,
    source_match_json: str | Path | None,
) -> dict | None:
    if not isinstance(tool, str) or not tool.strip():
        return None
    if not isinstance(start, str) or not start.strip():
        return None
    if not isinstance(end, str) or not end.strip():
        return None
    if tool.strip().lower() == "hermes":
        if not isinstance(source_jsonl, (str, Path)) or not str(source_jsonl).strip():
            raise ValueError("Hermes session identity requires a readable logical artifact")
        source_path = Path(source_jsonl).expanduser().resolve()
        profile_name, root_id = _hermes_logical_identity_from_source(source_path)
        return _canonical_session_identity_for_source(
            tool=tool,
            source_jsonl=source_path,
            start=start,
            end=end,
            profile_name=profile_name,
            logical_root_session_id=root_id,
        )

    native_source_path = _native_source_path_from_match_metadata(source_match_json)
    if native_source_path is None:
        if not isinstance(source_jsonl, (str, Path)) or not str(source_jsonl).strip():
            return None
        native_source_path = _resolve_native_source_path_from_transcript(
            tool=tool,
            source_jsonl=Path(source_jsonl),
            start=start,
            end=end,
        )

    transcript_source_path = Path(source_jsonl).expanduser() if isinstance(source_jsonl, (str, Path)) else None
    session_id = _native_session_id_for_source(tool=tool, source_jsonl=transcript_source_path)
    if session_id is None:
        session_id = _native_session_id_for_source(tool=tool, source_jsonl=native_source_path)

    return _canonical_session_identity_for_source(
        tool=tool,
        source_jsonl=native_source_path,
        start=start,
        end=end,
        session_id=session_id,
    )


def _native_session_id_for_source(*, tool: str, source_jsonl: Path | None) -> str | None:
    normalized_tool = (tool or "").strip().lower()
    if not isinstance(source_jsonl, Path):
        return None
    source_path = source_jsonl.expanduser()
    if not source_path.exists():
        return None
    try:
        if normalized_tool == "codex":
            _, _, _, session_id = _codex_rollout_session_times(source_path)
        elif normalized_tool == "claude":
            _, _, _, session_id = _claude_session_times(source_path)
        elif normalized_tool == "omp":
            _, _, _, session_id = _omp_session_times(source_path)
        else:
            return None
    except Exception:
        return None
    if isinstance(session_id, str) and session_id.strip():
        return session_id.strip()
    return None


def _native_source_path_from_match_metadata(source_match_json: str | Path | None) -> Path | None:
    if not isinstance(source_match_json, (str, Path)):
        return None
    match_path = Path(source_match_json).expanduser()
    if not str(match_path).strip() or not match_path.exists():
        return None
    try:
        data = json.loads(match_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    best = data.get("best") if isinstance(data, dict) else None
    best_path = best.get("path") if isinstance(best, dict) else None
    if not isinstance(best_path, str) or not best_path.strip():
        return None
    return Path(best_path).expanduser().resolve()


def _resolve_native_source_path_from_transcript(*, tool: str, source_jsonl: Path, start: str, end: str) -> Path:
    source_path = Path(source_jsonl).expanduser().resolve()
    normalized_tool = (tool or "").strip().lower()
    if normalized_tool not in {"codex", "claude"}:
        return source_path

    if normalized_tool == "codex":
        _, _, _, transcript_session_id = _codex_rollout_session_times(source_path)
    else:
        _, _, _, transcript_session_id = _claude_session_times(source_path)

    start_dt = _parse_iso8601(start)
    end_dt = _parse_iso8601(end)
    if start_dt is None or end_dt is None:
        return source_path

    discover_native_sessions = _discover_native_sessions
    module_override = sys.modules.get("ai_code_sessions")
    if module_override is not None:
        discover_native_sessions = getattr(module_override, "_discover_native_sessions", discover_native_sessions)

    try:
        candidates = discover_native_sessions(tools=(normalized_tool,), since=start_dt, until=end_dt)
    except Exception:
        return source_path

    target_session_id = transcript_session_id.strip() if isinstance(transcript_session_id, str) else None
    canonical_start = _canonicalize_iso8601_utc(start)
    canonical_end = _canonicalize_iso8601_utc(end)
    matches: list[Path] = []

    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        candidate_path = candidate.get("source_jsonl")
        if not isinstance(candidate_path, str) or not candidate_path.strip():
            continue

        candidate_session_id = candidate.get("session_id")
        if target_session_id and isinstance(candidate_session_id, str) and candidate_session_id == target_session_id:
            matches.append(Path(candidate_path).expanduser().resolve())
            continue

        candidate_start = candidate.get("start")
        candidate_end = candidate.get("end")
        if (
            canonical_start
            and canonical_end
            and isinstance(candidate_start, str)
            and isinstance(candidate_end, str)
            and _canonicalize_iso8601_utc(candidate_start) == canonical_start
            and _canonicalize_iso8601_utc(candidate_end) == canonical_end
        ):
            matches.append(Path(candidate_path).expanduser().resolve())

    if not matches:
        return source_path
    if len(matches) == 1:
        return matches[0]
    if source_path in matches:
        return source_path
    return matches[0]


def _session_identity_key(identity: dict | None) -> tuple[str, ...] | None:
    if not isinstance(identity, dict):
        return None
    tool = identity.get("tool")
    if isinstance(tool, str) and tool.strip().lower() == "hermes":
        profile_name = identity.get("profile_name")
        root_id = identity.get("session_id")
        if not all(isinstance(value, str) and value.strip() for value in (profile_name, root_id)):
            return None
        return "hermes", profile_name, root_id
    session_id = identity.get("session_id")
    native_source_path = identity.get("native_source_path")
    start = identity.get("start")
    if not isinstance(tool, str) or not tool.strip():
        return None
    if isinstance(session_id, str) and session_id.strip():
        return "session_id", tool, session_id
    if not all(isinstance(value, str) and value.strip() for value in (native_source_path, start)):
        return None
    return "path_start", tool, native_source_path, start


def _looks_truncated(text: str) -> bool:
    """Check if text appears to be truncated mid-word or mid-sentence."""
    if not text:
        return False
    text = text.strip()
    if not text:
        return False

    # Valid sentence endings
    if re.search(r"[.!?:;)\]`\"']$", text):
        return False

    # Common abbreviations that end with lowercase
    if text.endswith(("etc", "ie", "eg", "vs", "al")):
        return False

    # Ends with lowercase letter (likely mid-word)
    if re.search(r"[a-z]$", text):
        return True

    # Ends with incomplete syntax
    if text.endswith(("/", "\\", "`", '"', "(", "[", "{", ",", "=")):
        return True

    return False


# Unicode patterns that indicate garbage/corruption (e.g., Devanagari from ANSI issues)
_UNICODE_GARBAGE_RE = re.compile(r"[\u0900-\u097F]")  # Devanagari range


@dataclass
class ValidationResult:
    """Result of validating a changelog entry."""

    valid: bool
    warnings: list[str]
    errors: list[str]


def _validate_changelog_entry(entry: dict) -> ValidationResult:
    """Validate a changelog entry for quality issues.

    Checks for:
    - Missing or empty required fields
    - Truncated content (incomplete words/sentences)
    - Unicode garbage
    - Suspiciously short content
    """
    warnings: list[str] = []
    errors: list[str] = []

    # Required fields
    summary = entry.get("summary", "")
    bullets = entry.get("bullets", [])

    if not summary:
        errors.append("Missing summary")
    elif not summary.strip():
        errors.append("Empty summary")

    if not bullets:
        errors.append("Missing bullets")
    elif not isinstance(bullets, list):
        errors.append(f"bullets is not a list (got {type(bullets).__name__})")

    # Summary validation
    if isinstance(summary, str) and summary.strip():
        if _looks_truncated(summary):
            warnings.append(f"summary may be truncated: ...{summary[-30:]!r}")
        if _UNICODE_GARBAGE_RE.search(summary):
            warnings.append("summary contains unexpected Unicode characters")
        if len(summary.strip()) < 10:
            warnings.append(f"summary suspiciously short ({len(summary.strip())} chars)")

    # Bullet validation
    if isinstance(bullets, list):
        for i, bullet in enumerate(bullets):
            if not isinstance(bullet, str):
                errors.append(f"bullet[{i}] is not a string (got {type(bullet).__name__})")
                continue
            if not bullet.strip():
                warnings.append(f"bullet[{i}] is empty")
                continue
            if _looks_truncated(bullet):
                warnings.append(f"bullet[{i}] may be truncated: ...{bullet[-30:]!r}")
            if _UNICODE_GARBAGE_RE.search(bullet):
                warnings.append(f"bullet[{i}] contains unexpected Unicode")
            if len(bullet.strip()) < 5:
                warnings.append(f"bullet[{i}] suspiciously short ({len(bullet.strip())} chars)")
            # Check for path-only content (likely incomplete)
            if re.match(r"^[a-zA-Z0-9_/.-]+$", bullet.strip()) and "/" in bullet:
                warnings.append(f"bullet[{i}] appears to be just a file path")

    return ValidationResult(
        valid=len(errors) == 0,
        warnings=warnings,
        errors=errors,
    )


def _now_iso8601() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json_schema_tempfile(schema: dict) -> Path:
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".schema.json", delete=False)
    try:
        tmp.write(json.dumps(schema, indent=2, ensure_ascii=False))
        tmp.flush()
        return Path(tmp.name)
    finally:
        tmp.close()


def _compute_run_id(*, tool: str, start: str, end: str, session_dir: Path, source_jsonl: Path) -> str:
    if (tool or "").strip().lower() == "hermes":
        profile_name, root_id = _hermes_logical_identity_from_source(Path(source_jsonl))
        payload = {"tool": "hermes", "profile_name": profile_name, "logical_root_session_id": root_id}
    else:
        payload = {
            "tool": tool or "unknown",
            "start": start or "",
            "end": end or "",
            "session_dir": str(session_dir),
            "source_jsonl": str(source_jsonl),
        }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    return digest[:16]


def _append_jsonl(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with _JSONL_IO_LOCK:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)


def _load_existing_run_ids(entries_path: Path) -> set[str]:
    run_ids: set[str] = set()
    if not entries_path.exists():
        return run_ids
    try:
        with _JSONL_IO_LOCK:
            with open(entries_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    run_id = obj.get("run_id")
                    if isinstance(run_id, str) and run_id:
                        run_ids.add(run_id)
    except OSError:
        return run_ids
    return run_ids


def _load_existing_session_identity_keys(entries_path: Path) -> set[tuple[str, ...]]:
    identities: set[tuple[str, ...]] = set()
    if not entries_path.exists():
        return identities
    try:
        with _JSONL_IO_LOCK:
            with open(entries_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    identity_key = _session_identity_key(_entry_session_identity(obj))
                    if identity_key is not None:
                        identities.add(identity_key)
    except OSError:
        return identities
    return identities


def _find_existing_entry_by_run_id(entry_paths: tuple[Path, ...], run_id: str) -> dict | None:
    if not isinstance(run_id, str) or not run_id.strip():
        return None
    for entry_path in entry_paths:
        if not entry_path.exists():
            continue
        try:
            with _JSONL_IO_LOCK:
                with open(entry_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if obj.get("run_id") == run_id:
                            return obj
        except OSError:
            continue
    return None


def _find_existing_entry_by_session_identity(
    entry_paths: tuple[Path, ...], identity_key: tuple[str, ...]
) -> dict | None:
    for entry_path in entry_paths:
        if not entry_path.exists():
            continue
        try:
            with _JSONL_IO_LOCK:
                with open(entry_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        entry_identity_key = _session_identity_key(_entry_session_identity(obj))
                        if entry_identity_key == identity_key:
                            return obj
        except OSError:
            continue
    return None


def _preview_changelog_append_status(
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
    changelog_dir = project_root / ".changelog"
    actor_value = actor or _detect_actor(project_root=project_root)
    entries_path, _ = _changelog_paths(changelog_dir=changelog_dir, actor=actor_value)
    session_dir_abs = session_dir.resolve()
    run_id = _compute_run_id(
        tool=tool,
        start=start,
        end=end,
        session_dir=session_dir_abs,
        source_jsonl=source_jsonl,
    )
    source_identity = _canonical_session_identity_from_transcript(
        tool=tool,
        start=start,
        end=end,
        source_jsonl=source_jsonl,
        source_match_json=source_match_json,
    ) or _canonical_session_identity_for_source(
        tool=tool,
        source_jsonl=source_jsonl,
        start=start,
        end=end,
    )
    source_identity_key = _session_identity_key(source_identity)

    entry_paths = _changelog_entry_paths(changelog_dir=changelog_dir, actor=actor_value)
    existing_by_run_id = _find_existing_entry_by_run_id(entry_paths, run_id)
    if existing_by_run_id is not None:
        return run_id, "exists"
    if source_identity_key is not None:
        existing_by_identity = _find_existing_entry_by_session_identity(entry_paths, source_identity_key)
        if existing_by_identity is not None:
            existing_run_id = existing_by_identity.get("run_id")
            if isinstance(existing_run_id, str) and existing_run_id.strip():
                return existing_run_id, "exists"
            return run_id, "exists"
    return run_id, "appended"


def _is_sync_owned_changelog_entry(entry: dict | None) -> bool:
    if not isinstance(entry, dict):
        return False
    source = entry.get("source")
    transcript = entry.get("transcript")
    if not isinstance(source, dict) or source.get("kind") != "native_session":
        return False
    if not isinstance(transcript, dict):
        return False
    source_jsonl = transcript.get("source_jsonl")
    return (
        isinstance(source_jsonl, str)
        and source_jsonl.strip() != ""
        and transcript.get("output_dir") is None
        and transcript.get("index_html") is None
    )


def _native_sync_grouping_key(entry: dict) -> tuple[str, str, str] | None:
    source = entry.get("source")
    if not isinstance(source, dict) or source.get("kind") != "native_session":
        return None
    identity = _entry_session_identity(entry)
    if not isinstance(identity, dict):
        return None
    tool = identity.get("tool")
    native_source_path = identity.get("native_source_path")
    start = identity.get("start")
    if not all(isinstance(value, str) and value.strip() for value in (tool, native_source_path, start)):
        return None
    normalized_start = _canonicalize_iso8601_utc(start)
    if not isinstance(normalized_start, str) or not normalized_start.strip():
        return None
    return tool, native_source_path, normalized_start


def _native_sync_grouping_path_key(entry: dict) -> tuple[str, str] | None:
    source = entry.get("source")
    if not isinstance(source, dict) or source.get("kind") != "native_session":
        return None
    identity = _entry_session_identity(entry)
    if not isinstance(identity, dict):
        return None
    tool = identity.get("tool")
    native_source_path = identity.get("native_source_path")
    if not (
        isinstance(tool, str) and tool.strip() and isinstance(native_source_path, str) and native_source_path.strip()
    ):
        return None
    return tool, native_source_path


def _native_sync_ownership_rank(entry: dict) -> int:
    if _is_sync_owned_changelog_entry(entry):
        return 0
    transcript = entry.get("transcript")
    source = entry.get("source")
    if not isinstance(source, dict) or source.get("kind") != "native_session":
        return -1
    if not isinstance(transcript, dict):
        return -1
    source_jsonl = transcript.get("source_jsonl")
    if isinstance(source_jsonl, str) and source_jsonl.strip():
        return 1
    return -1


def _native_sync_sortable_timestamp(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    return _canonicalize_iso8601_utc(value) or ""


def _native_sync_entry_winner_sort_key(record: dict) -> tuple[int, str, str, str]:
    entry = record.get("entry") if isinstance(record, dict) else None
    if not isinstance(entry, dict):
        return (-1, "", "", "")
    run_id = entry.get("run_id")
    return (
        _native_sync_ownership_rank(entry),
        _native_sync_sortable_timestamp(entry.get("end")),
        _native_sync_sortable_timestamp(entry.get("created_at")),
        run_id if isinstance(run_id, str) else "",
    )


def _native_sync_record_metadata(record: dict) -> dict:
    entry = record.get("entry") if isinstance(record, dict) else {}
    if not isinstance(entry, dict):
        entry = {}
    return {
        "run_id": entry.get("run_id"),
        "actor": record.get("actor"),
        "entries_path": str(record.get("entries_path")) if isinstance(record.get("entries_path"), Path) else None,
        "line_index": record.get("line_index"),
        "ownership": "sync" if _is_sync_owned_changelog_entry(entry) else "export",
        "end": _native_sync_sortable_timestamp(entry.get("end")),
        "created_at": _native_sync_sortable_timestamp(entry.get("created_at")),
    }


def _subagent_sync_record_metadata(record: dict) -> dict:
    entry = record.get("entry") if isinstance(record, dict) else {}
    if not isinstance(entry, dict):
        entry = {}
    transcript = entry.get("transcript")
    source_jsonl = None
    session_meta_payload = None
    if isinstance(transcript, dict):
        raw_source_jsonl = transcript.get("source_jsonl")
        if isinstance(raw_source_jsonl, str) and raw_source_jsonl.strip():
            source_jsonl = raw_source_jsonl
            session_meta_payload = _read_first_codex_session_meta_payload(Path(source_jsonl))

    parent_thread_id = None
    agent_role = None
    agent_nickname = None
    if isinstance(session_meta_payload, dict):
        source = session_meta_payload.get("source")
        if isinstance(source, dict):
            subagent = source.get("subagent")
            if isinstance(subagent, dict):
                thread_spawn = subagent.get("thread_spawn")
                if isinstance(thread_spawn, dict):
                    parent_thread_id = thread_spawn.get("parent_thread_id")

        agent_role = session_meta_payload.get("agent_role")
        agent_nickname = session_meta_payload.get("agent_nickname")

    return {
        "run_id": entry.get("run_id"),
        "actor": record.get("actor"),
        "ownership": "sync" if _is_sync_owned_changelog_entry(entry) else "export",
        "created_at": _native_sync_sortable_timestamp(entry.get("created_at")),
        "end": _native_sync_sortable_timestamp(entry.get("end")),
        "entries_path": str(record.get("entries_path")) if isinstance(record.get("entries_path"), Path) else None,
        "line_index": record.get("line_index"),
        "source_jsonl": source_jsonl,
        "parent_thread_id": parent_thread_id
        if isinstance(parent_thread_id, str) and parent_thread_id.strip()
        else None,
        "agent_role": agent_role if isinstance(agent_role, str) and agent_role.strip() else None,
        "agent_nickname": agent_nickname if isinstance(agent_nickname, str) and agent_nickname.strip() else None,
    }


def _group_subagent_sync_rows_for_repair(*, project_root: Path, actor: str | None = None) -> dict:
    changelog_dir = Path(project_root) / ".changelog"
    if not changelog_dir.exists():
        return {
            "auto_repair_groups": [],
            "manual_review_groups": [],
            "skipped_groups": [],
        }

    if actor:
        specific = changelog_dir / _slugify_actor(actor)
        actor_dirs = [specific] if specific.exists() else []
    else:
        actor_dirs = [path for path in changelog_dir.iterdir() if path.is_dir()]

    auto_repair_groups: list[dict] = []
    manual_review_groups: list[dict] = []
    skipped_groups: list[dict] = []

    for actor_dir in sorted(actor_dirs):
        entries_path = actor_dir / "entries.jsonl"
        if not entries_path.exists():
            continue
        try:
            raw_lines = entries_path.read_text(encoding="utf-8").splitlines(keepends=True)
        except OSError:
            continue
        for line_index, raw_line in enumerate(raw_lines):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            source = entry.get("source")
            if not isinstance(source, dict) or source.get("kind") != "native_session":
                continue

            record = {
                "actor": actor_dir.name,
                "entries_path": entries_path,
                "line_index": line_index,
                "entry": entry,
            }
            metadata = _subagent_sync_record_metadata(record)
            source_jsonl = metadata.get("source_jsonl")
            group_key = {
                "run_id": metadata.get("run_id"),
                "entries_path": metadata.get("entries_path"),
                "line_index": metadata.get("line_index"),
            }
            is_codex_entry = isinstance(entry.get("tool"), str) and entry.get("tool") == "codex"
            if not is_codex_entry:
                skipped_groups.append(
                    {
                        "group_key": group_key,
                        "auto_repair": False,
                        "reason": "out_of_scope_subagent_repair",
                        "winner": None,
                        "losers": [],
                        "entries": [metadata],
                    }
                )
                continue

            if not isinstance(source_jsonl, str) or not source_jsonl.strip():
                manual_review_groups.append(
                    {
                        "group_key": group_key,
                        "auto_repair": False,
                        "reason": "missing_source_jsonl",
                        "winner": None,
                        "losers": [],
                        "entries": [metadata],
                        "entry_records": [record],
                    }
                )
                continue
            if not _is_sync_owned_changelog_entry(entry):
                skipped_groups.append(
                    {
                        "group_key": group_key,
                        "auto_repair": False,
                        "reason": "out_of_scope_subagent_repair",
                        "winner": None,
                        "losers": [],
                        "entries": [metadata],
                    }
                )
                continue

            source_path = Path(source_jsonl)
            payload = _read_first_codex_session_meta_payload(source_path)
            if payload is None:
                manual_review_groups.append(
                    {
                        "group_key": group_key,
                        "auto_repair": False,
                        "reason": "unreadable_or_missing_source_jsonl",
                        "winner": None,
                        "losers": [],
                        "entries": [metadata],
                        "entry_records": [record],
                    }
                )
                continue

            if _is_explicit_codex_subagent_from_session_meta_payload(payload):
                auto_repair_groups.append(
                    {
                        "group_key": group_key,
                        "auto_repair": True,
                        "reason": "explicit_subagent_provenance",
                        "winner": None,
                        "losers": [],
                        "entries": [metadata],
                        "entry_records": [record],
                    }
                )
                continue

            skipped_groups.append(
                {
                    "group_key": group_key,
                    "auto_repair": False,
                    "reason": "not_explicit_subagent_provenance",
                    "winner": None,
                    "losers": [],
                    "entries": [metadata],
                }
            )

    return {
        "auto_repair_groups": auto_repair_groups,
        "manual_review_groups": manual_review_groups,
        "skipped_groups": skipped_groups,
    }


def _group_native_sync_duplicates_for_repair(*, project_root: Path, actor: str | None = None) -> dict:
    changelog_dir = Path(project_root) / ".changelog"
    if not changelog_dir.exists():
        return {
            "auto_repair_groups": [],
            "manual_review_groups": [],
            "skipped_groups": [],
        }

    if actor:
        specific = changelog_dir / _slugify_actor(actor)
        actor_dirs = [specific] if specific.exists() else []
    else:
        actor_dirs = [path for path in changelog_dir.iterdir() if path.is_dir()]

    exact_groups: dict[tuple[str, str, str], list[dict]] = {}
    path_groups: dict[tuple[str, str], list[dict]] = {}
    skipped_groups: list[dict] = []

    for actor_dir in sorted(actor_dirs):
        entries_path = actor_dir / "entries.jsonl"
        if not entries_path.exists():
            continue
        try:
            raw_lines = entries_path.read_text(encoding="utf-8").splitlines(keepends=True)
        except OSError:
            continue
        for line_index, raw_line in enumerate(raw_lines):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            source = entry.get("source")
            if not isinstance(source, dict) or source.get("kind") != "native_session":
                continue

            record = {
                "actor": actor_dir.name,
                "entries_path": entries_path,
                "line_index": line_index,
                "entry": entry,
            }

            path_key = _native_sync_grouping_path_key(entry)
            if path_key is not None:
                path_groups.setdefault(path_key, []).append(record)

            exact_key = _native_sync_grouping_key(entry)
            if exact_key is None:
                skipped_groups.append(
                    {
                        "group_key": None,
                        "auto_repair": False,
                        "reason": "incomplete_source_metadata",
                        "winner": None,
                        "losers": [],
                        "entries": [_native_sync_record_metadata(record)],
                    }
                )
                continue
            exact_groups.setdefault(exact_key, []).append(record)

    auto_repair_groups: list[dict] = []
    manual_review_groups: list[dict] = []

    for key in sorted(exact_groups):
        records = exact_groups[key]
        if len(records) < 2:
            continue
        actors = sorted({record["actor"] for record in records if isinstance(record.get("actor"), str)})
        group_key = {"tool": key[0], "native_source_path": key[1], "start": key[2]}
        if len(actors) > 1:
            manual_review_groups.append(
                {
                    "group_key": group_key,
                    "auto_repair": False,
                    "reason": "cross_actor_duplicate_group",
                    "winner": None,
                    "losers": [],
                    "entries": [_native_sync_record_metadata(record) for record in records],
                    "entry_records": records,
                }
            )
            continue

        winner_record = max(records, key=_native_sync_entry_winner_sort_key)
        loser_records = [record for record in records if record is not winner_record]
        auto_repair_groups.append(
            {
                "group_key": group_key,
                "auto_repair": True,
                "reason": "same_actor_duplicate_group",
                "winner": _native_sync_record_metadata(winner_record),
                "losers": [_native_sync_record_metadata(record) for record in loser_records],
                "entries": [_native_sync_record_metadata(record) for record in records],
                "winner_record": winner_record,
                "loser_records": loser_records,
            }
        )

    for path_key in sorted(path_groups):
        records = path_groups[path_key]
        if len(records) < 2:
            continue
        starts = {
            _native_sync_grouping_key(record["entry"])[2]
            for record in records
            if _native_sync_grouping_key(record["entry"]) is not None
        }
        if len(starts) <= 1:
            continue
        skipped_groups.append(
            {
                "group_key": {
                    "tool": path_key[0],
                    "native_source_path": path_key[1],
                    "start": None,
                },
                "auto_repair": False,
                "reason": "same_path_different_start",
                "winner": None,
                "losers": [],
                "entries": [_native_sync_record_metadata(record) for record in records],
            }
        )

    return {
        "auto_repair_groups": auto_repair_groups,
        "manual_review_groups": manual_review_groups,
        "skipped_groups": skipped_groups,
    }


def _rewrite_entry_row_by_run_id(*, entries_path: Path, run_id: str, entry: dict) -> bool:
    if not entries_path.exists():
        return False
    try:
        with _JSONL_IO_LOCK:
            lines = entries_path.read_text(encoding="utf-8").splitlines()
            rewritten = False
            output_lines: list[str] = []
            for line in lines:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    output_lines.append(line)
                    continue
                if not rewritten and obj.get("run_id") == run_id:
                    output_lines.append(json.dumps(entry, ensure_ascii=False))
                    rewritten = True
                else:
                    output_lines.append(json.dumps(obj, ensure_ascii=False))
            if not rewritten:
                return False
            entries_path.write_text("\n".join(output_lines) + "\n", encoding="utf-8")
            return True
    except OSError:
        return False


def _parse_relative_date(ref: str) -> datetime | None:
    """Parse relative date strings like '2 days ago', 'yesterday', 'last week'."""
    ref_lower = ref.lower().strip()
    now = datetime.now(timezone.utc)

    if ref_lower == "yesterday":
        return (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    if ref_lower == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)

    # Pattern: "N days/weeks/hours ago"
    match = re.match(r"(\d+)\s+(day|week|hour|minute|month)s?\s+ago", ref_lower)
    if match:
        n = int(match.group(1))
        unit = match.group(2)
        if unit == "day":
            return now - timedelta(days=n)
        if unit == "week":
            return now - timedelta(weeks=n)
        if unit == "hour":
            return now - timedelta(hours=n)
        if unit == "minute":
            return now - timedelta(minutes=n)
        if unit == "month":
            return now - timedelta(days=n * 30)  # Approximate

    # Pattern: "last week/month"
    if ref_lower == "last week":
        return now - timedelta(weeks=1)
    if ref_lower == "last month":
        return now - timedelta(days=30)

    return None


def _git_commit_timestamp(ref: str, cwd: Path) -> datetime | None:
    """Get the committer timestamp of a git commit."""
    try:
        result = subprocess.run(
            ["git", "log", "-1", "--format=%cI", ref],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0 and result.stdout.strip():
            return _parse_iso8601(result.stdout.strip())
    except Exception:
        pass
    return None


def _resolve_changelog_since_ref(ref: str, project_root: Path) -> datetime:
    """Resolve a date string or git ref to a datetime.

    Accepts:
    - ISO dates: 2026-01-06, 2026-01-06T10:30:00
    - Relative: yesterday, today, "2 days ago", "last week"
    - Git refs: abc1234, HEAD~5, main, v1.0.0
    """
    # Try ISO date first
    dt = _parse_iso8601(ref)
    if dt:
        return dt

    # Try date-only format (YYYY-MM-DD)
    try:
        dt = datetime.strptime(ref, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        pass

    # Try relative date parsing
    dt = _parse_relative_date(ref)
    if dt:
        return dt

    # Try git commit
    commit_ts = _git_commit_timestamp(ref, cwd=project_root)
    if commit_ts:
        return commit_ts

    raise click.ClickException(f"Could not parse '{ref}' as date or git ref")


def _load_changelog_entries(
    entries_path: Path,
    *,
    since: datetime | None = None,
    actor: str | None = None,
    tool: str | None = None,
    tags: list[str] | None = None,
) -> list[dict]:
    """Load and filter changelog entries from a JSONL file."""
    entries = []
    if not entries_path.exists():
        return entries

    try:
        with open(entries_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue

                # Apply filters
                if since:
                    entry_dt = _parse_iso8601(entry.get("created_at") or entry.get("start"))
                    if entry_dt and entry_dt < since:
                        continue

                if actor and entry.get("actor") != actor:
                    continue

                if tool and entry.get("tool") != tool:
                    continue

                if tags:
                    entry_tags = set(entry.get("tags", []))
                    if not entry_tags.intersection(tags):
                        continue

                entries.append(entry)
    except OSError:
        return entries

    return sorted(entries, key=lambda e: e.get("created_at", ""), reverse=True)


def _format_changelog_entries(entries: list[dict], output_format: str) -> str:
    """Format changelog entries for display."""
    if not entries:
        return "No matching changelog entries found."

    if output_format == "json":
        return json.dumps(entries, indent=2, ensure_ascii=False)

    if output_format == "summary":
        lines = []
        for e in entries:
            ts = (e.get("start") or e.get("created_at") or "")[:10]
            tool = e.get("tool", "?")
            summary = e.get("summary", "(no summary)")
            label = e.get("label")
            prefix = f"{ts} [{tool}]"
            if label:
                prefix += f" {label}:"
            lines.append(f"{prefix} {summary}")
        return "\n".join(lines)

    if output_format == "bullets":
        lines = []
        for e in entries:
            ts = (e.get("start") or "")[:10]
            label = e.get("label") or e.get("summary", "Untitled")
            lines.append(f"\n## {ts}: {label}\n")
            for bullet in e.get("bullets", []):
                lines.append(f"- {bullet}")
            tags = e.get("tags", [])
            if tags:
                lines.append(f"\nTags: {', '.join(tags)}")
        return "\n".join(lines)

    if output_format == "table":
        # Markdown table format
        lines = ["| Date | Tool | Summary |", "|------|------|---------|"]
        for e in entries:
            ts = (e.get("start") or e.get("created_at") or "")[:10]
            tool = e.get("tool", "?")
            summary = (e.get("summary") or "")[:60]
            if len(e.get("summary", "")) > 60:
                summary += "..."
            lines.append(f"| {ts} | {tool} | {summary} |")
        return "\n".join(lines)

    # Default to summary
    return _format_changelog_entries(entries, "summary")


def _detect_actor(*, project_root: Path) -> str:
    for key in (
        "CHANGELOG_ACTOR",
        "CTX_ACTOR",
        "GIT_AUTHOR_EMAIL",
        "GIT_AUTHOR_NAME",
        "USER",
    ):
        val = os.environ.get(key)
        if val:
            return val.strip()

    # Fall back to git config values if available.
    try:
        email = subprocess.check_output(
            ["git", "config", "--get", "user.email"],
            cwd=str(project_root),
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if email:
            return email
    except Exception:
        pass

    try:
        name = subprocess.check_output(
            ["git", "config", "--get", "user.name"],
            cwd=str(project_root),
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if name:
            return name
    except Exception:
        pass

    return "unknown"


def _env_truthy(name: str) -> bool:
    val = os.environ.get(name)
    if val is None:
        return False
    return val.strip().lower() in ("1", "true", "yes", "y", "on")


def _env_first(*names: str) -> str | None:
    for name in names:
        if not name:
            continue
        val = os.environ.get(name)
        if val is None:
            continue
        val = val.strip()
        if val:
            return val
    return None


_REPO_CONFIG_FILENAMES = (".ai-code-sessions.toml", ".ais.toml")


def _global_config_path() -> Path:
    override = os.environ.get("AI_CODE_SESSIONS_CONFIG")
    if override:
        return Path(override).expanduser()

    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "ai-code-sessions" / "config.toml"
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        if base:
            return Path(base) / "ai-code-sessions" / "config.toml"
        return home / "AppData" / "Roaming" / "ai-code-sessions" / "config.toml"

    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "ai-code-sessions" / "config.toml"
    return home / ".config" / "ai-code-sessions" / "config.toml"


def _repo_config_path(project_root: Path) -> Path:
    for name in _REPO_CONFIG_FILENAMES:
        candidate = project_root / name
        if candidate.exists():
            return candidate
    return project_root / _REPO_CONFIG_FILENAMES[0]


def _read_toml_file(path: Path) -> dict:
    try:
        raw = path.read_bytes()
    except OSError:
        return {}
    try:
        obj = tomllib.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    return obj if isinstance(obj, dict) else {}


def _deep_merge_dicts(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dicts(out[k], v)  # type: ignore[arg-type]
        else:
            out[k] = v
    return out


def _load_config(*, project_root: Path | None) -> dict:
    cfg: dict = {}

    global_path = _global_config_path()
    if global_path.exists():
        cfg = _deep_merge_dicts(cfg, _read_toml_file(global_path))

    if project_root is not None:
        repo_path = _repo_config_path(project_root)
        if repo_path.exists():
            cfg = _deep_merge_dicts(cfg, _read_toml_file(repo_path))

    return cfg


def _config_get(cfg: dict, dotted_key: str, default=None):
    cur = cfg
    for part in dotted_key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def _config_has(cfg: dict, dotted_key: str) -> bool:
    cur = cfg
    for part in dotted_key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True


def resolve_config_with_provenance(*, project_root: Path) -> tuple[dict, dict]:
    global_path = _global_config_path()
    repo_path = _repo_config_path(project_root)

    global_cfg = _read_toml_file(global_path) if global_path.exists() else {}
    repo_cfg = _read_toml_file(repo_path) if repo_path.exists() else {}

    resolved: dict = {"ctx": {}, "changelog": {}}
    provenance: dict = {}

    def set_value(key: str, value, source: str) -> None:
        section, field = key.split(".", 1)
        resolved.setdefault(section, {})[field] = value
        provenance[key] = source

    def from_env_or_cfg(key: str, env_vars: list[str], default):
        for env_var in env_vars:
            if env_var in os.environ:
                val = os.environ.get(env_var, "")
                return val, f"env:{env_var}"
        if _config_has(repo_cfg, key):
            return _config_get(repo_cfg, key), f"repo:{repo_path}"
        if _config_has(global_cfg, key):
            return _config_get(global_cfg, key), f"global:{global_path}"
        return default, "default"

    ctx_tz, src = from_env_or_cfg("ctx.tz", ["CTX_TZ"], "America/Los_Angeles")
    set_value("ctx.tz", ctx_tz, src)

    codex_cmd, src = from_env_or_cfg("ctx.codex_cmd", ["CTX_CODEX_CMD"], None)
    set_value("ctx.codex_cmd", codex_cmd, src)

    claude_cmd, src = from_env_or_cfg("ctx.claude_cmd", ["CTX_CLAUDE_CMD"], None)
    set_value("ctx.claude_cmd", claude_cmd, src)

    changelog_env = None
    changelog_src = None
    for env_var in ("AI_CODE_SESSIONS_CHANGELOG", "CTX_CHANGELOG"):
        if env_var in os.environ:
            changelog_env = _env_truthy(env_var)
            changelog_src = f"env:{env_var}"
            break
    if changelog_src:
        set_value("changelog.enabled", changelog_env, changelog_src)
    elif _config_has(repo_cfg, "changelog.enabled"):
        set_value("changelog.enabled", _config_get(repo_cfg, "changelog.enabled"), f"repo:{repo_path}")
    elif _config_has(global_cfg, "changelog.enabled"):
        set_value("changelog.enabled", _config_get(global_cfg, "changelog.enabled"), f"global:{global_path}")
    else:
        set_value("changelog.enabled", False, "default")

    actor, src = from_env_or_cfg("changelog.actor", ["CTX_ACTOR"], None)
    if actor in (None, ""):
        actor = _detect_actor(project_root=project_root)
        src = "auto:detect_actor"
    set_value("changelog.actor", actor, src)

    evaluator, src = from_env_or_cfg(
        "changelog.evaluator",
        ["CTX_CHANGELOG_EVALUATOR", "AI_CODE_SESSIONS_CHANGELOG_EVALUATOR"],
        None,
    )
    set_value("changelog.evaluator", evaluator, src)

    model, src = from_env_or_cfg(
        "changelog.model",
        ["CTX_CHANGELOG_MODEL", "AI_CODE_SESSIONS_CHANGELOG_MODEL"],
        None,
    )
    set_value("changelog.model", model, src)

    tokens, src = from_env_or_cfg(
        "changelog.claude_thinking_tokens",
        ["CTX_CHANGELOG_CLAUDE_THINKING_TOKENS", "AI_CODE_SESSIONS_CHANGELOG_CLAUDE_THINKING_TOKENS"],
        None,
    )
    set_value("changelog.claude_thinking_tokens", tokens, src)

    return resolved, provenance


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _render_config_toml(cfg: dict) -> str:
    lines: list[str] = []

    ctx_cfg = cfg.get("ctx") if isinstance(cfg.get("ctx"), dict) else {}
    if isinstance(ctx_cfg, dict) and ctx_cfg:
        lines.append("[ctx]")
        for key in ("tz", "codex_cmd", "claude_cmd"):
            val = ctx_cfg.get(key)
            if isinstance(val, str) and val.strip():
                lines.append(f"{key} = {_toml_string(val.strip())}")
        if lines and lines[-1] != "":
            lines.append("")

    changelog_cfg = cfg.get("changelog") if isinstance(cfg.get("changelog"), dict) else {}
    if isinstance(changelog_cfg, dict) and changelog_cfg:
        lines.append("[changelog]")
        enabled = changelog_cfg.get("enabled")
        if isinstance(enabled, bool):
            lines.append(f"enabled = {'true' if enabled else 'false'}")
        actor = changelog_cfg.get("actor")
        if isinstance(actor, str) and actor.strip():
            lines.append(f"actor = {_toml_string(actor.strip())}")
        evaluator = changelog_cfg.get("evaluator")
        if isinstance(evaluator, str) and evaluator.strip():
            lines.append(f"evaluator = {_toml_string(evaluator.strip())}")
        model = changelog_cfg.get("model")
        if isinstance(model, str) and model.strip():
            lines.append(f"model = {_toml_string(model.strip())}")
        tokens = changelog_cfg.get("claude_thinking_tokens")
        if isinstance(tokens, int) and tokens > 0:
            lines.append(f"claude_thinking_tokens = {tokens}")
        if lines and lines[-1] != "":
            lines.append("")

    content = "\n".join(lines).rstrip() + "\n"
    return content if content.strip() else ""


def _ensure_gitignore_ignores(project_root: Path, pattern: str) -> None:
    path = project_root / ".gitignore"
    existing = ""
    try:
        existing = path.read_text(encoding="utf-8")
    except OSError:
        existing = ""
    lines = existing.splitlines()
    if any(line.strip() == pattern for line in lines):
        return
    if existing and not existing.endswith("\n"):
        existing += "\n"
    existing += f"{pattern}\n"
    path.write_text(existing, encoding="utf-8")


def _slugify_actor(actor: str) -> str:
    if not isinstance(actor, str):
        return "unknown"
    value = actor.strip().lower()
    if not value:
        return "unknown"
    value = value.replace("@", "-at-")
    value = re.sub(r"[^a-z0-9._-]+", "-", value)
    value = value.strip("-._")
    return value or "unknown"


def _changelog_paths(*, changelog_dir: Path, actor: str) -> tuple[Path, Path]:
    actor_slug = _slugify_actor(actor)
    base = changelog_dir / actor_slug
    return base / "entries.jsonl", base / "failures.jsonl"


def _changelog_entry_paths(*, changelog_dir: Path, actor: str | None = None) -> tuple[Path, ...]:
    paths: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        resolved = path.resolve(strict=False)
        if resolved in seen:
            return
        seen.add(resolved)
        paths.append(path)

    if actor:
        current_entries_path, _ = _changelog_paths(changelog_dir=changelog_dir, actor=actor)
        add(current_entries_path)
        add(changelog_dir / "actors" / _slugify_actor(actor) / "entries.jsonl")

    add(changelog_dir / "entries.jsonl")

    if changelog_dir.exists():
        for child in sorted(changelog_dir.iterdir()):
            if child.is_dir() and child.name != "actors":
                add(child / "entries.jsonl")

        legacy_actors_dir = changelog_dir / "actors"
        if legacy_actors_dir.exists():
            for child in sorted(legacy_actors_dir.iterdir()):
                if child.is_dir():
                    add(child / "entries.jsonl")

    return tuple(paths)


def _parse_apply_patch_file_ops(patch_text: str) -> dict:
    """Extract file operations from an apply_patch payload."""
    result = {
        "created": set(),
        "modified": set(),
        "deleted": set(),
        "moved": [],  # list of {from,to}
    }
    if not isinstance(patch_text, str) or not patch_text.strip():
        return result

    current_path = None
    for raw in patch_text.splitlines():
        line = raw.strip()
        if line.startswith("*** Add File: "):
            current_path = line[len("*** Add File: ") :].strip()
            if current_path:
                result["created"].add(current_path)
            continue
        if line.startswith("*** Update File: "):
            current_path = line[len("*** Update File: ") :].strip()
            if current_path:
                result["modified"].add(current_path)
            continue
        if line.startswith("*** Delete File: "):
            current_path = line[len("*** Delete File: ") :].strip()
            if current_path:
                result["deleted"].add(current_path)
            continue
        if line.startswith("*** Move to: "):
            dest = line[len("*** Move to: ") :].strip()
            if current_path and dest:
                result["moved"].append({"from": current_path, "to": dest})
            continue

    return result


def _truncate_text(value: str, max_chars: int) -> str:
    if not isinstance(value, str):
        return ""
    if max_chars <= 0:
        return ""
    value = value.strip()
    if len(value) <= max_chars:
        return value
    return value[: max_chars - 3].rstrip() + "..."


def _truncate_text_middle(value: str, max_chars: int) -> str:
    if not isinstance(value, str):
        return ""
    if max_chars <= 0:
        return ""
    value = value.strip()
    if len(value) <= max_chars:
        return value
    glue = "\n...\n"
    if max_chars <= len(glue) + 10:
        return _truncate_text(value, max_chars)
    head_len = (max_chars - len(glue)) // 2
    tail_len = max_chars - len(glue) - head_len
    return value[:head_len].rstrip() + glue + value[-tail_len:].lstrip()


def _truncate_text_tail(value: str, max_chars: int) -> str:
    if not isinstance(value, str):
        return ""
    if max_chars <= 0:
        return ""
    value = value.strip()
    if len(value) <= max_chars:
        return value
    return "..." + value[-(max_chars - 3) :].lstrip()


def _strip_digest_json_block(text: str) -> str:
    if not isinstance(text, str):
        return ""
    if "DIGEST_JSON_START" not in text and "DIGEST_JSON_END" not in text:
        return text

    # Full block present.
    text = re.sub(
        r"DIGEST_JSON_START.*?DIGEST_JSON_END",
        "DIGEST_JSON_[REDACTED]",
        text,
        flags=re.DOTALL,
    )

    # Start marker present but end marker missing (truncated output).
    text = re.sub(
        r"DIGEST_JSON_START.*",
        "DIGEST_JSON_[REDACTED]",
        text,
        flags=re.DOTALL,
    )

    # End marker present but start marker missing (we captured the tail).
    if "DIGEST_JSON_START" not in text and "DIGEST_JSON_END" in text:
        after = text.split("DIGEST_JSON_END", 1)[1]
        text = "DIGEST_JSON_[REDACTED]\n" + after.lstrip()

    return text


def _extract_text_blocks_from_message(message: dict) -> list[str]:
    """Return plaintext text blocks from a normalized message dict."""
    if not isinstance(message, dict):
        return []
    content = message.get("content", "")
    if isinstance(content, str):
        txt = content.strip()
        return [txt] if txt else []
    if not isinstance(content, list):
        return []
    texts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") != "text":
            continue
        txt = block.get("text", "")
        if isinstance(txt, str) and txt.strip():
            texts.append(txt.strip())
    return texts


def _extract_tool_blocks_from_message(message: dict) -> list[dict]:
    if not isinstance(message, dict):
        return []
    content = message.get("content", "")
    if not isinstance(content, list):
        return []
    blocks: list[dict] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") in ("tool_use", "tool_result"):
            blocks.append(block)
    return blocks


def _tool_name_is_command(tool_name: str) -> bool:
    if not isinstance(tool_name, str):
        return False
    if tool_name in ("bash", "shell", "terminal"):
        return True
    return tool_name.endswith(".exec_command") or tool_name.endswith("exec_command")


def _tool_name_is_apply_patch(tool_name: str) -> bool:
    if not isinstance(tool_name, str):
        return False
    return tool_name.endswith(".apply_patch") or tool_name.endswith("apply_patch")


def _extract_patch_text(tool_input) -> str | None:
    if isinstance(tool_input, str):
        return tool_input
    if not isinstance(tool_input, dict):
        return None
    for key in ("patch", "arguments", "input"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return None


def _extract_path_from_tool_input(tool_input) -> str | None:
    if not isinstance(tool_input, dict):
        return None
    for key in ("path", "file_path", "filepath", "filename"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_cmd_from_tool_input(tool_input) -> str | None:
    if not isinstance(tool_input, dict):
        return None
    for key in ("cmd", "command"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _summarize_tool_input(tool_input, *, max_chars: int = 4000):
    if isinstance(tool_input, str):
        return _truncate_text(tool_input, max_chars)
    if isinstance(tool_input, dict):
        summary = {}
        for k, v in tool_input.items():
            if isinstance(v, str):
                summary[k] = _truncate_text(v, max_chars)
            elif isinstance(v, (dict, list)):
                summary[k] = _truncate_text(json.dumps(v, ensure_ascii=False), max_chars)
            else:
                summary[k] = v
        return summary
    if isinstance(tool_input, list):
        return _truncate_text(json.dumps(tool_input, ensure_ascii=False), max_chars)
    return tool_input


def _looks_like_test_command(cmd: str) -> bool:
    if not isinstance(cmd, str):
        return False
    cmd = cmd.strip()
    if not cmd:
        return False
    patterns = [
        r"\\bpytest\\b",
        r"\\buv\\s+run\\b.*\\bpytest\\b",
        r"\\bnpm\\s+test\\b",
        r"\\byarn\\s+test\\b",
        r"\\bpnpm\\s+test\\b",
        r"\\bgo\\s+test\\b",
        r"\\bmvn\\b.*\\btest\\b",
        r"\\bgradle\\b.*\\btest\\b",
        r"\\brake\\s+test\\b",
    ]
    return any(re.search(pat, cmd) for pat in patterns)


def _extract_commits_from_text(text: str) -> list[dict]:
    commits: list[dict] = []
    if not isinstance(text, str) or not text:
        return commits
    for m in COMMIT_PATTERN.finditer(text):
        commits.append({"hash": m.group(1), "message": m.group(2)})
    return commits


def _build_changelog_digest(
    *,
    source_jsonl: Path,
    start: str,
    end: str,
    prior_prompts: int = 3,
) -> dict:
    start_dt = _parse_iso8601(start)
    end_dt = _parse_iso8601(end)
    if start_dt is None or end_dt is None:
        raise click.ClickException("Invalid start/end timestamps for changelog digest")

    session_data = parse_session_file(source_jsonl)
    loglines = session_data.get("loglines", [])
    source_format = session_data.get("source_format") or "unknown"

    before: list[dict] = []
    within: list[dict] = []

    for entry in loglines:
        if not isinstance(entry, dict):
            continue
        ts = entry.get("timestamp", "")
        dt = _parse_iso8601(ts)
        if dt is None:
            continue
        if dt < start_dt:
            before.append(entry)
        elif dt > end_dt:
            continue
        else:
            within.append(entry)

    prior_user_prompts: list[dict] = []
    for entry in before:
        if entry.get("type") != "user":
            continue
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        content = msg.get("content", "")
        text = extract_text_from_content(content)
        if not text:
            continue
        if text.startswith("Stop hook feedback:"):
            continue
        prior_user_prompts.append(
            {
                "timestamp": entry.get("timestamp", ""),
                "text": _truncate_text(text, 2000),
            }
        )
    if prior_prompts > 0:
        prior_user_prompts = prior_user_prompts[-prior_prompts:]

    delta_user_prompts: list[dict] = []
    delta_assistant_text: list[dict] = []
    tool_calls: list[dict] = []
    tool_errors: list[dict] = []
    commits: list[dict] = []
    tests: list[dict] = []

    touched_created: set[str] = set()
    touched_modified: set[str] = set()
    touched_deleted: set[str] = set()
    touched_moved: list[dict] = []

    tool_calls_by_id: dict[str, dict] = {}
    fallback_tool_calls: list[dict] = []

    for entry in within:
        entry_type = entry.get("type")
        ts = entry.get("timestamp", "")
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}

        if entry_type == "user":
            content = msg.get("content", "")
            text = extract_text_from_content(content)
            if text and not text.startswith("Stop hook feedback:"):
                delta_user_prompts.append({"timestamp": ts, "text": _truncate_text(text, 2000)})
            continue

        if entry_type != "assistant":
            continue

        for txt in _extract_text_blocks_from_message(msg):
            commits.extend(_extract_commits_from_text(txt))
            delta_assistant_text.append({"timestamp": ts, "text": _truncate_text(txt, 2000)})

        for block in _extract_tool_blocks_from_message(msg):
            btype = block.get("type")
            if btype == "tool_use":
                tool_name = block.get("name") or "unknown"
                tool_input = block.get("input")
                tool_id = block.get("id")
                input_summary = _summarize_tool_input(tool_input)
                if _tool_name_is_apply_patch(tool_name) and isinstance(input_summary, dict):
                    for k in ("patch", "arguments"):
                        if k in input_summary:
                            input_summary[k] = "[omitted]"
                call = {
                    "timestamp": ts,
                    "tool": tool_name,
                    "input": input_summary,
                    "result": None,
                }
                if isinstance(tool_id, str) and tool_id:
                    call["id"] = tool_id

                if _tool_name_is_apply_patch(tool_name):
                    patch_text = _extract_patch_text(tool_input)
                    if patch_text:
                        file_ops = _parse_apply_patch_file_ops(patch_text)
                        touched_created |= set(file_ops["created"])
                        touched_modified |= set(file_ops["modified"])
                        touched_deleted |= set(file_ops["deleted"])
                        touched_moved.extend(file_ops["moved"])
                        call["patch_snippet"] = _truncate_text(patch_text, 12000)
                        patch_files: set[str] = (
                            set(file_ops["created"]) | set(file_ops["modified"]) | set(file_ops["deleted"])
                        )
                        for mv in file_ops["moved"]:
                            if not isinstance(mv, dict):
                                continue
                            for k in ("from", "to"):
                                v = mv.get(k)
                                if isinstance(v, str) and v.strip():
                                    patch_files.add(v.strip())
                        if patch_files:
                            call["patch_files"] = sorted(patch_files)

                path_hint = _extract_path_from_tool_input(tool_input)
                if path_hint:
                    touched_modified.add(path_hint)
                    call["path_hint"] = path_hint

                cmd_hint = None
                if _tool_name_is_command(tool_name):
                    cmd_hint = _extract_cmd_from_tool_input(tool_input)
                    if cmd_hint:
                        call["cmd"] = _truncate_text(cmd_hint, 500)
                        if _looks_like_test_command(cmd_hint):
                            call["is_test"] = True
                tool_calls.append(call)
                if isinstance(tool_id, str) and tool_id:
                    tool_calls_by_id[tool_id] = call
                fallback_tool_calls.append(call)
                continue

            if btype == "tool_result":
                content = block.get("content", "")
                if isinstance(content, (dict, list)):
                    content_text = json.dumps(content, ensure_ascii=False)
                else:
                    content_text = str(content)

                commits.extend(_extract_commits_from_text(content_text))

                is_error = block.get("is_error")
                if is_error is None:
                    is_error = _infer_is_error_from_exec_output(content_text)

                exit_code = None
                tool_use_id = block.get("tool_use_id")
                target_call = None
                if isinstance(tool_use_id, str) and tool_use_id:
                    target_call = tool_calls_by_id.get(tool_use_id)
                if target_call is None:
                    for candidate in reversed(fallback_tool_calls):
                        if candidate.get("result") is None:
                            target_call = candidate
                            break
                if target_call is not None and target_call.get("cmd"):
                    exit_code = _infer_exit_code_from_exec_output(content_text)

                result_obj = {
                    "timestamp": ts,
                    "is_error": bool(is_error),
                }
                if exit_code is not None:
                    result_obj["exit_code"] = exit_code
                if is_error:
                    # Keep command output only for errors (short tail for debugging).
                    result_obj["content_snippet"] = _truncate_text_tail(content_text, 4000)

                if target_call is not None and target_call.get("result") is None:
                    target_call["result"] = result_obj
                    if target_call.get("is_test") and target_call.get("cmd"):
                        if block.get("is_error") is True:
                            test_result = "fail"
                        elif exit_code == 0:
                            test_result = "pass"
                        elif exit_code is None:
                            test_result = "unknown"
                        else:
                            test_result = "fail"
                        tests.append(
                            {
                                "cmd": target_call["cmd"],
                                "result": test_result,
                            }
                        )
                if is_error:
                    tool_errors.append(result_obj)
                continue

    touched_files = {
        "created": sorted(touched_created),
        "modified": sorted(touched_modified),
        "deleted": sorted(touched_deleted),
        "moved": touched_moved,
    }

    # Keep assistant text short: include only the last few snippets.
    delta_assistant_text = delta_assistant_text[-8:]

    return {
        "schema_version": 1,
        "source_format": source_format,
        "window": {"start": start, "end": end},
        "context": {"prior_user_prompts": prior_user_prompts},
        "delta": {
            "user_prompts": delta_user_prompts,
            "assistant_text": delta_assistant_text,
            "tool_calls": tool_calls,
            "tool_errors": tool_errors,
            "touched_files": touched_files,
            "tests": tests,
            "commits": commits[:50],
        },
    }


_BUDGET_DIGEST_DEFAULT_MAX_CHARS = 200_000


def _touched_file_tokens_for_budget(touched_files: dict) -> set[str]:
    if not isinstance(touched_files, dict):
        return set()
    tokens: set[str] = set()

    def _add_path(path: str):
        p = path.replace("\\", "/").lower().strip()
        if not p:
            return
        base = p.rsplit("/", 1)[-1]
        if base:
            tokens.add(base)
            stem = base.split(".", 1)[0]
            if stem and stem != base:
                tokens.add(stem)

    for k in ("created", "modified", "deleted"):
        for v in touched_files.get(k, []) if isinstance(touched_files.get(k), list) else []:
            if isinstance(v, str):
                _add_path(v)
    moved = touched_files.get("moved")
    if isinstance(moved, list):
        for mv in moved:
            if not isinstance(mv, dict):
                continue
            for k in ("from", "to"):
                v = mv.get(k)
                if isinstance(v, str):
                    _add_path(v)

    # Keep only short-ish tokens to avoid pathological scoring loops.
    return {t for t in tokens if 1 <= len(t) <= 64 and "/" not in t}


_BUDGET_USER_KEYWORDS = (
    "fix",
    "bug",
    "refactor",
    "rename",
    "migrate",
    "upgrade",
    "security",
    "perf",
    "optimiz",
    "test",
    "failing",
    "error",
    "changelog",
)


def _score_budget_text(text: str, *, tokens: set[str]) -> int:
    if not isinstance(text, str) or not text:
        return 0
    lower = text.lower()
    score = 0
    for kw in _BUDGET_USER_KEYWORDS:
        if kw in lower:
            score += 2
    for tok in tokens:
        if tok in lower:
            score += 5
    return score


def _select_budget_items(
    items: list[dict],
    *,
    max_items: int,
    always_head: int,
    always_tail: int,
    score_fn,
) -> list[dict]:
    if not isinstance(items, list) or max_items <= 0:
        return []
    if len(items) <= max_items:
        return items

    keep: set[int] = set()
    for i in range(min(always_head, len(items))):
        keep.add(i)
    for i in range(max(0, len(items) - always_tail), len(items)):
        keep.add(i)

    remaining = max_items - len(keep)
    if remaining > 0:
        scored: list[tuple[int, int]] = []
        for i, item in enumerate(items):
            if i in keep:
                continue
            try:
                scored.append((int(score_fn(item)), i))
            except Exception:
                scored.append((0, i))
        scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        for _, i in scored[:remaining]:
            keep.add(i)

    return [items[i] for i in sorted(keep)]


def _slim_tool_call_for_budget(call: dict) -> dict:
    out = {
        "timestamp": call.get("timestamp", ""),
        "tool": call.get("tool", "unknown"),
    }

    for k in ("cmd", "is_test", "path_hint", "patch_files"):
        if k in call:
            out[k] = call.get(k)

    res = call.get("result")
    if isinstance(res, dict):
        is_err = bool(res.get("is_error"))
        res_out = {"timestamp": res.get("timestamp", ""), "is_error": is_err}
        if "exit_code" in res and res.get("exit_code") is not None:
            res_out["exit_code"] = res.get("exit_code")
        if is_err and isinstance(res.get("content_snippet"), str) and res.get("content_snippet"):
            res_out["content_snippet"] = res.get("content_snippet")
        if res_out.get("is_error") or ("exit_code" in res_out):
            out["result"] = res_out

    return out


def _budget_changelog_digest_once(
    digest: dict,
    *,
    max_user_prompts: int = 30,
    max_tool_calls: int = 200,
    max_assistant_text: int = 4,
    max_tool_errors: int = 20,
) -> dict:
    if not isinstance(digest, dict):
        return {"schema_version": 1, "digest_mode": "budget", "delta": {}}

    # Work off the already-parsed digest to avoid re-reading large transcripts.
    out = json.loads(json.dumps(digest, ensure_ascii=False))
    out["digest_mode"] = "budget"

    delta = out.get("delta") if isinstance(out.get("delta"), dict) else {}
    touched = delta.get("touched_files") if isinstance(delta.get("touched_files"), dict) else {}
    tokens = _touched_file_tokens_for_budget(touched)

    # Prompts: keep head/tail + highest-signal middle prompts.
    prompts = delta.get("user_prompts") if isinstance(delta.get("user_prompts"), list) else []

    def _prompt_score(item: dict) -> int:
        return _score_budget_text(item.get("text", ""), tokens=tokens) if isinstance(item, dict) else 0

    delta["user_prompts"] = _select_budget_items(
        prompts,
        max_items=max_user_prompts,
        always_head=5,
        always_tail=10,
        score_fn=_prompt_score,
    )

    # Assistant text: keep last few snippets only.
    assistant_text = delta.get("assistant_text") if isinstance(delta.get("assistant_text"), list) else []
    if max_assistant_text > 0:
        delta["assistant_text"] = assistant_text[-max_assistant_text:]
    else:
        delta["assistant_text"] = []

    # Tool errors: keep last N (these already include output only for errors).
    tool_errors = delta.get("tool_errors") if isinstance(delta.get("tool_errors"), list) else []
    if max_tool_errors > 0:
        delta["tool_errors"] = tool_errors[-max_tool_errors:]
    else:
        delta["tool_errors"] = []

    # Tool calls: keep the most informative calls and drop bulky input/patch text.
    tool_calls = delta.get("tool_calls") if isinstance(delta.get("tool_calls"), list) else []

    def _call_score(item: dict) -> int:
        if not isinstance(item, dict):
            return 0
        score = 0
        tool = item.get("tool", "")
        if _tool_name_is_apply_patch(tool):
            score += 80
        if item.get("is_test") is True:
            score += 70
        cmd = item.get("cmd")
        if isinstance(cmd, str) and cmd.strip().startswith("git "):
            score += 60
        res = item.get("result") if isinstance(item.get("result"), dict) else {}
        if res.get("is_error") is True:
            score += 100
        if item.get("patch_files"):
            score += 15
        if item.get("path_hint"):
            score += 10
        return score

    selected = _select_budget_items(
        tool_calls,
        max_items=max_tool_calls,
        always_head=10,
        always_tail=10,
        score_fn=_call_score,
    )

    delta["tool_calls"] = [_slim_tool_call_for_budget(c) for c in selected if isinstance(c, dict)]
    out["delta"] = delta

    return out


def _budget_changelog_digest(
    digest: dict,
    *,
    max_chars: int = _BUDGET_DIGEST_DEFAULT_MAX_CHARS,
    max_user_prompts: int = 30,
    max_tool_calls: int = 200,
    max_assistant_text: int = 4,
    max_tool_errors: int = 20,
) -> dict:
    budget_user = max_user_prompts
    budget_calls = max_tool_calls
    budget_assistant = max_assistant_text
    budget_errors = max_tool_errors

    last = _budget_changelog_digest_once(
        digest,
        max_user_prompts=budget_user,
        max_tool_calls=budget_calls,
        max_assistant_text=budget_assistant,
        max_tool_errors=budget_errors,
    )
    for _ in range(6):
        try:
            size = len(json.dumps(last, ensure_ascii=False))
        except Exception:
            size = max_chars + 1
        if size <= max_chars:
            break

        if budget_calls > 50:
            budget_calls = max(50, budget_calls // 2)
        elif budget_user > 15:
            budget_user = max(15, budget_user - 5)
        elif budget_assistant > 2:
            budget_assistant = 2
        elif budget_errors > 10:
            budget_errors = 10
        else:
            break

        last = _budget_changelog_digest_once(
            digest,
            max_user_prompts=budget_user,
            max_tool_calls=budget_calls,
            max_assistant_text=budget_assistant,
            max_tool_errors=budget_errors,
        )

    return last


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def _append_log_line(path: Path | None, message: str) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    ts = _now_iso8601()
    line = f"{ts} {message.strip()}\n"
    try:
        with _LOG_IO_LOCK:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
    except OSError:
        return


def _backfill_log_path(*, project_root: Path, actor: str | None, evaluator: str) -> Path | None:
    raw_dir = _env_first("CTX_LOG_DIR", "AI_CODE_SESSIONS_LOG_DIR")
    if isinstance(raw_dir, str) and raw_dir.strip():
        if raw_dir.strip().lower() in ("0", "false", "none", "off"):
            return None
        base = Path(raw_dir.strip()).expanduser()
        if not base.is_absolute():
            base = (project_root / base).resolve()
        log_dir = base
    else:
        log_dir = project_root / ".logs" / "ai-code-sessions"

    actor_slug = _slugify_actor(actor or _detect_actor(project_root=project_root))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return log_dir / f"changelog-backfill-{actor_slug}-{evaluator}-{stamp}.log"


def _run_with_activity_indicator(*, label: str, fn, interval_seconds: float = 1.0):
    if os.environ.get("CTX_CHANGELOG_PROGRESS") == "0":
        return fn()
    if not sys.stderr.isatty():
        return fn()

    stop = threading.Event()
    start = time.monotonic()

    def _line(prefix: str) -> str:
        elapsed = _format_elapsed(time.monotonic() - start)
        return f"{label} {prefix} {elapsed}"

    def _worker() -> None:
        for ch in itertools.cycle("|/-\\"):
            if stop.wait(interval_seconds):
                break
            try:
                sys.stderr.write("\r" + _line(ch))
                sys.stderr.flush()
            except Exception:
                break

    sys.stderr.write(_line("|"))
    sys.stderr.flush()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    try:
        return fn()
    finally:
        stop.set()
        t.join(timeout=2)
        sys.stderr.write("\r" + _line("done") + "\n")
        sys.stderr.flush()


def _run_codex_changelog_evaluator(
    *, prompt: str, schema_path: Path, cd: Path | None = None, model: str | None = None
) -> dict:
    codex_bin = shutil.which("codex")
    if not codex_bin:
        raise click.ClickException("codex CLI not found on PATH (required for changelog generation)")

    out_file = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".codex-last-message.json", delete=False)
    out_path = Path(out_file.name)
    out_file.close()

    temp_codex_home: tempfile.TemporaryDirectory[str] | None = None
    env = os.environ.copy()
    try:
        temp_codex_home = tempfile.TemporaryDirectory(prefix="ai-code-sessions-codex-home-")
        temp_home_path = Path(temp_codex_home.name)
        env["CODEX_HOME"] = str(temp_home_path)

        # Seed auth.json from the user's existing Codex home, if present, so a
        # headless `codex exec` can authenticate without additional prompts.
        try:
            src_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()
            auth_src = src_home / "auth.json"
            auth_dest = temp_home_path / "auth.json"
            if auth_src.is_file() and not auth_dest.exists():
                shutil.copy2(auth_src, auth_dest)
                try:
                    os.chmod(auth_dest, 0o600)
                except OSError:
                    pass
        except Exception:
            pass

    except Exception:
        # If we can't create an isolated CODEX_HOME for any reason, fall back to
        # the default environment (Codex may still work in non-sandboxed runs).
        if temp_codex_home is not None:
            try:
                temp_codex_home.cleanup()
            except Exception:
                pass
        temp_codex_home = None

    # Defaults for headless changelog evaluation.
    model = model or "gpt-5.2"

    cmd = [
        codex_bin,
        "exec",
        "--sandbox",
        "read-only",
        "--skip-git-repo-check",
        "--output-schema",
        str(schema_path),
        "--output-last-message",
        str(out_path),
        "-",
    ]
    if model:
        cmd[2:2] = ["-m", model]
    # Prefer high reasoning for changelog distillation (can be overridden via --model).
    cmd[2:2] = ["-c", 'model_reasoning_effort="xhigh"']
    if cd:
        cmd[2:2] = ["-C", str(cd)]

    proc = subprocess.run(
        cmd,
        input=prompt,
        text=True,
        capture_output=True,
        env=env,
    )
    try:
        if proc.returncode != 0:
            stderr_sanitized = _strip_digest_json_block(proc.stderr)
            stdout_sanitized = _strip_digest_json_block(proc.stdout)
            stderr_tail = _truncate_text_tail(stderr_sanitized, 4000)
            stdout_tail = _truncate_text_tail(stdout_sanitized, 2000)
            details = []
            if stderr_tail:
                details.append(f"stderr_tail: {stderr_tail}")
            if stdout_tail:
                details.append(f"stdout_tail: {stdout_tail}")
            suffix = ("\n" + "\n".join(details)) if details else ""
            raise click.ClickException(f"codex exec failed (exit {proc.returncode}).{suffix}")

        try:
            raw = out_path.read_text(encoding="utf-8").strip()
        except OSError as e:
            raise click.ClickException(f"Failed reading codex output: {e}")
    finally:
        try:
            out_path.unlink()
        except OSError:
            pass
        if temp_codex_home is not None:
            try:
                temp_codex_home.cleanup()
            except Exception:
                pass

    if not raw:
        raise click.ClickException("codex output was empty")

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Some versions may wrap JSON in markdown; attempt a minimal salvage.
        m = re.search(r"\\{.*\\}", raw, flags=re.DOTALL)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
        raise click.ClickException("codex output was not valid JSON")


_CLAUDE_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _strip_ansi(text: str) -> str:
    return _CLAUDE_ANSI_RE.sub("", text or "")


def _extract_json_object(text: str) -> dict:
    s = (text or "").strip()
    s = _strip_ansi(s).strip()
    start = s.find("{")
    end = s.rfind("}")
    if start < 0 or end < 0 or end <= start:
        raise click.ClickException("Claude output did not contain a JSON object")
    try:
        obj = json.loads(s[start : end + 1])
    except json.JSONDecodeError as e:
        raise click.ClickException(f"Claude output was not valid JSON ({e})")
    if not isinstance(obj, dict):
        raise click.ClickException("Claude output JSON was not an object")
    return obj


def _extract_json_from_result_string(result_text: str) -> dict:
    s = (result_text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\\s*", "", s.strip(), flags=re.IGNORECASE)
        s = re.sub(r"\\s*```\\s*$", "", s.strip())
    return _extract_json_object(s)


def _run_claude_changelog_evaluator(
    *,
    prompt: str,
    json_schema: dict,
    cd: Path | None = None,
    model: str | None = None,
    max_thinking_tokens: int | None = None,
    timeout_seconds: int = 900,
) -> dict:
    exe = shutil.which("claude")
    if not exe:
        raise click.ClickException(
            "Claude Code CLI ('claude') not found on PATH (required for changelog evaluation). "
            "Install and authenticate Claude Code, then retry."
        )

    model = model or "opus[1m]"
    max_thinking_tokens = 8192 if max_thinking_tokens is None else max_thinking_tokens

    args: list[str] = [
        exe,
        "--print",
        "--no-session-persistence",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(json_schema, ensure_ascii=False),
        "--strict-mcp-config",
        "--mcp-config",
        json.dumps({"mcpServers": {}}, ensure_ascii=False),
        "--permission-mode",
        "dontAsk",
        "--tools",
        "",
        "--model",
        model,
        "--max-thinking-tokens",
        str(max_thinking_tokens),
    ]

    try:
        proc = subprocess.run(
            args,
            cwd=str(cd) if cd else None,
            input=prompt,
            text=True,
            capture_output=True,
            timeout=timeout_seconds,
        )
    except OSError as e:
        raise click.ClickException(f"claude failed to start: {e}")

    stdout = _strip_ansi(proc.stdout or "").strip()
    stderr = _strip_ansi(proc.stderr or "").strip()
    if proc.returncode != 0:
        if _looks_like_evaluator_auth_error("\n".join(part for part in (stdout, stderr) if part)):
            raise click.ClickException(_format_claude_evaluator_auth_error())
        stderr_tail = _truncate_text_tail(stderr, 4000)
        stdout_tail = _truncate_text_tail(stdout, 2000)
        details = []
        if stderr_tail:
            details.append(f"stderr_tail: {stderr_tail}")
        if stdout_tail:
            details.append(f"stdout_tail: {stdout_tail}")
        suffix = ("\n" + "\n".join(details)) if details else ""
        raise click.ClickException(f"claude failed (exit {proc.returncode}).{suffix}")

    resp = _extract_json_object(stdout)
    if bool(resp.get("is_error")):
        if _looks_like_evaluator_auth_error(str(resp)):
            raise click.ClickException(_format_claude_evaluator_auth_error())
        raise click.ClickException(f"claude returned is_error=true. raw_response={_truncate_text(str(resp), 2000)}")

    structured = resp.get("structured_output")
    if isinstance(structured, dict):
        return structured

    result_text = resp.get("result")
    if isinstance(result_text, str) and result_text.strip():
        structured2 = _extract_json_from_result_string(result_text)
        if isinstance(structured2, dict):
            return structured2

    raise click.ClickException(
        "Claude did not return structured_output and no JSON could be parsed from result text. "
        f"raw_response_keys={list(resp.keys())}"
    )


def _build_codex_changelog_prompt(*, digest: dict) -> str:
    return (
        "You are generating an engineering changelog entry for a single terminal-based coding session.\n"
        "\n"
        "Requirements:\n"
        "- Focus ONLY on work done within the provided time window (the 'delta').\n"
        "- Do NOT quote user prompts verbatim; paraphrase context into searchable phrasing.\n"
        "- Do NOT include secrets, tokens, API keys, or credentials. If unsure, write [REDACTED].\n"
        "- Be concrete: mention what changed and why, and reference files by path when known.\n"
        "- Keep it concise.\n"
        "\n"
        "IMPORTANT: Each bullet MUST be a complete sentence ending with proper punctuation (period, exclamation, etc.).\n"
        "Never truncate mid-word or mid-sentence. If a bullet would be too long, split into multiple shorter bullets\n"
        "or summarize more concisely. Incomplete bullets are worse than shorter, complete ones.\n"
        "\n"
        "Return JSON matching the output schema.\n"
        "\n"
        "DIGEST_JSON_START\n"
        f"{json.dumps(digest, ensure_ascii=False, indent=2)}\n"
        "DIGEST_JSON_END\n"
    )


def _changelog_prompt_artifact_path(*, project_root: Path, run_id: str, variant: str) -> Path:
    root = Path(project_root).expanduser().resolve()
    tmp_dir = (root / ".tmp" / "changelog-eval").resolve()
    safe_run_id = _sanitize_changelog_artifact_component(run_id)
    safe_variant = _sanitize_changelog_artifact_component(variant)
    candidate = (tmp_dir / f"{safe_run_id}-{safe_variant}-prompt.txt").resolve()
    if not candidate.is_relative_to(root):
        raise ValueError(f"Prompt artifact path escaped project_root: {candidate}")
    return candidate


def _sanitize_changelog_artifact_component(value: str) -> str:
    component = (value or "").strip()
    if not component:
        return "unknown"
    sanitized = re.sub(r"[\\/]+", "_", component)
    sanitized = re.sub(r"[^A-Za-z0-9._-]", "_", sanitized)
    sanitized = re.sub(r"_+", "_", sanitized)
    sanitized = sanitized.strip("._-")
    return sanitized or "unknown"


def _write_changelog_prompt_artifact(*, project_root: Path, run_id: str, variant: str, prompt: str) -> Path:
    path = _changelog_prompt_artifact_path(project_root=project_root, run_id=run_id, variant=variant)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(prompt, encoding="utf-8")
    return path


def _archive_failed_changelog_prompt(*, project_root: Path, prompt_path: Path) -> Path:
    root = Path(project_root).expanduser().resolve()
    source = _validated_changelog_temp_artifact_path(project_root=root, prompt_path=prompt_path)

    archive_dir = (root / ".archive" / "changelog-eval").resolve()
    if not archive_dir.is_relative_to(root):
        raise ValueError(f"Archive directory escaped project_root: {archive_dir}")
    archive_dir.mkdir(parents=True, exist_ok=True)
    archived = (archive_dir / source.name).resolve()
    if archived.exists():
        for index in itertools.count(1):
            candidate = (archive_dir / f"{source.stem}-{index}{source.suffix}").resolve()
            if not candidate.exists():
                archived = candidate
                break
    if not archived.is_relative_to(archive_dir) or not archived.is_relative_to(root):
        raise ValueError(f"Archive path escaped project_root: {archived}")
    shutil.move(str(source), str(archived))
    return archived


def _validated_changelog_temp_artifact_path(*, project_root: Path, prompt_path: Path) -> Path:
    root = Path(project_root).expanduser().resolve()
    expected_tmp_dir = (root / ".tmp" / "changelog-eval").resolve()
    if not expected_tmp_dir.is_relative_to(root):
        raise ValueError(f"Temp artifact directory escaped project_root: {expected_tmp_dir}")

    source = Path(prompt_path).expanduser().resolve()
    if not source.is_relative_to(expected_tmp_dir):
        raise ValueError(f"Prompt path must be under project_root .tmp/changelog-eval: {source}")
    if source.parent != expected_tmp_dir:
        raise ValueError(f"Prompt path must be a direct child of project_root .tmp/changelog-eval: {source}")
    if not source.name.endswith("-prompt.txt"):
        raise ValueError(f"Prompt path is not a changelog temp artifact: {source}")

    stem = source.name[: -len("-prompt.txt")]
    if "-" not in stem or stem.startswith("-") or stem.endswith("-"):
        raise ValueError(f"Prompt path is not a changelog temp artifact: {source}")
    return source


def _cleanup_changelog_prompt_artifact(*, project_root: Path, prompt_path: Path | None) -> None:
    if prompt_path is None:
        return
    source = _validated_changelog_temp_artifact_path(project_root=project_root, prompt_path=prompt_path)
    if source.exists():
        source.unlink()


def _write_changelog_failure(
    *,
    changelog_dir: Path,
    run_id: str,
    tool: str,
    actor: str,
    project: str,
    project_root: Path,
    session_dir: Path,
    start: str,
    end: str,
    error: str,
    source_jsonl: Path | None,
    source_match_json: Path | None,
) -> None:
    payload = {
        "schema_version": 1,
        "run_id": run_id,
        "created_at": _now_iso8601(),
        "tool": tool or "unknown",
        "actor": actor,
        "project": project,
        "project_root": str(project_root),
        "session_dir": str(session_dir),
        "start": start,
        "end": end,
        "source_jsonl": str(source_jsonl) if source_jsonl else None,
        "source_match_json": str(source_match_json) if source_match_json else None,
        "error": _truncate_text_middle(error, 2000),
    }
    _, failures_path = _changelog_paths(changelog_dir=changelog_dir, actor=actor)
    _append_jsonl(failures_path, payload)


def _looks_like_usage_limit_error(error_text: str) -> bool:
    if not isinstance(error_text, str) or not error_text:
        return False
    lower = error_text.lower()
    return (
        "usage_limit_reached" in lower
        or "you've hit your usage limit" in lower
        or "too many requests" in lower
        or "rate_limit_exceeded" in lower
        or "rate_limit_reached" in lower
        or "rate_limit_hit" in lower
        or "rate limit exceeded" in lower
        or "rate limit reached" in lower
        or "rate limit hit" in lower
        or ("429" in re.findall(r"[0-9]+", lower))
    )


def _looks_like_evaluator_auth_error(error_text: str) -> bool:
    if not isinstance(error_text, str) or not error_text:
        return False
    lower = error_text.lower()
    return (
        ("api_error_status" in lower and "401" in lower)
        or "authentication_error" in lower
        or "authentication failed" in lower
        or "authentication error" in lower
        or "invalid authentication credentials" in lower
        or "failed to authenticate" in lower
        or "invalid api key" in lower
        or "please run /login" in lower
    )


def _format_claude_evaluator_auth_error() -> str:
    return (
        "Claude evaluator authentication failed. Claude Code reported an authentication error for the "
        "headless `claude --print` request.\n"
        "Fix: run `claude auth logout` and `claude auth login`, then verify with "
        "`claude --print 'Return exactly OK.' --output-format json --no-session-persistence "
        "--strict-mcp-config --mcp-config '{\"mcpServers\":{}}'`.\n"
        "Alternative: rerun with `--evaluator codex` to use Codex as the changelog evaluator."
    )


def _looks_like_context_window_error(error_text: str) -> bool:
    if not isinstance(error_text, str) or not error_text:
        return False
    lower = error_text.lower()
    return (
        "argument list too long" in lower
        or ("context window" in lower and ("ran out of room" in lower or "start a new conversation" in lower))
        or ("context length" in lower and ("exceeded" in lower or "too long" in lower))
        or ("prompt" in lower and "too long" in lower)
    )


def _generate_and_append_changelog_entry(
    *,
    tool: str,
    label: str | None,
    cwd: str,
    project_root: Path,
    session_dir: Path,
    start: str,
    end: str,
    source_jsonl: Path,
    source_match_json: Path | None,
    prior_prompts: int = 3,
    actor: str | None = None,
    evaluator: str = "codex",
    evaluator_model: str | None = None,
    claude_max_thinking_tokens: int | None = None,
    continuation_of_run_id: str | None = None,
    halt_on_429: bool = False,
    transcript_output_dir: Path | None | object = _AUTO_CHANGELOG_TRANSCRIPT_FIELD,
    transcript_index_html: Path | None | object = _AUTO_CHANGELOG_TRANSCRIPT_FIELD,
) -> tuple[bool, str | None, str]:
    project = project_root.name or str(project_root)
    actor_value = actor or _detect_actor(project_root=project_root)
    changelog_dir = project_root / ".changelog"
    entries_path, _ = _changelog_paths(changelog_dir=changelog_dir, actor=actor_value)
    session_dir_abs = session_dir.resolve()
    run_id, preview_status = _preview_changelog_append_status(
        tool=tool,
        project_root=project_root,
        session_dir=session_dir_abs,
        start=start,
        end=end,
        source_jsonl=source_jsonl,
        source_match_json=source_match_json,
        actor=actor_value,
    )
    existing_entry = _find_existing_entry_by_run_id((entries_path,), run_id) if preview_status == "exists" else None
    should_update_existing = preview_status == "exists" and _is_sync_owned_changelog_entry(existing_entry)
    if preview_status == "exists" and not should_update_existing:
        return False, run_id, "exists"

    source_identity = _canonical_session_identity_from_transcript(
        tool=tool,
        start=start,
        end=end,
        source_jsonl=source_jsonl,
        source_match_json=source_match_json,
    ) or _canonical_session_identity_for_source(
        tool=tool,
        source_jsonl=source_jsonl,
        start=start,
        end=end,
    )
    source_metadata = {"kind": "native_session", "identity": source_identity}
    if (tool or "").strip().lower() == "hermes":
        source_metadata["provenance"] = _hermes_artifact_provenance(Path(source_jsonl))

    try:
        module_override = sys.modules.get("ai_code_sessions")
        build_digest = _build_changelog_digest
        run_codex_eval = _run_codex_changelog_evaluator
        run_claude_eval = _run_claude_changelog_evaluator
        if module_override is not None:
            build_digest = getattr(module_override, "_build_changelog_digest", build_digest)
            run_codex_eval = getattr(module_override, "_run_codex_changelog_evaluator", run_codex_eval)
            run_claude_eval = getattr(module_override, "_run_claude_changelog_evaluator", run_claude_eval)

        digest = build_digest(
            source_jsonl=source_jsonl,
            start=start,
            end=end,
            prior_prompts=prior_prompts,
        )

        evaluator_value = (evaluator or "codex").strip().lower()
        if evaluator_value not in ("codex", "claude"):
            raise click.ClickException(f"Unknown changelog evaluator: {evaluator}")

        schema_path: Path | None = None
        try:
            if evaluator_value == "codex":
                schema_path = _write_json_schema_tempfile(_CHANGELOG_CODEX_OUTPUT_SCHEMA)

            activity_label = f"Changelog eval ({evaluator_value}) {session_dir.name}"

            def _run_eval_prompt(prompt: str) -> dict:
                if evaluator_value == "codex":
                    if schema_path is None:
                        raise click.ClickException("Internal error: missing Codex schema path")
                    return _run_with_activity_indicator(
                        label=activity_label,
                        fn=lambda: run_codex_eval(
                            prompt=prompt,
                            schema_path=schema_path,
                            cd=project_root,
                            model=evaluator_model,
                        ),
                    )
                return _run_with_activity_indicator(
                    label=activity_label,
                    fn=lambda: run_claude_eval(
                        prompt=prompt,
                        json_schema=_CHANGELOG_CODEX_OUTPUT_SCHEMA,
                        cd=project_root,
                        model=evaluator_model,
                        max_thinking_tokens=claude_max_thinking_tokens,
                    ),
                )

            try:
                if evaluator_value == "claude":
                    full_prompt = _build_codex_changelog_prompt(digest=digest)
                    full_prompt_path = _write_changelog_prompt_artifact(
                        project_root=project_root,
                        run_id=run_id,
                        variant="full",
                        prompt=full_prompt,
                    )
                    try:
                        evaluator_out = _run_eval_prompt(full_prompt)
                    except Exception as e:
                        timed_out = isinstance(e, subprocess.TimeoutExpired) or "timed out after" in str(e).lower()
                        context_too_large = _looks_like_context_window_error(str(e))
                        # Some sessions are too large to fit in a single evaluator prompt.
                        # Retry once with a budgeted digest before recording a failure.
                        if timed_out or context_too_large:
                            if timed_out:
                                click.echo("Changelog eval timed out; retrying with budget digest...", err=True)
                                budget_digest = _budget_changelog_digest(digest, max_chars=100_000)
                            else:
                                click.echo("Changelog eval too large; retrying with budget digest...", err=True)
                                budget_digest = _budget_changelog_digest(digest)
                            _archive_failed_changelog_prompt(project_root=project_root, prompt_path=full_prompt_path)
                            budget_prompt = _build_codex_changelog_prompt(digest=budget_digest)
                            budget_prompt_path = _write_changelog_prompt_artifact(
                                project_root=project_root,
                                run_id=run_id,
                                variant="budget",
                                prompt=budget_prompt,
                            )
                            try:
                                evaluator_out = _run_eval_prompt(budget_prompt)
                            except Exception:
                                _archive_failed_changelog_prompt(
                                    project_root=project_root, prompt_path=budget_prompt_path
                                )
                                raise
                            else:
                                _cleanup_changelog_prompt_artifact(
                                    project_root=project_root,
                                    prompt_path=budget_prompt_path,
                                )
                        else:
                            _archive_failed_changelog_prompt(project_root=project_root, prompt_path=full_prompt_path)
                            raise
                    else:
                        _cleanup_changelog_prompt_artifact(
                            project_root=project_root,
                            prompt_path=full_prompt_path,
                        )
                else:
                    evaluator_out = _run_eval_prompt(_build_codex_changelog_prompt(digest=digest))
            except Exception as e:
                if evaluator_value == "claude":
                    raise
                # Some sessions are too large to fit in a single evaluator prompt.
                # Retry once with a budgeted digest before recording a failure.
                if isinstance(e, subprocess.TimeoutExpired) or "timed out after" in str(e).lower():
                    click.echo("Changelog eval timed out; retrying with budget digest...", err=True)
                    evaluator_out = _run_eval_prompt(
                        _build_codex_changelog_prompt(digest=_budget_changelog_digest(digest, max_chars=100_000))
                    )
                elif _looks_like_context_window_error(str(e)):
                    click.echo("Changelog eval too large; retrying with budget digest...", err=True)
                    evaluator_out = _run_eval_prompt(
                        _build_codex_changelog_prompt(digest=_budget_changelog_digest(digest))
                    )
                else:
                    raise
        finally:
            if schema_path is not None:
                try:
                    schema_path.unlink()
                except OSError:
                    pass

        summary = evaluator_out.get("summary")
        bullets = evaluator_out.get("bullets")
        tags = evaluator_out.get("tags")
        notes = evaluator_out.get("notes")

        if not isinstance(summary, str) or not summary.strip():
            raise click.ClickException(f"{evaluator_value} output missing summary")
        if not isinstance(bullets, list) or not bullets:
            raise click.ClickException(f"{evaluator_value} output missing bullets")
        if not isinstance(tags, list):
            tags = []

        created_at_dt = _parse_iso8601(start) or _parse_iso8601(end)
        created_at = created_at_dt.isoformat() if created_at_dt else _now_iso8601()
        if should_update_existing and isinstance(existing_entry, dict):
            existing_created_at = existing_entry.get("created_at")
            if isinstance(existing_created_at, str) and existing_created_at.strip():
                created_at = existing_created_at

        output_dir_value = (
            str(session_dir_abs)
            if transcript_output_dir is _AUTO_CHANGELOG_TRANSCRIPT_FIELD
            else (str(Path(transcript_output_dir).expanduser().resolve()) if transcript_output_dir else None)
        )
        if transcript_index_html is _AUTO_CHANGELOG_TRANSCRIPT_FIELD:
            index_html_path = session_dir_abs / "index.html"
            if not index_html_path.exists():
                trace_path = session_dir_abs / "trace.html"
                if trace_path.exists():
                    index_html_path = trace_path
            index_html_value = str(index_html_path.resolve())
        else:
            index_html_value = (
                str(Path(transcript_index_html).expanduser().resolve()) if transcript_index_html else None
            )
        source_match_value = str(Path(source_match_json).expanduser().resolve()) if source_match_json else None

        entry = {
            "schema_version": CHANGELOG_ENTRY_SCHEMA_VERSION,
            "run_id": run_id,
            "created_at": created_at,
            "tool": tool or "unknown",
            "actor": actor_value,
            "project": project,
            "project_root": str(project_root),
            "label": label,
            "start": start,
            "end": end,
            "session_dir": str(session_dir_abs),
            "continuation_of_run_id": continuation_of_run_id,
            "transcript": {
                "output_dir": output_dir_value,
                "index_html": index_html_value,
                "source_jsonl": str(Path(source_jsonl).expanduser().resolve()),
                "source_match_json": source_match_value,
            },
            "source": source_metadata,
            "summary": _sanitize_changelog_text(summary.strip()),
            "bullets": [_sanitize_changelog_text(str(b).strip()) for b in bullets if str(b).strip()][:12],
            "tags": [str(t).strip() for t in tags if str(t).strip()][:24],
            "touched_files": digest.get("delta", {}).get(
                "touched_files", {"created": [], "modified": [], "deleted": [], "moved": []}
            ),
            "tests": digest.get("delta", {}).get("tests", []),
            "commits": digest.get("delta", {}).get("commits", []),
            "notes": _sanitize_changelog_text(notes.strip()) if isinstance(notes, str) and notes.strip() else None,
        }

        # Warn about potentially truncated bullets
        for i, bullet in enumerate(entry["bullets"]):
            if _looks_truncated(bullet):
                click.echo(
                    f"Warning: bullet[{i}] may be truncated: ...{bullet[-40:]!r}",
                    err=True,
                )

        if should_update_existing:
            if _rewrite_entry_row_by_run_id(entries_path=entries_path, run_id=run_id, entry=entry):
                return True, run_id, "updated"
            return False, run_id, "exists"

        _append_jsonl(entries_path, entry)
        return True, run_id, "appended"
    except Exception as e:
        error_text = _strip_digest_json_block(str(e))
        _write_changelog_failure(
            changelog_dir=changelog_dir,
            run_id=run_id,
            tool=tool,
            actor=actor_value,
            project=project,
            project_root=project_root,
            session_dir=session_dir,
            start=start,
            end=end,
            error=error_text,
            source_jsonl=source_jsonl,
            source_match_json=source_match_json,
        )
        if halt_on_429 and _looks_like_usage_limit_error(error_text):
            return False, run_id, "rate_limited"
        if _looks_like_evaluator_auth_error(error_text):
            return False, run_id, "auth_failed"
        return False, run_id, "failed"


def _derive_label_from_session_dir(session_dir: Path) -> str | None:
    name = session_dir.name
    if "_" not in name:
        return None
    # ctx uses <STAMP>_<SANITIZED_TITLE>[_N]
    label_part = name.split("_", 1)[1]
    # Drop trailing _N suffix if present.
    m = re.match(r"^(.*?)(?:_\\d+)?$", label_part)
    if m and m.group(1):
        label_part = m.group(1)
    label_part = label_part.replace("_", " ").strip()
    return label_part or None


def _parse_ctx_stamp_from_dir(session_dir: Path, tz_name: str | None = None) -> datetime | None:
    name = session_dir.name
    if "_" in name:
        stamp = name.split("_", 1)[0]
    else:
        stamp = name
    try:
        dt = datetime.strptime(stamp, "%Y-%m-%d-%H%M")
    except ValueError:
        return None
    try:
        tz = ZoneInfo(tz_name) if tz_name else ZoneInfo("America/Los_Angeles")
    except Exception:
        tz = ZoneInfo("America/Los_Angeles")
    return dt.replace(tzinfo=tz)


def _format_local_dt(dt: datetime | None, tz_name: str | None = None) -> str:
    if dt is None:
        return "N/A"
    try:
        tz = ZoneInfo(tz_name) if tz_name else ZoneInfo("America/Los_Angeles")
    except Exception:
        tz = ZoneInfo("America/Los_Angeles")
    local = dt.astimezone(tz)
    suffix = local.tzname() or tz.key
    return f"{local.strftime('%Y-%m-%d %H:%M')} {suffix}"


def _format_duration(start_dt: datetime | None, end_dt: datetime | None) -> str:
    if start_dt is None or end_dt is None:
        return "--"
    delta = end_dt - start_dt
    total_seconds = int(delta.total_seconds())
    if total_seconds <= 0:
        return "--"
    minutes = total_seconds // 60
    hours = minutes // 60
    minutes = minutes % 60
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m"


def _resume_id_from_jsonl(path: Path, tool: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if tool == "codex":
                    payload = obj.get("payload") if isinstance(obj, dict) else None
                    if isinstance(payload, dict) and payload.get("id"):
                        return str(payload.get("id"))
                else:
                    session_id = obj.get("sessionId") if isinstance(obj, dict) else None
                    if session_id:
                        return str(session_id)
                break
    except OSError:
        return None
    return None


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


def _session_dir_resume_id(session_dir: Path, tool: str) -> str | None:
    resume_id = _session_dir_session_id(session_dir)
    if resume_id:
        return resume_id
    export_runs_path = session_dir / "export_runs.jsonl"
    last_run = _read_last_jsonl_object(export_runs_path) if export_runs_path.exists() else None
    candidate_path = None
    if isinstance(last_run, dict):
        for key in ("copied_jsonl", "source_path"):
            value = last_run.get(key)
            if isinstance(value, str) and value:
                candidate_path = Path(value).expanduser()
                break
    if candidate_path is None or not candidate_path.exists():
        candidate_path = _choose_copied_jsonl_for_session_dir(session_dir)
    if candidate_path and candidate_path.exists():
        return _resume_id_from_jsonl(candidate_path, tool)
    return None


_INDEX_COUNTS_RE = re.compile(
    r"(\d+)\s+prompts\s+·\s+(\d+)\s+messages\s+·\s+(\d+)\s+tool calls\s+·\s+(\d+)\s+commits\s+·\s+(\d+)\s+pages",
    flags=re.IGNORECASE,
)


def _extract_counts_from_index(index_path: Path) -> dict:
    if not index_path.exists():
        return {}
    try:
        text = index_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {}
    match = _INDEX_COUNTS_RE.search(text)
    if not match:
        return {}
    try:
        prompts = int(match.group(1))
        messages = int(match.group(2))
        tool_calls = int(match.group(3))
        commits = int(match.group(4))
        pages = int(match.group(5))
    except ValueError:
        return {}
    return {
        "prompts": prompts,
        "messages": messages,
        "tool_calls": tool_calls,
        "commits": commits,
        "pages": pages,
    }


def _collect_repo_sessions(
    *,
    base_dir: Path,
    tool: str,
    limit: int | None = None,
    tz_name: str | None = None,
) -> list[dict]:
    sessions: list[dict] = []
    if not base_dir.exists():
        return sessions
    for session_dir in sorted([p for p in base_dir.iterdir() if p.is_dir()]):
        label = _derive_label_from_session_dir(session_dir) or session_dir.name
        export_runs_path = session_dir / "export_runs.jsonl"
        last_run = _read_last_jsonl_object(export_runs_path) if export_runs_path.exists() else None
        start_dt = _parse_iso8601(last_run.get("start")) if isinstance(last_run, dict) else None
        end_dt = _parse_iso8601(last_run.get("end")) if isinstance(last_run, dict) else None
        if start_dt is None:
            start_dt = _parse_ctx_stamp_from_dir(session_dir, tz_name)
        resume_id = _session_dir_resume_id(session_dir, tool)
        index_counts = _extract_counts_from_index(session_dir / "index.html")
        pages = index_counts.get("pages") or len(list(session_dir.glob("page-*.html")))
        sessions.append(
            {
                "session_dir": session_dir,
                "label": label,
                "start_dt": start_dt,
                "end_dt": end_dt,
                "duration": _format_duration(start_dt, end_dt),
                "resume_id": resume_id,
                "pages": pages,
                "prompts": index_counts.get("prompts"),
                "messages": index_counts.get("messages"),
                "tool_calls": index_counts.get("tool_calls"),
                "commits": index_counts.get("commits"),
            }
        )
    sessions.sort(key=lambda s: s["start_dt"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    if limit is not None:
        sessions = sessions[:limit]
    return sessions


def _read_jsonl_objects(path: Path) -> list[dict]:
    objs: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    objs.append(obj)
    except OSError:
        return objs
    return objs


def _choose_copied_jsonl_for_session_dir(session_dir: Path) -> Path | None:
    # Prefer the copied native JSONL (rollout-*.jsonl or <uuid>.jsonl) over legacy events.jsonl.
    candidates = [p for p in session_dir.glob("*.jsonl") if p.is_file()]
    if not candidates:
        return None
    preferred = []
    for p in candidates:
        if p.name == "events.jsonl":
            continue
        if p.name.startswith("rollout-"):
            preferred.append(p)
            continue
        if re.fullmatch(r"[0-9a-f\\-]{36}\\.jsonl", p.name, flags=re.IGNORECASE):
            preferred.append(p)
            continue
        preferred.append(p)
    # Choose largest file to bias toward the real transcript.
    preferred.sort(key=lambda p: p.stat().st_size if p.exists() else 0, reverse=True)
    return preferred[0] if preferred else None


_CODEX_RESUME_ID_RE = re.compile(
    r"\bcodex\s+resume\s+([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b",
    flags=re.IGNORECASE,
)


def _read_legacy_ctx_messages_json(session_dir: Path) -> dict | None:
    """Read legacy CTX `messages.json` (PTY transcription) if present."""
    path = session_dir / "messages.json"
    if not path.exists():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _read_legacy_ctx_events_first(session_dir: Path) -> dict | None:
    path = session_dir / "events.jsonl"
    if not path.exists():
        return None
    try:
        obj = _peek_first_jsonl_object(path)
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _legacy_ctx_first_user_input_from_events(session_dir: Path) -> str | None:
    path = session_dir / "events.jsonl"
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("type") != "user_input":
                    continue
                txt = obj.get("line")
                if isinstance(txt, str) and txt.strip():
                    return txt.strip()
    except OSError:
        return None
    return None


def _legacy_ctx_first_user_input_from_transcript_md(session_dir: Path) -> str | None:
    path = session_dir / "transcript.md"
    if not path.exists():
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    start_idx: int | None = None
    for i, line in enumerate(lines):
        if line.strip() == "## You":
            start_idx = i + 1
            break
    if start_idx is None:
        return None

    buf: list[str] = []
    for line in lines[start_idx:]:
        if line.startswith("## ") and line.strip() != "## You":
            break
        buf.append(line)
    text = "\n".join(buf).strip()
    return text or None


def _legacy_ctx_started_from_transcript_md(session_dir: Path) -> str | None:
    path = session_dir / "transcript.md"
    if not path.exists():
        return None
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("- Started:"):
                started = line.split(":", 1)[1].strip()
                return started or None
    except OSError:
        return None
    return None


def _normalize_search_text(text: str) -> str:
    return " ".join((text or "").split()).strip()


def _prompt_search_needles(prompt_text: str) -> list[str]:
    prompt_text = prompt_text or ""
    needles: list[str] = []
    for m in re.findall(r"(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.md", prompt_text):
        if 10 <= len(m) <= 240:
            needles.append(m)
    normalized = _normalize_search_text(prompt_text)
    if normalized:
        needles.append(normalized[:160])
    out: list[str] = []
    seen = set()
    for n in needles:
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _find_codex_rollout_by_prompt(
    *,
    prompt_text: str,
    start_dt: datetime,
    cwd: str | None,
    max_candidates: int = 200,
) -> Path | None:
    base = _user_codex_sessions_dir()
    if not base.exists():
        return None

    needles = _prompt_search_needles(prompt_text)
    if not needles:
        return None

    candidates: list[Path] = []
    for d in _candidate_codex_day_dirs(base, start_dt, start_dt):
        if not d.exists():
            continue
        candidates.extend([p for p in d.glob("rollout-*.jsonl") if p.is_file()])
        if len(candidates) >= max_candidates:
            break

    if not candidates:
        try:
            for p in base.rglob("rollout-*.jsonl"):
                if p.is_file():
                    candidates.append(p)
                if len(candidates) >= max_candidates:
                    break
        except Exception:
            return None

    best: Path | None = None
    best_score: float | None = None
    for path in candidates:
        sess_start, _, sess_cwd, _ = _codex_rollout_session_times(path)
        if cwd and sess_cwd and not _same_path(sess_cwd, cwd):
            continue

        matched = False
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    for needle in needles:
                        if needle and needle in line:
                            matched = True
                            break
                    if matched:
                        break
        except OSError:
            continue

        if not matched:
            continue

        score = abs(((sess_start or start_dt) - start_dt).total_seconds())
        if best_score is None or score < best_score:
            best_score = score
            best = path

    return best


def _extract_codex_resume_id_from_legacy_messages(messages_obj: dict) -> str | None:
    messages = messages_obj.get("messages")
    if not isinstance(messages, list):
        return None

    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        text = msg.get("text")
        if not isinstance(text, str) or not text:
            continue
        m = _CODEX_RESUME_ID_RE.search(text)
        if m:
            return m.group(1)
    return None


def _legacy_ctx_metadata(session_dir: Path) -> dict | None:
    """Best-effort metadata for legacy PTY session directories.

    This is only used to locate/copy the underlying native JSONL so changelog
    generation can run. We never overwrite any existing files in the session dir.
    """
    messages_obj = _read_legacy_ctx_messages_json(session_dir)
    events_first = _read_legacy_ctx_events_first(session_dir)
    if messages_obj is None or events_first is None:
        return None

    started = messages_obj.get("started")
    ended = messages_obj.get("ended")
    label = messages_obj.get("label")
    tool = messages_obj.get("tool")
    project_root = messages_obj.get("project_root")
    cwd = events_first.get("cwd") or messages_obj.get("cwd")

    # Fallback timestamps from events.jsonl if messages.json is missing them.
    if not started or not ended:
        events_path = session_dir / "events.jsonl"
        last = _read_last_jsonl_object(events_path)
        started = started or (events_first.get("ts") if isinstance(events_first, dict) else None)
        ended = ended or (last.get("ts") if isinstance(last, dict) else None)

    codex_resume_id = _extract_codex_resume_id_from_legacy_messages(messages_obj)

    meta = {
        "tool": tool,
        "label": label,
        "project_root": project_root,
        "cwd": cwd,
        "start": started,
        "end": ended,
        "codex_resume_id": codex_resume_id,
    }
    return meta


def _user_codex_sessions_dir() -> Path:
    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()
    return codex_home / "sessions"


def _user_omp_sessions_dir() -> Path:
    override = os.environ.get("CTX_OMP_SESSIONS_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".omp" / "agent" / "sessions"


def _candidate_codex_day_dirs(sessions_base: Path, start_dt: datetime, end_dt: datetime) -> list[Path]:
    candidate_dirs = set()
    for dt in (start_dt, end_dt):
        local = dt.astimezone()
        for offset in (-1, 0, 1):
            d = local.date() + timedelta(days=offset)
            candidate_dirs.add(sessions_base / f"{d.year:04d}" / f"{d.month:02d}" / f"{d.day:02d}")
    return sorted(candidate_dirs)


def _find_codex_rollout_by_resume_id(
    *,
    resume_id: str,
    start_dt: datetime,
    end_dt: datetime,
    cwd: str | None,
) -> Path | None:
    base = _user_codex_sessions_dir()
    if not base.exists() or not resume_id:
        return None

    pattern = f"rollout-*{resume_id}*.jsonl"
    candidates: list[Path] = []

    for d in _candidate_codex_day_dirs(base, start_dt, end_dt):
        if not d.exists():
            continue
        candidates.extend([p for p in d.glob(pattern) if p.is_file()])

    # Fallback: some installations may store rollouts outside YYYY/MM/DD.
    if not candidates:
        try:
            for p in base.rglob(pattern):
                if p.is_file():
                    candidates.append(p)
                if len(candidates) >= 25:
                    break
        except Exception:
            return None

    if not candidates:
        return None

    best_path: Path | None = None
    best_score: float | None = None
    for path in candidates:
        try:
            stat = path.stat()
        except OSError:
            continue
        mtime_dt = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
        sess_start, sess_end, sess_cwd, _ = _codex_rollout_session_times(path)
        if cwd and sess_cwd and not _same_path(sess_cwd, cwd):
            continue
        sess_start = _clamp_dt(sess_start, mtime_dt)
        sess_end = _clamp_dt(sess_end, mtime_dt)
        score = abs((sess_start - start_dt).total_seconds()) + abs((sess_end - end_dt).total_seconds())
        if best_score is None or score < best_score:
            best_score = score
            best_path = path

    return best_path or candidates[0]


def _maybe_copy_native_jsonl_into_legacy_session_dir(
    *,
    tool: str,
    session_dir: Path,
    start: str | None,
    end: str | None,
    cwd: str | None,
    codex_resume_id: str | None,
) -> Path | None:
    """If this is a legacy PTY session dir, try to copy the native JSONL in place.

    Never overwrites existing files.
    """
    existing = _choose_copied_jsonl_for_session_dir(session_dir)
    if existing and existing.exists():
        return existing

    if tool != "codex":
        return None

    # Fill missing metadata from legacy artifacts when possible.
    events_first = _read_legacy_ctx_events_first(session_dir)
    if not cwd and isinstance(events_first, dict):
        ev_cwd = events_first.get("cwd")
        if isinstance(ev_cwd, str) and ev_cwd.strip():
            cwd = ev_cwd.strip()
    if not start and isinstance(events_first, dict):
        ev_start = events_first.get("ts")
        if isinstance(ev_start, str) and ev_start.strip():
            start = ev_start.strip()
    if not end:
        last = _read_last_jsonl_object(session_dir / "events.jsonl")
        ev_end = last.get("ts") if isinstance(last, dict) else None
        if isinstance(ev_end, str) and ev_end.strip():
            end = ev_end.strip()
    if not start:
        start = _legacy_ctx_started_from_transcript_md(session_dir)

    start_dt = _parse_iso8601(start) if start else None
    end_dt = _parse_iso8601(end) if end else None
    if start_dt is None:
        return None
    end_dt = end_dt or start_dt

    src: Path | None = None
    if codex_resume_id:
        src = _find_codex_rollout_by_resume_id(
            resume_id=codex_resume_id,
            start_dt=start_dt,
            end_dt=end_dt,
            cwd=cwd,
        )

    if src is None and cwd:
        try:
            match = _find_best_codex_rollout(cwd=cwd, start_dt=start_dt, end_dt=end_dt)
            src = Path(match["best"]["path"])
        except Exception:
            src = None

    if src is None or not src.exists():
        # Fallback: locate rollout by searching for the first user prompt in the transcript.
        prompt_text = _legacy_ctx_first_user_input_from_events(
            session_dir
        ) or _legacy_ctx_first_user_input_from_transcript_md(session_dir)
        if prompt_text:
            src = _find_codex_rollout_by_prompt(prompt_text=prompt_text, start_dt=start_dt, cwd=cwd)

    if src is None or not src.exists():
        return None

    dest = session_dir / src.name
    if dest.exists():
        return dest

    try:
        shutil.copy2(src, dest)
    except Exception:
        return None

    return dest


def _git_toplevel(cwd: Path) -> Path | None:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(cwd),
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return Path(out).resolve() if out else None
    except Exception:
        return None


def _read_last_jsonl_object(filepath: Path, *, max_bytes: int = 256 * 1024):
    """Read and parse the last JSON object from a JSONL file."""
    try:
        with open(filepath, "rb") as f:
            f.seek(0, os.SEEK_END)
            end = f.tell()
            read_size = min(max_bytes, end)
            f.seek(end - read_size)
            chunk = f.read(read_size)
    except OSError:
        return None

    try:
        text = chunk.decode("utf-8", "replace")
    except Exception:
        return None

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for ln in reversed(lines):
        try:
            return json.loads(ln)
        except json.JSONDecodeError:
            continue
    return None


def _same_path(a: str, b: str) -> bool:
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except Exception:
        return a == b


def _codex_rollout_session_times(filepath: Path):
    """Return (start_dt, end_dt, cwd, session_id) for a Codex rollout JSONL."""
    first = _peek_first_jsonl_object(filepath)
    last = _read_last_jsonl_object(filepath)

    if not isinstance(first, dict) or first.get("type") != "session_meta":
        return None, None, None, None

    payload = first.get("payload") if isinstance(first.get("payload"), dict) else {}
    start_dt = _parse_iso8601((payload or {}).get("timestamp") or first.get("timestamp"))
    end_dt = _parse_iso8601(last.get("timestamp")) if isinstance(last, dict) else None
    cwd = (payload or {}).get("cwd")
    session_id = (payload or {}).get("id")
    return start_dt, end_dt, cwd, session_id


def _claude_session_times(filepath: Path):
    """Return (start_dt, end_dt, cwd, session_id) for a Claude JSONL session."""

    def _extract_timestamp(obj: dict):
        if not isinstance(obj, dict):
            return None

        ts = obj.get("timestamp")
        if isinstance(ts, str):
            dt = _parse_iso8601(ts)
            if dt is not None:
                return dt

        snapshot = obj.get("snapshot")
        if isinstance(snapshot, dict):
            snap_ts = snapshot.get("timestamp")
            if isinstance(snap_ts, str):
                dt = _parse_iso8601(snap_ts)
                if dt is not None:
                    return dt

        return None

    start_dt = None
    cwd = None
    session_id = None

    try:
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if start_dt is None:
                    start_dt = _extract_timestamp(obj)

                if cwd is None:
                    candidate_cwd = obj.get("cwd")
                    if isinstance(candidate_cwd, str) and candidate_cwd:
                        cwd = candidate_cwd

                if session_id is None:
                    candidate_session_id = obj.get("sessionId")
                    if isinstance(candidate_session_id, str) and candidate_session_id:
                        session_id = candidate_session_id

                if start_dt is not None and cwd is not None and session_id is not None:
                    break
    except OSError:
        return None, None, None, None

    last = _read_last_jsonl_object(filepath)
    end_dt = _extract_timestamp(last) if isinstance(last, dict) else None
    if isinstance(last, dict):
        if cwd is None:
            candidate_cwd = last.get("cwd")
            if isinstance(candidate_cwd, str) and candidate_cwd:
                cwd = candidate_cwd
        if session_id is None:
            candidate_session_id = last.get("sessionId")
            if isinstance(candidate_session_id, str) and candidate_session_id:
                session_id = candidate_session_id

    if start_dt and end_dt and start_dt > end_dt:
        start_dt = end_dt

    return start_dt, end_dt, cwd, session_id


def _omp_session_times(filepath: Path):
    """Return (start_dt, end_dt, cwd, session_id) for an OMP JSONL session."""
    header = _read_omp_session_header(filepath)
    if not isinstance(header, dict):
        return None, None, None, None

    start_dt = _parse_iso8601(header.get("timestamp"))
    cwd = header.get("cwd") if isinstance(header.get("cwd"), str) else None
    session_id = header.get("id") if isinstance(header.get("id"), str) else None

    last = _read_last_jsonl_object(filepath)
    end_dt = _parse_iso8601(last.get("timestamp")) if isinstance(last, dict) else None
    if start_dt and end_dt and start_dt > end_dt:
        start_dt = end_dt

    return start_dt, end_dt, cwd, session_id


def _clamp_dt(value, fallback):
    return value if value is not None else fallback


def _normalized_native_session_window(*, since: datetime, until: datetime) -> tuple[datetime, datetime]:
    if since <= until:
        return since, until
    return until, since


def _native_session_overlaps_window(
    *,
    start_dt: datetime | None,
    end_dt: datetime | None,
    since: datetime,
    until: datetime,
) -> bool:
    effective_start = start_dt or end_dt
    effective_end = end_dt or start_dt
    if effective_start is None or effective_end is None:
        return False
    return effective_start <= until and effective_end >= since


def _native_session_prompt_summary(source_jsonl: Path) -> str:
    summary = get_session_summary(source_jsonl)
    if summary and summary != "(no summary)":
        return summary
    if not _looks_like_hermes_session_jsonl(_peek_first_jsonl_object(source_jsonl)):
        return ""
    try:
        parsed = parse_session_file(source_jsonl)
    except (OSError, ValueError):
        return ""
    for entry in parsed.get("loglines", []):
        if not isinstance(entry, dict) or entry.get("type") != "user":
            continue
        message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        text = extract_text_from_content(message.get("content"))
        if text:
            return text[:197] + "..." if len(text) > 200 else text
    return ""


_HERMES_ARTIFACT_ROOT_KEY = "_ai_code_sessions_logical_root_id"
_HERMES_ARTIFACT_PROVENANCE_KEY = "_ai_code_sessions_provenance"


def _hermes_exports_dir() -> Path:
    override = os.environ.get("CTX_HERMES_EXPORTS_DIR")
    if override and override.strip():
        return Path(override).expanduser().absolute()
    return (_global_config_path().parent / "hermes-exports").absolute()


def _store_hermes_evidence(*, raw: bytes, subdirectory: str) -> Path:
    digest = hashlib.sha256(raw).hexdigest()
    export_directory = _hermes_exports_dir()
    directory = export_directory / subdirectory
    destination = directory / f"{digest}.jsonl"
    try:
        export_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.mkdir(mode=0o700, exist_ok=True)
        if export_directory.is_symlink() or directory.is_symlink() or destination.is_symlink():
            raise ValueError(f"Refusing symlink in Hermes evidence path: {destination}")
        if destination.exists():
            if destination.read_bytes() != raw:
                raise ValueError(f"Hermes evidence digest collision at {destination}")
            return destination.resolve()
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{digest}.", suffix=".tmp", dir=directory)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(raw)
            try:
                os.link(temporary, destination)
            except FileExistsError:
                if destination.read_bytes() != raw:
                    raise ValueError(f"Hermes evidence digest collision at {destination}") from None
        finally:
            temporary.unlink()
    except ValueError:
        raise
    except OSError as error:
        raise ValueError(f"Could not preserve Hermes export evidence at {destination}: {error}") from None
    return destination.resolve()


def _hermes_run_export(*, profile: str, session_id: str | None = None) -> bytes:
    executable = os.environ.get("CTX_HERMES_CMD", "").strip() or "hermes"
    command = [str(Path(executable).expanduser()), "--profile", profile, "sessions", "export"]
    command.extend(("--format", "jsonl", "--redact", "--yes"))
    if session_id is not None:
        command.extend(("--session-id", session_id))
    command.append("-")
    try:
        result = subprocess.run(command, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:
        raise ValueError(f"Could not run Hermes native export using {executable!r}: {error}") from None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or b"").decode("utf-8", errors="replace").strip()
        suffix = f": {detail}" if detail else ""
        raise ValueError(f"Hermes native export failed with exit status {result.returncode}{suffix}")
    return result.stdout or b""


def _hermes_record(line: bytes, line_number: int, *, allow_unidentified: bool = False) -> dict:
    try:
        record = json.loads(line.decode("utf-8"))
    except UnicodeDecodeError as error:
        raise ValueError(f"Hermes export is not valid UTF-8: {error}") from None
    except json.JSONDecodeError as error:
        raise ValueError(f"Malformed Hermes JSONL on line {line_number}: {error.msg}") from None
    if not isinstance(record, dict) or not isinstance(record.get("messages"), list):
        raise ValueError(f"Hermes export line {line_number} is not a native session object")
    session_id = record.get("id")
    profile_name = record.get("profile_name")
    source = record.get("source")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError(f"Hermes export line {line_number} is missing a usable session id")
    if not isinstance(source, str) or not source.strip():
        raise ValueError(f"Hermes export line {line_number} is missing a session source")
    parent_id = record.get("parent_session_id")
    if parent_id is not None and (not isinstance(parent_id, str) or not parent_id.strip()):
        raise ValueError(f"Hermes session {session_id!r} has an unparseable parent id")
    if not isinstance(profile_name, str) or not profile_name.strip():
        if not (allow_unidentified and (profile_name is None or isinstance(profile_name, str))):
            raise ValueError(f"Hermes export line {line_number} is missing a runtime profile name")
    return record


def _hermes_records_from_bytes(raw: bytes, *, allow_unidentified: bool = False) -> list[dict]:
    return [
        _hermes_record(line, n, allow_unidentified=allow_unidentified)
        for n, line in enumerate(io.BytesIO(raw), 1)
        if not line.isspace()
    ]


def _retain_hermes_records(raw: bytes, records: list[dict]) -> dict[tuple[str, str], Path]:
    """Publish only after input validation, keeping the exact LF-delimited bytes, including CRLF."""
    paths = {}
    lines = (line for line in io.BytesIO(raw) if not line.isspace())
    for record, line in zip(records, lines, strict=True):
        path = _store_hermes_evidence(raw=line, subdirectory="raw")
        if profile := record.get("profile_name"):
            paths.setdefault((profile, record["id"]), path)
    return paths


def _read_hermes_export(source_jsonl: Path) -> tuple[bytes, list[dict]]:
    path = Path(source_jsonl).expanduser()
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise ValueError(f"Could not read Hermes export {path}: {error}") from None
    return raw, _hermes_records_from_bytes(raw)


def _hermes_model_config(session: dict) -> dict:
    value = session.get("model_config")
    if value is None or value == "":
        return {}
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        raise ValueError(f"Hermes session {session.get('id')!r} has unparseable model_config")
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        raise ValueError(f"Hermes session {session.get('id')!r} has malformed model_config JSON") from None
    if not isinstance(parsed, dict):
        raise ValueError(f"Hermes session {session.get('id')!r} model_config is not an object")
    return parsed


def _hermes_parent_id(session: dict) -> str | None:
    value = session.get("parent_session_id")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _hermes_is_compression_child(child: dict, parent: dict) -> bool:
    if parent.get("end_reason") != "compression" or child.get("source") == "tool":
        return False
    markers = _hermes_model_config(child)
    parent_id = parent.get("id")
    return not any(markers.get(key) == parent_id for key in ("_branched_from", "_reset_from", "_delegate_from"))


def _hermes_group_records(records: list[dict]) -> list[tuple[dict, list[dict]]]:
    sessions: dict[tuple[str, str], dict] = {}
    ordered: list[dict] = []
    for record in records:
        profile_name = record["profile_name"]
        session_id = record["id"]
        key = (profile_name, session_id)
        previous = sessions.get(key)
        if previous is not None:
            if json.dumps(previous, sort_keys=True, ensure_ascii=False) != json.dumps(
                record, sort_keys=True, ensure_ascii=False
            ):
                raise ValueError(f"Conflicting Hermes records for session {session_id!r}")
            continue
        sessions[key] = record
        ordered.append(record)

    for record in ordered:
        parent_id = _hermes_parent_id(record)
        if parent_id is None:
            continue
        parent_key = (record["profile_name"], parent_id)
        if parent_key not in sessions:
            other_profile = next((profile for profile, session_id in sessions if session_id == parent_id), None)
            if other_profile is not None:
                raise ValueError(
                    f"Hermes session {record['id']!r} ancestry crosses runtime profiles "
                    f"({record['profile_name']!r} to {other_profile!r})"
                )
            raise ValueError(f"Hermes session {record['id']!r} is missing ancestor {parent_id!r}")

    states: dict[tuple[str, str], int] = {}
    lineage: dict[tuple[str, str], tuple[str, bool, int]] = {}

    def classify(key: tuple[str, str]) -> tuple[str, bool, int]:
        state = states.get(key, 0)
        if state == 1:
            raise ValueError(f"Hermes session ancestry contains a cycle at {key[1]!r}")
        if state == 2:
            return lineage[key]
        states[key] = 1
        record = sessions[key]
        parent_id = _hermes_parent_id(record)
        parent = sessions[(record["profile_name"], parent_id)] if parent_id else None
        if parent is None:
            root_id, inherited_exclusion, depth = record["id"], False, 0
        else:
            parent_root, parent_excluded, parent_depth = classify((record["profile_name"], parent_id))
            is_compression = _hermes_is_compression_child(record, parent)
            root_id = parent_root if is_compression else record["id"]
            depth = parent_depth + 1 if is_compression else 0
            inherited_exclusion = parent_excluded
        config = _hermes_model_config(record)
        excluded = (
            inherited_exclusion
            or bool(record.get("hidden"))
            or record.get("source") == "tool"
            or bool(config.get("_delegate_from"))
        )
        result = (root_id, excluded, depth)
        states[key] = 2
        lineage[key] = result
        return result

    for record in ordered:
        classify((record["profile_name"], record["id"]))

    groups: dict[tuple[str, str], list[tuple[int, int, dict]]] = {}
    positions = {(record["profile_name"], record["id"]): index for index, record in enumerate(ordered)}
    for record in ordered:
        key = (record["profile_name"], record["id"])
        root_id, excluded, depth = lineage[key]
        if not excluded:
            groups.setdefault((record["profile_name"], root_id), []).append((depth, positions[key], record))

    result = []
    for (profile_name, root_id), members in groups.items():
        members.sort(key=lambda item: (item[0], item[1]))
        root = sessions[(profile_name, root_id)]
        chain = [record for _, _, record in members]
        parent = root
        for child in chain[1:]:
            if _hermes_parent_id(child) != parent["id"]:
                raise ValueError(f"Hermes session {root_id!r} has ambiguous compression ancestry")
            parent = child
        result.append((root, chain))
    return result


def _hermes_datetime(value: object) -> datetime | None:
    timestamp = _hermes_timestamp(value)
    return _parse_iso8601(timestamp) if timestamp else None


def _hermes_session_window(sessions: list[dict]) -> tuple[datetime | None, datetime | None]:
    timestamps = []
    for session in sessions:
        start = _hermes_datetime(session.get("started_at"))
        end = _hermes_datetime(session.get("ended_at"))
        if start is not None:
            timestamps.append(start)
        if end is not None:
            timestamps.append(end)
        for message in session.get("messages", []):
            if not isinstance(message, dict) or message.get("role") not in {"user", "assistant", "tool"}:
                continue
            if (
                message.get("hidden")
                or message.get("is_hidden")
                or message.get("display_kind") in {"hidden", "system", "session_meta"}
            ):
                continue
            compacted = bool(message.get("compacted"))
            if not message.get("active") and not compacted:
                continue
            timestamp = _hermes_datetime(message.get("timestamp"))
            if timestamp is not None:
                timestamps.append(timestamp)
    return (min(timestamps), max(timestamps)) if timestamps else (None, None)


def _hermes_logical_identity_from_source(source_jsonl: Path) -> tuple[str, str]:
    _, records = _read_hermes_export(source_jsonl)
    return _hermes_logical_identity(records)


def _hermes_logical_identity(records: list[dict]) -> tuple[str, str]:
    if not records:
        raise ValueError("Hermes logical artifact contains no session records")
    root = records[0]
    profile_name = root.get("profile_name")
    root_id = root.get("id")
    provenance = root.get(_HERMES_ARTIFACT_PROVENANCE_KEY)
    if root.get(_HERMES_ARTIFACT_ROOT_KEY) != root_id or not isinstance(provenance, dict):
        raise ValueError("Hermes source is not a self-describing logical-root artifact")
    if (
        not isinstance(profile_name, str)
        or not profile_name.strip()
        or not isinstance(root_id, str)
        or not root_id.strip()
    ):
        raise ValueError("Hermes logical artifact has an unparseable root identity")
    if provenance.get("profile_name") != profile_name:
        raise ValueError("Hermes logical artifact profile provenance does not match its root")
    transport_profile = provenance.get("transport_profile")
    transport_profiles = provenance.get("transport_profiles")
    raw_export_paths = provenance.get("raw_export_paths")
    if transport_profile is not None and (not isinstance(transport_profile, str) or not transport_profile.strip()):
        raise ValueError("Hermes logical artifact has invalid transport-profile provenance")
    if not isinstance(transport_profiles, list) or not all(
        isinstance(value, str) and value.strip() for value in transport_profiles
    ):
        raise ValueError("Hermes logical artifact has invalid transport-profile history")
    if (
        not isinstance(raw_export_paths, list)
        or not raw_export_paths
        or not all(isinstance(value, str) and value.strip() for value in raw_export_paths)
    ):
        raise ValueError("Hermes logical artifact has invalid raw-export provenance")
    expected_ids = provenance.get("physical_session_ids")
    actual_ids = [record["id"] for record in records]
    if expected_ids != actual_ids:
        raise ValueError("Hermes logical artifact physical-session provenance does not match its records")
    parent = root
    for record in records[1:]:
        if _hermes_parent_id(record) != parent["id"]:
            raise ValueError(f"Hermes logical artifact has ambiguous compression ancestry at {record['id']!r}")
        if not _hermes_is_compression_child(record, parent):
            raise ValueError(f"Hermes logical artifact has an invalid continuation at {record['id']!r}")
        parent = record
    return profile_name, root_id


def _hermes_artifact_provenance(source_jsonl: Path) -> dict:
    _, records = _read_hermes_export(source_jsonl)
    _hermes_logical_identity(records)
    return dict(records[0][_HERMES_ARTIFACT_PROVENANCE_KEY])


def _hermes_logical_payload(*, root: dict, sessions: list[dict], raw_export_paths: list[Path]) -> tuple[bytes, dict]:
    profile_name = root["profile_name"]
    physical_ids = [session["id"] for session in sessions]
    transport_profiles = sorted(
        {
            session["transport_profile"]
            for session in sessions
            if isinstance(session.get("transport_profile"), str) and session["transport_profile"].strip()
        }
    )
    provenance = {
        "transport_profile": (
            root.get("transport_profile")
            if isinstance(root.get("transport_profile"), str) and root["transport_profile"].strip()
            else None
        ),
        "profile_name": profile_name,
        "physical_session_ids": physical_ids,
        "transport_profiles": transport_profiles,
        "raw_export_paths": sorted({str(Path(path).expanduser().resolve()) for path in raw_export_paths}),
    }
    artifact_records = [dict(session) for session in sessions]
    artifact_records[0][_HERMES_ARTIFACT_ROOT_KEY] = root["id"]
    artifact_records[0][_HERMES_ARTIFACT_PROVENANCE_KEY] = provenance
    raw = "".join(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n" for record in artifact_records).encode(
        "utf-8"
    )
    return raw, provenance


def _write_hermes_logical_artifact(
    *, root: dict, sessions: list[dict], raw_export_paths: list[Path]
) -> tuple[Path, dict]:
    raw, provenance = _hermes_logical_payload(root=root, sessions=sessions, raw_export_paths=raw_export_paths)
    return _store_hermes_evidence(raw=raw, subdirectory="logical"), provenance


def _hermes_candidates_from_records(records: list[dict], raw_paths: dict[tuple[str, str], Path]) -> list[dict]:
    candidates = []
    for root, sessions in _hermes_group_records(records):
        source_jsonl, provenance = _write_hermes_logical_artifact(
            root=root,
            sessions=sessions,
            raw_export_paths=[raw_paths[(s["profile_name"], s["id"])] for s in sessions],
        )
        start_dt, end_dt = _hermes_session_window(sessions)
        if start_dt is None or end_dt is None:
            raise ValueError(f"Hermes logical session {root['id']!r} has no usable timestamps")
        start = start_dt.astimezone(timezone.utc).isoformat()
        end = end_dt.astimezone(timezone.utc).isoformat()
        delta = _build_changelog_digest(source_jsonl=source_jsonl, start=start, end=end)["delta"]
        if not any(
            delta[field]
            for field in ("user_prompts", "assistant_text", "tool_calls", "tool_errors", "tests", "commits")
        ) and not any(delta["touched_files"].values()):
            continue
        title = root.get("title")
        title = title.strip() if isinstance(title, str) and title.strip() else ""
        prompt_summary = title or _native_session_prompt_summary(source_jsonl)
        identity = _canonical_session_identity_for_source(
            tool="hermes",
            source_jsonl=source_jsonl,
            start=start,
            end=end,
            profile_name=root["profile_name"],
            logical_root_session_id=root["id"],
        )
        candidates.append(
            {
                "tool": "hermes",
                "source_jsonl": str(source_jsonl),
                "start": start,
                "end": end,
                "session_id": root["id"],
                "profile_name": root["profile_name"],
                "transport_profile": root.get("transport_profile"),
                "physical_session_ids": list(provenance["physical_session_ids"]),
                "raw_export_paths": list(provenance["raw_export_paths"]),
                "cwd": root.get("cwd"),
                "git_repo_root": root.get("git_repo_root"),
                "hermes_project_evidence": [
                    {
                        "session_id": session["id"],
                        "cwd": session.get("cwd"),
                        "git_repo_root": session.get("git_repo_root"),
                    }
                    for session in sessions
                ],
                "title": title or prompt_summary,
                "prompt_summary": prompt_summary,
                "project_hints": [],
                "source": {
                    "kind": "native_session",
                    "identity": identity,
                    "provenance": provenance,
                },
            }
        )
    return candidates


def _hermes_candidates_from_export(source_jsonl: Path, *, profile: str | None = None) -> list[dict]:
    """Split a native Hermes JSONL export into validated logical-session candidates."""
    source_path = Path(source_jsonl).expanduser()
    try:
        raw = source_path.read_bytes()
    except OSError as error:
        raise ValueError(f"Could not read Hermes export {source_path}: {error}") from None
    records = _hermes_records_from_bytes(raw)
    if not records:
        raise ValueError("Hermes export contains no session records")
    if profile is not None:
        if not isinstance(profile, str) or not profile.strip():
            raise ValueError("Hermes runtime profile must be a non-empty name")
        mismatched = sorted({record["profile_name"] for record in records if record["profile_name"] != profile})
        if mismatched:
            raise ValueError(
                f"Hermes export profile mismatch: expected runtime profile {profile!r}, "
                f"found {', '.join(repr(name) for name in mismatched)}"
            )
    return _hermes_candidates_from_records(records, _retain_hermes_records(raw, records))


_CODEX_TOOL_PATH_HINT_RE = re.compile(r"(?<![\w:/])(?:~(?:/[^\s\"'`|;&<>$)]+)?|/[^\s\"'`|;&<>$)]+)")
_CODEX_TOOL_PATH_HINT_LIMIT = 24


def _append_project_hint(hints: list[dict], *, seen: set[tuple[str, str]], kind: str, value: str | None) -> None:
    if not isinstance(value, str) or not value.strip():
        return
    normalized_value = value.strip().rstrip(".,;)]}")
    if not normalized_value:
        return
    key = (kind, normalized_value)
    if key in seen:
        return
    seen.add(key)
    hints.append({"kind": kind, "value": normalized_value})


def _extract_local_path_hints_from_text(text: str) -> list[str]:
    if not isinstance(text, str) or not text:
        return []
    return [match.group(0).rstrip(".,;)]}") for match in _CODEX_TOOL_PATH_HINT_RE.finditer(text)]


def _codex_tool_call_project_hints(arguments: object) -> list[dict]:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            arguments = {}
    if not isinstance(arguments, dict):
        return []

    hints: list[dict] = []
    seen: set[tuple[str, str]] = set()

    for key in ("cwd", "workdir"):
        value = arguments.get(key)
        if isinstance(value, str):
            _append_project_hint(hints, seen=seen, kind=f"codex_tool_{key}", value=value)

    command = arguments.get("cmd")
    if isinstance(command, str):
        for path_hint in _extract_local_path_hints_from_text(command):
            _append_project_hint(hints, seen=seen, kind="codex_tool_path", value=path_hint)
            if len(hints) >= _CODEX_TOOL_PATH_HINT_LIMIT:
                return hints

    for key in ("path", "file", "filename"):
        value = arguments.get(key)
        if isinstance(value, str):
            _append_project_hint(hints, seen=seen, kind=f"codex_tool_{key}", value=value)

    return hints[:_CODEX_TOOL_PATH_HINT_LIMIT]


def _codex_rollout_project_hints(source_jsonl: Path) -> list[dict]:
    hints: list[dict] = []
    seen: set[tuple[str, str]] = set()
    try:
        with open(source_jsonl, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue

                payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                if obj.get("type") == "turn_context":
                    cwd_value = payload.get("cwd")
                    if isinstance(cwd_value, str):
                        _append_project_hint(hints, seen=seen, kind="codex_turn_context_cwd", value=cwd_value)
                elif obj.get("type") == "response_item" and payload.get("type") == "function_call":
                    for hint in _codex_tool_call_project_hints(payload.get("arguments")):
                        kind = hint.get("kind")
                        value = hint.get("value")
                        if isinstance(kind, str) and isinstance(value, str):
                            _append_project_hint(hints, seen=seen, kind=kind, value=value)

                if len(hints) >= _CODEX_TOOL_PATH_HINT_LIMIT:
                    return hints[:_CODEX_TOOL_PATH_HINT_LIMIT]
    except OSError:
        return []
    return hints


def _build_native_session_candidate(
    *,
    tool: str,
    source_jsonl: Path,
    start_dt: datetime | None,
    end_dt: datetime | None,
    cwd: str | None,
    session_id: str | None,
    project_hints: list[dict] | None = None,
) -> dict | None:
    effective_start = start_dt or end_dt
    effective_end = end_dt or start_dt
    if effective_start is None or effective_end is None:
        return None
    if effective_start > effective_end:
        effective_start = effective_end

    source_path = Path(source_jsonl).expanduser().resolve()
    start_value = effective_start.astimezone(timezone.utc).isoformat()
    end_value = effective_end.astimezone(timezone.utc).isoformat()

    cwd_value = None
    if isinstance(cwd, str) and cwd.strip():
        cwd_value = str(Path(cwd).expanduser().resolve())

    summary = _native_session_prompt_summary(source_path)
    return {
        "tool": tool,
        "source_jsonl": str(source_path),
        "start": start_value,
        "end": end_value,
        "session_id": session_id,
        "cwd": cwd_value,
        "prompt_summary": summary,
        "project_hints": list(project_hints or []),
        "source": {
            "kind": "native_session",
            "identity": _canonical_session_identity_for_source(
                tool=tool,
                source_jsonl=source_path,
                start=start_value,
                end=end_value,
            ),
        },
    }


def _native_session_candidate_from_source(*, tool: str, source_jsonl: Path) -> dict:
    """Build a sync candidate from one explicit native session log.

    Raises ValueError with a human-readable reason when the file is rejected.
    """
    normalized_tool = (tool or "").strip().lower()
    source_path = Path(source_jsonl).expanduser().resolve()
    if normalized_tool == "hermes":
        raise ValueError("Hermes exports require _hermes_candidates_from_export")

    try:
        first = _peek_first_jsonl_object(source_path)

        if normalized_tool == "codex":
            if not _looks_like_codex_rollout_jsonl(first):
                raise ValueError("not a codex session log")
            start_dt, end_dt, cwd, session_id = _codex_rollout_session_times(source_path)
        elif normalized_tool == "claude":
            if (
                _looks_like_codex_rollout_jsonl(first)
                or _looks_like_omp_session_jsonl(first)
                or _looks_like_hermes_session_jsonl(first)
            ):
                raise ValueError("not a claude session log")
            start_dt, end_dt, cwd, session_id = _claude_session_times(source_path)
        elif normalized_tool == "omp":
            header = _read_omp_session_header(source_path)
            if header is None:
                raise ValueError("not an OMP session log")
            parent_stem = source_path.parent.name
            if (source_path.parent.parent / f"{parent_stem}.jsonl").is_file():
                raise ValueError(
                    f"an OMP sidecar/subagent transcript nested under parent session '{parent_stem}'; "
                    "only top-level sessions can be synced"
                )
            if header.get("parentSession"):
                raise ValueError(
                    "an OMP subagent session (parentSession is set in the session header); "
                    "only top-level sessions can be synced"
                )
            start_dt, end_dt, cwd, session_id = _omp_session_times(source_path)
        else:
            raise ValueError(f"unsupported tool: {normalized_tool or tool}")
    except (OSError, UnicodeDecodeError):
        raise ValueError("not readable UTF-8 JSONL") from None

    candidate = _build_native_session_candidate(
        tool=normalized_tool,
        source_jsonl=source_path,
        start_dt=start_dt,
        end_dt=end_dt,
        cwd=cwd,
        session_id=session_id,
    )
    if candidate is None:
        raise ValueError("no usable timestamps found in the session log")
    return candidate


def _candidate_codex_day_dirs_for_window(sessions_base: Path, since: datetime, until: datetime) -> list[Path]:
    start_local = since.astimezone().date() - timedelta(days=1)
    end_local = until.astimezone().date() + timedelta(days=1)
    day_count = (end_local - start_local).days
    return [
        sessions_base
        / f"{(start_local + timedelta(days=offset)).year:04d}"
        / f"{(start_local + timedelta(days=offset)).month:02d}"
        / f"{(start_local + timedelta(days=offset)).day:02d}"
        for offset in range(day_count + 1)
    ]


def _candidate_codex_rollout_paths_for_window(sessions_base: Path, since: datetime, until: datetime) -> list[Path]:
    paths: list[Path] = []
    seen_paths: set[Path] = set()

    def add_path(path: Path) -> None:
        try:
            resolved_path = path.resolve()
        except OSError:
            return
        if resolved_path in seen_paths:
            return
        seen_paths.add(resolved_path)
        paths.append(resolved_path)

    for day_dir in _candidate_codex_day_dirs_for_window(sessions_base, since, until):
        if not day_dir.exists():
            continue
        for path in sorted(day_dir.glob("rollout-*.jsonl")):
            add_path(path)

    since_ts = since.timestamp()
    for path in sessions_base.glob("*/*/*/rollout-*.jsonl"):
        try:
            if path.stat().st_mtime < since_ts:
                continue
        except OSError:
            continue
        add_path(path)

    return paths


def _discover_native_codex_sessions(*, since: datetime, until: datetime) -> list[dict]:
    since, until = _normalized_native_session_window(since=since, until=until)
    base = _user_codex_sessions_dir()
    if not base.exists():
        return []

    candidates: list[dict] = []

    for resolved_path in _candidate_codex_rollout_paths_for_window(base, since, until):
        session_meta_payload = _read_first_codex_session_meta_payload(resolved_path)
        if _is_non_top_level_codex_source_from_session_meta_payload(session_meta_payload):
            continue
        start_dt, end_dt, cwd, session_id = _codex_rollout_session_times(resolved_path)
        if not _native_session_overlaps_window(start_dt=start_dt, end_dt=end_dt, since=since, until=until):
            continue
        candidate = _build_native_session_candidate(
            tool="codex",
            source_jsonl=resolved_path,
            start_dt=start_dt,
            end_dt=end_dt,
            cwd=cwd,
            session_id=session_id,
        )
        if candidate is not None:
            candidates.append(candidate)

    candidates.sort(
        key=lambda candidate: _parse_iso8601(candidate["end"]) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return candidates


def _discover_native_claude_sessions(*, since: datetime, until: datetime) -> list[dict]:
    since, until = _normalized_native_session_window(since=since, until=until)
    base = Path.home() / ".claude" / "projects"
    if not base.exists():
        return []

    candidates: list[dict] = []
    for project_dir in sorted([path for path in base.iterdir() if path.is_dir()]):
        for path in sorted(project_dir.glob("*.jsonl")):
            if path.name.startswith("agent-"):
                continue
            resolved_path = path.resolve()
            start_dt, end_dt, cwd, session_id = _claude_session_times(resolved_path)
            if not _native_session_overlaps_window(start_dt=start_dt, end_dt=end_dt, since=since, until=until):
                continue
            candidate = _build_native_session_candidate(
                tool="claude",
                source_jsonl=resolved_path,
                start_dt=start_dt,
                end_dt=end_dt,
                cwd=cwd,
                session_id=session_id,
                project_hints=[{"kind": "claude_project_dir", "value": project_dir.name}],
            )
            if candidate is not None:
                candidates.append(candidate)

    candidates.sort(
        key=lambda candidate: _parse_iso8601(candidate["end"]) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return candidates


def _discover_native_omp_sessions(*, since: datetime, until: datetime) -> list[dict]:
    since, until = _normalized_native_session_window(since=since, until=until)
    base = _user_omp_sessions_dir()
    if not base.exists():
        return []

    candidates: list[dict] = []
    for path in sorted(base.glob("*/*.jsonl")):
        header = _read_omp_session_header(path)
        if header is None or header.get("parentSession"):
            continue
        resolved_path = path.resolve()
        start_dt, end_dt, cwd, session_id = _omp_session_times(resolved_path)
        if not _native_session_overlaps_window(start_dt=start_dt, end_dt=end_dt, since=since, until=until):
            continue
        candidate = _build_native_session_candidate(
            tool="omp",
            source_jsonl=resolved_path,
            start_dt=start_dt,
            end_dt=end_dt,
            cwd=cwd,
            session_id=session_id,
        )
        if candidate is not None:
            candidates.append(candidate)

    candidates.sort(
        key=lambda candidate: _parse_iso8601(candidate["end"]) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return candidates


def _discover_native_hermes_sessions(*, since: datetime, until: datetime, profile: str) -> list[dict]:
    # Hermes bulk time filters exclude active sessions; apply the window locally.
    raw = _hermes_run_export(profile=profile)
    exported = _hermes_records_from_bytes(raw, allow_unidentified=True)
    raw_paths = _retain_hermes_records(raw, exported)
    records = [record for record in exported if record.get("profile_name") == profile]
    del raw, exported
    if not records:
        return []

    by_id = {record["id"]: record for record in records}
    # Select potentially overlapping families before fetching missing ancestry.
    # Keep all known relatives so a window cannot truncate a compression chain.
    children: dict[str, list[str]] = {}
    pending = []
    for record in records:
        parent_id = _hermes_parent_id(record)
        if parent_id is not None:
            children.setdefault(parent_id, []).append(record["id"])
        _, end_dt = _hermes_session_window([record])
        if end_dt is None or end_dt >= since:
            pending.append(record["id"])
    selected = set()
    while pending:
        session_id = pending.pop()
        if session_id in selected:
            continue
        selected.add(session_id)
        record = by_id.get(session_id)
        parent_id = _hermes_parent_id(record) if record is not None else None
        if parent_id is not None:
            pending.append(parent_id)
        pending.extend(children.get(session_id, ()))
    records = [record for record in records if record["id"] in selected]
    by_id = {record["id"]: record for record in records}

    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        parent_id = _hermes_parent_id(record)
        if parent_id is None or parent_id in by_id:
            continue
        parent_raw = _hermes_run_export(profile=profile, session_id=parent_id)
        parent_export = _hermes_records_from_bytes(parent_raw)
        parent_paths = _retain_hermes_records(parent_raw, parent_export)
        matches = [item for item in parent_export if item["id"] == parent_id]
        if not matches:
            raise ValueError(f"Hermes export did not return required ancestor {parent_id!r}")
        if any(item["profile_name"] != profile for item in matches):
            raise ValueError(f"Hermes ancestor {parent_id!r} belongs to a different runtime profile")
        raw_paths[(profile, parent_id)] = parent_paths[(profile, parent_id)]
        for parent in matches:
            records.append(parent)
            by_id[parent["id"]] = parent

    candidates = _hermes_candidates_from_records(records, raw_paths)
    candidates = [
        candidate
        for candidate in candidates
        if _native_session_overlaps_window(
            start_dt=_parse_iso8601(candidate["start"]),
            end_dt=_parse_iso8601(candidate["end"]),
            since=since,
            until=until,
        )
    ]
    return candidates


def _discover_native_sessions(
    *, tools: tuple[str, ...], since: datetime, until: datetime, hermes_profile: str = "default"
) -> list[dict]:
    since, until = _normalized_native_session_window(since=since, until=until)
    requested_tools = []
    for tool in tools:
        normalized = (tool or "").strip().lower()
        if normalized in {"codex", "claude", "omp", "hermes"} and normalized not in requested_tools:
            requested_tools.append(normalized)
    if "hermes" in requested_tools and (not isinstance(hermes_profile, str) or not hermes_profile.strip()):
        raise ValueError("Hermes runtime profile must be a non-empty name")

    candidates: list[dict] = []
    if "codex" in requested_tools:
        candidates.extend(_discover_native_codex_sessions(since=since, until=until))
    if "claude" in requested_tools:
        candidates.extend(_discover_native_claude_sessions(since=since, until=until))
    if "omp" in requested_tools:
        candidates.extend(_discover_native_omp_sessions(since=since, until=until))
    if "hermes" in requested_tools:
        candidates.extend(_discover_native_hermes_sessions(since=since, until=until, profile=hermes_profile))

    candidates.sort(
        key=lambda candidate: _parse_iso8601(candidate["end"]) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return candidates


def _normalize_project_hints(candidate: dict) -> list[dict]:
    hints = candidate.get("project_hints")
    if not isinstance(hints, list):
        return []
    normalized: list[dict] = []
    for hint in hints:
        if isinstance(hint, dict):
            normalized.append(dict(hint))
        elif isinstance(hint, str) and hint.strip():
            normalized.append({"kind": "hint", "value": hint.strip()})
    return normalized


def _merge_project_hints(*hint_groups: list[dict]) -> list[dict]:
    merged: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for hints in hint_groups:
        for hint in hints:
            if not isinstance(hint, dict):
                continue
            kind = hint.get("kind")
            value = hint.get("value")
            if not isinstance(kind, str) or not isinstance(value, str):
                continue
            _append_project_hint(merged, seen=seen, kind=kind, value=value)
    return merged


def _git_toplevel_from_path_hint(value: str) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        candidate_path = Path(value).expanduser().resolve(strict=False)
    except OSError:
        return None
    if not candidate_path.is_absolute():
        return None

    if candidate_path.exists() and candidate_path.is_dir():
        probe = candidate_path
    else:
        probe = candidate_path.parent

    while not (probe.exists() and probe.is_dir()):
        parent = probe.parent
        if parent == probe:
            return None
        probe = parent

    top = _git_toplevel(probe)
    if top is not None:
        return str(Path(top).expanduser().resolve())
    return None


def _project_hint_to_git_toplevel(hint: dict) -> str | None:
    kind = hint.get("kind") if isinstance(hint, dict) else None
    value = hint.get("value") if isinstance(hint, dict) else None
    if not isinstance(kind, str) or not isinstance(value, str):
        return None
    if kind not in {
        "codex_tool_cwd",
        "codex_tool_workdir",
        "codex_tool_path",
        "codex_tool_file",
        "codex_tool_filename",
        "codex_turn_context_cwd",
    }:
        return None
    return _git_toplevel_from_path_hint(value)


def _hermes_native_repo_root(value: object, *, exact: bool = False) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    path = Path(value).expanduser()
    if not path.is_dir():
        return None
    path = path.resolve()
    root = _git_toplevel(path)
    if root is None or (exact and root.resolve() != path):
        return None
    return str(root.resolve())


def _resolve_hermes_session_project(candidate: dict) -> dict:
    raw_cwd = candidate.get("cwd")
    raw_git_repo_root = candidate.get("git_repo_root")
    binding = candidate.get("hermes_project_root")
    raw_project_evidence = candidate.get("hermes_project_evidence")
    project_evidence = (
        [item for item in raw_project_evidence if isinstance(item, dict)]
        if isinstance(raw_project_evidence, list)
        else [{"cwd": raw_cwd, "git_repo_root": raw_git_repo_root}]
    )
    native_metadata_absent = (
        raw_cwd is None
        and raw_git_repo_root is None
        and all(item.get("cwd") is None and item.get("git_repo_root") is None for item in project_evidence)
    )
    cwd_root = _hermes_native_repo_root(raw_cwd)
    git_repo_root = _hermes_native_repo_root(raw_git_repo_root, exact=True)
    unresolved_recorded_root = raw_git_repo_root is not None and git_repo_root is None
    native_roots = []
    for root in (cwd_root, git_repo_root):
        if root is not None and root not in native_roots:
            native_roots.append(root)
    for item in project_evidence:
        if item.get("cwd") == raw_cwd and item.get("git_repo_root") == raw_git_repo_root:
            continue
        for key in ("cwd", "git_repo_root"):
            value = item.get(key)
            root = _hermes_native_repo_root(value, exact=key == "git_repo_root")
            if key == "git_repo_root" and value is not None and root is None:
                unresolved_recorded_root = True
            if root is not None and root not in native_roots:
                native_roots.append(root)

    conflicts = []
    if unresolved_recorded_root:
        conflicts.append("Recorded Hermes git_repo_root is not an available Git toplevel")
    if len(native_roots) > 1:
        conflicts.append("Hermes cwd and git_repo_root metadata resolve to different Git toplevels")
    plausible_project_roots = list(native_roots)
    binding_root = _git_toplevel_from_path_hint(str(binding)) if binding is not None else None
    if binding is not None:
        if binding_root is None:
            conflicts.append("Explicit Hermes project binding does not resolve to a Git toplevel")
        elif native_metadata_absent:
            if binding_root not in plausible_project_roots:
                plausible_project_roots.append(binding_root)
        elif binding_root not in native_roots:
            conflicts.append("Hermes project binding cannot override recorded cwd/git_repo_root evidence")
    if len(plausible_project_roots) > 1:
        conflicts.append("Multiple plausible Git toplevels were derived from Hermes session evidence")

    evidence = {
        "tool": "hermes",
        "source_jsonl": str(Path(candidate["source_jsonl"]).expanduser().resolve())
        if isinstance(candidate.get("source_jsonl"), (str, Path))
        else None,
        "session_id": candidate.get("session_id"),
        "profile_name": candidate.get("profile_name"),
        "start": _canonicalize_iso8601_utc(candidate.get("start"))
        if isinstance(candidate.get("start"), str)
        else candidate.get("start"),
        "end": _canonicalize_iso8601_utc(candidate.get("end"))
        if isinstance(candidate.get("end"), str)
        else candidate.get("end"),
        "cwd": raw_cwd,
        "git_repo_root": raw_git_repo_root,
        "cwd_git_toplevel": cwd_root,
        "recorded_git_repo_toplevel": git_repo_root,
        "hermes_project_root": binding,
        "hermes_project_evidence": project_evidence,
        "plausible_project_roots": plausible_project_roots,
        "conflicts": conflicts,
    }
    if len(plausible_project_roots) == 1 and not conflicts:
        return {
            "project_root": plausible_project_roots[0],
            "confidence": "high",
            "reason": (
                "Explicit Hermes profile binding for absent native project metadata"
                if native_metadata_absent and binding_root is not None
                else "Hermes native project evidence resolves to one Git toplevel"
            ),
            "evidence": evidence,
        }
    if conflicts:
        return {
            "project_root": None,
            "confidence": "low",
            "reason": "Conflicting Hermes project evidence; refusing to select a repo",
            "evidence": evidence,
        }
    return {
        "project_root": None,
        "confidence": "low",
        "reason": "No trustworthy Hermes project evidence found",
        "evidence": evidence,
    }


def _resolve_native_session_project(candidate: dict) -> dict:
    tool = (candidate.get("tool") or "").strip().lower() if isinstance(candidate, dict) else ""
    if tool == "hermes":
        return _resolve_hermes_session_project(candidate)
    source_jsonl = candidate.get("source_jsonl") if isinstance(candidate, dict) else None
    session_id = candidate.get("session_id") if isinstance(candidate, dict) else None
    start = candidate.get("start") if isinstance(candidate, dict) else None
    end = candidate.get("end") if isinstance(candidate, dict) else None
    prompt_summary = candidate.get("prompt_summary") if isinstance(candidate, dict) else None
    cwd = candidate.get("cwd") if isinstance(candidate, dict) else None

    source_value = None
    if isinstance(source_jsonl, (str, Path)):
        source_value = str(Path(source_jsonl).expanduser().resolve())

    cwd_value = None
    git_toplevel = None
    if isinstance(cwd, str) and cwd.strip():
        cwd_path = Path(cwd).expanduser().resolve()
        cwd_value = str(cwd_path)
        top = _git_toplevel(cwd_path)
        if top is not None:
            git_toplevel = str(Path(top).expanduser().resolve())

    project_hints = _normalize_project_hints(candidate)
    if git_toplevel is None and tool == "codex" and source_value is not None:
        project_hints = _merge_project_hints(project_hints, _codex_rollout_project_hints(Path(source_value)))
    plausible_project_roots: list[str] = []
    if git_toplevel is not None:
        plausible_project_roots.append(git_toplevel)

    for key in ("project_root", "project_root_hint"):
        value = candidate.get(key) if isinstance(candidate, dict) else None
        if not isinstance(value, str) or not value.strip():
            continue
        hinted_top = _git_toplevel(Path(value).expanduser().resolve())
        if hinted_top is None:
            continue
        hinted_value = str(Path(hinted_top).expanduser().resolve())
        if hinted_value not in plausible_project_roots:
            plausible_project_roots.append(hinted_value)

    if git_toplevel is None:
        for hint in project_hints:
            hinted_value = _project_hint_to_git_toplevel(hint)
            if hinted_value is not None and hinted_value not in plausible_project_roots:
                plausible_project_roots.append(hinted_value)

    conflicts: list[str] = []
    if len(plausible_project_roots) > 1:
        conflicts.append("Multiple plausible git toplevels were derived from session evidence")

    evidence = {
        "tool": tool,
        "source_jsonl": source_value,
        "session_id": session_id,
        "start": _canonicalize_iso8601_utc(start) if isinstance(start, str) else start,
        "end": _canonicalize_iso8601_utc(end) if isinstance(end, str) else end,
        "cwd": cwd_value,
        "git_toplevel": git_toplevel,
        "prompt_summary": prompt_summary,
        "project_hints": project_hints,
        "plausible_project_roots": plausible_project_roots,
        "conflicts": conflicts,
    }

    if git_toplevel is not None and not conflicts:
        return {
            "project_root": git_toplevel,
            "confidence": "high",
            "reason": "cwd resolves to a git toplevel with consistent evidence",
            "evidence": evidence,
        }

    if conflicts:
        return {
            "project_root": None,
            "confidence": "medium",
            "reason": "Multiple plausible repos found; user selection is required",
            "evidence": evidence,
        }

    if plausible_project_roots:
        return {
            "project_root": None,
            "confidence": "medium",
            "reason": "Repo evidence is plausible but not strong enough for automatic writes",
            "evidence": evidence,
        }

    return {
        "project_root": None,
        "confidence": "low",
        "reason": "No trustworthy repo evidence found",
        "evidence": evidence,
    }


def find_best_source_file(*, tool: str, cwd: str, project_root: str, start: str, end: str):
    """Find the best matching native session log file for a ctx.sh run."""
    start_dt = _parse_iso8601(start)
    end_dt = _parse_iso8601(end)
    if start_dt is None or end_dt is None:
        raise click.ClickException("Invalid --start/--end timestamp (expected ISO 8601)")

    tool = (tool or "").lower()
    if tool not in ("codex", "claude"):
        raise click.ClickException("--tool must be one of: codex, claude")

    if tool == "codex":
        return _find_best_codex_rollout(cwd=cwd, start_dt=start_dt, end_dt=end_dt)
    return _find_best_claude_session(cwd=cwd, project_root=project_root, start_dt=start_dt, end_dt=end_dt)


def _find_best_codex_rollout(*, cwd: str, start_dt: datetime, end_dt: datetime):
    base = _user_codex_sessions_dir()
    if not base.exists():
        raise click.ClickException(f"Codex sessions directory not found: {base}")

    window_start = start_dt - timedelta(minutes=15)
    window_end = end_dt + timedelta(minutes=15)

    # Restrict search to a few day-folders around the session, based on local time.
    candidate_dirs = set()
    for dt in (start_dt, end_dt):
        local = dt.astimezone()
        for offset in (-1, 0, 1):
            d = local.date() + timedelta(days=offset)
            candidate_dirs.add(base / f"{d.year:04d}" / f"{d.month:02d}" / f"{d.day:02d}")

    candidates = []
    for d in sorted(candidate_dirs):
        if not d.exists():
            continue
        for path in d.glob("rollout-*.jsonl"):
            try:
                stat = path.stat()
            except OSError:
                continue
            mtime_dt = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            if mtime_dt < window_start or mtime_dt > window_end:
                continue

            sess_start, sess_end, sess_cwd, sess_id = _codex_rollout_session_times(path)
            if sess_cwd and not _same_path(sess_cwd, cwd):
                continue

            sess_start = _clamp_dt(sess_start, mtime_dt)
            sess_end = _clamp_dt(sess_end, mtime_dt)

            score = abs((sess_start - start_dt).total_seconds()) + abs((sess_end - end_dt).total_seconds())
            candidates.append(
                {
                    "path": str(path),
                    "score": score,
                    "session_id": sess_id,
                    "cwd": sess_cwd,
                    "start": sess_start.isoformat(),
                    "end": sess_end.isoformat(),
                    "mtime": mtime_dt.isoformat(),
                    "size_bytes": stat.st_size,
                }
            )

    if not candidates:
        raise click.ClickException("No matching Codex rollout files found")

    candidates.sort(key=lambda c: c["score"])
    return {"best": candidates[0], "candidates": candidates[:25]}


def _encode_claude_project_folder(path: str) -> str:
    path = os.path.abspath(path)
    path = path.strip(os.sep)
    return "-" + path.replace(os.sep, "-")


def _find_best_claude_session(*, cwd: str, project_root: str, start_dt: datetime, end_dt: datetime):
    base = Path.home() / ".claude" / "projects"
    if not base.exists():
        raise click.ClickException(f"Claude projects directory not found: {base}")

    window_start = start_dt - timedelta(minutes=15)
    window_end = end_dt + timedelta(minutes=15)

    # Prefer the encoded git project root folder, with fallback to cwd.
    candidate_dirs = []
    for p in [project_root, cwd]:
        if not p:
            continue
        d = base / _encode_claude_project_folder(p)
        if d.exists() and d not in candidate_dirs:
            candidate_dirs.append(d)

    # Fallback: scan all project folders if we couldn't resolve a directory.
    if not candidate_dirs:
        candidate_dirs = [p for p in base.iterdir() if p.is_dir()]

    candidates = []
    for d in candidate_dirs:
        for path in d.glob("*.jsonl"):
            if path.name.startswith("agent-"):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            mtime_dt = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            if mtime_dt < window_start or mtime_dt > window_end:
                continue

            sess_start, sess_end, sess_cwd, sess_id = _claude_session_times(path)
            if sess_cwd and not _same_path(sess_cwd, cwd) and project_root and not _same_path(sess_cwd, project_root):
                continue

            sess_start = _clamp_dt(sess_start, mtime_dt)
            sess_end = _clamp_dt(sess_end, mtime_dt)

            # Claude session logs may include earlier history when resuming. Prefer end-alignment with
            # the export window, and only penalize start times that begin after the window start.
            score = abs((sess_end - end_dt).total_seconds()) + max(0.0, (sess_start - start_dt).total_seconds())
            candidates.append(
                {
                    "path": str(path),
                    "score": score,
                    "session_id": sess_id,
                    "cwd": sess_cwd,
                    "start": sess_start.isoformat(),
                    "end": sess_end.isoformat(),
                    "mtime": mtime_dt.isoformat(),
                    "size_bytes": stat.st_size,
                }
            )

    if not candidates:
        raise click.ClickException("No matching Claude session files found")

    candidates.sort(key=lambda c: c["score"])
    return {"best": candidates[0], "candidates": candidates[:25]}


class CredentialsError(Exception):
    """Raised when credentials cannot be obtained."""

    pass


def get_access_token_from_keychain():
    """Get access token from macOS keychain.

    Returns the access token or None if not found.
    Raises CredentialsError with helpful message on failure.
    """
    if platform.system() != "Darwin":
        return None

    try:
        result = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-a",
                os.environ.get("USER", ""),
                "-s",
                "Claude Code-credentials",
                "-w",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return None

        # Parse the JSON to get the access token
        creds = json.loads(result.stdout.strip())
        return creds.get("claudeAiOauth", {}).get("accessToken")
    except (json.JSONDecodeError, subprocess.SubprocessError):
        return None


def get_org_uuid_from_config():
    """Get organization UUID from ~/.claude.json.

    Returns the organization UUID or None if not found.
    """
    config_path = Path.home() / ".claude.json"
    if not config_path.exists():
        return None

    try:
        with open(config_path) as f:
            config = json.load(f)
        return config.get("oauthAccount", {}).get("organizationUuid")
    except (json.JSONDecodeError, IOError):
        return None


def resolve_credentials(token, org_uuid):
    """Resolve token and org_uuid from arguments or auto-detect.

    Returns (token, org_uuid) tuple.
    Raises click.ClickException if credentials cannot be resolved.
    """
    if token is None:
        token = get_access_token_from_keychain()
        if token is None:
            if platform.system() == "Darwin":
                raise click.ClickException(
                    "Could not retrieve access token from macOS keychain. "
                    "Make sure you are logged into Claude Code, or provide --token."
                )
            raise click.ClickException("On non-macOS platforms, you must provide --token with your access token.")

    if org_uuid is None:
        org_uuid = get_org_uuid_from_config()
        if org_uuid is None:
            raise click.ClickException(
                "Could not find organization UUID in ~/.claude.json. Provide --org-uuid with your organization UUID."
            )

    return token, org_uuid


def format_session_for_display(session_data):
    """Format a session for display in the list or picker.

    Shows repo first (if available), then date, then title.
    """
    title = session_data.get("title", "Untitled")
    created_at = session_data.get("created_at", "")
    repo = session_data.get("repo")
    if len(title) > 50:
        title = title[:47] + "..."
    repo_display = repo if repo else "(no repo)"
    date_display = created_at[:19] if created_at else "N/A"
    return f"{repo_display:30}  {date_display:19}  {title}"


def get_api_headers(token, org_uuid):
    """Build API request headers."""
    return {
        "Authorization": f"Bearer {token}",
        "anthropic-version": ANTHROPIC_VERSION,
        "Content-Type": "application/json",
        "x-organization-uuid": org_uuid,
    }


def fetch_sessions(token, org_uuid):
    """Fetch list of sessions from the API.

    Returns the sessions data as a dict.
    Raises httpx.HTTPError on network/API errors.
    """
    headers = get_api_headers(token, org_uuid)
    response = httpx.get(f"{API_BASE_URL}/sessions", headers=headers, timeout=30.0)
    response.raise_for_status()
    return response.json()


def fetch_session(token, org_uuid, session_id):
    """Fetch a specific session from the API.

    Returns the session data as a dict.
    Raises httpx.HTTPError on network/API errors.
    """
    headers = get_api_headers(token, org_uuid)
    response = httpx.get(
        f"{API_BASE_URL}/session_ingress/session/{session_id}",
        headers=headers,
        timeout=60.0,
    )
    response.raise_for_status()
    return response.json()


def _github_repo_from_repository_url(repository_url: str) -> str | None:
    if not isinstance(repository_url, str):
        return None
    url = repository_url.strip()
    if not url:
        return None
    m = GITHUB_REPO_URL_PATTERN.search(url)
    if m:
        repo = m.group("repo")
        if repo.endswith(".git"):
            repo = repo[:-4]
        return repo
    return None


def _detect_github_repo_from_meta(meta: dict | None) -> str | None:
    if not isinstance(meta, dict):
        return None
    git = meta.get("git")
    if isinstance(git, dict):
        repo_url = git.get("repository_url") or git.get("repositoryUrl") or git.get("repo_url") or git.get("repoUrl")
    else:
        repo_url = meta.get("repository_url")
    if isinstance(repo_url, str):
        return _github_repo_from_repository_url(repo_url)
    return None


def detect_github_repo(loglines):
    """
    Detect GitHub repo from git push output in tool results.

    Looks for patterns like:
    - github.com/owner/repo/pull/new/branch (from git push messages)

    Returns the first detected repo (owner/name) or None.
    """
    for entry in loglines:
        message = entry.get("message", {})
        content = message.get("content", [])
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":
                result_content = block.get("content", "")
                if isinstance(result_content, str):
                    match = GITHUB_REPO_PATTERN.search(result_content)
                    if match:
                        return match.group(1)
    return None


def extract_repo_from_session(session: dict) -> str | None:
    """Extract GitHub repo from Claude API session metadata.

    Looks in session_context.outcomes for git_info.repo, then falls back to parsing
    a repo from session_context.sources git_repository URLs.
    """
    if not isinstance(session, dict):
        return None

    context = session.get("session_context", {})
    if not isinstance(context, dict):
        return None

    outcomes = context.get("outcomes", [])
    if isinstance(outcomes, list):
        for outcome in outcomes:
            if not isinstance(outcome, dict):
                continue
            if outcome.get("type") != "git_repository":
                continue
            git_info = outcome.get("git_info", {})
            if isinstance(git_info, dict):
                repo = git_info.get("repo")
                if isinstance(repo, str) and repo.strip():
                    return repo.strip()

    sources = context.get("sources", [])
    if isinstance(sources, list):
        for source in sources:
            if not isinstance(source, dict):
                continue
            if source.get("type") != "git_repository":
                continue
            url = source.get("url", "")
            if isinstance(url, str):
                repo = _github_repo_from_repository_url(url)
                if repo:
                    return repo

    return None


def enrich_sessions_with_repos(sessions, token=None, org_uuid=None, fetch_fn=None):
    """Enrich Claude API sessions list with a best-effort 'repo' key."""
    _ = (token, org_uuid, fetch_fn)
    enriched = []
    for session in sessions:
        session_copy = dict(session)
        session_copy["repo"] = extract_repo_from_session(session)
        enriched.append(session_copy)
    return enriched


def filter_sessions_by_repo(sessions, repo: str | None):
    """Filter sessions by repo (owner/name)."""
    if repo is None:
        return sessions
    return [s for s in sessions if s.get("repo") == repo]


def format_json(obj):
    try:
        if isinstance(obj, str):
            obj = json.loads(obj)
        formatted = json.dumps(obj, indent=2, ensure_ascii=False)
        return f'<pre class="json">{html.escape(formatted)}</pre>'
    except (json.JSONDecodeError, TypeError):
        return f"<pre>{html.escape(str(obj))}</pre>"


@lru_cache(maxsize=2048)
def render_markdown_text(text):
    if not text:
        return ""
    return markdown.markdown(text, extensions=["fenced_code", "tables"])


def is_json_like(text):
    if not text or not isinstance(text, str):
        return False
    text = text.strip()
    return (text.startswith("{") and text.endswith("}")) or (text.startswith("[") and text.endswith("]"))


def render_todo_write(tool_input, tool_id):
    todos = tool_input.get("todos", [])
    if not todos:
        return ""
    return _macros.todo_list(todos, tool_id)


def render_write_tool(tool_input, tool_id):
    """Render Write tool calls with file path header and content preview."""
    file_path = tool_input.get("file_path", "Unknown file")
    content = tool_input.get("content", "")
    return _macros.write_tool(file_path, content, tool_id)


def render_edit_tool(tool_input, tool_id):
    """Render Edit tool calls with diff-like old/new display."""
    file_path = tool_input.get("file_path", "Unknown file")
    old_string = tool_input.get("old_string", "")
    new_string = tool_input.get("new_string", "")
    replace_all = tool_input.get("replace_all", False)
    return _macros.edit_tool(file_path, old_string, new_string, replace_all, tool_id)


def render_bash_tool(tool_input, tool_id):
    """Render Bash tool calls with command as plain text."""
    command = tool_input.get("command", "")
    description = tool_input.get("description", "")
    return _macros.bash_tool(command, description, tool_id)


def render_content_block(block):
    if not isinstance(block, dict):
        return f"<p>{html.escape(str(block))}</p>"
    block_type = block.get("type", "")
    if block_type == "image":
        source = block.get("source", {})
        media_type = source.get("media_type", "image/png")
        data = source.get("data", "")
        return _macros.image_block(media_type, data)
    elif block_type == "thinking":
        content_html = render_markdown_text(block.get("thinking", ""))
        return _macros.thinking(content_html)
    elif block_type == "text":
        content_html = render_markdown_text(block.get("text", ""))
        return _macros.assistant_text(content_html)
    elif block_type == "tool_use":
        tool_name = block.get("name", "Unknown tool")
        tool_input = block.get("input", {})
        tool_id = block.get("id", "")
        if tool_name == "TodoWrite":
            return render_todo_write(tool_input, tool_id)
        if tool_name == "Write":
            return render_write_tool(tool_input, tool_id)
        if tool_name == "Edit":
            return render_edit_tool(tool_input, tool_id)
        if tool_name == "Bash":
            return render_bash_tool(tool_input, tool_id)
        description = tool_input.get("description", "")
        display_input = {k: v for k, v in tool_input.items() if k != "description"}
        input_json = json.dumps(display_input, indent=2, ensure_ascii=False)
        return _macros.tool_use(tool_name, description, input_json, tool_id)
    elif block_type == "tool_result":
        content = block.get("content", "")
        is_error = block.get("is_error", False)

        # Check for git commits and render with styled cards
        if isinstance(content, str):
            commits_found = list(COMMIT_PATTERN.finditer(content))
            if commits_found:
                # Build commit cards + remaining content
                parts = []
                last_end = 0
                for match in commits_found:
                    # Add any content before this commit
                    before = content[last_end : match.start()].strip()
                    if before:
                        parts.append(f"<pre>{html.escape(before)}</pre>")

                    commit_hash = match.group(1)
                    commit_msg = match.group(2)
                    parts.append(_macros.commit_card(commit_hash, commit_msg, _github_repo))
                    last_end = match.end()

                # Add any remaining content after last commit
                after = content[last_end:].strip()
                if after:
                    parts.append(f"<pre>{html.escape(after)}</pre>")

                content_html = "".join(parts)
            else:
                content_html = f"<pre>{html.escape(content)}</pre>"
        elif isinstance(content, list):
            parts = []
            has_images = False
            for item in content:
                if isinstance(item, dict):
                    item_type = item.get("type", "")
                    if item_type == "text":
                        text = item.get("text", "")
                        if text:
                            parts.append(f"<pre>{html.escape(text)}</pre>")
                    elif item_type == "image":
                        source = item.get("source", {})
                        media_type = source.get("media_type", "image/png")
                        data = source.get("data", "")
                        if data:
                            parts.append(_macros.image_block(media_type, data))
                            has_images = True
                    else:
                        parts.append(format_json(item))
                else:
                    parts.append(f"<pre>{html.escape(str(item))}</pre>")
            content_html = "".join(parts) if parts else format_json(content)
            return _macros.tool_result(content_html, is_error, has_images)
        elif is_json_like(content):
            content_html = format_json(content)
        else:
            content_html = format_json(content)
        return _macros.tool_result(content_html, is_error)
    else:
        return format_json(block)


def render_user_message_content(message_data):
    content = message_data.get("content", "")
    if isinstance(content, str):
        if is_json_like(content):
            return _macros.user_content(format_json(content))
        return _macros.user_content(render_markdown_text(content))
    elif isinstance(content, list):
        return "".join(render_content_block(block) for block in content)
    return f"<p>{html.escape(str(content))}</p>"


def render_assistant_message(message_data):
    content = message_data.get("content", [])
    if not isinstance(content, list):
        return f"<p>{html.escape(str(content))}</p>"
    return "".join(render_content_block(block) for block in content)


def _load_message_json(message_json: str | None) -> dict | None:
    if not message_json:
        return None
    try:
        return json.loads(message_json)
    except json.JSONDecodeError:
        return None


def _message_role_class(log_type: str, message_data: dict | None) -> str:
    if log_type == "user":
        if message_data and is_tool_result_message(message_data):
            return "tool-reply"
        return "user"
    if log_type == "assistant":
        return "assistant"
    return "message"


def _message_plain_text(message_data: dict | None) -> str:
    if not isinstance(message_data, dict):
        return ""
    content = message_data.get("content", "")
    texts: list[str] = []
    if isinstance(content, str):
        if content.strip():
            texts.append(content.strip())
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                txt = block.get("text", "")
                if isinstance(txt, str) and txt.strip():
                    texts.append(txt.strip())
            elif btype == "thinking":
                thinking = block.get("thinking", "")
                if isinstance(thinking, str) and thinking.strip():
                    texts.append(thinking.strip())
            elif btype == "tool_use":
                tool_name = block.get("name", "")
                if tool_name:
                    texts.append(f"[tool_use:{tool_name}]")
                tool_input = block.get("input")
                if tool_input is not None:
                    try:
                        texts.append(json.dumps(tool_input, ensure_ascii=False))
                    except TypeError:
                        texts.append(str(tool_input))
            elif btype == "tool_result":
                result = block.get("content", "")
                if isinstance(result, (dict, list)):
                    texts.append(json.dumps(result, ensure_ascii=False))
                elif isinstance(result, str):
                    if result.strip():
                        texts.append(result.strip())
                else:
                    texts.append(str(result))
    text = "\n".join(t for t in texts if t)
    if not text:
        return ""
    return _truncate_text_middle(text, SEARCH_INDEX_TEXT_MAX_CHARS)


def _build_search_index(*, conversations: list[dict], total_pages: int) -> dict:
    items: list[dict] = []
    for i, conv in enumerate(conversations):
        page_num = (i // PROMPTS_PER_PAGE) + 1
        for log_type, message_json, timestamp in conv.get("messages", []):
            message_data = _load_message_json(message_json)
            text = _message_plain_text(message_data)
            if not text:
                continue
            msg_id = make_msg_id(timestamp)
            role_class = _message_role_class(log_type, message_data)
            items.append(
                {
                    "page": page_num,
                    "msg_id": msg_id,
                    "timestamp": timestamp,
                    "role": role_class,
                    "text": text,
                }
            )
    return {
        "schema_version": SEARCH_INDEX_SCHEMA_VERSION,
        "total_pages": total_pages,
        "items": items,
    }


def _json_for_script(obj: dict) -> str:
    raw = json.dumps(obj, ensure_ascii=False)
    return raw.replace("</", "<\\/")


def make_msg_id(timestamp):
    return f"msg-{timestamp.replace(':', '-').replace('.', '-')}"


def analyze_conversation(messages):
    """Analyze messages in a conversation to extract stats and long texts."""
    tool_counts = {}  # tool_name -> count
    long_texts = []
    commits = []  # list of (hash, message, timestamp)

    for log_type, message_json, timestamp in messages:
        if not message_json:
            continue
        try:
            message_data = json.loads(message_json)
        except json.JSONDecodeError:
            continue

        content = message_data.get("content", [])
        if not isinstance(content, list):
            continue

        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type", "")

            if block_type == "tool_use":
                tool_name = block.get("name", "Unknown")
                tool_counts[tool_name] = tool_counts.get(tool_name, 0) + 1
            elif block_type == "tool_result":
                # Check for git commit output
                result_content = block.get("content", "")
                if isinstance(result_content, str):
                    for match in COMMIT_PATTERN.finditer(result_content):
                        commits.append((match.group(1), match.group(2), timestamp))
            elif block_type == "text":
                text = block.get("text", "")
                if len(text) >= LONG_TEXT_THRESHOLD:
                    long_texts.append(text)

    return {
        "tool_counts": tool_counts,
        "long_texts": long_texts,
        "commits": commits,
    }


def format_tool_stats(tool_counts):
    """Format tool counts into a concise summary string."""
    if not tool_counts:
        return ""

    # Abbreviate common tool names
    abbrev = {
        "Bash": "bash",
        "Read": "read",
        "Write": "write",
        "Edit": "edit",
        "Glob": "glob",
        "Grep": "grep",
        "Task": "task",
        "TodoWrite": "todo",
        "WebFetch": "fetch",
        "WebSearch": "search",
    }

    parts = []
    for name, count in sorted(tool_counts.items(), key=lambda x: -x[1]):
        short_name = abbrev.get(name, name.lower())
        parts.append(f"{count} {short_name}")

    return " · ".join(parts)


def is_tool_result_message(message_data):
    """Check if a message contains only tool_result blocks."""
    content = message_data.get("content", [])
    if not isinstance(content, list):
        return False
    if not content:
        return False
    return all(isinstance(block, dict) and block.get("type") == "tool_result" for block in content)


def render_message(log_type, message_json, timestamp):
    if not message_json:
        return ""
    try:
        message_data = json.loads(message_json)
    except json.JSONDecodeError:
        return ""
    if log_type == "user":
        content_html = render_user_message_content(message_data)
        # Check if this is a tool result message
        if is_tool_result_message(message_data):
            role_class, role_label = "tool-reply", "Tool reply"
        else:
            role_class, role_label = "user", "User"
    elif log_type == "assistant":
        content_html = render_assistant_message(message_data)
        role_class, role_label = "assistant", "Assistant"
    else:
        return ""
    if not content_html.strip():
        return ""
    msg_id = make_msg_id(timestamp)
    return _macros.message(role_class, role_label, msg_id, timestamp, content_html)


CSS = """
:root { --bg-color: #f5f5f5; --card-bg: #ffffff; --user-bg: #e3f2fd; --user-border: #1976d2; --assistant-bg: #f5f5f5; --assistant-border: #9e9e9e; --thinking-bg: #fff8e1; --thinking-border: #ffc107; --thinking-text: #666; --tool-bg: #f3e5f5; --tool-border: #9c27b0; --tool-result-bg: #e8f5e9; --tool-error-bg: #ffebee; --text-color: #212121; --text-muted: #757575; --code-bg: #263238; --code-text: #aed581; }
* { box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: var(--bg-color); color: var(--text-color); margin: 0; padding: 16px; line-height: 1.6; }
.container { max-width: 800px; margin: 0 auto; }
h1 { font-size: 1.5rem; margin-bottom: 24px; padding-bottom: 8px; border-bottom: 2px solid var(--user-border); }
.header-row { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; border-bottom: 2px solid var(--user-border); padding-bottom: 8px; margin-bottom: 24px; }
.header-row h1 { border-bottom: none; padding-bottom: 0; margin-bottom: 0; flex: 1; min-width: 200px; }
.message { margin-bottom: 16px; border-radius: 12px; overflow: hidden; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
.message.user { background: var(--user-bg); border-left: 4px solid var(--user-border); }
.message.assistant { background: var(--card-bg); border-left: 4px solid var(--assistant-border); }
.message.tool-reply { background: #fff8e1; border-left: 4px solid #ff9800; }
.tool-reply .role-label { color: #e65100; }
.tool-reply .tool-result { background: transparent; padding: 0; margin: 0; }
.tool-reply .tool-result .truncatable.truncated::after { background: linear-gradient(to bottom, transparent, #fff8e1); }
.message-header { display: flex; justify-content: space-between; align-items: center; padding: 8px 16px; background: rgba(0,0,0,0.03); font-size: 0.85rem; }
.role-label { font-weight: 600; text-transform: uppercase; letter-spacing: 0.5px; }
.user .role-label { color: var(--user-border); }
time { color: var(--text-muted); font-size: 0.8rem; }
.timestamp-link { color: inherit; text-decoration: none; }
.timestamp-link:hover { text-decoration: underline; }
.message:target { animation: highlight 2s ease-out; }
@keyframes highlight { 0% { background-color: rgba(25, 118, 210, 0.2); } 100% { background-color: transparent; } }
.message-content { padding: 16px; }
.message-content p { margin: 0 0 12px 0; }
.message-content p:last-child { margin-bottom: 0; }
.thinking { background: var(--thinking-bg); border: 1px solid var(--thinking-border); border-radius: 8px; padding: 12px; margin: 12px 0; font-size: 0.9rem; color: var(--thinking-text); }
.thinking-label { font-size: 0.75rem; font-weight: 600; text-transform: uppercase; color: #f57c00; margin-bottom: 8px; }
.thinking p { margin: 8px 0; }
.assistant-text { margin: 8px 0; }
.tool-use { background: var(--tool-bg); border: 1px solid var(--tool-border); border-radius: 8px; padding: 12px; margin: 12px 0; }
.tool-header { font-weight: 600; color: var(--tool-border); margin-bottom: 8px; display: flex; align-items: center; gap: 8px; }
.tool-icon { font-size: 1.1rem; }
.tool-description { font-size: 0.9rem; color: var(--text-muted); margin-bottom: 8px; font-style: italic; }
.tool-result { background: var(--tool-result-bg); border-radius: 8px; padding: 12px; margin: 12px 0; }
.tool-result.tool-error { background: var(--tool-error-bg); }
.file-tool { border-radius: 8px; padding: 12px; margin: 12px 0; }
.write-tool { background: linear-gradient(135deg, #e3f2fd 0%, #e8f5e9 100%); border: 1px solid #4caf50; }
.edit-tool { background: linear-gradient(135deg, #fff3e0 0%, #fce4ec 100%); border: 1px solid #ff9800; }
.file-tool-header { font-weight: 600; margin-bottom: 4px; display: flex; align-items: center; gap: 8px; font-size: 0.95rem; }
.write-header { color: #2e7d32; }
.edit-header { color: #e65100; }
.file-tool-icon { font-size: 1rem; }
.file-tool-path { font-family: monospace; background: rgba(0,0,0,0.08); padding: 2px 8px; border-radius: 4px; }
.file-tool-fullpath { font-family: monospace; font-size: 0.8rem; color: var(--text-muted); margin-bottom: 8px; word-break: break-all; }
.file-content { margin: 0; }
.edit-section { display: flex; margin: 4px 0; border-radius: 4px; overflow: hidden; }
.edit-label { padding: 8px 12px; font-weight: bold; font-family: monospace; display: flex; align-items: flex-start; }
.edit-old { background: #fce4ec; }
.edit-old .edit-label { color: #b71c1c; background: #f8bbd9; }
.edit-old .edit-content { color: #880e4f; }
.edit-new { background: #e8f5e9; }
.edit-new .edit-label { color: #1b5e20; background: #a5d6a7; }
.edit-new .edit-content { color: #1b5e20; }
.edit-content { margin: 0; flex: 1; background: transparent; font-size: 0.85rem; }
.edit-replace-all { font-size: 0.75rem; font-weight: normal; color: var(--text-muted); }
.write-tool .truncatable.truncated::after { background: linear-gradient(to bottom, transparent, #e6f4ea); }
.edit-tool .truncatable.truncated::after { background: linear-gradient(to bottom, transparent, #fff0e5); }
.todo-list { background: linear-gradient(135deg, #e8f5e9 0%, #f1f8e9 100%); border: 1px solid #81c784; border-radius: 8px; padding: 12px; margin: 12px 0; }
.todo-header { font-weight: 600; color: #2e7d32; margin-bottom: 10px; display: flex; align-items: center; gap: 8px; font-size: 0.95rem; }
.todo-items { list-style: none; margin: 0; padding: 0; }
.todo-item { display: flex; align-items: flex-start; gap: 10px; padding: 6px 0; border-bottom: 1px solid rgba(0,0,0,0.06); font-size: 0.9rem; }
.todo-item:last-child { border-bottom: none; }
.todo-icon { flex-shrink: 0; width: 20px; height: 20px; display: flex; align-items: center; justify-content: center; font-weight: bold; border-radius: 50%; }
.todo-completed .todo-icon { color: #2e7d32; background: rgba(46, 125, 50, 0.15); }
.todo-completed .todo-content { color: #558b2f; text-decoration: line-through; }
.todo-in-progress .todo-icon { color: #f57c00; background: rgba(245, 124, 0, 0.15); }
.todo-in-progress .todo-content { color: #e65100; font-weight: 500; }
.todo-pending .todo-icon { color: #757575; background: rgba(0,0,0,0.05); }
.todo-pending .todo-content { color: #616161; }
pre { background: var(--code-bg); color: var(--code-text); padding: 12px; border-radius: 6px; overflow-x: auto; font-size: 0.85rem; line-height: 1.5; margin: 8px 0; white-space: pre-wrap; word-wrap: break-word; }
pre.json { color: #e0e0e0; }
code { background: rgba(0,0,0,0.08); padding: 2px 6px; border-radius: 4px; font-size: 0.9em; }
pre code { background: none; padding: 0; }
.user-content { margin: 0; }
.truncatable { position: relative; }
.truncatable.truncated .truncatable-content { max-height: 200px; overflow: hidden; }
.truncatable.truncated::after { content: ''; position: absolute; bottom: 32px; left: 0; right: 0; height: 60px; background: linear-gradient(to bottom, transparent, var(--card-bg)); pointer-events: none; }
.message.user .truncatable.truncated::after { background: linear-gradient(to bottom, transparent, var(--user-bg)); }
.message.tool-reply .truncatable.truncated::after { background: linear-gradient(to bottom, transparent, #fff8e1); }
.tool-use .truncatable.truncated::after { background: linear-gradient(to bottom, transparent, var(--tool-bg)); }
.tool-result .truncatable.truncated::after { background: linear-gradient(to bottom, transparent, var(--tool-result-bg)); }
.expand-btn { display: none; width: 100%; padding: 8px 16px; margin-top: 4px; background: rgba(0,0,0,0.05); border: 1px solid rgba(0,0,0,0.1); border-radius: 6px; cursor: pointer; font-size: 0.85rem; color: var(--text-muted); }
.expand-btn:hover { background: rgba(0,0,0,0.1); }
.truncatable.truncated .expand-btn, .truncatable.expanded .expand-btn { display: block; }
.pagination { display: flex; justify-content: center; gap: 8px; margin: 24px 0; flex-wrap: wrap; }
.pagination a, .pagination span { padding: 5px 10px; border-radius: 6px; text-decoration: none; font-size: 0.85rem; }
.pagination a { background: var(--card-bg); color: var(--user-border); border: 1px solid var(--user-border); }
.pagination a:hover { background: var(--user-bg); }
.pagination .current { background: var(--user-border); color: white; }
.pagination .disabled { color: var(--text-muted); border: 1px solid #ddd; }
.pagination .index-link { background: var(--user-border); color: white; }
details.continuation { margin-bottom: 16px; }
details.continuation summary { cursor: pointer; padding: 12px 16px; background: var(--user-bg); border-left: 4px solid var(--user-border); border-radius: 12px; font-weight: 500; color: var(--text-muted); }
details.continuation summary:hover { background: rgba(25, 118, 210, 0.15); }
details.continuation[open] summary { border-radius: 12px 12px 0 0; margin-bottom: 0; }
.index-item { margin-bottom: 16px; border-radius: 12px; overflow: hidden; box-shadow: 0 1px 3px rgba(0,0,0,0.1); background: var(--user-bg); border-left: 4px solid var(--user-border); }
.index-item a { display: block; text-decoration: none; color: inherit; }
.index-item a:hover { background: rgba(25, 118, 210, 0.1); }
.index-item-header { display: flex; justify-content: space-between; align-items: center; padding: 8px 16px; background: rgba(0,0,0,0.03); font-size: 0.85rem; }
.index-item-number { font-weight: 600; color: var(--user-border); }
.index-item-content { padding: 16px; }
.index-item-stats { padding: 8px 16px 12px 32px; font-size: 0.85rem; color: var(--text-muted); border-top: 1px solid rgba(0,0,0,0.06); }
.index-item-commit { margin-top: 6px; padding: 4px 8px; background: #fff3e0; border-radius: 4px; font-size: 0.85rem; color: #e65100; }
.index-item-commit code { background: rgba(0,0,0,0.08); padding: 1px 4px; border-radius: 3px; font-size: 0.8rem; margin-right: 6px; }
.commit-card { margin: 8px 0; padding: 10px 14px; background: #fff3e0; border-left: 4px solid #ff9800; border-radius: 6px; }
.commit-card a { text-decoration: none; color: #5d4037; display: block; }
.commit-card a:hover { color: #e65100; }
.commit-card-hash { font-family: monospace; color: #e65100; font-weight: 600; margin-right: 8px; }
.index-commit { margin-bottom: 12px; padding: 10px 16px; background: #fff3e0; border-left: 4px solid #ff9800; border-radius: 8px; box-shadow: 0 1px 2px rgba(0,0,0,0.05); }
.index-commit a { display: block; text-decoration: none; color: inherit; }
.index-commit a:hover { background: rgba(255, 152, 0, 0.1); margin: -10px -16px; padding: 10px 16px; border-radius: 8px; }
.index-commit-header { display: flex; justify-content: space-between; align-items: center; font-size: 0.85rem; margin-bottom: 4px; }
.index-commit-hash { font-family: monospace; color: #e65100; font-weight: 600; }
.index-commit-msg { color: #5d4037; }
.index-item-long-text { margin-top: 8px; padding: 12px; background: var(--card-bg); border-radius: 8px; border-left: 3px solid var(--assistant-border); }
.index-item-long-text .truncatable.truncated::after { background: linear-gradient(to bottom, transparent, var(--card-bg)); }
.index-item-long-text-content { color: var(--text-color); }
#search-box { display: none; align-items: center; gap: 8px; }
#search-box input { padding: 6px 12px; border: 1px solid var(--assistant-border); border-radius: 6px; font-size: 16px; width: 180px; }
#search-box button, #modal-search-btn, #modal-close-btn { background: var(--user-border); color: white; border: none; border-radius: 6px; padding: 6px 10px; cursor: pointer; display: flex; align-items: center; justify-content: center; }
#search-box button:hover, #modal-search-btn:hover { background: #1565c0; }
#modal-close-btn { background: var(--text-muted); margin-left: 8px; }
#modal-close-btn:hover { background: #616161; }
#search-modal[open] { border: none; border-radius: 12px; box-shadow: 0 4px 24px rgba(0,0,0,0.2); padding: 0; width: 90vw; max-width: 900px; height: 80vh; max-height: 80vh; display: flex; flex-direction: column; }
#search-modal::backdrop { background: rgba(0,0,0,0.5); }
.search-modal-header { display: flex; align-items: center; gap: 8px; padding: 16px; border-bottom: 1px solid var(--assistant-border); background: var(--bg-color); border-radius: 12px 12px 0 0; }
.search-modal-header input { flex: 1; padding: 8px 12px; border: 1px solid var(--assistant-border); border-radius: 6px; font-size: 16px; }
#search-status { padding: 8px 16px; font-size: 0.85rem; color: var(--text-muted); border-bottom: 1px solid rgba(0,0,0,0.06); }
#search-results { flex: 1; overflow-y: auto; padding: 16px; }
.search-result { margin-bottom: 16px; border-radius: 8px; overflow: hidden; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
.search-result a { display: block; text-decoration: none; color: inherit; }
.search-result a:hover { background: rgba(25, 118, 210, 0.05); }
.search-result-page { padding: 6px 12px; background: rgba(0,0,0,0.03); font-size: 0.8rem; color: var(--text-muted); border-bottom: 1px solid rgba(0,0,0,0.06); }
.search-result-content { padding: 12px; }
.search-result mark { background: #fff59d; padding: 1px 2px; border-radius: 2px; }
@media (max-width: 600px) { body { padding: 8px; } .message, .index-item { border-radius: 8px; } .message-content, .index-item-content { padding: 12px; } pre { font-size: 0.8rem; padding: 8px; } #search-box input { width: 120px; } #search-modal[open] { width: 95vw; height: 90vh; } }
"""

JS = """
document.querySelectorAll('time[data-timestamp]').forEach(function(el) {
    const timestamp = el.getAttribute('data-timestamp');
    const date = new Date(timestamp);
    const now = new Date();
    const isToday = date.toDateString() === now.toDateString();
    const timeStr = date.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
    if (isToday) { el.textContent = timeStr; }
    else { el.textContent = date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) + ' ' + timeStr; }
});
document.querySelectorAll('pre.json').forEach(function(el) {
    let text = el.textContent;
    text = text.replace(/"([^"]+)":/g, '<span style="color: #ce93d8">"$1"</span>:');
    text = text.replace(/: "([^"]*)"/g, ': <span style="color: #81d4fa">"$1"</span>');
    text = text.replace(/: (\\d+)/g, ': <span style="color: #ffcc80">$1</span>');
    text = text.replace(/: (true|false|null)/g, ': <span style="color: #f48fb1">$1</span>');
    el.innerHTML = text;
});
document.querySelectorAll('.truncatable').forEach(function(wrapper) {
    const content = wrapper.querySelector('.truncatable-content');
    const btn = wrapper.querySelector('.expand-btn');
    if (content.scrollHeight > 250) {
        wrapper.classList.add('truncated');
        btn.addEventListener('click', function() {
            if (wrapper.classList.contains('truncated')) { wrapper.classList.remove('truncated'); wrapper.classList.add('expanded'); btn.textContent = 'Show less'; }
            else { wrapper.classList.remove('expanded'); wrapper.classList.add('truncated'); btn.textContent = 'Show more'; }
        });
    }
});
"""

# JavaScript to fix relative URLs when served via gisthost.github.io or gistpreview.github.io
# Fixes issue #26: Pagination links broken on gisthost.github.io
GIST_PREVIEW_JS = r"""
(function() {
    var hostname = window.location.hostname;
    if (hostname !== 'gisthost.github.io' && hostname !== 'gistpreview.github.io') return;
    // URL format: https://gisthost.github.io/?GIST_ID/filename.html
    var match = window.location.search.match(/^\?([^/]+)/);
    if (!match) return;
    var gistId = match[1];

    function rewriteLinks(root) {
        (root || document).querySelectorAll('a[href]').forEach(function(link) {
            var href = link.getAttribute('href');
            // Skip already-rewritten links (issue #26 fix)
            if (href.startsWith('?')) return;
            // Skip external links and anchors
            if (href.startsWith('http') || href.startsWith('#') || href.startsWith('//')) return;
            // Handle anchor in relative URL (e.g., page-001.html#msg-123)
            var parts = href.split('#');
            var filename = parts[0];
            var anchor = parts.length > 1 ? '#' + parts[1] : '';
            link.setAttribute('href', '?' + gistId + '/' + filename + anchor);
        });
    }

    // Run immediately
    rewriteLinks();

    // Also run on DOMContentLoaded in case DOM isn't ready yet
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function() { rewriteLinks(); });
    }

    // Use MutationObserver to catch dynamically added content
    // gistpreview.github.io may add content after initial load
    var observer = new MutationObserver(function(mutations) {
        mutations.forEach(function(mutation) {
            mutation.addedNodes.forEach(function(node) {
                if (node.nodeType === 1) { // Element node
                    rewriteLinks(node);
                    // Also check if the node itself is a link
                    if (node.tagName === 'A' && node.getAttribute('href')) {
                        var href = node.getAttribute('href');
                        if (!href.startsWith('?') && !href.startsWith('http') &&
                            !href.startsWith('#') && !href.startsWith('//')) {
                            var parts = href.split('#');
                            var filename = parts[0];
                            var anchor = parts.length > 1 ? '#' + parts[1] : '';
                            node.setAttribute('href', '?' + gistId + '/' + filename + anchor);
                        }
                    }
                }
            });
        });
    });

    // Start observing once body exists
    function startObserving() {
        if (document.body) {
            observer.observe(document.body, { childList: true, subtree: true });
        } else {
            setTimeout(startObserving, 10);
        }
    }
    startObserving();

    // Handle fragment navigation after dynamic content loads
    // gisthost.github.io/gistpreview.github.io loads content dynamically, so the browser's
    // native fragment navigation fails because the element doesn't exist yet
    function scrollToFragment() {
        var hash = window.location.hash;
        if (!hash) return false;
        var targetId = hash.substring(1);
        var target = document.getElementById(targetId);
        if (target) {
            target.scrollIntoView({ behavior: 'smooth', block: 'start' });
            return true;
        }
        return false;
    }

    // Try immediately in case content is already loaded
    if (!scrollToFragment()) {
        // Retry with increasing delays to handle dynamic content loading
        var delays = [100, 300, 500, 1000, 2000];
        delays.forEach(function(delay) {
            setTimeout(scrollToFragment, delay);
        });
    }
})();
"""


def inject_gist_preview_js(output_dir):
    """Inject gist preview JavaScript into all HTML files in the output directory."""
    output_dir = Path(output_dir)
    for html_file in output_dir.glob("*.html"):
        content = html_file.read_text(encoding="utf-8")
        # Insert the gist preview JS before the closing </body> tag
        if "</body>" in content:
            content = content.replace("</body>", f"<script>{GIST_PREVIEW_JS}</script>\n</body>")
            html_file.write_text(content, encoding="utf-8")


def create_gist(output_dir, public=False):
    """Create a GitHub gist from the HTML files in output_dir.

    Returns the gist ID on success, or raises click.ClickException on failure.
    """
    output_dir = Path(output_dir)
    html_files = list(output_dir.glob("*.html"))
    if not html_files:
        raise click.ClickException("No HTML files found to upload to gist.")

    # Build the gh gist create command
    # gh gist create file1 file2 ... --public/--private
    cmd = ["gh", "gist", "create"]
    cmd.extend(str(f) for f in sorted(html_files))
    if public:
        cmd.append("--public")

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
        )
        # Output is the gist URL, e.g., https://gist.github.com/username/GIST_ID
        gist_url = result.stdout.strip()
        # Extract gist ID from URL
        gist_id = gist_url.rstrip("/").split("/")[-1]
        return gist_id, gist_url
    except subprocess.CalledProcessError as e:
        error_msg = e.stderr.strip() if e.stderr else str(e)
        raise click.ClickException(f"Failed to create gist: {error_msg}")
    except FileNotFoundError:
        raise click.ClickException("gh CLI not found. Install it from https://cli.github.com/ and run 'gh auth login'.")


def is_url(path: str) -> bool:
    """Check if a path is a URL (starts with http:// or https://)."""
    return isinstance(path, str) and (path.startswith("http://") or path.startswith("https://"))


def fetch_url_to_tempfile(url: str) -> Path:
    """Fetch a URL and save to a temporary file.

    Returns the Path to the temporary file.
    Raises click.ClickException on network errors.
    """
    try:
        response = httpx.get(url, timeout=60.0, follow_redirects=True)
        response.raise_for_status()
    except httpx.RequestError as e:
        raise click.ClickException(f"Failed to fetch URL: {e}")
    except httpx.HTTPStatusError as e:
        raise click.ClickException(f"Failed to fetch URL: {e.response.status_code} {e.response.reason_phrase}")

    url_path = url.split("?")[0]
    if url_path.endswith(".jsonl"):
        suffix = ".jsonl"
    elif url_path.endswith(".json"):
        suffix = ".json"
    else:
        suffix = ".jsonl"

    url_name = Path(url_path).stem or "session"

    temp_dir = Path(tempfile.gettempdir())
    temp_file = temp_dir / f"claude-url-{url_name}{suffix}"
    temp_file.write_text(response.text, encoding="utf-8")
    return temp_file


def generate_pagination_html(current_page, total_pages):
    return _macros.pagination(current_page, total_pages)


def generate_index_pagination_html(total_pages):
    """Generate pagination for index page where Index is current (first page)."""
    return _macros.index_pagination(total_pages)


def _tool_display_name_from_source_format(source_format: str) -> str:
    if source_format == "codex_rollout":
        return "Codex"
    if source_format == "hermes_jsonl":
        return "Hermes"
    return "Claude Code"


def generate_html(
    json_path,
    output_dir,
    github_repo=None,
    *,
    session_label=None,
    tool_display_name=None,
    output_mode: str = "merge",
    prune_pages: bool = False,
    project_root: Path | None = None,
):
    output_dir = Path(output_dir)
    prepare_output_dir(output_dir=output_dir, mode=output_mode, project_root=project_root)

    # Load session file (supports both JSON and JSONL)
    data = parse_session_file(json_path)

    loglines = data.get("loglines", [])
    source_format = data.get("source_format", "")

    if tool_display_name is None:
        tool_display_name = _tool_display_name_from_source_format(source_format)

    transcript_title = f"{tool_display_name} transcript"

    # Auto-detect GitHub repo if not provided
    if github_repo is None:
        github_repo = _detect_github_repo_from_meta(data.get("meta")) or detect_github_repo(loglines)
        if github_repo:
            _LOGGER.info("Auto-detected GitHub repo: %s", github_repo)
        else:
            _LOGGER.warning("Could not auto-detect GitHub repo. Commit links will be disabled.")

    # Set module-level variable for render functions
    global _github_repo
    _github_repo = github_repo

    conversations = []
    current_conv = None
    for entry in loglines:
        log_type = entry.get("type")
        timestamp = entry.get("timestamp", "")
        is_compact_summary = entry.get("isCompactSummary", False)
        message_data = entry.get("message", {})
        if not message_data:
            continue
        # Convert message dict to JSON string for compatibility with existing render functions
        message_json = json.dumps(message_data)
        is_user_prompt = False
        user_text = None
        if log_type == "user":
            content = message_data.get("content", "")
            text = extract_text_from_content(content)
            if text:
                is_user_prompt = True
                user_text = text
        if is_user_prompt:
            if current_conv:
                conversations.append(current_conv)
            current_conv = {
                "user_text": user_text,
                "timestamp": timestamp,
                "messages": [(log_type, message_json, timestamp)],
                "is_continuation": bool(is_compact_summary),
            }
        elif current_conv:
            current_conv["messages"].append((log_type, message_json, timestamp))
    if current_conv:
        conversations.append(current_conv)

    total_convs = len(conversations)
    total_pages = (total_convs + PROMPTS_PER_PAGE - 1) // PROMPTS_PER_PAGE
    search_index = _build_search_index(conversations=conversations, total_pages=total_pages)

    for page_num in range(1, total_pages + 1):
        start_idx = (page_num - 1) * PROMPTS_PER_PAGE
        end_idx = min(start_idx + PROMPTS_PER_PAGE, total_convs)
        page_convs = conversations[start_idx:end_idx]
        messages_html = []
        for conv in page_convs:
            is_first = True
            for log_type, message_json, timestamp in conv["messages"]:
                msg_html = render_message(log_type, message_json, timestamp)
                if msg_html:
                    # Wrap continuation summaries in collapsed details
                    if is_first and conv.get("is_continuation"):
                        msg_html = f'<details class="continuation"><summary>Session continuation summary</summary>{msg_html}</details>'
                    messages_html.append(msg_html)
                is_first = False
        pagination_html = generate_pagination_html(page_num, total_pages)
        page_template = get_template("page.html")
        page_content = page_template.render(
            css=CSS,
            js=JS,
            transcript_title=transcript_title,
            session_label=session_label,
            tool_display_name=tool_display_name,
            page_num=page_num,
            total_pages=total_pages,
            pagination_html=pagination_html,
            messages_html="".join(messages_html),
        )
        (output_dir / f"page-{page_num:03d}.html").write_text(page_content, encoding="utf-8")
        _LOGGER.info("Generated page-%03d.html", page_num)

    # Calculate overall stats and collect all commits for timeline
    total_tool_counts = {}
    total_messages = 0
    all_commits = []  # (timestamp, hash, message, page_num, conv_index)
    for i, conv in enumerate(conversations):
        total_messages += len(conv["messages"])
        stats = analyze_conversation(conv["messages"])
        for tool, count in stats["tool_counts"].items():
            total_tool_counts[tool] = total_tool_counts.get(tool, 0) + count
        page_num = (i // PROMPTS_PER_PAGE) + 1
        for commit_hash, commit_msg, commit_ts in stats["commits"]:
            all_commits.append((commit_ts, commit_hash, commit_msg, page_num, i))
    total_tool_calls = sum(total_tool_counts.values())
    total_commits = len(all_commits)

    # Build timeline items: prompts and commits merged by timestamp
    timeline_items = []

    # Add prompts
    prompt_num = 0
    for i, conv in enumerate(conversations):
        if conv.get("is_continuation"):
            continue
        if conv["user_text"].startswith("Stop hook feedback:"):
            continue
        prompt_num += 1
        page_num = (i // PROMPTS_PER_PAGE) + 1
        msg_id = make_msg_id(conv["timestamp"])
        link = f"page-{page_num:03d}.html#{msg_id}"
        rendered_content = render_markdown_text(conv["user_text"])

        # Collect all messages including from subsequent continuation conversations
        # This ensures long_texts from continuations appear with the original prompt
        all_messages = list(conv["messages"])
        for j in range(i + 1, len(conversations)):
            if not conversations[j].get("is_continuation"):
                break
            all_messages.extend(conversations[j]["messages"])

        # Analyze conversation for stats (excluding commits from inline display now)
        stats = analyze_conversation(all_messages)
        tool_stats_str = format_tool_stats(stats["tool_counts"])

        long_texts_html = ""
        for lt in stats["long_texts"]:
            rendered_lt = render_markdown_text(lt)
            long_texts_html += _macros.index_long_text(rendered_lt)

        stats_html = _macros.index_stats(tool_stats_str, long_texts_html)

        item_html = _macros.index_item(prompt_num, link, conv["timestamp"], rendered_content, stats_html)
        timeline_items.append((conv["timestamp"], "prompt", item_html))

    # Add commits as separate timeline items
    for commit_ts, commit_hash, commit_msg, page_num, conv_idx in all_commits:
        item_html = _macros.index_commit(commit_hash, commit_msg, commit_ts, _github_repo)
        timeline_items.append((commit_ts, "commit", item_html))

    # Sort by timestamp
    timeline_items.sort(key=lambda x: x[0])
    index_items = [item[2] for item in timeline_items]

    index_pagination = generate_index_pagination_html(total_pages)
    index_template = get_template("index.html")
    index_content = index_template.render(
        css=CSS,
        js=JS,
        transcript_title=transcript_title,
        session_label=session_label,
        tool_display_name=tool_display_name,
        pagination_html=index_pagination,
        prompt_num=prompt_num,
        total_messages=total_messages,
        total_tool_calls=total_tool_calls,
        total_commits=total_commits,
        total_pages=total_pages,
        index_items_html="".join(index_items),
        search_index_json=_json_for_script(search_index),
    )
    index_path = output_dir / "index.html"
    index_path.write_text(index_content, encoding="utf-8")
    _LOGGER.info(
        "Generated %s (%s prompts, %s pages)",
        index_path.resolve(),
        total_convs,
        total_pages,
    )
    if prune_pages:
        prune_stale_pages(output_dir=output_dir, total_pages=total_pages)


def generate_html_from_session_data(
    session_data,
    output_dir,
    github_repo=None,
    *,
    session_label=None,
    tool_display_name=None,
):
    """Generate HTML from session data dict (instead of file path)."""
    output_dir = Path(output_dir)
    output_dir.mkdir(exist_ok=True, parents=True)

    loglines = session_data.get("loglines", [])
    source_format = session_data.get("source_format", "")

    if tool_display_name is None:
        tool_display_name = _tool_display_name_from_source_format(source_format)

    transcript_title = f"{tool_display_name} transcript"

    if github_repo is None:
        github_repo = _detect_github_repo_from_meta(session_data.get("meta")) or detect_github_repo(loglines)
        if github_repo:
            _LOGGER.info("Auto-detected GitHub repo: %s", github_repo)
        else:
            _LOGGER.warning("Could not auto-detect GitHub repo. Commit links will be disabled.")

    global _github_repo
    _github_repo = github_repo

    conversations = []
    current_conv = None
    for entry in loglines:
        log_type = entry.get("type")
        timestamp = entry.get("timestamp", "")
        is_compact_summary = entry.get("isCompactSummary", False)
        message_data = entry.get("message", {})
        if not message_data:
            continue
        message_json = json.dumps(message_data)
        is_user_prompt = False
        user_text = None
        if log_type == "user":
            content = message_data.get("content", "")
            text = extract_text_from_content(content)
            if text:
                is_user_prompt = True
                user_text = text
        if is_user_prompt:
            if current_conv:
                conversations.append(current_conv)
            current_conv = {
                "user_text": user_text,
                "timestamp": timestamp,
                "messages": [(log_type, message_json, timestamp)],
                "is_continuation": bool(is_compact_summary),
            }
        elif current_conv:
            current_conv["messages"].append((log_type, message_json, timestamp))
    if current_conv:
        conversations.append(current_conv)

    total_convs = len(conversations)
    total_pages = (total_convs + PROMPTS_PER_PAGE - 1) // PROMPTS_PER_PAGE
    search_index = _build_search_index(conversations=conversations, total_pages=total_pages)

    for page_num in range(1, total_pages + 1):
        start_idx = (page_num - 1) * PROMPTS_PER_PAGE
        end_idx = min(start_idx + PROMPTS_PER_PAGE, total_convs)
        page_convs = conversations[start_idx:end_idx]
        messages_html = []
        for conv in page_convs:
            is_first = True
            for log_type, message_json, timestamp in conv["messages"]:
                msg_html = render_message(log_type, message_json, timestamp)
                if msg_html:
                    if is_first and conv.get("is_continuation"):
                        msg_html = (
                            '<details class="continuation"><summary>Session continuation summary</summary>'
                            f"{msg_html}</details>"
                        )
                    messages_html.append(msg_html)
                is_first = False
        pagination_html = generate_pagination_html(page_num, total_pages)
        page_template = get_template("page.html")
        page_content = page_template.render(
            css=CSS,
            js=JS,
            transcript_title=transcript_title,
            session_label=session_label,
            tool_display_name=tool_display_name,
            page_num=page_num,
            total_pages=total_pages,
            pagination_html=pagination_html,
            messages_html="".join(messages_html),
        )
        (output_dir / f"page-{page_num:03d}.html").write_text(page_content, encoding="utf-8")
        _LOGGER.info("Generated page-%03d.html", page_num)

    total_tool_counts = {}
    total_messages = 0
    all_commits = []
    for i, conv in enumerate(conversations):
        total_messages += len(conv["messages"])
        stats = analyze_conversation(conv["messages"])
        for tool, count in stats["tool_counts"].items():
            total_tool_counts[tool] = total_tool_counts.get(tool, 0) + count
        page_num = (i // PROMPTS_PER_PAGE) + 1
        for commit_hash, commit_msg, commit_ts in stats["commits"]:
            all_commits.append((commit_ts, commit_hash, commit_msg, page_num, i))
    total_tool_calls = sum(total_tool_counts.values())
    total_commits = len(all_commits)

    timeline_items = []
    prompt_num = 0
    for i, conv in enumerate(conversations):
        if conv.get("is_continuation"):
            continue
        if conv["user_text"].startswith("Stop hook feedback:"):
            continue
        prompt_num += 1
        page_num = (i // PROMPTS_PER_PAGE) + 1
        msg_id = make_msg_id(conv["timestamp"])
        link = f"page-{page_num:03d}.html#{msg_id}"
        rendered_content = render_markdown_text(conv["user_text"])

        all_messages = list(conv["messages"])
        for j in range(i + 1, len(conversations)):
            if not conversations[j].get("is_continuation"):
                break
            all_messages.extend(conversations[j]["messages"])

        stats = analyze_conversation(all_messages)
        tool_stats_str = format_tool_stats(stats["tool_counts"])

        long_texts_html = ""
        for lt in stats["long_texts"]:
            rendered_lt = render_markdown_text(lt)
            long_texts_html += _macros.index_long_text(rendered_lt)

        stats_html = _macros.index_stats(tool_stats_str, long_texts_html)
        item_html = _macros.index_item(prompt_num, link, conv["timestamp"], rendered_content, stats_html)
        timeline_items.append((conv["timestamp"], "prompt", item_html))

    for commit_ts, commit_hash, commit_msg, page_num, conv_idx in all_commits:
        item_html = _macros.index_commit(commit_hash, commit_msg, commit_ts, _github_repo)
        timeline_items.append((commit_ts, "commit", item_html))

    timeline_items.sort(key=lambda x: x[0])
    index_items = [item[2] for item in timeline_items]

    index_pagination = generate_index_pagination_html(total_pages)
    index_template = get_template("index.html")
    index_content = index_template.render(
        css=CSS,
        js=JS,
        transcript_title=transcript_title,
        session_label=session_label,
        tool_display_name=tool_display_name,
        pagination_html=index_pagination,
        prompt_num=prompt_num,
        total_messages=total_messages,
        total_tool_calls=total_tool_calls,
        total_commits=total_commits,
        total_pages=total_pages,
        index_items_html="".join(index_items),
        search_index_json=_json_for_script(search_index),
    )
    index_path = output_dir / "index.html"
    index_path.write_text(index_content, encoding="utf-8")
    _LOGGER.info(
        "Generated %s (%s prompts, %s pages)",
        index_path.resolve(),
        total_convs,
        total_pages,
    )
