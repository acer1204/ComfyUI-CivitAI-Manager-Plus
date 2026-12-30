import json
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import make_model, make_png

from lmp import sidecar
from lmp.util import LmpError

VERSION = {
    "id": 22, "modelId": 11, "name": "v2", "baseModel": "Pony", "publishedAt": "2024-05-01T10:00:00.000Z",
    "trainedWords": ["raw word"], "nsfwLevel": 4, "model": {"name": "Raw", "type": "LORA"},
    "files": [{"id": 1, "name": "other.safetensors", "primary": True, "hashes": {"SHA256": "AA"}},
              {"id": 2, "name": "模型 #1.safetensors", "hashes": {"SHA256": "BB"}}],
}


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.model = make_model(os.path.join(self.dir, "模型 #1.safetensors"))
        self.stem = self.model[:-len(".safetensors")]

    def put(self, suffix, data):
        text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        Path(self.stem + suffix).write_text(text, encoding="utf-8")

    def stored(self):
        return json.loads(Path(self.stem + ".json").read_text(encoding="utf-8"))


class Reading(Case):
    def test_model_without_any_information(self):
        meta = sidecar.read_meta(self.model)
        self.assertEqual(set(meta), set(sidecar.META_KEYS))
        self.assertEqual((meta["tags"], meta["trained_words"], meta["user"]), ([], [], {}))
        self.assertEqual({v for k, v in meta.items() if k not in ("tags", "trained_words", "user", "to_import")}, {None})

    def test_file_of_the_sd_webui_extension(self):
        self.put(".json", {"sha256": "0D9B", "model_id": 122359, "version_id": 135867, "model_name": "Detail Tweaker XL",
                           "version_name": "v1.0", "download_date": "2025-01-02 03:04:05",
                           "published_at": "2023-08-07T14:55:02.627Z", "trained_words": ["a, b", " c, ", "", "c"],
                           "tags": ["style", "style", 5]})
        meta = sidecar.read_meta(self.model)
        self.assertEqual((meta["model_id"], meta["version_id"], meta["model_name"]), (122359, 135867, "Detail Tweaker XL"))
        self.assertEqual((meta["trained_words"], meta["tags"]), (["a, b", "c"], ["style"]))
        self.assertEqual(meta["download_date"], "2025-01-02 03:04:05")

    def test_civitai_info(self):
        self.put(".civitai.info", VERSION)
        meta = sidecar.read_meta(self.model)
        self.assertEqual((meta["model_id"], meta["version_id"], meta["model_name"], meta["version_name"]), (11, 22, "Raw", "v2"))
        self.assertEqual((meta["base_model"], meta["base_model_source"]), ("Pony", "civitai"))
        self.assertEqual((meta["sha256"], meta["file_id"]), ("BB", 2))
        self.assertEqual((meta["content_type"], meta["nsfw_level"], meta["trained_words"]), ("LORA", 4, ["raw word"]))

    def test_lora_manager_file(self):
        self.put(".metadata.json", {
            "file_name": "模型 #1", "model_name": "模型 #1", "sha256": "cc", "base_model": "Illustrious", "tags": ["t"],
            "notes": "my note", "usage_tips": "{\"strength\": 0.7, \"clip_strength\": 0.5}", "preview_nsfw_level": 2,
            "civitai": {**VERSION, "creator": {"username": "maker"}}})
        meta = sidecar.read_meta(self.model)
        self.assertEqual((meta["model_name"], meta["creator"], meta["base_model"]), ("Raw", "maker", "Illustrious"))
        self.assertEqual((meta["notes"], meta["strength_model"], meta["strength_clip"]), ("my note", 0.7, 0.5))
        self.assertEqual((meta["sha256"], meta["nsfw_level"], meta["tags"]), ("cc", 2, ["t"]))

    def test_lora_manager_file_without_a_match(self):
        self.put(".metadata.json", {"file_name": "old", "model_name": "old", "base_model": "Unknown", "civitai": {},
                                    "tags": [], "usage_tips": "", "preview_nsfw_level": 0})
        meta = sidecar.read_meta(self.model)
        self.assertEqual((meta["model_name"], meta["base_model"], meta["base_model_source"]), (None, None, None))

    def test_a1111_keys(self):
        self.put(".json", {"activation text": "blue hair, smile", "notes": "n", "preferred weight": 0.6, "sd version": "SDXL"})
        meta = sidecar.read_meta(self.model)
        self.assertEqual((meta["trained_words"], meta["notes"], meta["strength_model"], meta["base_model"]),
                         (["blue hair, smile"], "n", 0.6, "SDXL 1.0"))
        self.put(".json", {"preferred weight": 0, "sd version": "Unknown"})
        meta = sidecar.read_meta(self.model)
        self.assertEqual((meta["strength_model"], meta["base_model"]), (None, None))

    def test_order_is_field_by_field(self):
        self.put(".json", {"version_id": 22, "model_name": "Main", "trained_words": [], "activation text": "last"})
        self.put(".metadata.json", {"base_model": "NoobAI", "civitai": {"id": 22, "trainedWords": ["second"]}})
        self.put(".civitai.info", VERSION)
        meta = sidecar.read_meta(self.model)
        self.assertEqual((meta["model_name"], meta["base_model"], meta["trained_words"], meta["content_type"]),
                         ("Main", "NoobAI", ["second"], "LORA"))

    def test_leftover_of_a_wrong_match_fills_no_gaps(self):
        self.put(".json", {"model_id": 1, "version_id": 9, "model_name": "Right"})
        self.put(".civitai.info", VERSION)
        meta = sidecar.read_meta(self.model)
        self.assertEqual((meta["model_id"], meta["trained_words"], meta["base_model"]), (1, [], None))

    def test_damaged_files_are_read_as_empty(self):
        for text in ("{oops", "[]", "", "null", "\x00\x01"):
            self.put(".json", text)
            self.put(".metadata.json", text)
            self.assertIsNone(sidecar.read_meta(self.model)["model_id"], text)
        self.put(".json", {"model_id": "7", "version_id": True, "tags": {"a": 1}, "trained_words": "solo", "creator": 3,
                           "lmp": "x", "nsfw_level": "high"})
        self.put(".metadata.json", {"civitai": [], "usage_tips": "{", "tags": None})
        meta = sidecar.read_meta(self.model)
        self.assertEqual((meta["model_id"], meta["version_id"], meta["tags"], meta["trained_words"]), (7, None, [], ["solo"]))
        self.assertEqual((meta["creator"], meta["nsfw_level"], meta["user"]), (None, None, {}))

    def test_odd_values_hide_nothing_else(self):
        """Seen in no real file, but one of them must not stop the scan of a whole category."""
        deep, long = "[" * 100_000, "9" * 5000
        for suffix, text in ((".json", deep), (".metadata.json", deep), (".civitai.info", deep),
                             (".metadata.json", json.dumps({"usage_tips": deep})),
                             (".json", json.dumps({"model_id": long, "version_id": "9" * 16, "file_id": 10 ** 30})),
                             (".json", '{"preferred weight": 1%s}' % ("0" * 400)),
                             (".metadata.json", '{"usage_tips": "{\\"strength\\": NaN, \\"clip_strength\\": -Infinity}"}')):
            with self.subTest(suffix, text=text[:40]):
                self.put(suffix, text)
                meta = sidecar.read_meta(self.model)
                self.assertEqual({v for k, v in meta.items() if k not in ("tags", "trained_words", "user", "to_import")}, {None})
                os.unlink(self.stem + suffix)

    def test_byte_order_mark(self):
        Path(self.stem + ".json").write_text('{"model_id": 3}', encoding="utf-8-sig")
        self.assertEqual(sidecar.read_meta(self.model)["model_id"], 3)


class Writing(Case):
    def test_unknown_keys_survive_and_user_edits_win_over_a_new_fetch(self):
        self.put(".json", {"foreign": {"深": [1]}, "notes": "A1111 note", "lmp": {"schema": 1, "future": 2}})
        first = {"model_id": 1, "version_id": 2, "model_name": "A", "base_model": "Pony", "tags": ["x"],
                 "trained_words": ["w"], "creator": "me", "not_ours": 1}
        sidecar.write_civitai_meta(self.model, first)
        sidecar.write_user_meta(self.model, {"base_model": "NoobAI", "tags": [], "trained_words": ["mine"], "notes": "",
                                             "strength_model": 0.8, "other": 1})
        sidecar.write_civitai_meta(self.model, {**first, "model_name": "B", "tags": ["y"], "creator": None})
        stored = self.stored()
        self.assertEqual((stored["foreign"], stored["notes"]), ({"深": [1]}, "A1111 note"))
        self.assertEqual((stored["model_name"], stored["tags"], stored["creator"]), ("B", ["y"], "me"))
        self.assertNotIn("not_ours", stored)
        self.assertEqual(stored["lmp"], {"schema": 1, "future": 2, "base_model": "NoobAI", "tags": [],
                                         "trained_words": ["mine"], "notes": "", "strength_model": 0.8})
        meta = sidecar.read_meta(self.model)
        self.assertEqual((meta["base_model"], meta["base_model_source"], meta["tags"], meta["notes"]), ("NoobAI", "user", [], ""))
        self.assertEqual((meta["trained_words"], sidecar.trained_words(self.model)), (["mine"], ["mine"]))

        sidecar.write_user_meta(self.model, {"trained_words": None, "tags": None, "base_model": None, "notes": None})
        meta = sidecar.read_meta(self.model)
        self.assertEqual((meta["trained_words"], meta["tags"], meta["base_model"], meta["notes"]),
                         (["w"], ["y"], "Pony", "A1111 note"))
        self.assertEqual(meta["strength_model"], 0.8)

    def test_link_to_another_version_drops_the_old_values(self):
        sidecar.write_civitai_meta(self.model, {"model_id": 1, "version_id": 2, "creator": "wrong", "sha256": "A",
                                                "download_date": "2025-01-01 00:00:00"})
        sidecar.write_civitai_meta(self.model, {"model_id": 3, "version_id": 4, "creator": None})
        self.assertEqual(self.stored(), {"model_id": 3, "version_id": 4, "download_date": "2025-01-01 00:00:00"})

    def test_a_damaged_file_is_never_overwritten(self):
        for text in ("{oops", "[1]", "", "null"):
            self.put(".json", text)
            for write in (sidecar.write_civitai_meta, sidecar.write_user_meta):
                with self.assertRaises(LmpError) as caught:
                    write(self.model, {"notes": "n"})
                self.assertEqual(caught.exception.code, "sidecar_unreadable")
            self.assertEqual(Path(self.stem + ".json").read_text(encoding="utf-8"), text)

    def test_nothing_is_left_when_writing_fails(self):
        os.mkdir(self.stem + "2.json")
        with self.assertRaises(LmpError):
            sidecar.write_user_meta(self.stem + "2.safetensors", {"notes": "n"})
        self.assertEqual(sorted(os.listdir(self.dir)), ["模型 #1.safetensors", "模型 #12.json"])


class Companions(Case):
    def test_only_files_of_this_stem(self):
        mine = ["foo.json", "foo.metadata.json", "foo.civitai.info", "foo.txt", "foo.yaml", "foo.preview.png", "foo.jpg"]
        others = ["foo.safetensors", "foo.v2.safetensors", "foo.v2.json", "foo.v2.preview.png", "foo2.png", "foo.bak", "foo.svg"]
        for name in mine + others:
            Path(self.dir, name).write_bytes(b"x")
        for model, want in (("foo", set(mine)), ("foo.v2", {"foo.v2.json", "foo.v2.preview.png"})):
            path = os.path.join(self.dir, model + ".safetensors")
            for siblings in (None, os.listdir(self.dir)):
                found = sidecar.companion_files(path, siblings)
                self.assertEqual({os.path.basename(p) for p in found}, want)
                self.assertTrue(all(os.path.dirname(p) == self.dir for p in found))

    def test_preview_order(self):
        for name in ("模型 #1.png", "模型 #1.preview.mp4", "模型 #1.preview.webp"):
            Path(self.dir, name).write_bytes(b"x")
        self.assertEqual(sidecar.find_preview(self.model), (self.stem + ".preview.webp", "image"))
        os.unlink(self.stem + ".preview.webp")
        self.assertEqual(sidecar.find_preview(self.model, os.listdir(self.dir)), (self.stem + ".preview.mp4", "video"))
        os.unlink(self.stem + ".preview.mp4")
        self.assertEqual(sidecar.find_preview(self.model), (self.stem + ".png", "image"))
        os.unlink(self.stem + ".png")
        self.assertIsNone(sidecar.find_preview(self.model))

    @unittest.skipUnless(os.name == "nt", "case-insensitive names")
    def test_other_letter_case(self):
        make_png(os.path.join(self.dir, "模型 #1.Preview.PNG"))
        self.assertEqual(sidecar.find_preview(self.model, os.listdir(self.dir)),
                         (os.path.join(self.dir, "模型 #1.Preview.PNG"), "image"))


class Header(Case):
    def model_with(self, **info):
        return make_model(self.model, {"__metadata__": info})

    def test_base_model_comes_from_the_header_when_no_sidecar_names_one(self):
        self.model_with(ss_base_model_version="sdxl_base_v1-0")
        meta = sidecar.read_meta(self.model)
        self.assertEqual((meta["base_model"], meta["base_model_source"]), ("SDXL 1.0", "header"))
        self.put(".json", {"base_model": "Pony"})
        self.assertEqual(sidecar.read_meta(self.model)["base_model"], "Pony")

    def test_known_architectures(self):
        cases = {
            "sd_v1": "SD 1.5", "sd_v2_v": "SD 2.1", "sd_1.5": "SD 1.5", "sd3": "SD 3", "flux1": "Flux.1 D",
            "wan2.1": "Wan Video", "qwen_image": "Qwen", "minimax_h3_ref2va": "MiniMax H3", "something new": None, "": None,
        }
        for value, want in cases.items():
            self.assertEqual(sidecar.infer_base_model({"__metadata__": {"ss_base_model_version": value}}), want, value)
        for value, want in {"stable-diffusion-xl-v1-base/lora": "SDXL 1.0", "stable-diffusion-3.5-large": "SD 3.5",
                            "flux-1-dev/lora": "Flux.1 D", "Flux.1-schnell": "Flux.1 S"}.items():
            self.assertEqual(sidecar.infer_base_model({"__metadata__": {"modelspec.architecture": value}}), want, value)
        info = {"ss_base_model_version": "sdxl_base_v1-0", "ss_sd_model_name": "ponyDiffusionV6XL.safetensors"}
        self.assertEqual(sidecar.infer_base_model({"__metadata__": info}), "Pony")
        for broken in ({}, {"__metadata__": None}, {"__metadata__": {"ss_base_model_version": 5}}):
            self.assertIsNone(sidecar.infer_base_model(broken))

    def test_damaged_headers(self):
        self.assertIn("filler", sidecar.read_safetensors_header(self.model))
        path = os.path.join(self.dir, "x.safetensors")
        deep = b"[" * 100_000
        for data in (b"", b"123", b"\xff" * 64, len(deep).to_bytes(8, "little") + deep, b"\x04\0\0\0\0\0\0\0[1]", b"\x04\0\0\0\0\0\0\0[1] ", b"\x02\0\0\0\0\0\0\0\xff\xfe"):
            Path(path).write_bytes(data)
            self.assertEqual(sidecar.read_safetensors_header(path), {}, data)
        self.assertEqual(sidecar.read_safetensors_header(os.path.join(self.dir, "none.safetensors")), {})
        self.assertEqual(sidecar.read_safetensors_header(os.path.join(self.dir, "x.ckpt")), {})

    def test_a_giant_header_is_not_read(self):
        """The parser holds up the whole program: a header of 60 MB for more than five seconds."""
        model = make_model(self.model, {"__metadata__": {"ss_output_name": "x" * sidecar.MAX_HEADER}},
                           size=sidecar.MAX_HEADER + 4096)
        self.assertEqual(sidecar.read_safetensors_header(model), {})
        self.assertLessEqual(sidecar.MAX_HEADER, 10_000_000)

    def test_training_fields(self):
        self.model_with(ss_network_dim="16", ss_steps="None", ss_output_name="x",
                        ss_tag_frequency=json.dumps({"10_a": {"1girl": 3, " hat ": 9}, "5_b": {"1girl": 8}}))
        fields = sidecar.training_fields(sidecar.read_safetensors_header(self.model))
        self.assertEqual(fields, {"network_dim": "16", "output_name": "x", "tags": ["1girl", "hat"]})
        self.assertEqual(sidecar.training_fields({}), {})
        self.assertEqual(sidecar.training_fields({"__metadata__": {"ss_tag_frequency": "{"}}), {})


if __name__ == "__main__":
    unittest.main()
