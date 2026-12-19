"""One-time conversion of private Hermes batch exports. Normal sync never runs this."""

import hashlib
import io
import json
import os
import re
import shutil
import stat
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from . import core


@dataclass(frozen=True)
class _Transcript:
    path: Path
    identity: tuple[str, str]
    provenance: dict
    size: int


def _fingerprint(record: dict) -> bytes:
    # The logical writer sorts keys, whereas the native export retains its own ordering.
    return hashlib.sha256(json.dumps(record, ensure_ascii=False, sort_keys=True).encode()).digest()


def _checked_path(path: Path) -> Path:
    path = path.absolute()
    if path.resolve(strict=True) != path:
        raise ValueError(f"Refusing indirect path: {path}")
    return path


def _stamp(path: Path, *, staging: Path | None = None) -> tuple:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != (2 if staging else 1):
        raise ValueError(f"Not a private regular file: {path}")
    if staging and not os.path.samestat(info, staging.lstat()):
        raise ValueError(f"Unexpected evidence hard link: {path}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _replace_changelog(path: Path, data: bytes, stamp: tuple) -> None:
    original = path.lstat()
    if original.st_ctime_ns != stamp[-1]:
        raise ValueError(f"Changelog changed during repair: {path}")
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            temporary = os.fstat(fd)
            if (temporary.st_uid, temporary.st_gid) != (original.st_uid, original.st_gid):
                os.fchown(fd, original.st_uid, original.st_gid)
            os.fchmod(fd, original.st_mode & 0o777)
            os.fsync(fd)
        if _stamp(path) != stamp:
            raise ValueError(f"Changelog changed during repair: {path}")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class _Inventory:
    def __init__(self, root: Path):
        self.root = _checked_path(root)
        self.originals = {}
        self.staging = set()
        self.linked = {}
        self.sizes = {}
        self.pinned = set()
        # Keep offsets and hashes, not the contents of historical profile exports.
        self.raw_sources = {}
        self.batches = {}
        self.chains = {}
        self.transcripts = {}
        self.dependencies = {}
        self.counts = Counter(entries=0, failures=0, relinked=0, raw_files=0, logical_files=0)

    def _files(self, kind: str):
        directory = self.root / kind
        if kind == "logical" and not directory.is_symlink() and not directory.exists():
            return
        directory = _checked_path(directory)
        # A stopped publisher can leave its private tempfile before or just after os.link.
        # Leave it untouched. Only a verified pair may share an evidence inode.
        for temp in directory.glob(".*.tmp"):
            match = re.fullmatch(r"\.([0-9a-f]{64})\.[a-z0-9_]{8}\.tmp", temp.name)
            if not match:
                continue
            info = temp.lstat()
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError(f"Not a private staging file: {temp}")
            dest = directory / f"{match[1]}.jsonl"
            if info.st_nlink == 2:
                self.linked[dest] = temp
            _stamp(temp, staging=dest if info.st_nlink == 2 else None)
            self.staging.add(temp)
        for p in directory.iterdir():
            if p in self.staging:
                continue
            if not re.fullmatch(r"[0-9a-f]{64}\.jsonl", p.name):
                raise ValueError(f"Unrecognized file in {kind} store; inspect before repair")
            self.originals[p] = _stamp(p, staging=self.linked.get(p))
            self.counts[f"{kind}_files"] += 1
            yield p

    def index_raw(self):
        versions = {}
        for batch in self._files("raw"):
            digest = hashlib.sha256()
            records = self.batches[batch] = {}
            offset = 0
            with batch.open("rb") as stream:
                for number, line in enumerate(stream, 1):
                    digest.update(line)
                    start = offset
                    offset += len(line)
                    if line.isspace():
                        continue
                    key = hashlib.sha256(line).digest()
                    if key not in versions:
                        record = core._hermes_record(line, number, allow_unidentified=True)
                        target = batch.with_name(key.hex() + ".jsonl")
                        versions[key] = (_fingerprint(record), target)
                        self.raw_sources[target] = batch, start, len(line)
                        self.sizes[target] = len(line)
                    fingerprint, target = versions[key]
                    if records.setdefault(fingerprint, target) != target:
                        raise ValueError(f"Ambiguous physical record versions in {batch.name}")
            if digest.hexdigest() != batch.stem:
                raise ValueError(f"Damaged Hermes export: {batch.name}")
            if not records:
                self.pinned.add(batch)

    def index_logical(self):
        for path in self._files("logical"):
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != path.stem:
                raise ValueError(f"Damaged logical transcript: {path.name}")
            sessions = core._hermes_records_from_bytes(data)
            identity = core._hermes_logical_identity(sessions)
            root = sessions[0]
            root.pop(core._HERMES_ARTIFACT_ROOT_KEY)
            previous = root.pop(core._HERMES_ARTIFACT_PROVENANCE_KEY)
            sources = tuple(Path(p) for p in previous["raw_export_paths"])
            if not all(p in self.batches for p in sources):
                raise ValueError(f"Missing or external raw dependency: {path.name}")
            # The same ID may have changed hundreds of times. Only match records
            # from this transcript's original exports, including hydrated parents.
            chain = []
            for record in sessions:
                key = _fingerprint(record)
                matches = {self.batches[p][key] for p in sources if key in self.batches[p]}
                if len(matches) != 1:
                    raise ValueError(f"No unique matching raw version for {path.name}")
                chain.append(matches.pop())
            chain = tuple(chain)
            if chain not in self.chains:
                payload, metadata = core._hermes_logical_payload(root=root, sessions=sessions, raw_export_paths=chain)
                destination = path.with_name(hashlib.sha256(payload).hexdigest() + ".jsonl")
                self.chains[chain] = _Transcript(destination, identity, metadata, len(payload))
                self.sizes[destination] = len(payload)
            new = self.chains[chain]
            if {**previous, "raw_export_paths": new.provenance["raw_export_paths"]} != new.provenance:
                raise ValueError(f"Inconsistent logical provenance: {path.name}")
            self.transcripts[path] = new
            self.dependencies[path] = sources
        self.batches.clear()

    def _protect(self, data: bytes):
        # Non-owned rows, preserved notes and backups are roots, not rewrite targets.
        # Normalize JSON escapes for ASCII path characters without rewriting the backup.
        if b"\\/" in data or b"\\u" in data:
            data = re.sub(rb"\\(?:/|u00[0-7][0-9a-fA-F])", lambda m: json.loads(b'"' + m[0] + b'"').encode(), data)
        for match in re.finditer(rb"(raw|logical)/([0-9a-f]{64}\.jsonl)", data):
            path = self.root / match[1].decode() / match[2].decode()
            if path in self.originals:
                self.pinned.add(path)
                self.pinned.update(self.dependencies.get(path, ()))

    def changelog(self, path: Path, original: bytes) -> bytes:
        if path.name not in ("entries.jsonl", "failures.jsonl"):
            self._protect(original)
            return original
        failure = path.name == "failures.jsonl"
        output = io.BytesIO()
        for number, line in enumerate(io.BytesIO(original), 1):
            if not line.isspace():
                try:
                    row = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise ValueError(f"Unreadable row at {path}:{number}") from None
                if not isinstance(row, dict):
                    raise ValueError(f"Invalid row at {path}:{number}")
                if row.get("tool") == "hermes":
                    link = row if failure else row["transcript"]
                    old = Path(link.get("source_jsonl") or "")
                    if old in self.transcripts:
                        new = self.transcripts[old]
                        if not failure:
                            source = row["source"]
                            ident = source["identity"]
                            previous = {**new.provenance, "raw_export_paths": [str(p) for p in self.dependencies[old]]}
                            if (
                                ident["tool"] != "hermes"
                                or ident["native_source_path"] != str(old)
                                or (ident["profile_name"], ident["session_id"]) != new.identity
                                or source["provenance"] != previous
                            ):
                                raise ValueError(f"Conflicting evidence pointers at {path}:{number}")
                            ident["native_source_path"] = str(new.path)
                            source["provenance"] = new.provenance
                        self.counts["failures" if failure else "entries"] += 1
                        if old != new.path:
                            link["source_jsonl"] = str(new.path)
                            ending = line[len(line.rstrip(b"\r\n")) :]
                            line = json.dumps(row, ensure_ascii=False).encode() + ending
                            self.counts["relinked"] += 1
                    elif old.is_relative_to(self.root):
                        raise ValueError(f"Missing logical source at {path}:{number}")
            self._protect(line)
            output.write(line)
        return output.getvalue()

    def publish(self):
        for dest, (source, start, length) in self.raw_sources.items():
            if dest not in self.originals:
                with source.open("rb") as stream:
                    stream.seek(start)
                    line = stream.read(length)
                if hashlib.sha256(line).hexdigest() != dest.stem:
                    raise ValueError(f"Raw source changed during repair: {source.name}")
                core._store_hermes_evidence(raw=line, subdirectory="raw")
            if hashlib.sha256(dest.read_bytes()).hexdigest() != dest.stem:
                raise ValueError(f"Raw verification failed: {dest.name}")
        for chain, transcript in self.chains.items():
            if transcript.path not in self.originals:
                records = [core._hermes_record(p.read_bytes(), i) for i, p in enumerate(chain, 1)]
                path, _ = core._write_hermes_logical_artifact(root=records[0], sessions=records, raw_export_paths=chain)
                if path != transcript.path:
                    raise ValueError("Rebuilt transcript differs from the planned replacement")
            data, records = core._read_hermes_export(transcript.path)
            if (
                hashlib.sha256(data).hexdigest() != transcript.path.stem
                or core._hermes_logical_identity(records) != transcript.identity
            ):
                raise ValueError(f"Logical verification failed: {transcript.path.name}")
            self.transcripts[transcript.path] = transcript
            self.dependencies[transcript.path] = tuple(Path(p) for p in transcript.provenance["raw_export_paths"])


def _changelogs(roots):
    snapshots = {}
    pending = [_checked_path(project / ".changelog") for project in roots]
    while pending:
        for path in pending.pop().iterdir():
            if path.is_symlink():
                raise ValueError(f"Refusing indirect changelog: {path}")
            if path.is_dir():
                pending.append(path)
            else:
                snapshots[path] = _stamp(path)
    return snapshots


def repair_hermes_exports(projects: tuple[Path, ...], *, apply: bool = False) -> dict:
    """Report first. Applying requires the complete set of projects sharing this private store."""
    if not projects:
        raise ValueError("Supply every project sharing this Hermes export store")
    plan = _Inventory(core._hermes_exports_dir())
    logs = _changelogs(projects)
    plan.index_raw()
    plan.index_logical()
    changes = {}
    for p in logs:
        original = p.read_bytes()
        replacement = plan.changelog(p, original)
        if replacement != original:
            changes[p] = replacement
    for path in plan.linked:
        plan.pinned.add(path)
        plan.pinned.update(plan.dependencies.get(path, ()))
    remove = plan.originals.keys() - plan.sizes.keys() - plan.pinned
    fragment = os.statvfs(plan.root).f_frsize

    def allocated(size):
        return ((size + fragment - 1) // fragment) * fragment

    before = sum(p.stat().st_blocks * 512 for p in plan.originals)
    extra = sum(allocated(size) for p, size in plan.sizes.items() if p not in plan.originals)
    retained = before + extra - sum(p.stat().st_blocks * 512 for p in remove)
    growth = [allocated(len(data)) - p.stat().st_blocks * 512 for p, data in changes.items()]
    peak = extra + sum(max(0, n) for n in growth) + max((allocated(len(data)) for data in changes.values()), default=0)
    free = shutil.disk_usage(plan.root).free
    report = dict(
        plan.counts,
        raw_versions=len(plan.raw_sources),
        logical_versions=len(plan.chains),
        obsolete_files=len(remove),
        pinned_files=len(plan.pinned - plan.sizes.keys()),
        before_bytes=before,
        retained_bytes=retained,
        reclaimable_bytes=before - retained - sum(growth),
        peak_extra_bytes=peak,
        available_bytes=free,
    )
    if not apply or not (remove or changes):
        return report
    if not plan.counts["entries"] and not plan.counts["failures"]:
        raise ValueError("None of the supplied changelogs refer to this store")
    if peak > free:
        raise ValueError(f"Insufficient space for replacements: {peak - free} bytes short")

    def unchanged():
        if _changelogs(projects) != logs or any(
            _stamp(p, staging=plan.linked.get(p)) != stamp for p, stamp in plan.originals.items()
        ):
            raise ValueError("Inputs changed during repair. Keep all evidence and repeat the inventory.")

    unchanged()
    plan.publish()
    unchanged()
    for p, data in changes.items():
        _replace_changelog(p, data, logs[p])
        logs[p] = _stamp(p)
        if p.read_bytes() != data:
            raise ValueError(f"Failed to verify updated references in {p}")
    # Check the actual published links, including unchanged actors and retained copies.
    for path in logs:
        data = path.read_bytes()
        if plan.changelog(path, data) != data:
            raise ValueError(f"Unresolved references in {path}")
    unchanged()
    expected = plan.originals.keys() | plan.sizes.keys() | plan.staging
    for kind in ("logical", "raw"):
        directory = _checked_path(plan.root / kind)
        if set(directory.iterdir()) != {p for p in expected if p.parent == directory}:
            raise ValueError("Export inventory changed during repair")
    if plan.pinned & remove:
        raise ValueError("A reference still needs the original evidence")
    # Remove old logical files before their dependencies. A partial run is safe to repeat.
    for path in sorted(remove, key=lambda p: p.parent.name):
        if _stamp(path) != plan.originals[path]:
            raise ValueError("Evidence changed during removal; repeat the inventory")
        path.unlink()
    return report
