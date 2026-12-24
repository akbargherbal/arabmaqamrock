#!/usr/bin/env python3
"""Repair the two deterministic SheetSage2 ABC-export edge failures.

Known failure classes handled (only when the recorded ``result.json`` error
matches the expected exporter guard):

* a duplicated final beat ID in one downbeat span (e.g. ``[1, 2, 3, 4, 4]``):
  relabel the duplicated beat as the next beat, producing one inferred 5/4 bar
  while preserving every decoded beat event;
* a terminal chord/note fragment at EOF shorter than the final ABC subbeat:
  merge it into the preceding same-value chord/note when contiguous.

The model outputs, raw LAB/MIDI/event files, and all completed tracks are left
untouched.  Only derived notation inputs, ``score.abc``, playback metadata, and
the track's ``meta.json``/``result.json`` are refreshed, then the track is
verified with the same completeness check used by zip backup/restore.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import pretty_midi

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = ROOT / "out" / "v3_arabmaqamrock_transcripts"
DEFAULT_BACKUP_DIR = ROOT / "work" / "v3_arabmaqamrock_dataset" / "no_abc_repair_backup"
REVISION = "b83c3d79a6d98bcffaf8f9ed112c90aa887887bc"
DEFAULT_MODULE_DIR = (
    ROOT / ".cache" / "hf_modules" / "transformers_modules"
    / "m-a-p" / "SheetSage2" / REVISION
)

sys.path.insert(0, str(ROOT))
from plumbing.transcript_zip_backup import check_track  # noqa: E402


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def atomic_write_json(path: Path, data: dict) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def write_rows(path: Path, rows: list[list[str]]) -> None:
    atomic_write_text(
        path,
        "".join("\t".join(str(value) for value in row) + "\n" for row in rows),
    )


def read_rows(path: Path) -> list[list[str]]:
    return [
        line.split("\t")
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def load_module(module_dir: Path):
    if not (module_dir / "__init__.py").is_file():
        raise SystemExit(f"SheetSage2 cache module not found: {module_dir}")
    name = "sheetsage2_cache_repair"
    spec = importlib.util.spec_from_file_location(
        name,
        module_dir / "__init__.py",
        submodule_search_locations=[str(module_dir)],
    )
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load SheetSage2 cache module: {module_dir}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    from sheetsage2_cache_repair.midi_sheetsage2 import export_playback, midi_bytes
    from sheetsage2_cache_repair.notation_sheetsage2 import generate_abc_from_data
    return generate_abc_from_data, export_playback, midi_bytes


def repair_one(tdir: Path, generate_abc_from_data, export_playback, midi_bytes,
               *, backup_dir: Path | None, apply: bool) -> dict:
    result_path = tdir / "result.json"
    meta_path = tdir / "meta.json"
    if not result_path.is_file() or not meta_path.is_file():
        raise RuntimeError(f"{tdir.name}: missing result.json or meta.json")
    result = read_json(result_path)
    error = result.get("abc_error")
    if not error:
        return {"stem": tdir.name, "action": "skip", "reason": "no abc_error"}
    if read_json(meta_path).get("status") == "ok":
        return {"stem": tdir.name, "action": "skip", "reason": "already ok"}

    notation_dir = tdir / "notation"
    beats_path = notation_dir / "song_beats.txt"
    chords_path = notation_dir / "song_chords.txt"
    keys_path = notation_dir / "song_keys.txt"
    structures_path = notation_dir / "song_structures.txt"
    midi_path = notation_dir / "song_melody.mid"

    beats = read_rows(beats_path)
    chords = read_rows(chords_path)
    keys = read_rows(keys_path)
    structures = read_rows(structures_path)
    midi = pretty_midi.PrettyMIDI(str(midi_path))
    original_beats = [row[:] for row in beats]
    original_chords = [row[:] for row in chords]
    midi_changed = False

    repairs: list[str] = []

    if "non-consecutive beat IDs" in error:
        ids = [int(row[1]) for row in beats]
        downbeats = [i for i, value in enumerate(ids) if value == 1]
        fixed = False
        for k, start in enumerate(downbeats):
            end = downbeats[k + 1] if k + 1 < len(downbeats) else len(beats) - 1
            span = ids[start:end]
            if (len(span) >= 3
                    and span[:-1] == list(range(1, len(span)))
                    and span[-1] == span[-2]):
                old_id = span[-1]
                new_id = old_id + 1
                beats[end - 1][1] = str(new_id)
                repairs.append(
                    f"repaired duplicate beat ID {old_id} in measure {k} "
                    f"(beat at {float(beats[end - 1][0]):.3f}s): "
                    f"relabeled final beat as {new_id}, inferring one "
                    f"{new_id}/{beats[end - 1][3]} bar"
                )
                fixed = True
                break
        if not fixed:
            raise RuntimeError(f"{tdir.name}: unsupported beat-grid error: {error}")

    last_grid_t = float(beats[-1][0])
    prev_grid_t = float(beats[-2][0])
    subbeat = (last_grid_t - prev_grid_t) / 4.0

    if "shorter than the ABC subbeat grid" in error:
        if len(chords) < 2:
            raise RuntimeError(f"{tdir.name}: too few chord rows to repair")
        previous, terminal = chords[-2], chords[-1]
        duration = float(terminal[1]) - float(terminal[0])
        contiguous = abs(float(terminal[0]) - prev_grid_t) <= 1e-3
        if not (terminal[2] == previous[2] and duration < subbeat and contiguous):
            raise RuntimeError(
                f"{tdir.name}: unsupported chord tail repair: "
                f"label={terminal[2]} previous={previous[2]} "
                f"duration={duration:.6f}s subbeat={subbeat:.6f}s"
            )
        previous[1] = str(last_grid_t)
        chords = chords[:-1]
        repairs.append(
            f"merged terminal {duration:.4f}s chord fragment {terminal[2]!r} "
            f"at {float(terminal[0]):.3f}s into the preceding row and extended "
            f"it to the final grid boundary {last_grid_t:.4f}s "
            f"(final subbeat={subbeat:.4f}s)"
        )

    if "cannot be represented on the decoded subbeat grid" in error:
        fixed = False
        for instrument in midi.instruments:
            ordered = sorted(
                instrument.notes,
                key=lambda note: (note.start, note.end, note.pitch),
            )
            if len(ordered) < 2:
                continue
            previous, terminal = ordered[-2], ordered[-1]
            duration = terminal.end - terminal.start
            if (abs(previous.end - terminal.start) <= 1e-3
                    and previous.pitch == terminal.pitch
                    and duration < subbeat
                    and terminal.start >= prev_grid_t - 1e-3
                    and terminal.end <= last_grid_t + 1e-3):
                previous.end = terminal.end
                instrument.notes.remove(terminal)
                midi_changed = True
                repairs.append(
                    f"merged terminal {duration:.4f}s {instrument.name} note "
                    f"pitch={terminal.pitch} at {terminal.start:.3f}s into the "
                    f"preceding same-pitch note (final subbeat={subbeat:.4f}s)"
                )
                fixed = True
                break
        if not fixed:
            raise RuntimeError(f"{tdir.name}: unsupported melody-tail error: {error}")

    if not repairs:
        raise RuntimeError(f"{tdir.name}: no repair matched error: {error}")

    abc_text, score = generate_abc_from_data(
        midi, beats, chords, keys, structures,
        meter_conflict="infer", melody_only=False,
    )
    if not abc_text or "\nK:" not in abc_text:
        raise RuntimeError(f"{tdir.name}: regenerated ABC failed basic check")

    summary = {
        "stem": tdir.name,
        "action": "would-repair" if not apply else "repaired",
        "original_error": error,
        "repairs": repairs,
        "abc_measures": len(score.measures),
        "abc_bytes": len(abc_text.encode("utf-8")),
        "diagnostics": list(score.diagnostics),
    }
    if not apply:
        return summary

    if backup_dir is not None:
        backup_target = backup_dir / tdir.name
        if not backup_target.exists():
            backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.copytree(tdir, backup_target)

    if beats != original_beats:
        write_rows(beats_path, beats)
    if chords != original_chords:
        write_rows(chords_path, chords)
    if midi_changed:
        atomic_write_bytes(midi_path, midi_bytes(midi))

    abc_bytes = abc_text.encode("utf-8")
    abc_sha256 = hashlib.sha256(abc_bytes).hexdigest()
    atomic_write_bytes(tdir / "score.abc", abc_bytes)

    playback = export_playback(tdir, score, float(result["duration_seconds"]))
    diagnostics = list(result.get("diagnostics") or [])
    diagnostics.extend(repairs)
    diagnostics.extend(score.diagnostics)
    diagnostics.extend(playback.get("warnings") or [])
    result["abc_measures"] = len(score.measures)
    result["abc_error"] = None
    result["diagnostics"] = diagnostics
    atomic_write_json(result_path, result)

    meta = read_json(meta_path)
    meta["created_utc"] = utcnow()
    meta["status"] = "ok"
    meta["abc"] = "score.abc"
    meta["abc_sha256"] = abc_sha256
    meta["abc_bytes"] = len(abc_bytes)
    meta.pop("error", None)
    atomic_write_json(meta_path, meta)

    ok, reason, _ = check_track(tdir)
    if not ok:
        raise RuntimeError(f"{tdir.name}: repaired track failed check: {reason}")
    summary["abc_sha256"] = abc_sha256
    summary["verified"] = True
    return summary


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--module-dir", type=Path, default=DEFAULT_MODULE_DIR)
    parser.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_DIR)
    parser.add_argument("--stems", nargs="*", help="optional stems to repair")
    parser.add_argument("--apply", action="store_true",
                        help="write repairs; otherwise dry-run only")
    parser.add_argument("--report", type=Path,
                        help="write JSON repair report")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    generate_abc_from_data, export_playback, midi_bytes = load_module(
        args.module_dir.resolve()
    )
    out_dir = args.out_dir.resolve()
    wanted = set(args.stems or [])
    candidates = []
    for tdir in sorted(out_dir.iterdir(), key=lambda path: path.name):
        if not tdir.is_dir() or tdir.name.startswith("."):
            continue
        if wanted and tdir.name not in wanted:
            continue
        candidates.append(tdir)

    report = []
    errors = 0
    for tdir in candidates:
        try:
            entry = repair_one(
                tdir,
                generate_abc_from_data,
                export_playback,
                midi_bytes,
                backup_dir=args.backup_dir.resolve() if args.apply else None,
                apply=args.apply,
            )
        except Exception as exc:  # noqa: BLE001
            errors += 1
            entry = {
                "stem": tdir.name,
                "action": "error",
                "error": f"{type(exc).__name__}: {exc}",
            }
            print(f"[ERROR] {tdir.name}: {entry['error']}", file=sys.stderr)
        report.append(entry)
        if entry.get("action") in {"would-repair", "repaired"}:
            print(f"[{entry['action']}] {tdir.name}")
            for note in entry["repairs"]:
                print(f"  - {note}")
            print(f"  ABC: {entry['abc_measures']} measures, {entry['abc_bytes']} B")
            if entry.get("verified"):
                print(f"  verified ok, sha256={entry['abc_sha256']}")
        elif entry.get("action") == "skip":
            print(f"[skip] {tdir.name}: {entry['reason']}")

    payload = {
        "tool": "repair-no-abc/1",
        "updated_utc": utcnow(),
        "out_dir": str(out_dir),
        "apply": bool(args.apply),
        "n_entries": len(report),
        "n_errors": errors,
        "entries": report,
    }
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(args.report, payload)
    print(f"done: entries={len(report)} errors={errors}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
