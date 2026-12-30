import importlib
import logging
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import helpers


class FakeComfy:
    """folder_paths, comfy.utils and comfy.sd with the signatures of ComfyUI 0.32."""

    def __init__(self, base, metadata=True):
        self.root = os.path.join(base, "loras")
        os.makedirs(self.root, exist_ok=True)
        self.loaded = []
        self.applied = []
        self.modules = {name: types.ModuleType(name) for name in ("comfy", "comfy.sd", "comfy.utils", "folder_paths")}
        self.modules["comfy"].sd = self.modules["comfy.sd"]
        self.modules["comfy"].utils = self.modules["comfy.utils"]
        self.modules["folder_paths"].get_filename_list = self.names
        self.modules["folder_paths"].get_full_path = self.full_path
        if metadata:
            self.modules["comfy.utils"].load_torch_file = self.load_torch_file
            self.modules["comfy.sd"].load_lora_for_models = self.load_lora_for_models
        else:
            self.modules["comfy.utils"].load_torch_file = \
                lambda ckpt, safe_load=False, device=None: self.load_torch_file(ckpt, safe_load, device)
            self.modules["comfy.sd"].load_lora_for_models = \
                lambda model, clip, lora, sm, sc: self.load_lora_for_models(model, clip, lora, sm, sc)

    def names(self, category):
        assert category == "loras"
        found = [os.path.relpath(os.path.join(folder, name), self.root)
                 for folder, _, names in os.walk(self.root) for name in names if name.endswith(".safetensors")]
        return sorted(found)

    def full_path(self, category, name):
        path = os.path.join(self.root, name)
        return path if os.path.isfile(path) else None

    def load_torch_file(self, ckpt, safe_load=False, device=None, return_metadata=False):
        assert safe_load
        self.loaded.append(os.path.basename(ckpt))
        weights = {"file": os.path.basename(ckpt)}
        return (weights, {"ss": "1"}) if return_metadata else weights

    def load_lora_for_models(self, model, clip, lora, strength_model, strength_clip, lora_metadata=None):
        self.applied.append((lora["file"], strength_model, strength_clip, lora_metadata))
        return model + [lora["file"]], None if clip is None else clip + [lora["file"]]


class Loader(unittest.TestCase):
    metadata = True

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.comfy = FakeComfy(folder.name, self.metadata)
        self.words = {}
        sidecar = types.ModuleType("lmp.sidecar")
        sidecar.trained_words = lambda path: self.words.get(os.path.basename(path), [])
        sys.modules.pop("lmp.nodes", None)
        patch = mock.patch.dict(sys.modules, {**self.comfy.modules, "lmp.sidecar": sidecar})
        patch.start()
        self.addCleanup(patch.stop)
        self.nodes = importlib.import_module("lmp.nodes")
        self.node = self.nodes.LoraLoaderPlus()

    def file(self, name, seed=0):
        return helpers.make_model(os.path.join(self.comfy.root, name), seed=seed)


class Load(Loader):
    def test_applies_in_order(self):
        self.file("a.safetensors")
        self.file("水彩/b c.safetensors")
        text = "<lora:水彩/b c:0.5:0.25>\n// <lora:gone:1>\n<lora:a:-1>"
        model, clip, _, loaded = self.node.load([], text, [])
        self.assertEqual(model, ["b c.safetensors", "a.safetensors"])
        self.assertEqual(clip, model)
        self.assertEqual(self.comfy.applied, [("b c.safetensors", 0.5, 0.25, {"ss": "1"}),
                                              ("a.safetensors", -1.0, -1.0, {"ss": "1"})])
        self.assertEqual(loaded, "<lora:水彩/b c:0.5:0.25> <lora:a:-1>")

    def test_empty_list_changes_nothing(self):
        self.assertEqual(self.node.load(["m"], "", ["c"]), (["m"], ["c"], "", ""))

    def test_without_clip(self):
        self.file("a.safetensors")
        model, clip, _, _ = self.node.load([], "<lora:a:1>")
        self.assertEqual((model, clip), (["a.safetensors"], None))

    def test_zero_strength_is_not_loaded(self):
        self.file("a.safetensors")
        self.node.load([], "<lora:a:0>", [])
        self.node.load([], "<lora:a:0:1>")
        self.assertEqual(self.comfy.loaded, [])
        self.node.load([], "<lora:a:0:1>", [])
        self.assertEqual(self.comfy.loaded, ["a.safetensors"])

    def test_missing_files_are_named_together(self):
        self.file("a.safetensors")
        with self.assertRaises(FileNotFoundError) as caught:
            self.node.load([], "<lora:gone:1><lora:a:1><lora:sub/lost:1><lora:gone:1>", [])
        message = str(caught.exception)
        self.assertEqual(message, "找不到這些 LoRA 檔案：gone、sub/lost\nLoRA files not found: gone、sub/lost")
        self.assertEqual(self.comfy.loaded, [])

    def test_ambiguous_name_warns(self):
        self.file("x/a.safetensors")
        self.file("y/a.safetensors")
        with self.assertLogs("lora_manager_plus", logging.WARNING):
            self.node.load([], "<lora:a:1>", [])

    def test_file_from_another_folder_warns(self):
        self.file("Flux/a.safetensors")
        self.file("b.safetensors")
        with self.assertLogs("lora_manager_plus", logging.WARNING) as caught:
            self.node.load([], "<lora:sdxl/a:1>", [])
            self.node.load([], "<lora:old\\b:1>", [])
        self.assertEqual([record.args for record in caught.records],
                         [("sdxl/a", os.path.join("Flux", "a.safetensors")), ("old\\b", "b.safetensors")])
        with self.assertNoLogs("lora_manager_plus", logging.WARNING):
            self.node.load([], "<lora:flux/A:1><lora:a:1><lora:b:1>", [])

    def test_keeps_only_the_files_of_the_last_run(self):
        for name in ("a", "b"):
            self.file(f"{name}.safetensors")
        self.node.load([], "<lora:a:1><lora:b:1>", [])
        self.node.load([], "<lora:a:0.5>", [])
        self.assertEqual(self.comfy.loaded, ["a.safetensors", "b.safetensors"])
        self.assertEqual([os.path.basename(key[0]) for key in self.node._files], ["a.safetensors"])
        path = self.file("a.safetensors", seed=5)
        os.utime(path, ns=(1, 1))
        self.node.load([], "<lora:a:0.5>", [])
        self.assertEqual(self.comfy.loaded, ["a.safetensors", "b.safetensors", "a.safetensors"])
        self.assertEqual(len(self.node._files), 1)

    def test_trigger_words(self):
        for name in ("a", "b", "off"):
            self.file(f"{name}.safetensors")
        self.words = {"a.safetensors": ["girl, red hair, ", "ink"], "b.safetensors": ["ink", ""], "off.safetensors": ["no"]}
        words = self.node.load([], "<lora:a:1>\n<lora:b:1>\n//<lora:off:1>", [])[2]
        self.assertEqual(words, "girl, red hair, ink")


class LoadWithOldComfyUI(Loader):
    metadata = False

    def test_no_metadata(self):
        self.file("a.safetensors")
        self.node.load([], "<lora:a:1>", [])
        self.assertEqual(self.comfy.applied, [("a.safetensors", 1.0, 1.0, None)])


class IsChanged(Loader):
    def value(self, text="<lora:a:1>\n//<lora:b:1>"):
        return self.nodes.LoraLoaderPlus.IS_CHANGED(loras=text, model=None, clip=None)

    def test_only_files_and_trigger_words_count(self):
        path = self.file("a.safetensors")
        other = self.file("b.safetensors")
        self.words = {"a.safetensors": ["ink"]}
        before = self.value()
        helpers.make_png(os.path.join(self.comfy.root, "a.preview.png"))
        with open(os.path.join(self.comfy.root, "a.json"), "w", encoding="utf-8") as f:
            f.write('{"lmp": {"notes": "x"}}')
        os.utime(other, ns=(5, 5))
        self.words["b.safetensors"] = ["switched off"]
        self.assertEqual(self.value(), before)

        self.words["a.safetensors"] = ["ink", "wash"]
        with_words = self.value()
        self.assertNotEqual(with_words, before)
        os.utime(path, ns=(5, 5))
        self.assertNotEqual(self.value(), with_words)

    def test_missing_file_and_linked_text(self):
        self.assertIsInstance(self.value("<lora:gone:1>"), str)
        self.assertEqual(self.value(None), self.value(""))


class Definition(Loader):
    def test_shape(self):
        self.assertEqual(list(self.nodes.NODE_CLASS_MAPPINGS), ["LMP_LoraLoader"])
        self.assertEqual(self.nodes.NODE_DISPLAY_NAME_MAPPINGS, {"LMP_LoraLoader": "LoRA Loader Plus"})
        cls = self.nodes.LoraLoaderPlus
        inputs = cls.INPUT_TYPES()
        self.assertEqual({name: spec[0] for name, spec in inputs["required"].items()}, {"model": "MODEL", "loras": "STRING"})
        self.assertEqual(inputs["optional"]["clip"][0], "CLIP")
        self.assertEqual(cls.RETURN_TYPES, ("MODEL", "CLIP", "STRING", "STRING"))
        self.assertEqual(cls.RETURN_NAMES, ("MODEL", "CLIP", "trigger_words", "loaded_loras"))
        self.assertEqual(len(cls.OUTPUT_TOOLTIPS), len(cls.RETURN_TYPES))


if __name__ == "__main__":
    unittest.main()
