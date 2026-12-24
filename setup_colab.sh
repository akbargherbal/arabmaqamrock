#!/usr/bin/env bash
#
# Fresh Colab VM -> ready to generate, in one command.
#
#   ./setup_colab.sh
#   ./setup_colab.sh --verify            # re-hash cached LoRAs too (default: only fresh)
#   ./setup_colab.sh --with-transcribe   # also build the optional CPU transcription env
#
# Does, in order:
#   1. sanity-check tooling (nvidia-smi, gcloud/gsutil auth, hf, python3) and
#      install GNU time if absent (run_one.sh wraps the binary in /usr/bin/time)
#   2. stage the prebuilt audiocpp_cli for this GPU's arch (./plumbing/fetch_binary.sh)
#   3. download the YuE2 GGUF model from Hugging Face, then stage the LoRA sets
#      declared in plumbing/loras.manifest (today: the blend a0.15 pair and the
#      own Arabic-instrumental pair). The scales, guidance and cot settings are
#      in docs/generation-defaults.md. Opt-in sets live in that manifest — flip
#      a row to `on`, or stage one ad hoc with
#      ./plumbing/fetch_loras.sh --only <set>.
#   4. start the GCS backup sidecar (detached; MP3 trials + transcript archives)
#
# Idempotent: re-running skips what is already present. Nothing here needs a build
# unless the prebuilt is missing (then fetch_binary.sh falls back to a source build).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
. plumbing/env.sh

WITH_TRANSCRIBE=0
FORCE_VERIFY=0       # 0 = sha256 only for files fetched in this run (fast restart)
while [ $# -gt 0 ]; do
  case "$1" in
    --with-transcribe) WITH_TRANSCRIBE=1; shift ;;
    --verify)          FORCE_VERIFY=1; shift ;;
    -h|--help)         awk 'NR>1 && /^set -euo/{exit} NR>1{print}' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

MODELS="$REPO_ROOT/models/Yue2-3B-GGUF"
LOG_DIR="$REPO_ROOT/logs"
mkdir -p "$MODELS" "$LOG_DIR"

HF_GGUF_REPO="audio-cpp/Yue2-3B-GGUF"
# LoRA repos, target paths and sha256 pins live in plumbing/loras.manifest;
# plumbing/fetch_loras.sh stages the rows with `on` in that table.

ok()   { printf '  [ok]   %s\n' "$*"; }
warn() { printf '  [warn] %s\n' "$*"; }
die()  { printf '  [FAIL] %s\n' "$*" >&2; exit 1; }

echo "== 1. tooling =="
command -v nvidia-smi >/dev/null 2>&1 && ok "nvidia-smi: $(nvidia-smi --query-gpu=name --format=csv,noheader | head -n1)" || die "no nvidia-smi (no GPU?)"
[ -n "$GCS_CLI" ] && ok "gcs cli: $GCS_CLI" || die "need gcloud or gsutil on PATH (and gcloud auth login)"
command -v hf >/dev/null 2>&1 && ok "hf cli present" || die "hf missing: pip install -U 'huggingface_hub[cli]'"
command -v ffmpeg >/dev/null 2>&1 && ok "ffmpeg present (MP3 trial upload)" || warn "ffmpeg missing — backup will upload WAVs instead of MP3"
[ -n "${HF_TOKEN:-}" ] && ok "HF_TOKEN set" || warn "HF_TOKEN not set in this shell (public repos only)"
if command -v gcloud >/dev/null 2>&1 || command -v gsutil >/dev/null 2>&1; then
  ok "GCS storage CLI present (backup daemon)"
else
  warn "no gcloud/gsutil — backup daemon will not run"
fi
# Standalone gsutil (pip/apt) does not read gcloud's auth and runs anonymously
# (401 on the bucket). Link it to gcloud's legacy credentials once, if present;
# otherwise prefer `gcloud storage` (backup_to_gcp.py does this automatically).
if command -v gsutil >/dev/null 2>&1 && command -v gcloud >/dev/null 2>&1 \
   && [ ! -e "$HOME/.boto" ]; then
  acct="$(gcloud config get-value account 2>/dev/null | tail -n1 || true)"
  legacy="${CLOUDSDK_CONFIG:-$HOME/.config/gcloud}/legacy_credentials/$acct/.boto"
  if [ -n "$acct" ] && [ "$acct" != "(unset)" ] && [ -f "$legacy" ]; then
    ln -s "$legacy" "$HOME/.boto"
    ok "gsutil auth linked to gcloud account $acct"
  else
    warn "standalone gsutil has no ~/.boto; use 'gcloud storage' instead"
  fi
fi

# run_one.sh wraps the binary in /usr/bin/time -v -o for its wall/RSS metrics; the
# bash builtin cannot do that. Colab images don't always ship the time package, and
# when it is missing every track fails as an instant exit=127 before any model loads.
if [ -x /usr/bin/time ]; then
  ok "GNU time present"
else
  warn "GNU time missing — installing (run_one.sh needs it)"
  if [ "$(id -u)" -eq 0 ]; then APT=(apt-get); else APT=(sudo apt-get); fi
  "${APT[@]}" update -qq || true
  "${APT[@]}" install -y -qq time >/dev/null 2>&1 || true
  # Verify the file, not apt's exit code: `apt-get install time` returns 0 even
  # when the package is registered but /usr/bin/time is actually absent.
  [ -x /usr/bin/time ] && ok "GNU time installed" \
    || die "could not install GNU time (apt-get install time)"
fi

echo "== 2. binary =="
./plumbing/fetch_binary.sh

# The prebuilt audiocpp_cli links CUDA 12 (libcublas.so.12/libcudart.so.12). On a
# CUDA-13 Colab image those ship only in the pip nvidia-*-cu12 wheels, and
# cuda_loader_path.sh (sourced by run_one.sh) can only find libs that exist.
# Without them every track dies in 0 s with exit=127 at load time.
echo "== 2b. CUDA 12 runtime for the prebuilt binary =="
if bash ./cuda_loader_path.sh --check ./bin/audiocpp_cli >/dev/null 2>&1; then
  ok "audiocpp_cli shared libs resolve"
else
  warn "audiocpp_cli is missing CUDA 12 shared libs (libcublas.so.12/libcudart.so.12) — installing nvidia-*-cu12 wheels"
  python3 -m pip install -q --disable-pip-version-check \
    nvidia-cublas-cu12 nvidia-cuda-runtime-cu12 \
    || die "pip install of nvidia-cublas-cu12 / nvidia-cuda-runtime-cu12 failed"
  if ! bash ./cuda_loader_path.sh --check ./bin/audiocpp_cli; then
    die "audiocpp_cli still has missing shared libs after installing CUDA 12 runtime wheels"
  fi
  ok "audiocpp_cli shared libs resolve (CUDA 12 runtime installed)"
fi

echo "== 3. model + LoRA (plumbing/loras.manifest) =="
hf download "$HF_GGUF_REPO" yue2-3b-bf16.gguf yue2-vae-f16.gguf --local-dir "$MODELS" >/dev/null && ok "ggufs"
hf download "$HF_GGUF_REPO" --include "sidecars/*" --local-dir "$MODELS" >/dev/null && ok "sidecars"
if [ "$FORCE_VERIFY" = 1 ]; then
  ./plumbing/fetch_loras.sh --verify
else
  ./plumbing/fetch_loras.sh
fi

echo "== 4. backup sidecar =="
if pgrep -f 'plumbing/backup_to_gcp.py' >/dev/null; then
  warn "backup daemon already running"
else
  setsid nohup python3 plumbing/backup_to_gcp.py \
    > "$LOG_DIR/gcp_backup_stdout.log" 2>&1 & disown
  sleep 2
  pgrep -f 'plumbing/backup_to_gcp.py' >/dev/null && ok "backup daemon started (logs/gcp_backup.log)" || warn "backup daemon did not start"
fi

if [ "$WITH_TRANSCRIBE" = 1 ]; then
  echo "== 5. optional transcription env =="
  "$REPO_ROOT/plumbing/setup_transcribe.sh"
fi

echo
echo "Ready. Validate then generate (the built-in adapter pair is blend a0.15):"
echo "  python3 generate.py manifests/songs.example.json --dry-run"
echo "  (drop --dry-run to render; loras/arabic-instrumental/ holds the"
echo "   instrumental-only pair; opt-in sets are declared in plumbing/loras.manifest)"
if [ "$WITH_TRANSCRIBE" = 1 ]; then
  echo "  ./transcribe.sh out/latest --dry-run"
else
  echo "Optional symbolic transcription: ./plumbing/setup_transcribe.sh"
fi
echo "Backup verify:  ${GCS_CLI} ls ${GCP_PREFIX}/runs/"
echo "Upload plan (no writes): python3 plumbing/backup_to_gcp.py --once --dry-run"
echo "Keep a take as WAV:      python3 plumbing/mark_production.py out/<run> --take <name>_<seed>"
