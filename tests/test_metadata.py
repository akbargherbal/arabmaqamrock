#!/usr/bin/env python3
"""Unit tests for per-song metadata in generate.py.

No model, no GPU: schema resolution, validation and propagation into the
batch manifest and per-track sidecar.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import generate  # noqa: E402


def manifest(songs: list[dict], defaults: dict | None = None) -> dict:
    return {
        "defaults": defaults or {
            "style": "arabmaqamrock test style",
            "lyrics": "[instrumental]",
            "cot": "off",
        },
        "songs": songs,
    }


class MetadataSchema(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "style.txt").write_text("arabmaqamrock test style", encoding="utf-8")
        (self.tmp / "lyrics.txt").write_text("يا ليل", encoding="utf-8")
        (self.tmp / "manifest.json").write_bytes(b"{}")

    def resolve(self, data: dict):
        return generate.resolve_songs(data, self.tmp, cli_trigger=False)

    def test_direct_maqam_and_mood_become_metadata(self):
        song = self.resolve(manifest([{
            "name": "a",
            "maqam": "Ajam",
            "mood": "heroic, noble, triumphant, proud",
        }]))[0]
        self.assertEqual(song.metadata, {
            "maqam": "Ajam",
            "mood": "heroic, noble, triumphant, proud",
        })

    def test_mood_list_is_valid(self):
        song = self.resolve(manifest([{
            "name": "a",
            "mood": ["heroic", "noble"],
        }]))[0]
        self.assertEqual(song.metadata, {"mood": ["heroic", "noble"]})

    def test_metadata_defaults_merge_and_song_wins(self):
        data = manifest(
            [{"name": "inherit"},
             {"name": "override", "maqam": "Ajam", "mood": ["proud"],
              "metadata": {"source": "song", "year": 2026}}],
            defaults={
                "style": "arabmaqamrock test style",
                "lyrics": "[instrumental]",
                "cot": "off",
                "maqam": "Hijaz",
                "mood": "solemn",
                "metadata": {"maqam": "Kurd", "tags": ["tarab"],
                             "source": "defaults"},
            },
        )
        inherit, override = self.resolve(data)
        self.assertEqual(inherit.metadata, {
            "maqam": "Hijaz", "mood": "solemn",
            "tags": ["tarab"], "source": "defaults",
        })
        self.assertEqual(override.metadata, {
            "maqam": "Ajam", "mood": ["proud"],
            "tags": ["tarab"], "source": "song", "year": 2026,
        })

    def test_unknown_song_key_is_still_rejected(self):
        with self.assertRaisesRegex(generate.PlanError, "unknown key"):
            self.resolve(manifest([{"name": "a", "titel": "typo"}]))

    def test_maqam_must_be_nonempty_string(self):
        for bad in ("", "   ", 42, None, ["Hijaz"]):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                    generate.PlanError, r"\.maqam"):
                self.resolve(manifest([{"name": "a", "maqam": bad}]))

    def test_mood_must_be_nonempty_string_or_string_list(self):
        for bad in ("", "   ", [], [""], ["ok", 2], 3, None):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                    generate.PlanError, r"\.mood"):
                self.resolve(manifest([{"name": "a", "mood": bad}]))

    def test_metadata_must_be_object_with_nonempty_keys(self):
        for bad in ([], "x", 1, None):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                    generate.PlanError, r"\.metadata: object required"):
                self.resolve(manifest([{"name": "a", "metadata": bad}]))
        with self.assertRaisesRegex(generate.PlanError, r"\.metadata: keys"):
            self.resolve(manifest([{"name": "a", "metadata": {"": "x"}}]))

    def test_metadata_is_recorded_in_run_outputs(self):
        song = self.resolve(manifest([{
            "name": "a",
            "seed": 7,
            "maqam": "Hijaz",
            "mood": "longing, nostalgic",
            "metadata": {"tags": ["tarab"], "source": "test"},
        }]))[0]
        tracks = generate.build_tracks([song], draw=False)
        self.assertEqual(tracks[0].metadata, song.metadata)

        fp = {
            "loras": {},
            "lora_ar_sha256": "x", "lora_nar_sha256": "y",
            "model_gguf": "m", "vae_gguf": "v",
            "model_gguf_sha256": "a", "vae_gguf_sha256": "b",
            "checkpoint_step": 5000, "audio_cpp_commit": "c",
        }
        gpu = {"name": "T4", "compute_cap": "75"}
        run_dir = self.tmp / "run"
        prompt_info = generate.materialize(
            run_dir, [song], b"{}", self.tmp / "manifest.json",
            tracks, fp, gpu,
        )
        batch = json.loads((run_dir / "batch_manifest.json").read_text(encoding="utf-8"))
        expected = {
            "maqam": "Hijaz", "mood": "longing, nostalgic",
            "tags": ["tarab"], "source": "test",
        }
        self.assertEqual(batch["tracks"][0]["metadata"], expected)
        sidecar = generate.sidecar_fields(tracks[0], prompt_info, fp, gpu)
        self.assertEqual(sidecar["metadata"], expected)

    def test_metadata_does_not_change_style_or_lyrics(self):
        plain = self.resolve(manifest([{"name": "a"}]))[0]
        tagged = self.resolve(manifest([{
            "name": "a",
            "maqam": "Hijaz",
            "mood": "solemn",
            "metadata": {"tags": ["tarab"]},
        }]))[0]
        self.assertEqual(tagged.style_text, plain.style_text)
        self.assertEqual(tagged.lyrics_text, plain.lyrics_text)


if __name__ == "__main__":
    unittest.main()
