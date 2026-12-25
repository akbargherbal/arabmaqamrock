# ArabMaqamRock — generation

Generate **Arabic maqam rock** songs from lyrics you supply, using a fine-tuned
**YuE2** LoRA. This repo is the *what we have and how to use it* half of the project:
download, build, generate. No training, no cloud, no infrastructure.

- **What you get:** a LoRA that turns YuE2 into a symphonic/orchestral Arabic
  maqam-rock generator (four maqams: Hijaz, Kurd, Nahawand, Ajam).
- **What you need:** an NVIDIA CUDA GPU.
- **License:** the weights are **non-commercial** (CC-BY-NC-4.0). Read
  [License](#license) before you use anything.

> Status: **BETA.** The v3 adapter was listening-judged 4/5; quality is a settings
> problem, not a finished product. See [MODEL_CARD.md](MODEL_CARD.md) and the parent
> repo for the research trail.

## Requirements

| | |
|---|---|
| GPU | NVIDIA CUDA GPU. Verified on a **Tesla T4**; also builds/runs on L4 (sm_89) and A100 (sm_80) |
| Disk | ~15 GB (CUDA build tree + ~7.5 GB GGUF + adapters) |
| Toolchain | CUDA toolkit (`nvcc`), `cmake`, `g++`, `ccache`, `git`, GNU `time` (`/usr/bin/time`), Python 3 |
| HF CLI | `pip install -U "huggingface_hub[cli]"` (provides `hf`) |
| Base model | downloaded automatically from [`audio-cpp/Yue2-3B-GGUF`](https://huggingface.co/audio-cpp/Yue2-3B-GGUF) |

On Debian/Ubuntu: `apt-get install git cmake g++ ccache time python3` plus the
[NVIDIA CUDA toolkit](https://developer.nvidia.com/cuda-downloads).

## Quickstart

```bash
git clone https://github.com/akbargherbal/arabmaqamrock.git
cd arabmaqamrock

./install.sh                        # stage the binary + fetch the model & LoRA

python3 generate.py manifests/songs.example.json --dry-run   # validate + print the plan (no GPU, writes nothing)
python3 generate.py manifests/songs.example.json             # the real run  → out/<timestamp>_.../  (a .wav)
```

The staged adapter pair is the blend `a0.15` pair (v3 × Arabic-instrumental),
and it is also the built-in default — no `--lora-ar` / `--lora-nar` flags needed.
See [Generation defaults](docs/generation-defaults.md). What gets staged is
declared in [`plumbing/loras.manifest`](plumbing/loras.manifest): the other arms
are rows marked `off` there, one flag away (`./plumbing/fetch_loras.sh --only v3`).

`install.sh` stages `audiocpp_cli` for your GPU's arch — from this project's GCS
prefix when reachable (fast), otherwise by building from source (~20 min cold; no GPU
needed to build). Force either path:

```bash
./plumbing/fetch_binary.sh --cuda-arch 75   # build for sm_75 yourself
./plumbing/fetch_binary.sh --build          # force a source build
```

### On Colab (ephemeral VM)

Colab wipes `/content` on VM loss, so this repo fetches fast and backs up its output:

```bash
git clone https://github.com/akbargherbal/arabmaqamrock.git /content/arabmaqamrock
cd /content/arabmaqamrock
./setup_colab.sh    # binary (prebuilt, arch-selected) + model + LoRA + backup sidecar
python3 generate.py manifests/songs.example.json
```

`setup_colab.sh` wants `gcloud auth login` (to read the prebuilt binary and write
backups) and `HF_TOKEN`. Outputs mirror to
`gs://akbar-december-2024-backup/arabmaqamrock/runs/`. The helpers live in
[`plumbing/`](plumbing/) — you do not need any of them to just generate.

Expect **~6–7 minutes per track** on a T4. Generation is **sequential** (two
concurrent runs can run out of memory), so a batch of N songs takes roughly N × that.

## Bring your own lyrics

A run is driven by one JSON file. Each song takes a **style** (or a style file) and
**lyrics** (or a lyrics file), and renders 1..N takes.

```json
{
  "defaults": { "style_file": "prompts/Hijaz_style.txt", "quantile": 0.95 },
  "songs": [
    { "name": "my_song",  "lyrics": "[Verse 1]\nيا لَيلُ ...", "seed": 7 },
    { "name": "two_takes", "lyrics_file": "my_lyrics.txt", "repeat": 2 }
  ]
}
```

```bash
python3 generate.py my_songs.json --dry-run     # plan only
python3 generate.py my_songs.json               # generate
python3 generate.py my_songs.json --out-dir out/20261013_mysongs   # resume later (skips finished takes)
```

Manifests live in [`manifests/`](manifests/). Relative asset paths are resolved
against the manifest's own directory by default; the repo manifests set
`"base_dir": ".."` so `scores/...`, `prompts/...` and `loras/...` stay written
from the repo root. Omit `base_dir` for a manifest whose assets sit next to it.

Per-song fields (`strict` — unknown keys are an error):

| Field | Meaning |
|---|---|
| `name` | required slug (letters/digits, `-`/`_`); the output filename prefix |
| `style` / `style_file` | exactly one — the style text, or a path (relative to `base_dir`) |
| `lyrics` / `lyrics_file` | exactly one — the lyrics |
| `lyrics_from_score` | `true`: build the lyrics from the score's `% section` comments instead of supplying text (needs `abc_file`/`score`; mutually exclusive with `lyrics`/`lyrics_file`) |
| `seed` / `seeds` / `repeat` | one seed, an explicit list, or N takes with random seeds (`< 2^32`) |
| `cap` / `quantile` | `cap`: explicit token cap. `quantile`: the maqamrock lyrics fit (0.90 / 0.95 / 0.975, default 0.95) for **score-free** songs. A scored song gets `score length + 3%`; a `quantile` on a scored song is ignored with a warning, and an explicit `cap` may not exceed that 3% margin |
| `lora` | optional alias into the top-level `loras` map (see below) |
| `abc_file` / `score` | optional ABC score: a path, or an alias into the top-level `scores` map (mutually exclusive) |
| `cot` | `off` (default) / `melody` / `full`; required when a score is given |
| `trigger` | `true` (default) / `false`; `false` keeps the LoRA trigger word out of the style (base-model runs) |
| `guidance_scale`, `semantic_*`, `abc_*` | optional per-song sampler controls (see below) |
| `lora_ar_scale` / `lora_nar_scale` | optional adapter blend, 0.0–1.5 (default 1.0) |
| `maqam` / `mood` | optional metadata conveniences: non-empty string, or (mood) a non-empty list of strings; recorded, never sent to the model |
| `metadata` | optional free-form JSON object for any other provenance fields (maqam, mood, tags, source, …); recorded, never sent to the model |

`defaults` supplies `style`/`style_file`, `lyrics`/`lyrics_file`,
`lyrics_from_score`, `repeat`, `quantile`, `lora`, `score`/`abc_file`/`cot`,
`trigger`, `maqam`, `mood`, `metadata`, and any control key for every song; a
per-song field always wins. `metadata` is shallow-merged (song keys override
defaults); direct `maqam`/`mood` win over the same key inside `metadata`. Both
land in `batch_manifest.json` and the per-track sidecar. Metadata is provenance
only — it does not alter style/lyrics conditioning; put maqam/mood in the style
prompt when the model should hear it.
This makes the section plan a corpus constant instead of a line repeated in every
song entry — either a hand-written tag plan (e.g.
`"lyrics": "[intro]\n[instrumental]\n[outro]"`) or one derived per song from that
song's own score (`"lyrics_from_score": true`). See *Section plan from the score*
below. The
trigger word **`arabmaqamrock`** is prepended to any style that lacks it (every
training caption carried it). Set `"trigger": false` per song or in `defaults`
for base-model runs; `--no-trigger` still forces it off for the whole batch.

The optional top-level `loras` map lets one batch mix adapters:

```json
"loras": { "v3": { "dir": "loras" }, "quran": { "dir": "loras/quran" } }
```

### ABC scores (melody / chord conditioning)

Hand a song an ABC score and the model conditions on it: tempo, structure and how
busy the vocal and lead lines are come from the score; the style prompt dresses
what the score allows. This is the supported way to edit an arrangement (e.g.
guitar fills) without regenerating the song blind.

```json
{
  "scores": { "v1": "scores/score_v1.abc", "v2": "scores/score_v2.abc" },
  "defaults": { "style_file": "prompts/Hijaz_style.txt", "cot": "full" },
  "songs": [
    { "name": "bm_v1", "score": "v1", "lyrics_file": "baghdad.txt", "seed": 20261024 },
    { "name": "bm_v2", "score": "v2", "lyrics_file": "baghdad.txt", "seed": 20261024 }
  ]
}
```

| Field | Meaning |
|---|---|
| `abc_file` | path to an ABC file (relative to `base_dir`) |
| `score` | alias into the top-level `scores` map |
| `cot` | `off` (default) / `melody` (melody-only; the cover path) / `full` (melody + chord symbols) |

A score requires an explicit `cot` of `melody` or `full`. `cot` is never
inferred: it changes what the model conditions on, so guessing it would silently
decide an A/B variable. Inline `abc` is rejected — chord symbols are
double-quoted, so inline scores would need escaping on every bar. The runtime
dialect requires every music line to end with a plain `|`; **end the score with
a full-bar rest in both voices** (`Z|`) after the final cadence. `]` is not
supported by the runtime parser.

**A score is the length contract.** With no `cap`, a scored song gets
`cap = ceil(score length × 1.03 × 25)` — the score plus a **3% guardrail**.
`quantile` is the *maqamrock* path (lyrics fit on letter count) for score-free
songs; on a scored song it is ignored with a warning, so a manifest-wide
`"quantile": 0.95` cannot silently stretch a score. An explicit `cap` is still a
manual override, but it may not exceed the same 3% margin; a shorter cap is
allowed with a warning because it will cut the score. `--dry-run` prints where
each cap came from (`from cap` / `from quantile` / `from score`), the parsed
length, and the headroom.

The 3% is measured, not picked. For the Ibn Zuraiq song the written score is
243.3 s; the same song without ABC finished at 234.8–237.8 s (−3.5% to −2.3%),
while the ABC-conditioned takes ran to 280.0 s (+15.2%). A 3% cap leaves room
for a natural release without allowing a whole extra section. The score still
needs its own end signal — `]`, a final rest, and a cadence on the tonic — so the
cap is a safety net, not the musical ending.

`cot=melody|full` **without** a score asks the model to write its own plan, saved
as `plans/<name>_<seed>/score.abc`; edit it and feed it back with `abc_file`.
Re-running into the same `--out-dir` with a changed score is a hard error, not a
skip: the WAV name carries no score id, so use a new `--out-dir`/`--label` (one
folder per score batch) or `--force`.

#### Section plan from the score

A score's `% section` comments are the transcriber's own view of the song's
sections. `"lyrics_from_score": true` turns them into the tag plan the
instrumental LoRA wants — one tag per line, no timing, nothing else:

```json
"defaults": { "lyrics_from_score": true, "cot": "full", "score": "v1" }
```

For `% intro / % chorus / % interlude / % verse / % chorus` that is

```
[intro]
[chorus]
[bridge]
[outro]
```

Rules: labels are lower-cased, a trailing take number is dropped (`verse 2` →
`verse`), `interlude` → `bridge` (a contrast section between sung ones) and
`silence`/`ending`/`end` → `outro`; a label repeated in place is one section;
labels outside the six-tag vocabulary (`intro, verse, pre-chorus, chorus,
bridge, outro`) are dropped with a warning; the **last section always becomes
`outro`**, because that trailing END signal is what the bare `[instrumental]`
form lacked; a score with no usable labels is an error. `--dry-run` prints the
resulting plan per score.

Useful flags: `--dry-run`, `--limit N`, `--label`, `--out-dir`, `--force`,
`--lora-ar` / `--lora-nar`, `--no-trigger`.

### Sampler and adapter controls

Generation controls are normal per-song fields, validated against the runtime's
own bounds and recorded in the sidecar and `batch_manifest.json`. Only the keys
you write are passed — an absent key leaves the binary on its built-in default,
so a manifest without them renders exactly as before.

```json
{
  "defaults": { "style_file": "prompts/Hijaz_style.txt", "cot": "full",
                "guidance_scale": 1.5, "semantic_temperature": 0.9 },
  "songs": [
    { "name": "tight",  "lyrics_file": "l.txt", "seed": 7, "guidance_scale": 2.0 },
    { "name": "wilder", "lyrics_file": "l.txt", "seed": 7, "semantic_temperature": 1.15 },
    { "name": "half",   "lyrics_file": "l.txt", "seed": 7,
      "lora_ar_scale": 0.7, "lora_nar_scale": 0.5 }
  ]
}
```

| Key | Default | Bounds | Acts on |
|---|---|---|---|
| `guidance_scale` | 1.0 when a score/plan is used (CFG off), else 1.01 | 0–20 | text adherence: **tags + lyrics together**; never the ABC |
| `semantic_temperature` | 1.0 | 0–5 (0 = greedy) | randomness of the vocal/melody token stream |
| `semantic_top_p` / `semantic_top_k` | 0.95 / 100 | (0,1] / ≥1 | candidate truncation |
| `semantic_repetition_penalty` | 1.2 | > 0 | literal loops / repeated syllables |
| `num_inference_steps` | 8 | ≥ 1 | NAR audio detail (not adherence) |
| `abc_temperature`, `abc_top_p`, `abc_top_k`, `abc_repetition_penalty`, `abc_min_tokens`, `abc_max_tokens` | 0.7 / 0.9 / 30 / 1.005 / 32 / 4096 | see runtime | the model's **own** ABC plan only |
| `lora_ar_scale` / `lora_nar_scale` | 1.0 | 0–1.5 | adapter blend: AR plan/vocals, NAR rendered audio |

Rules that keep it predictable:

- `abc_*` requires `cot=melody|full` **and** no external score; otherwise the
  key would be ignored, so it is a hard error.
- Setting any control key is mutually exclusive with the batch-global
  `EXTRA_REQUEST_OPTS` environment variable (hard error, no silent precedence).
  A manifest without control keys can still use the env var as before; the same
  applies to `LORA_AR_SCALE` / `LORA_NAR_SCALE`.
- `semantic_max_tokens` is not a control key: it is the `cap` field.

`manifests/controls.example.json` is a four-take sweep (same seed, one variable
each) to compare against. `--dry-run` prints the resolved values per track;
semantics and code references are in
[docs/suno-generation-controls.md](docs/suno-generation-controls.md) Appendix D.

### Default preset

Adopted 2026-11-16 from the five-poem blend-arm listening batch. The default
is the blend `a0.15` pair at `lora_ar_scale: 0.75`, `lora_nar_scale: 1.0`,
`guidance_scale: 1.5`, `cot: off`, `quantile: 0.95`, one take per song. The
built-in adapter pair and the installer already use it, so a manifest without a
`lora` field renders the default.

- Recipe, evidence, scope and the copy-paste `defaults` block:
  [docs/generation-defaults.md](docs/generation-defaults.md)
- Runnable reference (five poems, winning seeds):
  [`manifests/imru_al_qais_sama_laka_shawqun_a015.json`](manifests/imru_al_qais_sama_laka_shawqun_a015.json)

Experiments, sweeps and test manifests are exempt: override the axis you are
testing and record the verdict.

## Base prompt

The canonical manifest prompt is the tag-list style adopted on 2026-11-05 from
`manifests/space-stallion.json`. It writes the Western scale name beside the
maqam — the winning variable in that A/B. Full recipe, field order and rationale:
[docs/base-prompt.md](docs/base-prompt.md).

`arabmaqamrock` is the LoRA trigger word, not a genre:

```text
arabmaqamrock: LoRA trigger word.
arabmaqamrock: The music feels like a grand, solemn symphonic-rock ballad driven by a commanding, deeply resonant Arabic male vocal delivering ornate, hymn-like melodies over heavy guitars and sweeping orchestral strings.
```

Canonical prompt:

```text
arabmaqamrock, classical arabic, melismatic, microtonal ornaments, belting, tarab, Khaliji, emotive expressive delivery, symphonic metal, powerful operatic performance, rhythm guitar, electric oud, epic, clear enunciation, vocal-forward mix, crisp consonants, audiophile, call and response, backing vocals, rich layered vocal harmonies, massive choir, Maqam Hijaz, Phrygian Dominant, mood: "longing, nostalgic, lush beauty"
```

| Maqam | Western scale to write beside it |
|---|---|
| Hijaz | `Phrygian Dominant` |
| Kurd | `Phrygian Mode` |
| Nahawand | `Natural Minor Scale (Aeolian)` |
| Ajam | `Major Scale (Ionian)` |

Keep both names: the maqam carries the idiom, the Western name gives the model a
familiar frame. Do not replace one with the other, and keep `mood:` last.

## Maqam style templates

`prompts/` also ships four full-caption templates, one per maqam. They are an
alternative to the tag-list base above and are what `run_one.sh` uses:

| File | Maqam | Mood |
|---|---|---|
| `prompts/Hijaz_style.txt` | Hijaz | poignant, chivalric, emotional |
| `prompts/Kurd_style.txt` | Kurd | tense, ominous, lethal, dramatic |
| `prompts/Nahawand_style.txt` | Nahawand | nostalgic, faithful, solemn hope |
| `prompts/Ajam_style.txt` | Ajam | heroic, proud, defiant |

`prompts/example_lyrics.txt` is the lyrics file used by the smoke test.

Single-track use without JSON (style/lyrics default to `prompts/<Maqam>_*.txt`):

```bash
STYLE_FILE=prompts/Kurd_style.txt LYRICS_FILE=my_lyrics.txt ./run_one.sh Kurd 1
```

## Output

Every run lands in `out/<YYYYMMDD-HHMMSS>_<label>/`:

```
input.json                 exact copy of your input
batch_manifest.json        resolved seeds/caps + asset hashes (written before generation)
batch_summary.txt          per-track exit/wall/duration
prompts/<name>_{style,lyrics}.txt   the conditioning text actually used
scores/<name>.abc           the ABC score copy actually used
plans/<name>_<seed>/score.abc   model-planned score (cot != off, no score given)
<name>_<seed>.wav          the audio
<name>_<seed>.log / _time.txt / _gpu.csv / .json   per-track log, timings, GPU trace, sidecar
```

`out/latest` names the newest run. Re-run with `--out-dir <folder>` to resume.

`_gpu.csv` is a 1 Hz GPU trace with a header row:
`timestamp_utc,elapsed_s,gpu_index,gpu_util_pct,mem_used_mib,power_w,temp_c`
(one row per visible GPU; `[N/A]` passes through when the driver does not report
a field). Host wall time, peak RSS and CPU% are in `_time.txt`, not the CSV.
Runs recorded before 2026-11-16 have headerless CSV files (four GPU columns in
the same order); they were left as-is.

Generation always writes the `.wav` locally. The GCS backup sidecar treats
runs as trials by default: it transcodes finished WAVs to MP3 and uploads only
the MP3. If an encode fails, that take is withheld from the pass and retried —
no WAV is uploaded unless you ask for it. To keep a take (or a whole run) as
WAV in GCS:

```bash
python plumbing/mark_production.py out/<run> --take <name>_<seed>
# or: python plumbing/mark_production.py out/<run> --all
```

The next backup pass uploads the selected WAVs. For a global escape hatch use
`backup_to_gcp.py --include-wav` (WAV on encode failure) or `--audio-upload wav`
(the old upload-everything-WAV behaviour). Running a second daemon in another
terminal is refused while the first one is alive; GCS never deletes, so a WAV
uploaded by accident has to be removed by hand.

## Optional: symbolic transcription

Turn a finished run into melody **ABC** scores on CPU with SheetSage2. This is
separate from generation: no GPU, no changes to `bin/audiocpp_cli`, and no extra
model in the audio.cpp stack.

```bash
./plumbing/setup_transcribe.sh        # once; CPU wheels by default
./transcribe.sh out/latest --dry-run  # plan only
./transcribe.sh out/latest --smoke    # one track
./transcribe.sh out/latest            # whole run
```

Scores land in `out/<run>/transcripts/<name>_<seed>/score.abc`, with MIDI/event
side artifacts, a per-track `meta.json`, and a run-level manifest. Existing
scores are skipped only when their recorded source-WAV hash still matches; use
`--force` after re-rendering a take. The GCS backup sidecar archives each
completed song directory to `<name>_<seed>.tar.gz` before upload (failed or
interrupted tracks are never archived); see
[docs/transcription.md](docs/transcription.md).

See [docs/transcription.md](docs/transcription.md) for CPU/GPU options, resume
guards, and licensing. ABC scores can also be used as a symbolic guide for a new
render via `run_one.sh`’s `COT`/`ABC_FILE` environment variables; see
[the Baghdad Moon session](docs/sessions/2026-10-24_baghdad_moon_abc_guide.md).
The optional env is also available via `./install.sh --with-transcribe` and
`./setup_colab.sh --with-transcribe`.

To *read* a `score.abc` as a printed page or open it in MuseScore, use the
separate sandbox [akbargherbal/score-lab](https://github.com/akbargherbal/score-lab)
(ABC primer, MuseScore setup, ABC → MusicXML). Nothing here depends on it.

## License

**The weights are non-commercial.** This project is a derivative of
[YuE2](https://huggingface.co/m-a-p/YuE2-3B), which is **CC-BY-NC-4.0**. The LoRAs
released here inherit that: **non-commercial use only.**

- **Code** in this repository: **MIT** (see [LICENSE](LICENSE)).
- **Weights** (the LoRAs) and the base model: **CC-BY-NC-4.0** (see
  [MODEL_CARD.md](MODEL_CARD.md)).
- **Transcription model** (optional): SheetSage2 / MERT-v2-FullSong are
  **CC-BY-NC-4.0**; their use is non-commercial too.
- The training data (Suno-rendered audio) is **not** distributed.

## Provenance

- **Weights:**
  [`akbargherbal/arabmaqamrock-yue2-lora`](https://huggingface.co/akbargherbal/arabmaqamrock-yue2-lora)
  (v3 style, vocals),
  [`akbargherbal/arabic-instrumental-yue2-lora`](https://huggingface.co/akbargherbal/arabic-instrumental-yue2-lora)
  (instrumental donor) and
  [`akbargherbal/arabmaqamrock-blend-yue2-lora`](https://huggingface.co/akbargherbal/arabmaqamrock-blend-yue2-lora)
  (v3 × instrumental blends `a0.1` / `a0.15` / `a0.2`, alpha baked in). The
  [`quran-pronunciation-yue2-lora`](https://huggingface.co/akbargherbal/quran-pronunciation-yue2-lora)
  diction adapter is published but shelved (not staged by `install.sh`).
- **Parent project** (training, dataset, research trail, monitoring): [`akbargherbal/maqamrock-yue2-lora-finetuning`](https://github.com/akbargherbal/maqamrock-yue2-lora-finetuning).
- **Base model:** [`m-a-p/YuE2-3B`](https://huggingface.co/m-a-p/YuE2-3B) →
  [`audio-cpp/Yue2-3B-GGUF`](https://huggingface.co/audio-cpp/Yue2-3B-GGUF).
- **Runtime:** [`0xShug0/audio.cpp`](https://github.com/0xShug0/audio.cpp).
- **Training toolkit:** [`ostris/ai-toolkit`](https://github.com/ostris/ai-toolkit).
