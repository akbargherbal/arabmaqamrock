# Plan — transcribe `v3_arabmaqamrock_dataset.zip` with SheetSage2

**Status:** implementation in `plumbing/transcript_zip_backup.py` and
`plumbing/run_v3_transcription.py`; running detached on the T4 VM
**Date:** 2026-12-24
**Input:** `/content/v3_arabmaqamrock_dataset.zip`
**Dataset copy (for fresh VMs):** `gs://akbar-december-2024-backup/OSTRIS_Arabic_Suno_Finetuning/v3_arabmaqamrock_dataset.zip`
**Output (durable):** `gs://akbar-december-2024-backup/TRANSCRIPTS/v3_arabmaqamrock_dataset/`
**Local output:** `/content/arabmaqamrock/out/v3_arabmaqamrock_transcripts/`

## Bottom line

- **438 tracks** (438 `.mp3` + 438 `.txt`; all stems ASCII and unique; four
  maqams: Ajam 118, Nahawand 112, Hijaz 107, Kurd 101).
- One `--full` SheetSage2 score per track (Vocal + Ins staves + chord symbols),
  matching `transcribe.py`'s normal output layout.
- **Resume is per track:** finished track output directories are restored from
  GCS before the driver starts; `transcribe.py` then skips them using its
  source/ABC hash guard (`meta.json` → `source_wav_sha256` + `abc_sha256`).
- **Backup is per track and zipped:** every complete track directory is packed
  as `<stem>.zip` and uploaded to
  `gs://akbar-december-2024-backup/TRANSCRIPTS/v3_arabmaqamrock_dataset/<stem>.zip`
  by a sidecar that runs every **5 minutes** (and once immediately at start).
- A new VM only needs the repo + GCS credentials: the launcher re-fetches the
  dataset zip if `/content/v3_arabmaqamrock_dataset.zip` is absent, restores
  every remote track zip, and resumes. Tracks already on GCS are never
  retranscribed.

## Storage layout

Local (ignored by git, under `work/`, `out/`, `logs/`):

```
work/v3_arabmaqamrock_dataset/
  audio/                         extracted 438 mp3 + 438 txt (fixed path)
  transcript_zips/<stem>.zip    local zip cache + restore cache
  transcript_zips/.backup_state.json
  supervisor.pid, supervisor.lock
out/v3_arabmaqamrock_transcripts/
  <stem>/score.abc, *.mid, *.lab, events.*, notation/, meta.json
  _driver.log, _timings.csv, transcribe_manifest.json
  _run_status.json               supervisor heartbeat / completion state
logs/v3_transcribe/
  supervisor.log, backup.log, transcribe.stdout.log
```

GCS (`PREFIX` = `gs://akbar-december-2024-backup/TRANSCRIPTS/v3_arabmaqamrock_dataset/`):

```
<stem>.zip                       complete track dir, one per finished track
_index.json                      uploaded-track index + zip/source/ABC hashes
_run/_driver.log
_run/_timings.csv
_run/transcribe_manifest.json
_run/_run_status.json
```

The dataset zip is already mirrored at
`gs://akbar-december-2024-backup/OSTRIS_Arabic_Suno_Finetuning/v3_arabmaqamrock_dataset.zip`
with a `.sha256` sidecar (`5b5624ee…`), so a fresh VM can rebuild the source
without touching the original copy.

## Execution

1. **Environment (once per VM).**
   `./plumbing/setup_transcribe.sh --cuda --warm --doctor` builds the isolated
   Python 3.11 venv with `torch==2.8.0+cu126` and `transformers==4.45.2`, and
   warms `m-a-p/SheetSage2` + `m-a-p/MERT-v2-FullSong`. T4 uses `dtype=auto`
   which falls back to fp32 (Turing emulates bf16).
2. **Prepare.** Verify the local dataset zip (or download from GCS), extract
   atomically to `work/.../audio/`, record a marker so restarts skip raw
   extraction.
3. **Restore.** `gcloud storage rsync` down the remote prefix and extract every
   remote `<stem>.zip` whose local track is absent/incomplete. Each zip is
   validated (safe paths, `meta.json` status `ok`, ABC sha256 matches) before it
   replaces a local track dir.
4. **Smoke.** Run `./transcribe.sh work/.../audio --limit 1 --out-dir ... --full
   --device cuda` and verify the score/meta plus GPU timing before the batch.
5. **Detached supervisor.** Launches `transcribe.py` on the whole audio dir and
   a 5-minute backup sidecar. `transcribe.py` loads the model once, loops
   alphabetically, writes `meta.json` per track only after verifying the source
   hash and ABC; the sidecar zips and uploads complete tracks, plus run-level
   logs/status. Both processes live in a new session (`start_new_session`), so
   closing the browser/SSH session does not stop them.
6. **Retry / failure policy.** `transcribe.py` catches per-track errors and
   continues. Failed tracks get one automatic second pass; a process crash
   restarts the driver (up to 5 times), and all completed work resumes from
   local + GCS zips. If tracks still fail, the supervisor stops with a manifest
   listing them for inspection instead of looping forever.
7. **Finish.** Final synchronous backup pass uploads the remaining zips,
   `_run/transcribe_manifest.json`, `_timings.csv`, `_driver.log` and status.

## Resume runbook (new VM)

```bash
cd /content/arabmaqamrock
# venv is VM-local; rebuild only if .venv-sheetsage2 is missing:
./plumbing/setup_transcribe.sh --cuda --warm
python3 plumbing/run_v3_transcription.py --detach
python3 plumbing/run_v3_transcription.py --status
```

`--detach` is idempotent: a lock prevents a second supervisor from running; if
the dataset zip is missing locally it downloads it from GCS, verifies the
sha256, extracts, restores all remote track zips, and starts the driver +
backup sidecar detached.

## Guardrails

- Never `--force` on resume: that would retranscribe and overwrite finished
  tracks. The normal skip path is hash-verified.
- Only `meta.json.status == "ok"` tracks are zipped; partial/failed tracks are
  left for the driver to retry.
- GCS uploads are append/overwrite of the completed track zip; no remote file
  is deleted, including older versions replaced on retry.
- One backup daemon at a time (flock on `work/.../backup.lock`); one supervisor
  at a time (flock on `work/.../supervisor.lock`).
- T4 is 15 GB VRAM / 12 GB system RAM; run sequentially and keep the repo's
  default `--threads 4`. Long tracks are covered by a per-track timeout
  (default 1800 s) so one bad decode cannot wedge the batch.
- Verified units of work are the `<stem>.zip` objects + `_index.json` in GCS;
  done means every mp3 has a valid `ok` meta and a remote zip (or a failure
  listed in the final manifest).
