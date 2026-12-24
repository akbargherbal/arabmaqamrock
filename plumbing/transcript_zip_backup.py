#!/usr/bin/env python3
"""Zip completed transcript track dirs and mirror them to GCS.

Designed for long, interruptible dataset transcription runs:

* a track directory is eligible only when ``meta.json`` says ``status: ok`` and
  ``score.abc`` matches the recorded ``abc_sha256``;
* each eligible directory is packed deterministically as ``<stem>.zip`` (with
  ``<stem>/...`` at the archive root);
* uploads are verified by remote size, recorded in a local state file, and
  summarized in ``<prefix>/_index.json``;
* ``--restore-only`` rebuilds missing/incomplete local track dirs from the remote
  zips so ``transcribe.py``'s source/ABC hash guard skips finished tracks;
* ``--interval-minutes 5`` runs the backup pass as a detached-safe daemon.

The script shells out to ``gcloud storage`` (or ``gsutil``) and never deletes
anything remote.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TOOL = "transcript-zip-backup/1"
DEFAULT_INTERVAL_MINUTES = 5.0
STATE_NAME = ".backup_state.json"
INDEX_NAME = "_index.json"
RUN_FILE_NAMES = (
    "transcribe_manifest.json",
    "_timings.csv",
    "_driver.log",
    "_run_status.json",
)
_LOG = logging.getLogger("transcript_zip_backup")


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class GCSError(RuntimeError):
    pass


class GCS:
    """Tiny subprocess wrapper around gcloud storage (or gsutil)."""

    def __init__(self, cli: str = "gcloud", timeout: float = 600.0):
        self.cli = cli
        self.timeout = timeout
        self.gsutil = Path(cli).name == "gsutil"

    def _cmd(self, *args: str) -> list[str]:
        if self.gsutil:
            return [self.cli, *args]
        return [self.cli, "storage", *args]

    def run(self, *args: str, timeout: float | None = None,
            check: bool = True) -> subprocess.CompletedProcess:
        cmd = self._cmd(*args)
        try:
            res = subprocess.run(
                cmd, capture_output=True, text=True,
                timeout=timeout or self.timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GCSError(f"{' '.join(cmd)}: {exc}") from exc
        if check and res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()[-2000:]
            raise GCSError(
                f"{' '.join(cmd)} failed ({res.returncode}): {detail}")
        return res

    def ls(self, pattern: str) -> list[str]:
        res = self.run("ls", pattern, check=False)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            low = detail.lower()
            if "matched no objects" in low or "no such" in low:
                return []
            raise GCSError(f"ls {pattern} failed ({res.returncode}): {detail[-2000:]}")
        return [line.strip() for line in res.stdout.splitlines()
                if line.strip().startswith("gs://")]

    def cat(self, uri: str) -> str:
        return self.run("cat", uri).stdout

    def cp(self, src: str, dst: str, timeout: float | None = None) -> None:
        self.run("cp", src, dst, timeout=timeout)

    def rsync_down(self, src: str, dst: Path) -> None:
        dst.mkdir(parents=True, exist_ok=True)
        if self.gsutil:
            self.run("-m", "rsync", "-r", src, str(dst), timeout=1800)
        else:
            self.run("rsync", src, str(dst), "--recursive", timeout=1800)

    def object_size(self, uri: str) -> int | None:
        res = self.run("ls", "-l", uri, check=False)
        if res.returncode != 0:
            return None
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("TOTAL:") or line.startswith("ERROR"):
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[0].isdigit() and uri in line:
                return int(parts[0])
        return None


def check_track(tdir: Path) -> tuple[bool, str, dict | None]:
    """Is ``tdir`` a complete successful transcribe.py track directory?"""
    if not tdir.is_dir():
        return False, "not a directory", None
    meta = read_json(tdir / "meta.json")
    if meta is None:
        return False, "missing/invalid meta.json", None
    if meta.get("status") != "ok":
        return False, f"status={meta.get('status')!r}", meta
    abc = tdir / "score.abc"
    if not abc.is_file() or abc.stat().st_size <= 0:
        return False, "missing/empty score.abc", meta
    expected_abc = meta.get("abc_sha256")
    if not expected_abc:
        return False, "meta.json has no abc_sha256", meta
    if sha256_file(abc) != expected_abc:
        return False, "score.abc does not match abc_sha256", meta
    if not meta.get("source_wav_sha256"):
        return False, "meta.json has no source_wav_sha256", meta
    return True, "ok", meta


def build_zip(tdir: Path, zpath: Path) -> tuple[str, int]:
    """Deterministically pack ``tdir`` as ``<tdir.name>/...`` into ``zpath``."""
    zpath.parent.mkdir(parents=True, exist_ok=True)
    tmp = zpath.with_name(f".{zpath.name}.tmp.{os.getpid()}")
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6) as zf:
            files = sorted(p for p in tdir.rglob("*") if p.is_file())
            for path in files:
                rel = path.relative_to(tdir).as_posix()
                info = zipfile.ZipInfo(
                    f"{tdir.name}/{rel}", date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = (0o644 & 0xFFFF) << 16
                with open(path, "rb") as src, zf.open(info, "w") as dst:
                    shutil.copyfileobj(src, dst, length=1 << 20)
        os.replace(tmp, zpath)
    finally:
        if tmp.exists():
            tmp.unlink()
    return sha256_file(zpath), zpath.stat().st_size


def _safe_zip_members(zpath: Path, stem: str) -> list[str]:
    with zipfile.ZipFile(zpath, "r") as zf:
        names = zf.namelist()
    prefix = stem + "/"
    for name in names:
        if "\\" in name or name.startswith("/") or ".." in name.split("/"):
            raise ValueError(f"unsafe zip member {name!r} in {zpath.name}")
        if name != stem and not name.startswith(prefix):
            raise ValueError(
                f"unexpected top-level member {name!r} in {zpath.name} "
                f"(expected {stem}/)")
    return names


def zip_meta(zpath: Path, stem: str) -> dict | None:
    try:
        _safe_zip_members(zpath, stem)
        with zipfile.ZipFile(zpath, "r") as zf:
            raw = zf.read(f"{stem}/meta.json")
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return None


def extract_zip_track(zpath: Path, stem: str, out_dir: Path) -> dict:
    """Validate and atomically restore ``zpath`` into ``out_dir/<stem>``."""
    _safe_zip_members(zpath, stem)
    out_dir.mkdir(parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix=".restore-", dir=str(out_dir)))
    try:
        with zipfile.ZipFile(zpath, "r") as zf:
            zf.extractall(tmpdir)
        extracted = tmpdir / stem
        ok, reason, meta = check_track(extracted)
        if not ok or meta is None:
            raise ValueError(f"restored {stem} is not complete: {reason}")
        target = out_dir / stem
        if target.exists():
            shutil.rmtree(target)
        os.replace(extracted, target)
        return meta
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def load_state(path: Path) -> dict:
    data = read_json(path)
    if data is None:
        data = {}
    data.setdefault("tool", TOOL)
    data.setdefault("tracks", {})
    data.setdefault("run_files", {})
    return data


def save_state(path: Path, state: dict) -> None:
    state["updated_utc"] = utcnow()
    write_json_atomic(path, state)


def _remote_stem(uri: str) -> str | None:
    name = urllib.parse.unquote(urllib.parse.urlparse(uri).path.rsplit("/", 1)[-1])
    return name[:-4] if name.endswith(".zip") else None


def restore_from_gcs(prefix: str, out_dir: Path, zip_dir: Path,
                     gcs: GCS, logger: logging.Logger | None = None
                     ) -> dict:
    """Download remote zips and restore any missing/incomplete local tracks."""
    log = logger or _LOG
    prefix = prefix.rstrip("/")
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_dir.mkdir(parents=True, exist_ok=True)
    state_path = zip_dir / STATE_NAME
    state = load_state(state_path)
    stats = {"remote_zips": 0, "already_complete": 0, "restored": 0,
             "errors": 0}

    remote_uris = gcs.ls(prefix + "/*.zip")
    remote: dict[str, str] = {}
    for uri in remote_uris:
        stem = _remote_stem(uri)
        if stem:
            remote[stem] = uri
    stats["remote_zips"] = len(remote)
    if not remote:
        log.info("restore: no remote zips under %s", prefix)
        return stats

    log.info("restore: syncing %d remote zip(s) from %s", len(remote), prefix)
    gcs.rsync_down(prefix, zip_dir)

    for stem in sorted(remote):
        uri = remote[stem]
        zpath = zip_dir / f"{stem}.zip"
        if not zpath.is_file():
            try:
                log.info("restore: downloading missing %s", uri)
                gcs.cp(uri, str(zpath))
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                log.error("restore: download failed for %s: %s", stem, exc)
                continue
        target = out_dir / stem
        ok, _reason, meta = check_track(target)
        if ok and meta is not None:
            stats["already_complete"] += 1
            entry = state["tracks"].get(stem, {})
            same_remote = (
                zpath.is_file()
                and entry.get("abc_sha256") == meta.get("abc_sha256")
                and entry.get("source_wav_sha256") == meta.get("source_wav_sha256")
                and entry.get("uploaded_utc")
            )
            if same_remote:
                continue
            zm = zip_meta(zpath, stem)
            if (zm is not None
                    and zm.get("abc_sha256") == meta.get("abc_sha256")
                    and zm.get("source_wav_sha256") == meta.get("source_wav_sha256")):
                state["tracks"][stem] = {
                    "abc_sha256": meta.get("abc_sha256"),
                    "source_wav_sha256": meta.get("source_wav_sha256"),
                    "zip": zpath.name,
                    "zip_bytes": zpath.stat().st_size,
                    "zip_sha256": sha256_file(zpath),
                    "uploaded_utc": utcnow(),
                    "restored_utc": utcnow(),
                }
            else:
                log.warning(
                    "restore: remote zip for %s differs from local complete "
                    "track; leaving local intact (backup will refresh remote)",
                    stem)
            continue
        try:
            meta = extract_zip_track(zpath, stem, out_dir)
            state["tracks"][stem] = {
                "abc_sha256": meta.get("abc_sha256"),
                "source_wav_sha256": meta.get("source_wav_sha256"),
                "zip": zpath.name,
                "zip_bytes": zpath.stat().st_size,
                "zip_sha256": sha256_file(zpath),
                "uploaded_utc": utcnow(),
                "restored_utc": utcnow(),
            }
            stats["restored"] += 1
        except Exception as exc:  # noqa: BLE001
            stats["errors"] += 1
            log.error("restore: failed for %s: %s", stem, exc)

    save_state(state_path, state)
    log.info("restore: remote=%d restored=%d already_complete=%d errors=%d",
             stats["remote_zips"], stats["restored"],
             stats["already_complete"], stats["errors"])
    return stats


def _upload_run_files(out_dir: Path, prefix: str, gcs: GCS, state: dict,
                      state_path: Path, log: logging.Logger) -> None:
    for name in RUN_FILE_NAMES:
        src = out_dir / name
        if not src.is_file():
            continue
        try:
            digest = sha256_file(src)
        except OSError:
            continue
        if state["run_files"].get(name) == digest:
            continue
        remote = f"{prefix}/_run/{name}"
        gcs.cp(str(src), remote)
        state["run_files"][name] = digest
        save_state(state_path, state)
        log.info("uploaded %s (%d B)", remote, src.stat().st_size)


def _upload_index(prefix: str, zip_dir: Path, gcs: GCS, state: dict,
                  log: logging.Logger) -> None:
    tracks = state.get("tracks", {})
    index = {
        "tool": TOOL,
        "updated_utc": utcnow(),
        "prefix": prefix,
        "n_tracks": len(tracks),
        "tracks": {stem: tracks[stem] for stem in sorted(tracks)},
    }
    local = zip_dir / INDEX_NAME
    write_json_atomic(local, index)
    gcs.cp(str(local), f"{prefix}/{INDEX_NAME}")


def backup_once(out_dir: Path, zip_dir: Path, prefix: str, gcs: GCS,
                state_path: Path, state: dict, log: logging.Logger,
                *, run_files: bool = True) -> dict:
    """Upload every complete local track not yet recorded as uploaded."""
    prefix = prefix.rstrip("/")
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_dir.mkdir(parents=True, exist_ok=True)
    stats = {"complete": 0, "uploaded": 0, "skipped": 0, "failed": 0}

    entries = sorted(out_dir.iterdir(), key=lambda p: p.name)
    for tdir in entries:
        if not tdir.is_dir() or tdir.name.startswith("."):
            continue
        ok, _reason, meta = check_track(tdir)
        if not ok or meta is None:
            continue
        stats["complete"] += 1
        stem = tdir.name
        abc_sha = meta.get("abc_sha256")
        src_sha = meta.get("source_wav_sha256")
        entry = state["tracks"].get(stem, {})
        if (entry.get("uploaded_utc")
                and entry.get("abc_sha256") == abc_sha
                and entry.get("source_wav_sha256") == src_sha
                and entry.get("zip_sha256")):
            stats["skipped"] += 1
            continue
        zpath = zip_dir / f"{stem}.zip"
        remote = f"{prefix}/{zpath.name}"
        try:
            zip_sha, zip_bytes = build_zip(tdir, zpath)
            gcs.cp(str(zpath), remote)
            remote_size = gcs.object_size(remote)
            if remote_size is not None and remote_size != zip_bytes:
                raise GCSError(
                    f"size mismatch after upload: local={zip_bytes} "
                    f"remote={remote_size}")
            state["tracks"][stem] = {
                "abc_sha256": abc_sha,
                "source_wav_sha256": src_sha,
                "zip": zpath.name,
                "zip_bytes": zip_bytes,
                "zip_sha256": zip_sha,
                "uploaded_utc": utcnow(),
            }
            save_state(state_path, state)
            stats["uploaded"] += 1
            log.info("uploaded %s (%d B)", remote, zip_bytes)
        except Exception as exc:  # noqa: BLE001
            stats["failed"] += 1
            log.error("upload failed for %s: %s", stem, exc)

    if run_files:
        try:
            _upload_run_files(out_dir, prefix, gcs, state, state_path, log)
        except Exception as exc:  # noqa: BLE001
            stats["failed"] += 1
            log.error("run-file upload failed: %s", exc)

    try:
        _upload_index(prefix, zip_dir, gcs, state, log)
    except Exception as exc:  # noqa: BLE001
        stats["failed"] += 1
        log.error("index upload failed: %s", exc)

    log.info("backup pass: complete=%d uploaded=%d skipped=%d failed=%d",
             stats["complete"], stats["uploaded"], stats["skipped"],
             stats["failed"])
    return stats


def setup_logging(log_file: str | None, verbose: bool = False) -> logging.Logger:
    log = logging.getLogger("transcript_zip_backup")
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                            "%Y-%m-%d %H:%M:%S")
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    log.addHandler(stream)
    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(path, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
    if verbose:
        log.setLevel(logging.DEBUG)
    return log


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out-dir", required=True,
                   help="transcribe.py output root containing <stem>/ dirs")
    p.add_argument("--zip-dir", required=True,
                   help="local cache for <stem>.zip archives and state")
    p.add_argument("--dest", required=True,
                   help="GCS prefix, e.g. gs://bucket/TRANSCRIPTS/dataset")
    p.add_argument("--interval-minutes", type=float,
                   default=DEFAULT_INTERVAL_MINUTES,
                   help=f"minutes between daemon passes "
                        f"(default {DEFAULT_INTERVAL_MINUTES:g})")
    p.add_argument("--once", action="store_true",
                   help="run one backup pass and exit")
    p.add_argument("--restore-only", action="store_true",
                   help="restore missing/incomplete tracks from GCS and exit")
    p.add_argument("--gcs-cli", default="gcloud",
                   help="gcloud (default) or gsutil executable")
    p.add_argument("--log-file", default=None,
                   help="append log lines to this file too")
    p.add_argument("--lock-file", default=None,
                   help="flock file for daemon mode (prevents duplicates)")
    p.add_argument("--no-run-files", action="store_true",
                   help="do not upload _driver.log/_timings/manifest to _run/")
    p.add_argument("--verbose", action="store_true")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    log = setup_logging(args.log_file, args.verbose)
    if args.interval_minutes <= 0:
        log.error("--interval-minutes must be > 0")
        return 2
    out_dir = Path(args.out_dir).expanduser().resolve()
    zip_dir = Path(args.zip_dir).expanduser().resolve()
    prefix = args.dest.rstrip("/")
    gcs = GCS(args.gcs_cli)
    state_path = zip_dir / STATE_NAME

    if args.restore_only:
        try:
            stats = restore_from_gcs(prefix, out_dir, zip_dir, gcs, log)
        except Exception as exc:  # noqa: BLE001
            log.error("restore failed: %s", exc)
            return 1
        return 0 if stats.get("errors", 0) == 0 else 1

    if args.once:
        zip_dir.mkdir(parents=True, exist_ok=True)
        state = load_state(state_path)
        try:
            stats = backup_once(
                out_dir, zip_dir, prefix, gcs, state_path, state, log,
                run_files=not args.no_run_files)
        except Exception as exc:  # noqa: BLE001
            log.error("backup failed: %s", exc)
            return 1
        return 0 if stats.get("failed", 0) == 0 else 1

    lock_fh = None
    if args.lock_file:
        lock_path = Path(args.lock_file).expanduser().resolve()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fh = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.error("another backup daemon holds %s; exiting (code 4)",
                      lock_path)
            return 4
        lock_fh.seek(0)
        lock_fh.truncate()
        lock_fh.write(f"{os.getpid()}\n")
        lock_fh.flush()

    stop = False

    def _stop(_signum, _frame):  # noqa: ARG001
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("backup daemon start pid=%d interval=%g min dest=%s",
             os.getpid(), args.interval_minutes, prefix)
    zip_dir.mkdir(parents=True, exist_ok=True)
    state = load_state(state_path)
    while not stop:
        try:
            backup_once(
                out_dir, zip_dir, prefix, gcs, state_path, state, log,
                run_files=not args.no_run_files)
        except Exception as exc:  # noqa: BLE001
            log.error("backup pass failed: %s", exc)
        deadline = time.monotonic() + args.interval_minutes * 60.0
        while not stop and time.monotonic() < deadline:
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    log.info("backup daemon stop pid=%d", os.getpid())
    if lock_fh is not None:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        lock_fh.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
