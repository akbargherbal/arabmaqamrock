#!/usr/bin/env python3
"""Run the resumable SheetSage2 transcription of the v3 ArabMaqamRock dataset.

Flow (idempotent on any VM):

1. verify/download ``v3_arabmaqamrock_dataset.zip`` from GCS (or use the local
   copy at ``/content/v3_arabmaqamrock_dataset.zip``), extract atomically into
   a fixed work directory;
2. restore completed per-track ``<stem>.zip`` archives from GCS so
   ``transcribe.py`` skips them via its source/ABC hash guard;
3. run ``transcribe.py --full --device cuda`` on the audio directory while a
   sidecar uploads every completed track as ``<stem>.zip`` every 5 minutes;
4. retry a failed pass once, and do a final synchronous backup when done.

Usage:
    python3 plumbing/run_v3_transcription.py --prepare-only
    python3 plumbing/run_v3_transcription.py --detach
    python3 plumbing/run_v3_transcription.py --status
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
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import transcript_zip_backup as tzb  # noqa: E402

TOOL = "v3-transcribe-supervisor/1"
DATASET_URI = (
    "gs://akbar-december-2024-backup/OSTRIS_Arabic_Suno_Finetuning/"
    "v3_arabmaqamrock_dataset.zip"
)
DATASET_SHA_URI = DATASET_URI + ".sha256"
DEFAULT_LOCAL_ZIP = Path("/content/v3_arabmaqamrock_dataset.zip")
DEFAULT_DEST = (
    "gs://akbar-december-2024-backup/TRANSCRIPTS/v3_arabmaqamrock_dataset"
)
WORK = REPO_ROOT / "work" / "v3_arabmaqamrock_dataset"
AUDIO_DIR = WORK / "audio"
ZIP_DIR = WORK / "transcript_zips"
OUT_DIR = REPO_ROOT / "out" / "v3_arabmaqamrock_transcripts"
LOG_DIR = REPO_ROOT / "logs" / "v3_transcribe"
BACKUP_SCRIPT = Path(__file__).resolve().parent / "transcript_zip_backup.py"
VENV_PY = REPO_ROOT / ".venv-sheetsage2" / "bin" / "python"


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def setup_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("v3_transcription")
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                            "%Y-%m-%d %H:%M:%S")
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(fmt)
    log.addHandler(handler)
    return log


def write_status(payload: dict) -> None:
    data = {"tool": TOOL, "updated_utc": utcnow(), **payload}
    tzb.write_json_atomic(OUT_DIR / "_run_status.json", data)


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def count_complete_tracks(out_dir: Path) -> int:
    if not out_dir.is_dir():
        return 0
    n = 0
    for tdir in out_dir.iterdir():
        if tdir.is_dir() and not tdir.name.startswith("."):
            ok, _reason, _meta = tzb.check_track(tdir)
            if ok:
                n += 1
    return n


def fetch_expected_dataset_sha(gcs: tzb.GCS, log: logging.Logger) -> str | None:
    try:
        text = gcs.cat(DATASET_SHA_URI).strip()
        token = text.split()[0] if text else ""
        if len(token) == 64 and all(c in "0123456789abcdef" for c in token.lower()):
            return token.lower()
        log.warning("unexpected .sha256 content: %r", text[:120])
    except Exception as exc:  # noqa: BLE001
        log.warning("could not fetch dataset .sha256 from GCS: %s", exc)
    return None


def prepare_dataset(gcs: tzb.GCS, local_zip_arg: str | None,
                    log: logging.Logger) -> Path:
    """Ensure the dataset zip is present/valid and extracted to AUDIO_DIR."""
    WORK.mkdir(parents=True, exist_ok=True)
    expected_sha = fetch_expected_dataset_sha(gcs, log)
    candidates = []
    if local_zip_arg:
        candidates.append(Path(local_zip_arg).expanduser())
    else:
        candidates.append(DEFAULT_LOCAL_ZIP)
        candidates.append(WORK / "v3_arabmaqamrock_dataset.zip")

    chosen: Path | None = None
    for cand in candidates:
        if cand.is_file():
            digest = tzb.sha256_file(cand)
            if expected_sha is None or digest == expected_sha:
                chosen = cand
                log.info("dataset zip: using %s (sha256 %s)", cand, digest[:12])
                break
            log.warning("dataset zip %s has sha256 %s != expected %s",
                        cand, digest[:12], expected_sha[:12])

    if chosen is None:
        chosen = WORK / "v3_arabmaqamrock_dataset.zip"
        chosen.parent.mkdir(parents=True, exist_ok=True)
        tmp = chosen.with_name(chosen.name + f".tmp.{os.getpid()}")
        log.info("dataset zip: downloading %s -> %s", DATASET_URI, chosen)
        started = time.monotonic()
        try:
            gcs.cp(DATASET_URI, str(tmp), timeout=3600)
            digest = tzb.sha256_file(tmp)
            if expected_sha is not None and digest != expected_sha:
                raise RuntimeError(
                    f"downloaded dataset sha256 {digest} != expected {expected_sha}")
            os.replace(tmp, chosen)
        finally:
            if tmp.exists():
                tmp.unlink()
        log.info("dataset zip: downloaded in %.1fs (sha256 %s)",
                 time.monotonic() - started, digest[:12])
    else:
        digest = tzb.sha256_file(chosen)

    marker_path = WORK / ".extract_state.json"
    marker = read_json(marker_path)
    if (marker is not None
            and marker.get("zip_sha256") == digest
            and AUDIO_DIR.is_dir()):
        n_mp3 = sum(1 for p in AUDIO_DIR.iterdir()
                    if p.is_file() and p.suffix.lower() == ".mp3")
        if n_mp3 == marker.get("n_mp3", -1):
            log.info("dataset extraction: already complete (%d mp3 in %s)",
                     n_mp3, AUDIO_DIR)
            return chosen

    tmpdir = WORK / f".extract-tmp-{os.getpid()}"
    if tmpdir.exists():
        shutil.rmtree(tmpdir)
    tmpdir.mkdir(parents=True)
    log.info("dataset extraction: unpacking %s -> %s", chosen, AUDIO_DIR)
    started = time.monotonic()
    try:
        with zipfile.ZipFile(chosen, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                name = info.filename
                if name.startswith("/") or ".." in name.split("/") or "\\" in name:
                    raise RuntimeError(f"unsafe zip path: {name!r}")
                zf.extract(info, tmpdir)
        n_mp3 = sum(1 for p in tmpdir.iterdir()
                    if p.is_file() and p.suffix.lower() == ".mp3")
        if n_mp3 == 0:
            raise RuntimeError("dataset zip produced no mp3 files")
        if AUDIO_DIR.exists():
            shutil.rmtree(AUDIO_DIR)
        os.replace(tmpdir, AUDIO_DIR)
        tzb.write_json_atomic(marker_path, {
            "zip_sha256": digest,
            "n_mp3": n_mp3,
            "extracted_utc": utcnow(),
            "source_zip": str(chosen),
        })
        log.info("dataset extraction: extracted %d mp3 in %.1fs",
                 n_mp3, time.monotonic() - started)
    finally:
        if tmpdir.exists():
            shutil.rmtree(tmpdir, ignore_errors=True)
    return chosen


def restore(args: argparse.Namespace, log: logging.Logger) -> None:
    gcs = tzb.GCS(args.gcs_cli)
    stats = tzb.restore_from_gcs(args.dest, OUT_DIR, ZIP_DIR, gcs, log)
    if stats.get("errors", 0):
        log.warning("restore completed with %d error(s); continuing",
                    stats["errors"])


def is_lock_held(lock_path: Path) -> bool:
    if not lock_path.is_file():
        return False
    with open(lock_path, "a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return False


def file_digest(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        return tzb.sha256_file(path)
    except OSError:
        return None


def run_supervisor(args: argparse.Namespace) -> int:
    log = setup_logging()
    WORK.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if not VENV_PY.is_file():
        log.error("missing %s; run ./plumbing/setup_transcribe.sh --cuda first",
                  VENV_PY)
        write_status({"state": "failed",
                      "last_error": "transcribe venv missing"})
        return 1

    lock_path = WORK / "supervisor.lock"
    lock_fh = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.error("another supervisor is already running (lock %s); exiting",
                  lock_path)
        return 0
    lock_fh.seek(0)
    lock_fh.truncate()
    lock_fh.write(f"{os.getpid()}\n")
    lock_fh.flush()
    pid_path = WORK / "supervisor.pid"
    pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    gcs = tzb.GCS(args.gcs_cli)
    backup_proc: subprocess.Popen | None = None
    child: subprocess.Popen | None = None
    stop_requested = False

    def _on_signal(_signum, _frame):  # noqa: ARG001
        nonlocal stop_requested
        stop_requested = True
        if child is not None and child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    final_state = "failed"
    final_counts = {"n_ok": 0, "n_failed": 0}
    try:
        log.info("supervisor start pid=%d out=%s dest=%s",
                 os.getpid(), OUT_DIR, args.dest)
        write_status({
            "state": "preparing", "pid": os.getpid(), "out_dir": str(OUT_DIR),
            "dest": args.dest,
        })
        prepare_dataset(gcs, args.dataset_zip, log)
        write_status({
            "state": "restoring", "pid": os.getpid(), "out_dir": str(OUT_DIR),
            "dest": args.dest,
        })
        restore(args, log)

        # Start the 5-minute backup sidecar (first pass runs immediately).
        backup_log = LOG_DIR / "backup.log"
        backup_cmd = [
            sys.executable, str(BACKUP_SCRIPT),
            "--out-dir", str(OUT_DIR),
            "--zip-dir", str(ZIP_DIR),
            "--dest", args.dest,
            "--interval-minutes", str(args.interval_minutes),
            "--gcs-cli", args.gcs_cli,
            "--log-file", str(backup_log),
            "--lock-file", str(WORK / "backup.lock"),
        ]
        if args.verbose:
            backup_cmd.append("--verbose")
        log.info("starting backup sidecar: %s", " ".join(backup_cmd))
        backup_proc = subprocess.Popen(
            backup_cmd, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True)
        time.sleep(2.0)
        if backup_proc.poll() is not None:
            log.error("backup sidecar exited early rc=%s; see %s",
                      backup_proc.returncode, backup_log)

        manifest_path = OUT_DIR / "transcribe_manifest.json"
        pass_no = 0
        crashes = 0
        while not stop_requested:
            pass_no += 1
            before = file_digest(manifest_path)
            write_status({
                "state": "running", "pid": os.getpid(), "pass": pass_no,
                "max_passes": args.max_passes, "out_dir": str(OUT_DIR),
                "dest": args.dest, **final_counts,
            })
            cmd = [
                str(VENV_PY), str(REPO_ROOT / "transcribe.py"),
                str(AUDIO_DIR),
                "--out-dir", str(OUT_DIR),
                "--device", args.device,
                "--dtype", args.dtype,
                "--full",
                "--threads", str(args.threads),
                "--per-track-timeout", str(args.per_track_timeout),
                "--on-collision", "error",
                "--verbose",
            ]
            log.info("transcribe pass %d/%d: %s",
                     pass_no, args.max_passes, " ".join(cmd))
            started = time.monotonic()
            with open(LOG_DIR / "transcribe.stdout.log", "a",
                      encoding="utf-8") as out_fh:
                child = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=out_fh,
                    stderr=subprocess.STDOUT, close_fds=True)
                rc = child.wait()
                child = None
            elapsed = time.monotonic() - started
            if stop_requested:
                log.info("stop requested; exiting after pass %d", pass_no)
                break

            after = file_digest(manifest_path)
            fresh = after is not None and after != before
            if fresh:
                data = read_json(manifest_path) or {}
                n_ok = int(data.get("n_ok", 0))
                n_failed = int(data.get("n_failed", 0))
                final_counts = {"n_ok": n_ok, "n_failed": n_failed}
                log.info(
                    "pass %d done rc=%d in %.1fs: n_ok=%d n_failed=%d",
                    pass_no, rc, elapsed, n_ok, n_failed)
                if rc == 0 and n_failed == 0:
                    final_state = "done"
                    break
                if pass_no < args.max_passes:
                    log.info("retrying failed tracks in pass %d", pass_no + 1)
                    time.sleep(5.0)
                    continue
                final_state = "done-with-failures"
                log.warning("stopping after %d pass(es) with %d failed track(s)",
                            pass_no, n_failed)
                break

            crashes += 1
            log.error("transcribe exited rc=%d in %.1fs without updating "
                      "manifest (crash %d/%d)",
                      rc, elapsed, crashes, args.max_crash_restarts)
            if crashes > args.max_crash_restarts:
                final_state = "failed"
                log.error("too many crashes; stopping")
                break
            deadline = time.monotonic() + 30.0
            while not stop_requested and time.monotonic() < deadline:
                time.sleep(1.0)
        if stop_requested and final_state == "failed":
            final_state = "stopped"
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
        if backup_proc is not None and backup_proc.poll() is None:
            backup_proc.terminate()
            try:
                backup_proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                backup_proc.kill()
                backup_proc.wait(timeout=10)

        final_counts = {
            "n_ok": count_complete_tracks(OUT_DIR),
            "n_failed": 0,
        }
        manifest = read_json(OUT_DIR / "transcribe_manifest.json") or {}
        if "n_failed" in manifest:
            final_counts["n_failed"] = int(manifest.get("n_failed", 0))
            final_counts["n_ok"] = int(manifest.get("n_ok", final_counts["n_ok"]))
        write_status({
            "state": final_state, "pid": os.getpid(),
            "out_dir": str(OUT_DIR), "dest": args.dest,
            "finished_utc": utcnow(),
            **final_counts,
        })
        # Final synchronous backup (retries transient CLI failures).
        final_rc = 1
        for attempt in range(1, 4):
            cmd = [
                sys.executable, str(BACKUP_SCRIPT),
                "--out-dir", str(OUT_DIR),
                "--zip-dir", str(ZIP_DIR),
                "--dest", args.dest,
                "--gcs-cli", args.gcs_cli,
                "--log-file", str(LOG_DIR / "backup.log"),
                "--once",
            ]
            log.info("final backup pass (attempt %d/3)", attempt)
            res = subprocess.run(cmd, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            final_rc = res.returncode
            if final_rc == 0:
                break
            time.sleep(5.0 * attempt)
        if final_rc != 0:
            log.error("final backup pass failed rc=%d", final_rc)
            if final_state == "done":
                final_state = "done-backup-failed"
            write_status({
                "state": final_state, "pid": os.getpid(),
                "out_dir": str(OUT_DIR), "dest": args.dest,
                "finished_utc": utcnow(),
                "backup_final_rc": final_rc,
                **final_counts,
            })
        log.info("supervisor stop pid=%d state=%s ok=%d failed=%d",
                 os.getpid(), final_state,
                 final_counts["n_ok"], final_counts["n_failed"])
        try:
            pid_path.unlink()
        except OSError:
            pass
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        lock_fh.close()
    return 0 if final_state == "done" else 1


def print_status() -> int:
    status = read_json(OUT_DIR / "_run_status.json")
    state = read_json(ZIP_DIR / tzb.STATE_NAME) or {}
    backup_daemon = is_lock_held(WORK / "backup.lock")
    supervisor = is_lock_held(WORK / "supervisor.lock")
    payload = {
        "supervisor_running": supervisor,
        "backup_daemon_running": backup_daemon,
        "local_complete_tracks": count_complete_tracks(OUT_DIR),
        "local_zip_cache": len(list(ZIP_DIR.glob("*.zip")))
        if ZIP_DIR.is_dir() else 0,
        "state_tracks": len(state.get("tracks", {})),
        "run_status": status,
        "paths": {
            "audio_dir": str(AUDIO_DIR),
            "out_dir": str(OUT_DIR),
            "zip_dir": str(ZIP_DIR),
            "log_dir": str(LOG_DIR),
        },
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def launch_detached(args: argparse.Namespace) -> int:
    if is_lock_held(WORK / "supervisor.lock"):
        print("supervisor already running; use --status", file=sys.stderr)
        return 0
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    WORK.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "supervisor.log"
    cmd = [
        sys.executable, str(Path(__file__).resolve()),
        "--dest", args.dest,
        "--gcs-cli", args.gcs_cli,
        "--interval-minutes", str(args.interval_minutes),
        "--threads", str(args.threads),
        "--device", args.device,
        "--dtype", args.dtype,
        "--per-track-timeout", str(args.per_track_timeout),
        "--max-passes", str(args.max_passes),
        "--max-crash-restarts", str(args.max_crash_restarts),
    ]
    if args.dataset_zip:
        cmd += ["--dataset-zip", args.dataset_zip]
    if args.verbose:
        cmd.append("--verbose")
    with open(log_path, "a", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=log_fh,
            stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
    (WORK / "supervisor.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
    print(f"started detached supervisor pid={proc.pid}")
    print(f"log: {log_path}")
    print(f"backup log: {LOG_DIR / 'backup.log'}")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dest", default=DEFAULT_DEST,
                   help=f"GCS transcript prefix (default {DEFAULT_DEST})")
    p.add_argument("--dataset-zip", default=None,
                   help="local dataset zip path (default: /content copy if "
                        "present, else work/ copy or download from GCS)")
    p.add_argument("--gcs-cli", default="gcloud")
    p.add_argument("--interval-minutes", type=float, default=5.0,
                   help="backup interval in minutes (default 5)")
    p.add_argument("--threads", type=int,
                   default=min(4, os.cpu_count() or 1))
    p.add_argument("--device", choices=["auto", "cuda", "cpu"], default="cuda")
    p.add_argument("--dtype", choices=["auto", "bf16", "fp32"], default="auto")
    p.add_argument("--per-track-timeout", type=float, default=1800.0,
                   help="best-effort per-track timeout in seconds (default 1800)")
    p.add_argument("--max-passes", type=int, default=2,
                   help="transcribe passes incl. one retry of failed tracks")
    p.add_argument("--max-crash-restarts", type=int, default=5)
    p.add_argument("--prepare-only", action="store_true",
                   help="prepare/restore local state, do not transcribe")
    p.add_argument("--detach", action="store_true",
                   help="start the supervisor in a new detached session")
    p.add_argument("--status", action="store_true",
                   help="print local/GCS-safe status summary without network")
    p.add_argument("--verbose", action="store_true")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.interval_minutes <= 0:
        print("--interval-minutes must be > 0", file=sys.stderr)
        return 2
    if args.max_passes < 1:
        print("--max-passes must be >= 1", file=sys.stderr)
        return 2
    if args.status:
        return print_status()
    if args.detach:
        return launch_detached(args)
    if args.prepare_only:
        log = setup_logging()
        gcs = tzb.GCS(args.gcs_cli)
        prepare_dataset(gcs, args.dataset_zip, log)
        restore(args, log)
        log.info("prepare-only complete: complete_tracks=%d",
                 count_complete_tracks(OUT_DIR))
        return 0
    return run_supervisor(args)


if __name__ == "__main__":
    raise SystemExit(main())
