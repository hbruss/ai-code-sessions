# Changelog Generation

`ai-code-sessions` generates structured changelog entries from native Codex, Claude, OMP, and Hermes sessions or exported transcript directories. These aren't git commit messages; they're higher-level summaries of what an entire AI-assisted coding session accomplished.

## Why Changelogs?

When you work with an AI coding assistant, a lot happens in a single session:
- Multiple files get created, modified, or deleted
- Tests get written and run
- Bugs get fixed, features get added
- Sometimes you go down rabbit holes and back out

Changelog entries capture the *intent* and *outcome* of a session, not just the individual changes. They're useful for:

- **Context for future AI sessions**: "What did I accomplish yesterday?"
- **Team visibility**: "What has this AI assistant been doing in our codebase?"
- **Release notes**: Aggregate session changelogs into release summaries
- **Personal productivity tracking**: See patterns in your AI-assisted work

---

## What Gets Captured

Each changelog entry includes:

| Field | Description | Example |
|-------|-------------|---------|
| `schema_version` | Entry schema version | `1` |
| `run_id` | Content-based hash (prevents duplicates) | `"c2157e415f33ca4a"` |
| `created_at` | When the entry was created | `"2026-01-04T10:17:01.096900+00:00"` |
| `tool` | Session source (`"codex"`, `"claude"`, `"omp"`, `"hermes"`, or `"unknown"`) | `"codex"` |
| `actor` | Changelog actor | `"russronchi"` |
| `project` | Repo name | `"ai-code-sessions"` |
| `project_root` | Repo root path | `"$HOME/.../ai-code-sessions"` |
| `label` | Session label | `"Code Review 1"` |
| `start` / `end` | Session window | `"2026-01-04T10:07:18.024479+00:00"` |
| `session_dir` | Session artifact directory used for changelog processing | `".../.codex/sessions/2026-01-04-0207_Code_Review_1"` |
| `continuation_of_run_id` | Prior run when resuming | `"b1a2..."` or `null` |
| `transcript` | Transcript paths | `{ "index_html": "...", "source_jsonl": "...", ... }` |
| `source` | Canonical native-session identity | `{ "kind": "native_session", "identity": { ... } }` |
| `summary` | One-line description | `"Fixed authentication race condition"` |
| `bullets` | 3-12 specific accomplishments | `["Added mutex to token refresh", "Added retry logic", ...]` |
| `tags` | Classification | `["fix", "auth"]` |
| `touched_files` | Created/modified/deleted/moved | `{ "created": [...], "moved": [{"from":"...","to":"..."}] }` |
| `tests` | Test commands + results | `[{"cmd":"uv run pytest","result":"pass"}]` |
| `commits` | Git commits made | `[{"hash":"abc1234","message":"Fix auth race"}]` |
| `notes` | Optional extra notes | `null` |

---

## File Locations

### In Your Project Repo

```
.changelog/
└── your-username/
    ├── entries.jsonl    # Successful changelog entries (one JSON object per line)
    └── failures.jsonl   # Failed generation attempts (for debugging)
```

### In Each Transcript Directory

```
.codex/sessions/2026-01-02-1435_My_Session/
├── index.html
├── ...
└── export_runs.jsonl    # Tracks each export for delta-aware backfills
```

---

## Primary Workflow: Sync Recent Native Sessions

This is the normal post-session workflow:

```bash
# Sync Codex sessions that overlap the last 48 hours
ais changelog sync --codex

# Sync OMP sessions that overlap the last 48 hours
ais changelog sync --omp

# Scan the three local-file sources over a custom window
ais changelog sync --all --since "7 days ago"

# Sync one explicit OMP JSONL file
ais changelog sync --omp --source-jsonl "$HOME/.omp/agent/sessions/-path-to-project/2026-01-02T12-00-00-000Z_abc.jsonl"

# Preview what would be written
ais changelog sync --claude --dry-run
```

Key behaviors:

- The default scan window is the last 48 hours
- Codex sync discovers sessions by overlap with the scan window, including long-running sessions that started earlier but ended or were updated during the window
- OMP sync discovers top-level sessions under `~/.omp/agent/sessions/<encoded-project>/*.jsonl`; set `CTX_OMP_SESSIONS_DIR` to override the sessions directory
- Hermes is opt-in with `--hermes`; default scans and `--all` keep the existing three local-file sources. Use `--all --hermes` to include all four.
- `ais` writes only when repo targeting is high confidence
- Codex tool-call `workdir` and local path usage can provide medium-confidence repo evidence when the rollout `cwd` is broad
- If multiple repos are plausible, `ais` prompts you to choose
- In non-interactive runs, ambiguous sessions are reported as unresolved instead of prompting
- If repo evidence is too weak, the session is reported as unresolved and skipped
- `ais changelog sync --codex` ignores Codex non-top-level sessions discovered from native rollout provenance (`session_meta.source.subagent`), including explicit spawned subagents
- `ais changelog sync --omp` ignores OMP sessions marked with `parentSession`
- Native-session sync uses stable logical session identity, so re-running sync for the same live session does not append duplicate rows
- Sync-owned native-session rows are updated in place as the same session grows
- If a richer export-owned row already represents that session, sync leaves it alone instead of replacing it

Sync-generated entries still include a `transcript` object, but `transcript.output_dir`, `transcript.index_html`, and `transcript.source_match_json` may be `null` when no HTML export exists yet. `transcript.source_jsonl` remains the required on-disk source of truth.

### Forward Sync Behavior

- `ais changelog sync` handles new native sessions and in-place updates for existing sync-owned rows
- It does not perform bulk historical cleanup operations
- It excludes explicit Codex subagent sessions from forward sync discovery

### Hermes native exports

Hermes support uses its native read-only JSONL export, not direct access to
`state.db`. A compatible Hermes CLI must be available as `hermes`, or set
`CTX_HERMES_CMD` to its executable path. Offline `--source-jsonl` ingestion does
not require the Hermes CLI.

```bash
# Export and sync recent sessions from one runtime profile
ais changelog sync --hermes --hermes-profile research --actor assistant

# Bind missing project metadata explicitly; this does not override recorded paths
ais changelog sync --hermes --hermes-profile research \
  --hermes-project-root /path/to/repo --actor assistant

# Import a retained native JSONL export
ais changelog sync --hermes --source-jsonl /path/to/export.jsonl \
  --hermes-profile research --hermes-project-root /path/to/repo --actor assistant

# Include Hermes alongside the existing local-file sources
ais changelog sync --all --hermes --hermes-profile research --dry-run
```

`--hermes-profile` targets a native profile and matches exported `profile_name`,
not `transport_profile`. Names are stripped and case-folded like Hermes's CLI.
Discovery targets `default` if it is omitted. Explicit source/profile mismatches
are errors.

Discovery exports the selected profile without Hermes's bulk time filters,
which exclude active sessions, then applies `--since`/`--until` locally. Raw
records can therefore include sessions outside the sync window.
Discovery skips session records without a runtime profile rather than assigning
one. Explicit imports and required ancestors still reject missing profiles.

Hermes can export null `cwd` and `git_repo_root`. Without trustworthy repo
metadata, the session stays unresolved unless `--hermes-project-root` supplies
an explicit binding for the selected profile. The binding requires an explicit
`--hermes-profile` and a real Git repo; it applies only when both native project
fields are absent. Foreign, deleted, or conflicting recorded paths are not
silently reassigned. A recorded `git_repo_root` must still be that exact Git
toplevel, even if its directory survives after its Git metadata is removed.
`--project-root` remains a write filter, not a binding.
Actor selection keeps the normal `--actor`/config rules; a Discord user ID or
profile name is not guessed to be the actor.

Each JSONL line is a complete physical Hermes session. Sync separates unrelated
sessions and assembles verified compression continuations into one logical
entry. Re-exporting, resuming, or compacting that conversation updates the same
entry, preserving its `run_id` and `created_at`. Runtime profile plus logical
root ID supplies identity; transport changes and export filenames do not.
Branches/resets remain separate conversations; delegated sessions are excluded.
Missing or ambiguous ancestry is an error rather than a guessed identity.

Lineages with no eligible content in the normalized digest are skipped before
evaluation or changelog writes; their raw exports are still retained. Read-only
conversations with real discussion remain eligible even without file changes.

Active and compaction-archived messages contribute evidence; undone/inactive
messages remain in the raw export but not the summary digest. Repeated message
UIDs use the latest exported version; native tool-occurrence UIDs keep results
paired with their calls even when provider-facing call IDs repeat. AIS keeps
one private copy of each distinct raw session record under `hermes-exports/raw/`
beside the global config. Each `logical/` transcript references only its own
records. Another conversation changing does not create a copy of this one.
`CTX_HERMES_EXPORTS_DIR` selects a different store. Even `sync --dry-run` can
save evidence. Keep it: `transcript.source_jsonl` points to the logical file.

### Repair older Hermes exports

`ais changelog repair-hermes-exports` reports bytes retained, net bytes
reclaimable and peak additional space before removing anything. It does not
run Hermes or an evaluator. Include **every** project and worktree sharing
the store, not just the last one synced:

```bash
ais changelog repair-hermes-exports --project-root /path/to/one --project-root /path/to/two
```

Before adding `--apply`, stop all writers, verify a private, restorable
backup of the store and changelogs, and check the report. The command can
only see references in the supplied `.changelog` trees. Don't apply if
other references are unaccounted for. It keeps distinct historical versions,
publishes verified replacements, updates entry and failure links without
regenerating summaries, then removes redundant copies. If interrupted,
keep the new links and repeat the inventory. To roll back, restore and
verify the old evidence **before** restoring the old changelogs.

### Historical Cleanup: Duplicate Native-Session Rows (`repair-native-sync`)

Use `repair-native-sync` for duplicate logical native-session rows already written before the stable-identity sync fix:

```bash
# Report only
ais changelog repair-native-sync

# Target one repo and actor
ais changelog repair-native-sync --project-root /path/to/repo --actor your-username

# Apply only the high-confidence repairs
ais changelog repair-native-sync --project-root /path/to/repo --apply
```

`repair-native-sync` only auto-repairs high-confidence groups where `tool`, native source path, and session start all match. Cross-actor duplicates and same-path different-start groups are reported for manual review and are not rewritten automatically.
The default report prints each group’s headline plus indented winner/loser or entry metadata, including ownership, actor, timestamps, and source file location, so you can inspect proposed repairs without digging into code.

### Historical Cleanup: Explicit Subagent-Derived Rows (`repair-subagent-sync`)

Use `repair-subagent-sync` for rows that were previously synced from explicit Codex subagent provenance and should be removed from historical changelog files:

```bash
# Report only
ais changelog repair-subagent-sync

# Target one repo and actor
ais changelog repair-subagent-sync --project-root /path/to/repo --actor your-username

# Apply safe removals
ais changelog repair-subagent-sync --project-root /path/to/repo --apply
```

`repair-subagent-sync` is report-first and only removes rows identified as explicit Codex subagent-derived sync entries in auto-repair groups. Ambiguous groups are reported for manual review.

---

## Defaults and Configuration

> **Note:** Changelog entries are **delta-aware** only when `export_runs.jsonl` exists in the session directory. This file is created by `ais ctx` and tracks each export window, enabling backfill to generate separate entries for resumed sessions instead of one big entry per directory.

### Option 1: Environment Variables

Quick setup for your shell:

```bash
# Add to ~/.bashrc or ~/.zshrc
export CTX_ACTOR="your-github-username"
export CTX_CHANGELOG=1
```

### Option 2: Setup Wizard

Run the interactive wizard:

```bash
ais setup
```

It will ask about changelog generation, ask which evaluator should generate entries, run readiness checks, and print the manual changelog-skill install commands relevant to your selected workflow.

To find the packaged changelog skill bundle directly:

```bash
ais skill path changelog
```

### Option 3: Config File

Create `.ai-code-sessions.toml` in your project root:

```toml
[changelog]
enabled = true
actor = "your-github-username"
```

### Option 4: CLI Flag

Enable for a single export:

```bash
ais export-latest ... --changelog --changelog-actor "your-username"
```

---

## Choosing an Evaluator

Changelog entries are generated by running an AI model over a digest of your session. You can choose which model to use:

### Codex (Default)

By default, ai-code-sessions invokes Codex CLI with `gpt-5.2` and `model_reasoning_effort="xhigh"` (overrideable):

```bash
export CTX_CHANGELOG_EVALUATOR="codex"
```

Or in config:

```toml
[changelog]
evaluator = "codex"
model = ""  # Blank uses the ai-code-sessions default (gpt-5.2 + xhigh)
```

Codex CLI documents its model list (for example, `gpt-5.2-codex` and `gpt-5.1-codex-mini`) and accepts `--model`/`-m` overrides. See the [Codex CLI documentation](https://platform.openai.com/docs/guides/codex) for the current list of supported models.

### Claude

Uses Claude Code CLI with `opus[1m]` and 8192 thinking tokens by default:

> **Note:** When using Claude for changelog evaluation, `ai-code-sessions` disables MCP servers for the headless `claude --print` run (via `--strict-mcp-config` and an empty `--mcp-config`). This avoids slow/flaky MCP startup and makes changelog generation more deterministic.

```bash
export CTX_CHANGELOG_EVALUATOR="claude"
export CTX_CHANGELOG_MODEL=""  # Optional; blank uses the Claude long-context default
export CTX_CHANGELOG_CLAUDE_THINKING_TOKENS="8192"
```

Or in config:

```toml
[changelog]
evaluator = "claude"
model = ""  # Optional; blank uses the Claude long-context default (`opus[1m]`)
claude_thinking_tokens = 8192
```

See the [Claude Code documentation](https://docs.anthropic.com/en/docs/claude-code) for the current list of supported models.

### Trade-offs

| Evaluator | Speed | Cost | Quality |
|-----------|-------|------|---------|
| Codex (default `gpt-5.2`) | Fast | Lower | Good summarization |
| Claude (default `opus[1m]`) | Slower | Higher | More detailed analysis |

---

## How It Works Under the Hood

1. **Digest Creation**: The session transcript is condensed into a "digest" that includes:
   - User prompts (full text)
   - Assistant text responses (truncated if long)
   - Tool calls (name + key parameters)
   - Tool outputs (only for errors—success output is omitted to save tokens)

2. **Evaluator Invocation**: The digest is passed to the evaluator (Codex or Claude) with a prompt asking for structured JSON output.
   - Codex receives the prompt through its normal CLI flow
   - Claude receives the prompt through a non-argv transport (stdin) so large prompt bodies do not hit shell argument-size limits first
   - For Claude runs, the full prompt artifact is written under `.tmp/changelog-eval/` during evaluation

3. **Retry on Overflow**: If the context window overflows, the evaluator retries with a smaller "budget" digest that aggressively truncates content.
   - Claude first attempts the full prompt (normal path)
   - If Claude times out or the prompt is too large, `ai-code-sessions` archives the failed full prompt under `.archive/changelog-eval/` and retries once with a budget digest
   - This budget retry is a last-resort fallback after a failed full-prompt attempt
   - If the retry also fails, the budget prompt is archived too for debugging

4. **Deduplication**: Each entry gets a content-based ID. If you re-run export on the same session, duplicate entries are detected and skipped.

5. **Storage Behavior**:
   - Export and backfill flows append new rows to `entries.jsonl`
   - Native-session sync keeps one canonical sync-owned row per logical live session and updates that row in place until the session is represented completely
   - Historical duplicate cleanup is handled separately by `ais changelog repair-native-sync`, which is report-only unless `--apply` is provided

---

## Backfilling Existing Sessions

If you have exported session directories from before you started using `ais changelog sync`, you can generate entries retroactively:

### Basic Backfill

```bash
# Backfill all sessions in current repo
ais changelog backfill --project-root "$(git rev-parse --show-toplevel)"
```

### Backfill a Specific Directory

```bash
ais changelog backfill --sessions-dir ./.codex/sessions
```

### Using Claude for Backfill

For higher-quality entries (at higher cost):

```bash
ais changelog backfill \
  --evaluator claude \
  --model opus \
  --max-concurrency 3
```

Claude backfill runs evaluations in parallel (default: 5 concurrent). Reduce concurrency if you hit rate limits:

```bash
ais changelog backfill --evaluator claude --max-concurrency 1
```

### Limiting Backfill Scope

For testing or gradual migration:

```bash
# Process only 5 sessions
ais changelog backfill --limit 5

# Single session at a time (useful with --limit)
ais changelog backfill --limit 5 --max-concurrency 1
```

### Delta-Aware Backfill

If `export_runs.jsonl` exists in a session directory (created by newer versions of `ais ctx`), backfill can generate **separate entries for each session run** instead of one big entry per directory.

This is useful for resumed sessions that span multiple work periods.

---

## Querying Entries

Use `ais changelog since` to query entries by date or git commit.

### Basic Queries

```bash
# Entries since a specific date
ais changelog since 2026-01-06

# Entries since yesterday
ais changelog since yesterday

# Entries from the last 3 days
ais changelog since "3 days ago"

# Entries since a git commit
ais changelog since HEAD~5
ais changelog since abc1234
```

### Output Formats

```bash
# One-line summaries (default)
ais changelog since yesterday

# Full JSON for scripting
ais changelog since yesterday --format json

# Markdown with bullets and tags
ais changelog since "last week" --format bullets

# Markdown table
ais changelog since yesterday --format table
```

### Filtering

```bash
# By tool
ais changelog since yesterday --tool codex
ais changelog since yesterday --tool claude

# By tag (can repeat for OR)
ais changelog since "2 days ago" --tag feat
ais changelog since "2 days ago" --tag feat --tag fix

# By actor
ais changelog since yesterday --actor myusername
```

### Example Output

```bash
$ ais changelog since yesterday
2026-01-07 [codex] Fix auth bug: Fixed authentication race condition by adding mutex lock
2026-01-07 [codex] Add tests: Added unit tests for checkout flow
2026-01-06 [claude] Refactor API: Restructured API handlers for better testability
```

---

## Handling Failures

Changelog generation is **best-effort**—if it fails, the export still succeeds. Check for failures in:

```bash
cat .changelog/your-username/failures.jsonl | jq .
```

### Common Failure Causes

| Error | Cause | Solution |
|-------|-------|----------|
| `usage_limit_reached` / `HTTP 429` | Rate limited | Wait, then retry |
| `context window overflow` | Session too large | Retries with smaller digest automatically |
| `codex: command not found` | CLI not installed | Install Codex CLI |
| `claude: command not found` | CLI not installed | Install Claude CLI |
| Network timeout | Connectivity issue | Retry later |

### Viewing Failure Details

```bash
# See the most recent failure
tail -1 .changelog/*/failures.jsonl | jq .

# See the error message
tail -1 .changelog/*/failures.jsonl | jq '.error'

# See stderr output (most actionable)
tail -1 .changelog/*/failures.jsonl | jq '.stderr_tail'
```

---

## Validating and Fixing Entries

Sometimes changelog entries may have quality issues like truncated content or Unicode garbage. Use `ais changelog lint` to identify and fix these problems.

### Scanning for Issues

```bash
# Scan all entries
ais changelog lint

# Scan entries for a specific actor
ais changelog lint --actor myusername

# Show verbose output (including valid entries)
ais changelog lint --verbose
```

### What Gets Flagged

| Issue | Description |
|-------|-------------|
| Truncated content | Text ending mid-word or mid-sentence |
| Unicode garbage | Unexpected characters (e.g., Devanagari from ANSI issues) |
| Short bullets | Bullets with fewer than 5 characters |
| Path-only bullets | Bullets that appear to be just file paths |

### Fixing Issues

The `--fix` flag re-evaluates problematic entries using the stored session data:

```bash
# Preview what would be fixed
ais changelog lint --fix --dry-run

# Fix using the default evaluator (codex)
ais changelog lint --fix

# Fix using Claude
ais changelog lint --fix --evaluator claude
```

**Notes:**

- A backup (`entries.jsonl.bak`) is created before modifying entries
- Only entries with source transcripts still available can be fixed
- If source files have been deleted, those entries cannot be re-evaluated

### Refreshing Metadata (No Evaluator)

Some fields like `touched_files`, `tests`, and `commits` are derived from the stored transcript JSONL. If metadata extraction improves in a newer `ais` version, you can recompute these fields for historical entries without spending evaluator usage:

```bash
# Preview changes
ais changelog refresh-metadata --dry-run

# Refresh a specific actor's entries
ais changelog refresh-metadata --actor myusername

# Force recompute for every entry (not just empty touched_files)
ais changelog refresh-metadata --all
```

This command:

- Does **not** call Codex or Claude (no evaluator tokens)
- Creates a backup (`entries.jsonl.bak`) before modifying entries
- Skips entries that don't have an on-disk transcript at `transcript.source_jsonl`

---

## Privacy Considerations

Changelog entries contain:
- Summaries of your prompts and AI responses
- File paths that were created/modified/deleted/moved
- Git commit hashes and short messages
- Test commands and pass/fail results

They do **not** contain:
- Full file contents
- Command output (except for error snippets)
- Secrets (unless they appeared in prompts/responses)

### Recommendation

Add `.changelog/` to your `.gitignore` for public repos:

```gitignore
.changelog/
```

For private repos or team visibility, you may want to commit changelogs.

---

## Example Entries

### A Bug Fix Session

```json
{
  "schema_version": 1,
  "run_id": "c2157e415f33ca4a",
  "created_at": "2026-01-04T10:17:01.096900+00:00",
  "tool": "codex",
  "actor": "russronchi",
  "project": "ai-code-sessions",
  "project_root": "$HOME/Projects/ai-code-sessions",
  "label": "Fix Checkout Race",
  "start": "2026-01-04T10:07:18.024479+00:00",
  "end": "2026-01-04T10:16:34.084243+00:00",
  "session_dir": "$HOME/Projects/ai-code-sessions/.codex/sessions/2026-01-04-0207_Fix_Checkout_Race",
  "continuation_of_run_id": null,
  "transcript": {
    "output_dir": "$HOME/Projects/ai-code-sessions/.codex/sessions/2026-01-04-0207_Fix_Checkout_Race",
    "index_html": "$HOME/Projects/ai-code-sessions/.codex/sessions/2026-01-04-0207_Fix_Checkout_Race/index.html",
    "source_jsonl": "$HOME/Projects/ai-code-sessions/.codex/sessions/2026-01-04-0207_Fix_Checkout_Race/rollout-2026-01-04T02-07-18-019b8879-bc8e-7282-b235-118cc5d9949b.jsonl",
    "source_match_json": "$HOME/Projects/ai-code-sessions/.codex/sessions/2026-01-04-0207_Fix_Checkout_Race/source_match.json"
  },
  "summary": "Fixed race condition in checkout flow causing duplicate orders",
  "bullets": [
    "Added mutex lock around order creation",
    "Implemented idempotency key validation",
    "Added integration test for concurrent checkout",
    "Fixed flaky test in CartServiceTest"
  ],
  "tags": ["fix", "checkout", "concurrency"],
  "touched_files": {
    "created": ["src/checkout/mutex.ts", "tests/checkout/concurrent.test.ts"],
    "modified": ["src/checkout/order.ts", "src/checkout/cart.ts"],
    "deleted": [],
    "moved": []
  },
  "tests": [{"cmd": "uv run pytest", "result": "pass"}],
  "commits": [{"hash": "abc1234", "message": "Fix checkout race condition"}],
  "notes": null
}
```

---

## Tips

### Use Descriptive Session Labels

The session label influences the changelog summary. Good labels → good changelogs:

```bash
# Good
ais ctx "Fix checkout race condition causing duplicate orders" --codex

# Less good
ais ctx "fix bug" --codex
```

### Review Before Committing

If you decide to commit changelogs, review them first:

```bash
# See recent entries
tail -5 .changelog/*/entries.jsonl | jq .summary
```

### Aggregate for Release Notes

Use `jq` to extract and aggregate:

```bash
# All summaries from the past week
cat .changelog/*/entries.jsonl | \
  jq -r 'select(.created_at > "2026-01-01") | .summary'

# Group by tag
cat .changelog/*/entries.jsonl | \
  jq -r '.tags[]' | sort | uniq -c | sort -rn
```
