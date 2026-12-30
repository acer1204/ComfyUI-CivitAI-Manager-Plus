"""What becomes of a click on 下載: choosing files, folders and names, and what is refused."""

import json
import os
import unittest
from pathlib import Path

import helpers
from test_download import DownloadCase, content, until

from lmp import downloader
from lmp.sidecar import write_civitai_meta
from lmp.util import LmpError


class Plan(DownloadCase):
    async def add(self, *items, **options):
        return await self.downloads.add([dict(zip(("model_id", "version_id", "file_id"), item)) for item in items],
                                        **options)

    def codes(self, result):
        return [(skip["version_id"], skip["code"]) for skip in result["skipped"]]

    def two_files(self, version_id=11):
        small = self.file(f"{version_id} fp16.safetensors", content(version_id), version_id * 10)
        big = self.file(f"{version_id} fp32.safetensors", content(version_id + 100), version_id * 10 + 1, primary=False)
        return self.version(version_id, small, big)

    async def test_a_name_in_a_workflow_keeps_its_file(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(1), 5)),
                            self.version(12, self.file("A.safetensors", content(2), 6)),
                            self.version(13, self.file("a.safetensors", content(3), 7))])
        old = await self.start(1, 11, folder="SDXL 1.0/作者")
        await self.finished(old)
        new = await self.start(1, 12)
        await self.finished(new)
        self.assertEqual(new["_path"], self.rig.path("SDXL 1.0", "style", "A_v12.safetensors"))
        os.remove(old["_path"])  # the name is free again, although the library does not know it yet
        self.assertEqual((await self.start(1, 13))["file_name"], "a.safetensors")

    async def test_several_files(self):
        self.client.add(1, [self.two_files(11), self.two_files(12)])
        result = await self.add((1, 11))
        self.assertEqual((result["added"], self.activity.rows()), ([], []))
        choice, = result["choose"]
        self.assertEqual((choice["model_id"], choice["version_id"], choice["name"]), (1, 11, "模型 A"))
        self.assertEqual([(f["id"], f["primary"], f["installed"]) for f in choice["files"]],
                         [(110, True, False), (111, False, False)])

        result = await self.add((1, 11, 111))
        self.assertEqual(result["added"][0]["file_name"], "11 fp32.safetensors")
        await self.finished(self.activity.get(result["added"][0]["id"]))
        # The other file of the same version is a different download, this one is not.
        self.assertEqual(self.codes(await self.add((1, 11, 111))), [(11, "installed")])
        files = (await self.downloads.resolve(1, 11))["files"]
        self.assertEqual([f["installed"] for f in files], [False, True])

        result = await self.add((1, 11), (1, 12))
        self.assertEqual(result["choose"], [])
        self.assertEqual([row["file_name"] for row in result["added"]], ["11 fp16.safetensors", "12 fp16.safetensors"])
        self.assertEqual(result["multi_file"][1], {"name": "模型 A", "file_name": "12 fp16.safetensors"})
        self.assertIn(("models", (1,)), self.client.asked)

    async def test_refused(self):
        def one(id, name="x.safetensors", version=None, **file):
            return self.version(id, self.file(f"{id} {name}", content(id, 1000), id, **file), **(version or {}))

        self.client.add(1, [
            one(11, virusScanResult="Danger"), one(12, "x.ckpt", pickleScanResult="Pending"),
            one(13, virusScanResult="Pending"), one(14, version={"paidAccess": {"permanent": False}}),
            self.version(15, self.file("readme.zip", b"x", 15, type="Archive"))])
        self.client.add(2, [one(21)], type="Wildcards")
        result = await self.add((1, 11), (1, 12), (1, 13), (1, 14), (1, 15), (2, 21), (3, 31), (1, 99))
        self.assertEqual(self.codes(result), [
            (11, "unsafe_file"), (12, "needs_confirm"), (14, "paid"), (15, "unsupported_type"),
            (21, "unsupported_type"), (31, "not_found"), (99, "not_found")])
        self.assertEqual([added["version_id"] for added in result["added"]], [13])
        self.assertEqual(self.codes(await self.add((2, 21))), [(21, "unsupported_type")])
        with self.assertRaises(LmpError) as caught:
            await self.downloads.resolve(2)
        self.assertEqual(caught.exception.code, "unsupported_type")
        result = await self.downloads.add([{"model_id": 1, "version_id": 12, "confirm_unsafe": True},
                                           {"model_id": 1, "version_id": 11, "confirm_unsafe": True}])
        self.assertEqual((len(result["added"]), self.codes(result)), (1, [(11, "unsafe_file")]))

    async def test_queued_twice(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(1), 5))])
        self.served.delay = 0.05
        row = await self.start()
        self.assertEqual(self.codes(await self.add((1, 11))), [(11, "queued")])
        self.assertEqual(self.downloads.queued_versions(), {11: row["id"]})
        self.served.delay = 0
        await self.finished(row)
        self.assertEqual(self.downloads.queued_versions(), {})
        self.assertEqual(self.codes(await self.add((1, 11), (1, 11))), [(11, "installed")] * 2)

    async def test_click_on_a_failed_one_tries_again(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(1), 5))])
        self.served.statuses = [404]
        row = await self.start()
        await self.finished(row, "attention")
        result = await self.add((1, 11))
        self.assertEqual(result["added"][0]["id"], row["id"])
        await self.finished(row)

    async def test_already_there_without_any_data(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(1), 5)),
                            self.version(12, self.file("b.safetensors", content(2), 6)),
                            self.version(13, self.file("c.safetensors", content(3), 7))])
        Path(self.rig.path("my own name.safetensors")).write_bytes(content(1))   # found by size and AutoV1
        Path(self.rig.path("other.safetensors")).write_bytes(content(4))         # same size, other content
        hashed = self.rig.path("deep.safetensors", category="checkpoints")       # found by its computed hash
        Path(hashed).write_bytes(content(2))
        await self.rig.hasher.sha256(hashed)
        await self.rig.library.scan("loras")
        result = await self.add((1, 11), (1, 12), (1, 13))
        self.assertEqual(self.codes(result), [(11, "installed"), (12, "installed")])

    async def test_file_that_was_deleted_by_hand_is_not_installed(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(1), 5))])
        row = await self.start()
        await self.finished(row)
        os.unlink(row["_path"])
        again = await self.start()
        await self.finished(again)
        self.assertEqual(again["file_name"], "a.safetensors")

    async def test_resolve_and_other_places(self):
        self.client.add(1, [self.version(12, self.file("b.safetensors", content(2), 6)),
                            self.version(11, self.file("a.safetensors", content(1), 5))], creator=None)
        extra = self.rig.env.add_root("loras", "Lora 2")
        plan = await self.downloads.resolve(1)
        self.assertEqual((plan["version_id"], plan["category"], plan["folder"], plan["root_index"], plan["file_id"]),
                         (12, "loras", "SDXL 1.0/style", 0, 6))
        self.assertEqual([root["name"] for root in plan["roots"]], ["loras", "Lora 2"])
        row = await self.start(1, 11, root_index=1, folder="自選/x")
        self.assertEqual(row["_path"], os.path.join(extra, "自選", "x", "a.safetensors"))
        await self.finished(row)
        row = await self.start(1, 12, category="checkpoints", folder="")
        await self.finished(row)
        self.assertEqual(row["_path"], self.rig.path("b.safetensors", category="checkpoints"))
        self.assertEqual(self.rig.library.get(row["installed_id"]).category, "checkpoints")

    async def test_bad_places(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(1), 5))])
        for code, options in (("bad_name", {"folder": "../x"}), ("bad_name", {"folder": "C:/x"}),
                              ("bad_name", {"folder": ".hidden"}), ("bad_root", {"root_index": 7}),
                              ("bad_root", {"root_index": -1}), ("bad_category", {"category": "nope"})):
            with self.assertRaises(LmpError) as caught:
                await self.add((1, 11), **options)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.activity.rows(), [])

    async def test_names_from_civitai_are_cleaned(self):
        self.rig.settings.update({"path_template": "{type}/{author}"})
        self.client.add(1, [self.version(11, self.file("../..\\a:b?.safetensors", content(1), 5)),
                            self.version(12, self.file("名" * 300 + ".safetensors", content(2), 6))],
                        creator="..\\evil/con")
        row = await self.start(1, 11)
        await self.finished(row)
        self.assertEqual(os.path.basename(row["_path"]), "a_b_.safetensors")
        self.assertEqual(os.path.dirname(os.path.dirname(row["_path"])), self.rig.path("LORA"))
        long = await self.start(1, 12)
        await self.finished(long)
        self.assertTrue(long["file_name"].endswith("名.safetensors"))
        self.assertTrue(os.path.exists(long["_path"]))

    async def test_cover_choice(self):
        png = Path(helpers.make_png(os.path.join(self.base, "c.png"))).read_bytes()
        mp4 = b"\0\0\0\x20ftypisom" + b"\0" * 100
        adult = {"url": self.files.add_picture(png), "type": "image", "nsfwLevel": 8}
        mild = {"url": self.files.add_picture(png), "type": "image", "nsfwLevel": 2}
        video = {"url": self.files.add_picture(mp4, "mp4"), "type": "video", "nsfwLevel": 1}
        self.client.add(1, [
            self.version(11, self.file("a.safetensors", content(1), 5), images=[adult, mild]),
            self.version(12, self.file("b.safetensors", content(2), 6), images=[adult, mild]),
            self.version(13, self.file("c.safetensors", content(3), 7), images=[video, mild]),
            self.version(14, self.file("d.safetensors", content(4), 8))])
        names, levels = {}, {}
        for version_id, mode in ((11, "hide"), (12, "blur"), (13, "hide"), (14, "hide")):
            self.rig.settings.update({"nsfw_mode": mode})
            row = await self.start(1, version_id)
            await self.finished(row)
            entry = self.rig.library.get(row["installed_id"])
            names[version_id] = entry.preview and os.path.basename(entry.preview)
            levels[version_id] = entry.meta["nsfw_level"]
            self.assertIsNone(row["warning"])
        self.assertEqual(names, {11: "a.preview.png", 12: "b.preview.png", 13: "c.preview.mp4", 14: None})
        self.assertEqual((levels[11], levels[12], levels[13]), (2, 8, 1))
        shown = [path.split("/")[2] for path in self.files.shown]
        order = list(self.files.pictures)
        self.assertEqual(shown, [order[1], order[0], order[2]])

    async def test_save_without_a_model(self):
        self.client.add(1, [self.version(12, self.file("b.safetensors", content(2), 6)),
                            self.version(11, self.file("a.safetensors", content(1), 5))])
        self.examples.first = "running"
        id = await self.downloads.save(1, "all")
        row = self.activity.get(id)
        await until(lambda: row["examples"])
        self.assertEqual(self.examples.calls[0], ("info", 1, "user"))
        self.assertEqual((row["kind"], row["version_id"], row["examples"]["expected"]), ("save", None, 8))
        self.assertEqual(await self.downloads.save(1, "all"), id)
        self.examples.set(12, "done")
        self.assertEqual((row["status"], row["examples"]["saved"]), ("running", 4))
        self.examples.set(11, "none")
        self.assertEqual(row["status"], "done")
        self.assertFalse(self.served.requests)
        self.assertEqual(self.downloads.queued_versions(), {})
        with self.assertRaises(LmpError):
            await self.downloads.save(1, [99])
        with self.assertRaises(LmpError):
            await self.downloads.save(1, [])

    async def test_clear_done(self):
        self.client.add(1, [self.version(11, self.file("a.safetensors", content(1), 5)),
                            self.version(12, self.file("b.safetensors", content(2), 6))])
        self.files.files["6"].statuses = [404]
        good, bad = await self.start(1, 11), await self.start(1, 12)
        await self.finished(good)
        await self.finished(bad, "attention")
        await self.downloads.clear_done()
        self.assertEqual(self.activity.rows(), [bad])
        await self.downloads.cancel_all()
        self.assertEqual(self.activity.rows(), [])


class Paths(unittest.TestCase):
    def test_default_root(self):
        roots = [os.path.join("m", "unet"), os.path.join("m", "diffusion_models")]
        self.assertEqual(downloader.default_root_index(roots, "diffusion_models"), 1)
        self.assertEqual(downloader.default_root_index(roots, "loras"), 0)

    def test_free_path(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            def free(name, reserved=()):
                path = downloader._free_path(folder, name, 7, {downloader._stem_key(os.path.join(folder, r))
                                                               for r in reserved}, "row")
                return os.path.basename(path)

            self.assertEqual(free("a.safetensors"), "a.safetensors")
            self.assertEqual(free("a.safetensors", ["a.ckpt"]), "a_v7.safetensors")
            self.assertEqual(free("a.safetensors", ["a.x", "a_v7.x"]), "a_v7_2.safetensors")
            Path(folder, "b.gguf").write_bytes(b"")
            Path(folder, "c.preview.png").write_bytes(b"")
            Path(folder, "d.json").write_text("[1]")
            for name in "bcd":
                self.assertEqual(free(f"{name}.safetensors"), f"{name}_v7.safetensors")
            write_civitai_meta(os.path.join(folder, "e.safetensors"), {"version_id": 7})
            self.assertEqual(free("e.safetensors"), "e.safetensors")
            self.assertEqual(json.loads(Path(folder, "e.json").read_text()), {"version_id": 7})

    @unittest.skipUnless(os.name == "nt", "only Windows limits the path")
    def test_long_folder_shortens_the_name(self):
        folder = os.path.join("C:\\", "x" * 150)
        path = downloader._free_path(folder, "n" * 200 + ".safetensors", 7, set(), "12345678")
        self.assertLessEqual(len(downloader._part_path(path, "12345678")), 259)
        with self.assertRaises(LmpError) as caught:
            downloader._free_path(os.path.join("C:\\", "x" * 230), "n.safetensors" * 5, 7, set(), "12345678")
        self.assertEqual(caught.exception.code, "path_too_long")


if __name__ == "__main__":
    unittest.main()
