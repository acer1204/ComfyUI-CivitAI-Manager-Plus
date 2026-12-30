"""Models that ComfyUI-Lora-Manager has managed: what the check for updates completes, with a mock CivitAI."""

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import unquote, urlsplit

import helpers
from PIL import Image
from test_routes import Case, content, until

from lmp import examples, older, sidecar
from lmp.sidecar import read_meta
from lmp.util import entry_id

SHA = "ab" * 32


def every_address(url):
    return True


class OlderCase(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.pictures = Path(self.env.data_dir).parent / "舊的 範例圖"
        self.pictures.mkdir()
        settings = Path(self.env.data_dir).parent / "old" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"example_images_path": str(self.pictures), "civitai_api_key": "secret"}), "utf-8")
        self.env.older_files = [str(settings)]

    def managed(self, name="舊 #1", model_id=100, version_id=1001, seed=1, civitai=None, sha=SHA, **data):
        """A model file with the data of that program beside it. Returns the path of the model."""
        path = Path(self.root, f"{name}.safetensors")
        helpers.make_model(str(path), seed=seed)
        if civitai is None:
            model = self.mock._model_json(self.mock._models[model_id])
            version = next(item for item in model["modelVersions"] if item["id"] == version_id)
            civitai = {**version, "modelId": model_id, "creator": model["creator"],
                       "model": {key: model[key] for key in ("name", "type", "tags")}}
        about = {"file_name": name, "sha256": sha, "from_civitai": True, "base_model": "SDXL 1.0", "favorite": False,
                 "tags": civitai.get("model", {}).get("tags", []), "notes": "", "usage_tips": "{}", "civitai": civitai}
        path.with_suffix(".metadata.json").write_text(json.dumps({**about, **data}), "utf-8")
        return path

    def change(self, path, **civitai):
        """Change what that program says about a model on CivitAI."""
        file = path.with_suffix(".metadata.json")
        data = json.loads(file.read_text("utf-8"))
        data["civitai"].update(civitai)
        file.write_text(json.dumps(data), "utf-8")

    def ours(self, path, **data):
        path.with_suffix(".json").write_text(json.dumps(data), "utf-8")

    def words(self, path):
        return read_meta(str(path))["trained_words"]

    def bytes_saved(self, model_id=100, version_id=1001):
        folder = Path(self.env.models_dir, "lmp_examples", str(model_id), str(version_id))
        return {path.read_bytes() for path in folder.glob("*.*")}

    def picture(self, name, width=64, height=96, sha=SHA, color=(1, 2, 3)):
        return Path(helpers.make_png(str(self.pictures / sha / name), width, height, color))

    async def check(self, **scope):
        """「檢查更新」, and everything it starts. Returns the result of the task."""
        task = await self.page.task((await self.page.post("updates/check", scope or {"category": "loras"}))["task"])
        await self.quiet()
        return task["result"]

    async def refresh(self, **scope):
        """「重新整理」. Returns how many models it takes."""
        scope = scope or {"category": "loras"}
        await self.scanned()
        await self.services.library.scan("loras", force=True)
        models = (await self.page.post("repair/estimate", scope))["models"]
        if models:
            await self.page.post("repair", scope)
            await self.quiet()
        return models

    async def quiet(self):
        async def ended():
            rows = (await self.page.get("downloads"))["rows"]
            return all(row["status"] not in ("queued", "running") for row in rows)

        await until(ended)

    async def cards(self):
        return (await self.page.get("models", category="loras"))["items"]

    async def shown(self, model_id=100, version_id=1001):
        return await self.services.examples.load_images(model_id, version_id)


class CheckForUpdates(OlderCase):
    async def test_examples_trigger_words_and_favorites(self):
        self.publish(images=3)
        self.mock.version(1001).trained_words = ["wash", "paper"]
        path = self.managed(favorite=True, notes="我的筆記", usage_tips='{"strength": 0.7}')
        old = path.with_suffix(".metadata.json")
        before = old.read_bytes()
        about = json.loads(before)
        about["civitai"]["trainedWords"] = ["wash", "我加的詞"]
        about["tags"] = ["style", "我的標籤"]
        old.write_text(json.dumps(about), "utf-8")
        before = old.read_bytes()
        await self.scanned()
        self.assertEqual((await self.page.get("models", category="loras"))["to_import"], 1)

        self.assertEqual(await self.check(), {"updates": 0, "importing": 1})
        card, = await self.cards()
        self.assertEqual((card["examples"]["state"], card["examples"]["saved"]), ("done", 3))
        self.assertEqual(len(self.saved()), 3)
        meta = read_meta(str(path))
        self.assertEqual((meta["trained_words"], meta["tags"]), (["wash", "我加的詞", "paper"], ["style", "我的標籤"]))
        self.assertEqual((meta["notes"], meta["strength_model"], meta["to_import"]), ("我的筆記", 0.7, False))
        self.assertTrue(card["favorite"])
        self.assertTrue(card["preview"])
        self.assertEqual(old.read_bytes(), before)  # the older program can still use its data

        # Once is enough: what the user changes or deletes afterwards stays so.
        self.assertEqual((await self.page.get("models", category="loras"))["to_import"], 0)
        await self.services.examples.delete_version(100, 1001)
        asked = self.mock.count("/api/")
        self.assertEqual(await self.check(), {"updates": 0})
        self.assertEqual(self.saved(), [])
        self.assertLessEqual(self.mock.count("/api/") - asked, 1)

    async def test_newer_version_is_found_too(self):
        self.publish(images=1)
        path = self.managed()
        self.mock.add_version(100, 1002, "v2", published_at="2026-06-01T00:00:00.000Z")
        await self.scanned()
        self.assertEqual(await self.check(), {"updates": 1, "importing": 1})
        self.assertEqual(read_meta(str(path))["version_id"], 1001)

    async def test_switched_off(self):
        self.publish(images=1)
        path = self.managed()
        await self.scanned()
        await self.page.post("settings", {"patch": {"import_on_check": False}})
        self.assertEqual(await self.check(), {"updates": 0})
        self.assertTrue(read_meta(str(path))["to_import"])
        self.assertEqual(await self.page.error("settings", {"patch": {"import_on_check": "yes"}}), "bad_setting")

    async def test_only_the_given_models(self):
        self.publish(images=1)
        self.publish(version_id=1002, seed=2, images=1)
        first, second = self.managed("a"), self.managed("b", version_id=1002, seed=2)
        await self.scanned()
        self.assertEqual((await self.check(ids=[entry_id(str(second))]))["importing"], 1)
        self.assertEqual([read_meta(str(path))["to_import"] for path in (first, second)], [True, False])

    async def test_models_of_this_manager_are_left_alone(self):
        self.publish(images=2)
        await self.scanned()
        await self.download()
        await self.services.examples.delete_version(100, 1001)
        self.assertEqual(await self.check(), {"updates": 0})
        self.assertEqual(self.saved(), [])

    async def test_without_a_network_it_is_tried_again(self):
        self.publish(images=2)
        path = self.managed()
        await self.scanned()
        self.mock.fail("/api/", 500, times=100)
        await self.check()
        self.assertTrue(read_meta(str(path))["to_import"])
        self.mock.clear_faults()
        self.assertEqual((await self.check())["importing"], 1)
        self.assertFalse(read_meta(str(path))["to_import"])
        self.assertEqual(len(self.saved()), 2)

    async def test_the_button_does_the_same(self):
        self.publish(images=2)
        self.managed()
        self.model("unknown.safetensors", seed=5)
        await self.scanned()
        found = await self.page.post("repair/estimate", {"category": "loras", "to_import": True})
        self.assertEqual((found["models"], found["others"]), (1, 1))
        row = await self.page.post("repair", {"category": "loras", "to_import": True})
        row = await self.page.finished(row["row_id"])
        self.assertEqual((row["count"], row["ok"]), (1, 1))
        self.assertEqual(len(self.saved()), 2)


class Words(OlderCase):
    """No word, tag or favourite of the user is lost, and none of another model comes in."""

    async def test_match_that_the_user_has_corrected(self):
        self.publish(images=1)
        self.mock.add_model(200, "wrong")
        self.mock.add_version(200, 2001, trained_words=["wrongword"])
        path = self.managed(model_id=200, version_id=2001, favorite=True)
        self.ours(path, model_id=100, version_id=1001, trained_words=["wash"])
        await self.scanned()
        self.assertEqual((await self.check())["importing"], 1)
        self.assertEqual(self.words(path), ["wash"])
        self.assertTrue((await self.cards())[0]["favorite"])

    async def test_link_to_another_model(self):
        self.publish(images=1)
        self.mock.add_model(200, "wrong")
        self.mock.add_version(200, 2001, trained_words=["wrongword"])
        path = self.managed(model_id=200, version_id=2001)
        await self.scanned()
        await self.page.post(f"models/{entry_id(str(path))}/link", {"ref": "https://civitai.com/models/100?modelVersionId=1001"})
        await self.quiet()
        self.assertEqual((self.words(path), read_meta(str(path))["to_import"]), (["wash"], False))

    async def test_link_after_a_check_that_found_nothing(self):
        path = self.managed(seed=8, civitai={"trainedWords": ["mine"]}, tags=["mytag"])
        await self.scanned()
        await self.check()
        self.assertEqual(self.words(path), ["mine"])
        self.publish(images=1)
        await self.page.post(f"models/{entry_id(str(path))}/link", {"ref": "https://civitai.com/models/100?modelVersionId=1001"})
        meta = read_meta(str(path))
        self.assertEqual((meta["trained_words"], meta["tags"]), (["mine", "wash"], ["style", "mytag"]))

    async def test_gone_model_uploaded_again(self):
        self.publish(images=1)
        path = self.managed(seed=8)
        self.change(path, trainedWords=["wash", "mine"])
        self.mock.remove_model(100)
        await self.scanned()
        await self.check()
        self.publish(model_id=300, version_id=3001, images=1)
        await self.page.post(f"models/{entry_id(str(path))}/link", {"ref": "https://civitai.com/models/300"})
        self.assertEqual(self.words(path), ["wash", "mine"])

    async def test_newer_data_of_a_gone_model_stays(self):
        self.publish(images=1)
        path = self.managed()
        self.change(path, trainedWords=[])
        self.ours(path, model_id=100, version_id=1001, model_name="New name", trained_words=["wash", "brush"])
        self.mock.remove_model(100)
        await self.scanned()
        await self.check()
        meta = read_meta(str(path))
        self.assertEqual((meta["model_name"], meta["trained_words"], meta["content_type"]), ("New name", ["wash", "brush"], "LORA"))

    async def test_words_that_were_hidden_here(self):
        self.publish(images=1)
        hidden, deleted = self.managed("hidden"), self.managed("deleted", seed=2)
        for path in (hidden, deleted):
            self.change(path, trainedWords=["wash", "mine"])
        self.ours(hidden, model_id=100, version_id=1001, trained_words=["wash"], lmp={"trained_words": ["wash", "new here"]})
        self.ours(deleted, lmp={"trained_words": ["wash"]})  # the user saw both words and has deleted one
        await self.scanned()
        await self.check()
        self.assertEqual((self.words(hidden), self.words(deleted)), (["wash", "new here", "mine"], ["wash"]))

    async def test_words_follow_a_corrected_link(self):
        self.publish(images=1)
        self.mock.add_version(100, 1002, trained_words=["v2word"])
        path = self.managed(seed=8, civitai={"trainedWords": ["mine"]}, tags=["mytag"])
        await self.scanned()
        for version_id, words in ((1001, ["mine", "wash"]), (1002, ["v2word", "mine"])):
            ref = f"https://civitai.com/models/100?modelVersionId={version_id}"
            await self.page.post(f"models/{entry_id(str(path))}/link", {"ref": ref})
            self.assertEqual(self.words(path), words)
        self.assertEqual(read_meta(str(path))["tags"], ["style", "mytag"])
        # A list that the user has shortened is left alone.
        await self.services.fileops.edit(self.services.library.entries("loras")[0], lambda meta: {"trained_words": ["mine"]})
        await self.page.post(f"models/{entry_id(str(path))}/link", {"ref": "https://civitai.com/models/100?modelVersionId=1001"})
        self.assertEqual(self.words(path), ["mine"])

    async def test_word_that_the_author_has_taken_back(self):
        self.publish(images=1)
        path = self.managed()
        self.ours(path, model_id=100, version_id=1001, trained_words=["wash", "brush"])
        await self.scanned()
        await self.check()
        self.assertEqual(self.words(path), ["wash", "brush"])

    async def test_copies_that_are_merged_after_the_check(self):
        first = self.managed("a", seed=8, civitai={"trainedWords": ["mine"]}, tags=["mytag"])
        second = self.managed("b", seed=8, civitai={"trainedWords": ["other"]}, tags=["btag"])
        await self.scanned()
        await self.check()
        await self.page.delete(ids=[entry_id(str(first))], keep=entry_id(str(second)))
        meta = read_meta(str(second))
        self.assertEqual((set(meta["trained_words"]), set(meta["tags"])), ({"mine", "other"}, {"mytag", "btag"}))

    async def merged(self, first, second):
        await self.page.delete(ids=[entry_id(str(first))], keep=entry_id(str(second)))
        self.assertFalse(first.exists())
        return read_meta(str(second))

    async def test_kept_copy_does_not_lose_its_words(self):
        """The list of the other copy is ours, and the kept one has its own still from the older manager."""
        self.publish(images=1)
        ref = {"ref": "https://civitai.com/models/100?modelVersionId=1001"}
        for n, change in enumerate(("link", "edit", "link without older data")):
            data = {} if n == 2 else {"civitai": {"trainedWords": ["mine"]}, "tags": ["atag"]}
            first = self.managed(f"a{n}", seed=8 + n, **{"civitai": {}, **data})
            second = self.managed(f"b{n}", seed=8 + n, civitai={"trainedWords": ["other"]}, tags=["btag"])
            await self.scanned()
            await self.services.library.scan("loras", force=True)
            await self.check()
            id = entry_id(str(first))
            if change == "edit":
                entry = next(entry for entry in self.services.library.entries("loras") if entry.id == id)
                await self.services.fileops.edit(entry, lambda meta: {"trained_words": ["edited"], "tags": ["etag"]})
            else:
                await self.page.post(f"models/{id}/link", ref)
            await self.quiet()
            before = read_meta(str(first))
            await self.merged(first, second)
            await self.check()
            after = read_meta(str(second))
            for key, own in (("trained_words", "other"), ("tags", "btag")):
                self.assertEqual(set(after[key]), {own, *before[key]}, (change, key))
            second.unlink()

    async def test_only_the_other_copy_was_taken_over(self):
        self.publish(images=1)
        first = self.managed("a")
        self.change(first, trainedWords=["wash", "amine"])
        await self.scanned()
        await self.check()
        second = self.managed("b")
        self.change(second, trainedWords=["wash", "bmine"])
        await self.services.library.scan("loras", force=True)
        await self.merged(first, second)
        await self.check()
        self.assertEqual(set(self.words(second)), {"wash", "amine", "bmine"})

    async def test_base_model_that_was_chosen_there(self):
        first = self.managed("a", seed=8, civitai={}, base_model="Pony")
        second = self.managed("b", seed=8, civitai={}, base_model="")
        await self.scanned()
        self.assertEqual((await self.merged(first, second))["base_model"], "Pony")

    async def test_copy_that_is_merged_before_the_check(self):
        self.publish(images=1)
        first, second = self.managed("a", favorite=True), self.managed("b")
        self.change(first, trainedWords=["wash", "mine"])
        await self.scanned()
        await self.page.delete(ids=[entry_id(str(first))], keep=entry_id(str(second)))
        self.assertFalse(first.exists())
        await self.check()
        self.assertEqual(set(self.words(second)), {"wash", "mine"})
        self.assertTrue((await self.cards())[0]["favorite"])


class Merged(OlderCase):
    """「找重複檔案」: whatever has been taken over so far, the copy that stays gets what the user has written."""

    REF = {"ref": "https://civitai.com/models/100?modelVersionId=1001"}

    async def edit(self, path, **lists):
        await self.page.post(f"models/{entry_id(str(path))}/update",
                             {{"words": "trigger_words"}.get(key, key): value for key, value in lists.items()})

    async def link(self, path):
        await self.page.post(f"models/{entry_id(str(path))}/link", self.REF)
        await self.quiet()

    async def merge(self, copy, kept):
        await self.page.task((await self.page.post("duplicates/scan", {"category": "loras"}))["task"])
        await self.page.delete(ids=[entry_id(str(copy))], keep=entry_id(str(kept)))
        self.assertFalse(copy.exists())
        return self.lists(kept)

    def lists(self, path):
        meta = read_meta(str(path))
        return meta["trained_words"], meta["tags"]

    def bare(self, name, like):
        """A copy without any data, as somebody makes it in the Explorer."""
        return Path(shutil.copyfile(like, Path(self.root, f"{name}.safetensors")))

    async def test_what_the_user_has_removed_from_the_other_copy(self):
        self.publish(images=1)
        self.mock.version(1001).trained_words = ["wash", "paper"]
        a, b = self.managed("a", seed=8), self.managed("b", seed=8)
        await self.scanned()
        await self.edit(a, words=["wash"], tags=[])
        self.assertEqual(await self.merge(a, b), (["wash"], []))
        await self.refresh()
        self.assertEqual(self.lists(b), (["wash"], []))

    async def test_kept_copy_without_data(self):
        """Nothing that only the older manager knew may count as data of CivitAI, which the next answer replaces."""
        self.publish(images=1)
        a = self.managed("a", tags=["style", "mytag"], base_model="Pony")
        b = self.bare("b", a)
        self.change(a, trainedWords=["wash", "mine"],
                    customImages=[{"id": "abc", "nsfwLevel": 1, "meta": {"prompt": "my prompt"}}])
        self.picture("custom_abc.png", 40, 40)
        await self.scanned()
        await self.merge(a, b)
        self.assertEqual(await self.refresh(), 1)
        for more in ({}, {"ids": [entry_id(str(b))], "full": True}):
            if more:
                await self.refresh(**more)
            words, tags = self.lists(b)
            self.assertEqual((set(words), set(tags), read_meta(str(b))["base_model"]),
                             ({"wash", "mine"}, {"style", "mytag"}, "Pony"), more)
        own = [image for image in await self.shown() if image.get("own")]
        self.assertEqual([(image["nsfw_level"], image["meta"]["prompt"]) for image in own], [(1, "my prompt")])
        self.assertEqual(await self.refresh(), 0)

    async def test_kept_copy_without_a_match(self):
        self.publish(images=1)
        a = self.managed("a", tags=["style", "mytag"])
        b = self.managed("b", civitai={}, tags=[])
        self.change(a, trainedWords=["wash", "mine"])
        await self.scanned()
        await self.merge(a, b)
        await self.refresh()
        words, tags = self.lists(b)
        self.assertEqual((set(words), set(tags)), ({"wash", "mine"}, {"style", "mytag"}))

    async def test_what_the_user_removes_after_the_merge(self):
        self.publish(images=1)
        a = self.managed("a", seed=8, civitai={}, tags=["style"])
        b = self.managed("b", seed=8, civitai={"trainedWords": ["wash", "mine"]}, tags=["style", "btag"], favorite=True)
        await self.scanned()
        await self.link(a)
        self.assertEqual(await self.merge(a, b), (["wash", "mine"], ["style", "btag"]))
        self.assertTrue((await self.cards())[0]["favorite"])
        await self.edit(b, words=["wash"], tags=["style"])
        await self.refresh()
        self.assertEqual(self.lists(b), (["wash"], ["style"]))

    async def test_what_the_user_had_removed_from_the_kept_copy(self):
        self.publish(images=1)
        b = self.managed("b", seed=8, civitai={"trainedWords": ["bad word"]}, tags=["style", "bad tag"])
        a = self.bare("a", b)
        await self.scanned()
        await self.edit(b, words=[], tags=["style"])
        await self.link(a)
        await self.merge(a, b)
        await self.refresh()
        self.assertNotIn("bad word", self.lists(b)[0])
        self.assertEqual(self.lists(b)[1], ["style"])

    async def test_neither_is_on_civitai(self):
        for n, taken_over in enumerate((True, False)):
            a = self.managed(f"a{n}", seed=8 + n, civitai={"trainedWords": ["mine"]}, tags=["a"])
            b = self.managed(f"b{n}", seed=8 + n, civitai={"trainedWords": ["good", "bad word"]}, tags=["b", "bad tag"])
            await self.scanned()
            await self.services.library.scan("loras", force=True)
            if taken_over:
                await self.refresh()
            await self.edit(b, words=["good"], tags=["b"])
            self.assertEqual(await self.merge(a, b), (["good", "mine"], ["b", "a"]))
            await self.refresh()
            self.assertEqual(self.lists(b), (["good", "mine"], ["b", "a"]))

    async def test_words_that_were_hidden_in_the_kept_copy(self):
        self.publish(images=1)
        a, b = self.managed("a"), self.managed("b")
        self.change(a, trainedWords=["wash", "one"])
        self.change(b, trainedWords=["wash", "one", "two"])
        for path in (a, b):
            self.ours(path, model_id=100, version_id=1001, model_name="x", content_type="LORA",
                      trained_words=["wash"], tags=["style"])
        await self.scanned()
        await self.merge(a, b)
        await self.refresh()
        self.assertEqual(self.lists(b)[0], ["wash", "one", "two"])

    async def test_picture_of_a_kept_copy_that_was_unknown(self):
        self.publish(images=1)
        b = self.managed("b", seed=8, civitai={"customImages": [{"id": "abc", "nsfwLevel": 1, "meta": {"prompt": "mine"}}]})
        self.picture("custom_abc.png", 40, 40)
        await self.scanned()
        await self.check()
        a = self.bare("a", b)
        await self.services.library.scan("loras", force=True)
        await self.link(a)
        await self.merge(a, b)
        self.assertEqual(await self.refresh(), 1)
        self.assertEqual([image["nsfw_level"] for image in await self.shown() if image.get("own")], [1])
        self.assertEqual(await self.refresh(), 0)

    async def test_base_model_of_the_older_manager_and_the_header(self):
        header = {"__metadata__": {"ss_base_model_version": "sdxl_base_v1-0"}}
        for n, chosen in enumerate(("Pony", "")):
            a = self.managed(f"a{n}", civitai={}, base_model=chosen)
            helpers.make_model(str(a), seed=8 + n, header=header)
            b = self.bare(f"b{n}", a)
            await self.scanned()
            await self.services.library.scan("loras", force=True)
            await self.merge(a, b)
            meta = read_meta(str(b))
            self.assertEqual((meta["base_model"], meta["base_model_source"] == "header"),
                             ("Pony", False) if chosen else ("SDXL 1.0", True))


class Levels(OlderCase):
    """A cover or picture is never shown sharper than before."""

    def cover(self, path):
        helpers.make_png(str(path.with_suffix(".preview.png")))

    async def level(self):
        return (await self.cards())[0]["nsfw_level"]

    async def test_cover_whose_level_nobody_knows(self):
        self.publish(images=1)
        path = self.managed(preview_nsfw_level=0)
        self.ours(path, model_id=100, version_id=1001, nsfw_level=16)
        self.cover(path)
        await self.scanned()
        await self.check()
        self.assertEqual(await self.level(), 16)

    async def test_cover_of_the_older_manager_keeps_its_level(self):
        self.publish(images=1)
        path = self.managed(preview_nsfw_level=16)
        self.cover(path)
        await self.scanned()
        await self.check()
        self.assertEqual(await self.level(), 16)
        await self.page.post(f"models/{entry_id(str(path))}/link", {"ref": "https://civitai.com/models/100?modelVersionId=1001"})
        self.assertEqual(await self.level(), 16)

    async def test_new_cover_of_a_gone_model(self):
        self.publish(images=1)
        path = self.managed(seed=8)
        images = json.loads(path.with_suffix(".metadata.json").read_text("utf-8"))["civitai"]["images"]
        images[0]["nsfwLevel"] = 16
        self.change(path, images=images)
        self.ours(path, model_id=100, version_id=1001, nsfw_level=1)
        self.mock.remove_model(100, keep_images=True)
        await self.page.post("settings", {"patch": {"nsfw_mode": "blur"}})
        await self.scanned()
        await self.check()
        self.assertTrue((await self.cards())[0]["preview"])
        self.assertEqual(await self.level(), 16)

    async def test_picture_of_the_user_in_an_adult_model(self):
        self.publish(images=1)
        path = self.managed(seed=8)
        images = json.loads(path.with_suffix(".metadata.json").read_text("utf-8"))["civitai"]["images"]
        images[0]["nsfwLevel"] = 16
        self.change(path, images=images, customImages=[{"id": "abc", "nsfwLevel": 0}])
        self.picture("custom_abc.png", 40, 40)
        self.mock.remove_model(100, keep_images=True)
        await self.scanned()
        await self.check()
        self.assertEqual([image["nsfw_level"] for image in await self.shown()], [16, 16])

    async def test_picture_that_only_one_copy_lists(self):
        self.publish(images=1)
        for listed in "ab":
            for name in "ab":
                path = self.managed(name)
                if name == listed:
                    self.change(path, customImages=[{"id": "abc", "nsfwLevel": 16, "meta": {"prompt": "mine"}}])
            self.picture("custom_abc.png", 40, 40)
            saved = older.saved([str(Path(self.root, f"{name}.safetensors")) for name in "ab"], 1001, self.env.older_files,
                                every_address)
            self.assertEqual([(image["nsfw_level"], image["meta"]["prompt"]) for image in saved.own], [(16, "mine")], listed)
        # Nobody lists it any more: it stays blurred.
        saved = older.saved([str(Path(self.root, "a.safetensors"))], 1001, self.env.older_files, every_address)
        self.assertEqual([image["nsfw_level"] for image in saved.own], [examples.BLURRED])

    async def test_picture_that_both_copies_list(self):
        self.publish(images=1)
        known = {"id": "abc", "nsfwLevel": 16, "meta": {"prompt": "mine"}}
        for described in "ab":
            for name in "ab":
                self.change(self.managed(name), customImages=[known if name == described else {"id": "abc", "nsfwLevel": 0}])
            self.picture("custom_abc.png", 40, 40)
            saved = older.saved([str(Path(self.root, f"{name}.safetensors")) for name in "ab"], 1001, self.env.older_files,
                                every_address)
            self.assertEqual([(image["nsfw_level"], image["meta"]["prompt"]) for image in saved.own], [(16, "mine")])

    async def test_adult_image_that_only_the_other_copy_lists(self):
        self.publish(images=1)[0].nsfw_level = 16
        self.managed("a")
        self.publish(model_id=200, version_id=2001, seed=3, images=1)
        self.change(self.managed("b", model_id=200, version_id=2001), customImages=[{"id": "abc", "nsfwLevel": 0}])
        self.picture("image_0.png")
        self.picture("custom_abc.png", 40, 40)
        for names in ("ab", "ba"):
            saved = older.saved([str(Path(self.root, f"{name}.safetensors")) for name in names], 1001, self.env.older_files,
                                every_address)
            self.assertEqual([image["nsfw_level"] for image in saved.own], [16], names)

    async def test_full_check_of_an_adult_model_that_is_gone(self):
        self.publish(images=2)
        for image in self.mock.version(1001).images:
            image.nsfw_level = 16
        path = self.managed(seed=8)
        self.change(path, customImages=[{"id": "abc", "nsfwLevel": 0}], nsfwLevel=None)
        self.picture("custom_abc.png", 40, 40)
        self.mock.remove_model(100)
        await self.scanned()
        await self.page.post("settings", {"patch": {"nsfw_mode": "blur"}})
        await self.refresh(ids=[entry_id(str(path))], full=True)
        self.assertTrue((await self.cards())[0]["preview"])
        self.assertEqual(await self.level(), 16)

    async def test_picture_of_the_user_as_cover_of_an_adult_model(self):
        """The first image is a mild one, but it cannot be fetched."""
        self.publish(images=1)
        self.mock.add_images(1001, 2, nsfw_level=16)
        self.managed(civitai={"customImages": [{"id": "abc", "nsfwLevel": 0}]}).write_bytes(content(1))
        self.picture("custom_abc.png", 40, 40)
        self.mock.fail("width=", 404, times=1)
        await self.scanned()
        await self.page.post("settings", {"patch": {"nsfw_mode": "blur"}})
        await self.check()
        self.assertTrue((await self.cards())[0]["preview"])
        self.assertEqual(await self.level(), 16)

    async def test_cover_from_an_image_that_got_a_higher_level(self):
        paths = []
        for n in range(2):  # a run over several models does not look for news by itself
            self.publish(100 + n, 1001 + n, images=1, seed=20 + n)
            paths.append(Path(self.root, f"m{n}.safetensors"))
            paths[n].write_bytes(content(20 + n))
        await self.refresh()
        for n, path in enumerate(paths):
            self.mock.version(1001 + n).images[0].nsfw_level = 16
            os.unlink(sidecar.find_preview(str(path))[0])
        self.services.client._cache.clear()
        await self.page.post("settings", {"patch": {"nsfw_mode": "blur"}})
        self.mock.fail("width=", 404, times=None)
        self.assertEqual(await self.refresh(), 2)
        self.assertEqual([(bool(card["preview"]), card["nsfw_level"]) for card in await self.cards()], [(True, 16)] * 2)

    async def test_match_of_the_older_manager_that_was_wrong(self):
        """The pictures of the user get the level of the model that the file belongs to."""
        for right, wrong in ((1, 16), (16, 1)):
            for id, level in ((right * 100, right), (wrong * 100, wrong)):
                if id not in self.mock._models:
                    self.publish(model_id=id, version_id=id + 1, seed=id, images=1)[0].nsfw_level = level
            path = self.managed(f"file {right}", model_id=wrong * 100, version_id=wrong * 100 + 1, seed=right + 40,
                                sha=f"{right:02x}" * 32)
            self.change(path, customImages=[{"id": "abc", "nsfwLevel": 0}])
            self.picture("custom_abc.png", 40, 40, sha=f"{right:02x}" * 32)
            await self.scanned()
            await self.services.library.scan("loras", force=True)
            await self.page.post(f"models/{entry_id(str(path))}/link",
                                 {"ref": f"https://civitai.com/models/{right * 100}?modelVersionId={right * 100 + 1}"})

            async def ended():
                return self.services.examples.state(right * 100 + 1)["state"] == "done"

            await until(ended)
            own = [image["nsfw_level"] for image in await self.shown(right * 100, right * 100 + 1) if image.get("own")]
            self.assertEqual(own, [16 if right == 16 else 0])

    async def out_of_order(self):
        """The files still have the numbers from before the first image went away."""
        self.publish(images=3)
        path = self.managed(seed=8)
        images = json.loads(path.with_suffix(".metadata.json").read_text("utf-8"))["civitai"]["images"]
        for n, image in enumerate(images):
            image.update(meta={"prompt": str(n)}, nsfwLevel=16 if n == 1 else 1)
        for n in range(3):
            self.picture(f"image_{n}.png", color=(n, 0, 0))
        return path, images

    async def test_guess_is_kept_when_the_model_is_back(self):
        path, images = await self.out_of_order()
        self.change(path, images=images[1:])
        self.mock.remove_model(100)
        await self.scanned()
        await self.check()
        self.publish(images=3)
        await self.page.finished((await self.page.post("repair", {"ids": [entry_id(str(path))]}))["row_id"])
        self.assertEqual({(image["meta"] and image["meta"]["prompt"], image["nsfw_level"])
                          for image in await self.shown() if not image["online"]}, {(None, 16)})

    async def test_guess_is_written_before_the_file(self):
        path, images = await self.out_of_order()
        self.change(path, images=images[1:])
        self.mock.remove_model(100)
        await self.scanned()
        info, seen, real = Path(self.env.models_dir, "lmp_examples", "100", "info.json"), [], examples._copy_media

        def copy(*args):
            listed = json.loads(info.read_text("utf-8"))["examples"]["1001"]["images"]
            seen.append(max(image["nsfw_level"] for image in listed if image.get("guessed")))
            return real(*args)

        with mock.patch.object(examples, "_copy_media", copy):
            await self.check()
        self.assertEqual(seen, [16, 16])

    async def test_guess_is_kept_when_the_run_was_cancelled(self):
        """CivitAI still lists the image, but its file is gone, and the copy may show another one."""
        self.publish(images=3)
        path = self.managed()
        listed = self.mock.version(1001).images
        listed[1].missing = True
        for n in range(4):  # one more than the list has: the order is uncertain
            self.picture(f"image_{n}.png", color=(n, 0, 0))
        self.change(path, images=[{**image, "nsfwLevel": 16 if n == 2 else 1} for n, image in enumerate(
            json.loads(path.with_suffix(".metadata.json").read_text("utf-8"))["civitai"]["images"])])
        await self.scanned()
        self.mock.hold_media = asyncio.Event()
        real, copied = examples._copy_media, asyncio.Event()
        loop = asyncio.get_running_loop()

        def copy(*args):
            file = real(*args)
            loop.call_soon_threadsafe(copied.set)
            return file

        async def let_the_missing_one_through():
            await asyncio.wait_for(copied.wait(), 10)

        with mock.patch.object(examples, "_copy_media", copy):
            row = (await self.page.post("repair", {"category": "loras"}))["row_id"]
            await let_the_missing_one_through()
        await self.page.post(f"downloads/{row}/cancel")
        self.mock.hold_media.set()
        await self.page.finished((await self.page.post("repair", {"category": "loras"}))["row_id"])
        guessed = [image for image in await self.shown() if image.get("guessed")]
        self.assertEqual([(image["nsfw_level"], image["meta"], image["saved"]) for image in guessed], [(16, None, True)])

    async def test_names_that_were_filled_in_by_the_place(self):
        path, images = await self.out_of_order()
        for n, image in enumerate(images[1:]):
            image["localFile"] = f"image_{n}.png"
        self.change(path, images=images[1:])
        self.mock.remove_model(100)
        await self.scanned()
        await self.check()
        self.assertEqual([(image["meta"], image["nsfw_level"]) for image in await self.shown()], [(None, 16)] * 2)

    async def test_damaged_file_says_nothing_about_the_order(self):
        path, images = await self.out_of_order()
        self.change(path, images=images)
        self.picture("image_2.png")
        next(self.pictures.rglob("image_2.png")).write_bytes(b"")
        self.mock.remove_model(100)
        await self.scanned()
        await self.check()
        self.assertEqual([image["meta"]["prompt"] for image in await self.shown() if image["saved"]], ["0", "1"])


class Interrupted(OlderCase):
    async def test_cancelled_run_goes_on_at_the_next_check(self):
        self.publish(images=3)
        path = self.managed(favorite=True)
        await self.scanned()
        self.mock.hold_media = asyncio.Event()
        await self.page.task((await self.page.post("updates/check", {"category": "loras"}))["task"])

        async def fetching():
            return self.services.examples.state(1001) and self.services.examples.state(1001)["state"] == "running" \
                and (await self.page.get("downloads"))["rows"][0]["phase"] == "examples"

        await until(fetching)
        self.assertTrue(read_meta(str(path))["to_import"])  # not before the images are here
        await self.page.post(f"downloads/{(await self.page.get('downloads'))['rows'][0]['id']}/cancel")
        self.mock.hold_media.set()
        await self.services.library.scan("loras", force=True)
        self.assertEqual((await self.page.get("models", category="loras"))["to_import"], 1)
        await self.services.repair.fileops.edit((self.services.library.entries("loras"))[0], lambda meta: {"trained_words": ["wash"]})
        self.assertEqual((await self.check())["importing"], 1)
        self.assertEqual((len(self.saved()), read_meta(str(path))["to_import"]), (3, False))

    async def test_complete_images_get_the_pictures_of_the_user_after_a_restart(self):
        self.publish(images=2)
        path = self.managed()
        self.ours(path, model_id=100, version_id=1001)
        self.change(path, customImages=[{"id": "abc"}])
        self.picture("custom_abc.png", 40, 40)
        await self.scanned()
        with mock.patch.object(self.services.examples, "older", None):
            await self.services.examples.enqueue(100, 1001)
            await until(lambda: self.done())
        with mock.patch.object(self.services.examples, "enqueue", side_effect=asyncio.CancelledError):
            await self.page.task((await self.page.post("updates/check", {"category": "loras"}))["task"])
            await asyncio.sleep(0.2)
        await self.services.close()
        self.services, self.page = await self.open()
        await self.scanned()
        await self.quiet()
        if read_meta(str(path))["to_import"]:
            await self.check()
        self.assertEqual(len(await self.shown()), 3)
        self.assertFalse(read_meta(str(path))["to_import"])

    async def done(self):
        return (self.services.examples.state(1001) or {}).get("state") == "done"

    async def test_drive_that_was_away(self):
        self.publish(images=2)
        path = self.managed(seed=8)
        self.change(path, customImages=[{"id": "abc"}])
        self.picture("image_0.png")
        self.picture("custom_abc.png", 40, 40)
        self.mock.remove_model(100)
        away = self.pictures.with_name("away")
        self.pictures.rename(away)
        await self.scanned()
        self.assertEqual((await self.check())["importing"], 1)
        row = (await self.page.get("downloads"))["rows"][0]
        self.assertEqual((row["status"], row["warning"]), ("done", "older_examples_away"))
        self.assertEqual((await self.page.get("models", category="loras"))["to_import"], 0)
        self.assertEqual(await self.check(), {"updates": 0})  # no endless attempts
        away.rename(self.pictures)
        self.assertEqual((await self.check())["importing"], 1)
        self.assertEqual(len(self.saved()), 2)
        self.assertTrue((await self.cards())[0]["preview"])
        self.assertEqual(await self.check(), {"updates": 0})

    async def test_removed_image_on_a_drive_that_was_away(self):
        """CivitAI still has the model, but not all of its images. Nobody can know that they are on the other drive."""
        self.publish(images=3)
        self.managed()
        for n in range(3):
            self.picture(f"image_{n}.png", color=(n, 0, 0))
        del self.mock.version(1001).images[1]
        away = self.pictures.with_name("away")
        self.pictures.rename(away)
        await self.scanned()
        await self.check()
        self.assertEqual(len(self.saved()), 2)
        away.rename(self.pictures)
        self.assertEqual((await self.page.post("repair/estimate", {"category": "loras"}))["models"], 1)
        self.assertEqual((await self.check())["importing"], 1)
        self.assertEqual(len(self.saved()), 3)
        self.assertEqual(await self.check(), {"updates": 0})

    async def test_cover_on_a_drive_that_was_away(self):
        self.managed(seed=8, civitai={"customImages": [{"id": "abc"}]})
        self.picture("custom_abc.png", 40, 40)
        away = self.pictures.with_name("away")
        self.pictures.rename(away)
        await self.scanned()
        await self.check()
        self.assertEqual((await self.page.get("downloads"))["rows"][0]["warning"], "older_examples_away")
        self.assertEqual(await self.check(), {"updates": 0})
        away.rename(self.pictures)
        self.assertEqual((await self.check())["importing"], 1)
        self.assertTrue((await self.cards())[0]["preview"])
        self.assertEqual(await self.check(), {"updates": 0})

    async def test_problem_of_one_model_stays_its_own(self):
        images = self.publish(images=1)
        self.managed("first")
        await self.scanned()
        self.mock.fail(images[0].uuid, 500, times=None)
        with mock.patch("lmp.examples.RETRY_WAIT", 0):
            await self.check()
        self.mock.clear_faults()
        for n in (2, 3):
            self.publish(model_id=n * 100, version_id=n * 1000 + 1, seed=n, images=1)
            self.managed(f"model {n}", model_id=n * 100, version_id=n * 1000 + 1, seed=n)
        await self.services.library.scan("loras", force=True)
        await self.check()
        rows = (await self.page.get("downloads"))["rows"]
        self.assertEqual(sorted((row["status"], row["count"]) for row in rows), [("attention", 1), ("done", 2)])

    async def test_while_another_run_is_busy(self):
        self.publish(images=1)
        self.managed()
        self.publish(model_id=200, version_id=2001, seed=3, images=1)
        path = self.managed("other", model_id=200, version_id=2001, seed=3)
        os.makedirs(self.env.roots("checkpoints")[0], exist_ok=True)
        for suffix in (".safetensors", ".metadata.json"):
            os.rename(path.with_suffix(suffix), Path(self.env.roots("checkpoints")[0], "other" + suffix))
        await self.scanned()
        await self.scanned("checkpoints")
        self.mock.hold_media = asyncio.Event()
        first = await self.page.task((await self.page.post("updates/check", {"category": "loras"}))["task"])
        second = await self.page.task((await self.page.post("updates/check", {"category": "checkpoints"}))["task"])
        again = await self.page.task((await self.page.post("updates/check", {"category": "loras"}))["task"])
        self.assertEqual([task["result"] for task in (first, second, again)],
                         [{"updates": 0, "importing": 1}, {"updates": 0, "importing": 1}, {"updates": 0}])
        self.mock.hold_media.set()
        await self.quiet()
        self.assertEqual([len(self.saved()), len(self.saved(200, 2001))], [1, 1])


class Gone(OlderCase):
    """CivitAI no longer has the model."""

    async def test_pictures_that_are_still_there(self):
        self.publish(images=3)
        path = self.managed(seed=8)
        self.mock.remove_model(100, keep_images=True)
        await self.scanned()
        self.assertEqual((await self.check())["importing"], 1)
        self.assertEqual(len(self.saved()), 3)
        self.assertEqual([image["online"] for image in await self.shown()], [True] * 3)
        meta = read_meta(str(path))
        self.assertEqual((meta["model_id"], meta["model_name"], meta["trained_words"]), (100, "水彩 LoRA", ["wash"]))
        self.assertFalse(meta["to_import"])
        card, = await self.cards()
        self.assertTrue(card["preview"])

    async def test_copies_of_the_older_manager(self):
        self.publish(images=3)
        self.managed(seed=8)
        copies = [self.picture(f"image_{n}.png", color=(n, n, n)) for n in range(3)]
        self.mock.remove_model(100)
        await self.scanned()
        self.assertEqual((await self.check())["importing"], 1)
        shown = await self.shown()
        self.assertEqual([image["online"] for image in shown], [False] * 3)
        folder = Path(self.env.models_dir, "lmp_examples", "100", "1001")
        self.assertEqual({path.read_bytes() for path in folder.glob("*.png")}, {copy.read_bytes() for copy in copies})
        card, = await self.cards()
        self.assertTrue(card["preview"])
        self.assertTrue(all(copy.exists() for copy in copies))

    async def test_only_the_version_is_gone(self):
        self.publish(images=2)
        self.publish(version_id=1002, seed=2, images=1)
        path = self.managed(seed=8)
        self.picture("image_1.png")
        self.mock.remove_version(1001)
        await self.scanned()
        self.assertEqual((await self.check())["importing"], 1)
        self.assertEqual([bool(image["saved"]) for image in await self.shown()], [True])
        meta = read_meta(str(path))
        self.assertEqual((meta["version_id"], meta["trained_words"]), (1001, ["wash"]))

    async def test_neither_pictures_nor_copies(self):
        self.publish(images=2)
        path = self.managed(seed=8)
        self.mock.remove_model(100)
        await self.scanned()
        await self.check()
        self.assertEqual((read_meta(str(path))["to_import"], self.saved()), (False, []))
        row = (await self.page.get("downloads"))["rows"][0]
        self.assertEqual((row["status"], row["failed"]), ("done", 0))
        self.assertEqual(await self.check(), {"updates": 0})

    async def test_original_comes_first(self):
        self.publish(images=2)
        self.managed()
        self.picture("image_0.png")
        await self.scanned()
        await self.check()
        self.assertEqual([image["online"] for image in await self.shown()], [True, True])

    async def test_newer_names_of_the_copies(self):
        """An entry can name its file, or the file has the name of the address. The place says nothing then."""
        self.publish(images=3)
        path = self.managed(seed=8)
        images = json.loads(path.with_suffix(".metadata.json").read_text("utf-8"))["civitai"]["images"]
        images[0].update(localFile="image_1.png", meta={"prompt": "zero"})
        images[1].update(localFile="image_0.png", meta={"prompt": "one"})
        images[2]["meta"] = {"prompt": "two"}
        self.change(path, images=images)
        self.picture("image_0.png", color=(10, 0, 0))
        self.picture("image_1.png", color=(20, 0, 0))
        self.picture(f"img_{hashlib.sha256(images[2]['url'].encode()).hexdigest()[:16]}.png", color=(30, 0, 0))
        self.picture("image_2.png", color=(40, 0, 0))
        self.mock.remove_model(100)
        await self.scanned()
        await self.check()
        folder = Path(self.env.models_dir, "lmp_examples", "100", "1001")
        found = {}
        for image in await self.shown():
            file = folder / os.path.basename(unquote(urlsplit(image["url"]).path))
            found[image["meta"]["prompt"]] = Image.open(file).getpixel((0, 0))[0]
        self.assertEqual(found, {"zero": 20, "one": 10, "two": 30})

    async def test_order_that_has_changed(self):
        """Blurred too often is better than an adult picture that is shown, and no prompt better than a wrong one."""
        self.publish(images=3)
        path = self.managed(seed=8)
        images = json.loads(path.with_suffix(".metadata.json").read_text("utf-8"))["civitai"]["images"]
        for n, image in enumerate(images):
            image.update(meta={"prompt": str(n)}, nsfwLevel=16 if n == 1 else 1)
        self.change(path, images=images[1:])  # the files still have the numbers from before
        for n in range(3):
            self.picture(f"image_{n}.png", color=(n, 0, 0))
        self.mock.remove_model(100)
        await self.scanned()
        await self.check()
        self.assertEqual([(image["meta"], image["nsfw_level"]) for image in await self.shown()], [(None, 16)] * 2)

    async def test_two_files_of_one_version(self):
        self.publish(images=2)
        other = "cd" * 32
        first, second = self.managed("high", seed=8), self.managed("low", seed=9, sha256=other)
        self.change(first, customImages=[{"id": "one"}])
        self.change(second, customImages=[{"id": "two"}])
        self.picture("custom_one.png", color=(1, 0, 0))
        self.picture("custom_two.png", sha=other, color=(2, 0, 0))
        self.picture("image_1.png", sha=other, color=(3, 0, 0))
        self.mock.remove_model(100)
        await self.scanned()
        await self.check()
        self.assertEqual((len(self.bytes_saved()), len(await self.shown())), (3, 3))

    async def test_pictures_of_the_user_without_data_of_civitai(self):
        self.publish(images=1)
        path = self.managed(civitai={"customImages": [{"id": "abc"}]})
        path.write_bytes(content(1))
        self.picture("custom_abc.png", 40, 40)
        await self.scanned()
        await self.check()
        self.assertEqual([bool(image.get("own")) for image in await self.shown()], [False, True])

    async def test_picture_of_the_user_as_cover(self):
        """Nobody knows its level. That must not take the blur from the card of an adult model."""
        self.publish(images=0)
        path = self.managed(seed=8, nsfw=True)
        self.ours(path, model_id=100, version_id=1001, nsfw_level=16)
        self.change(path, customImages=[{"id": "abc", "nsfwLevel": 0}])
        unknown = self.managed("unknown", seed=9, civitai={"customImages": [{"id": "abc"}]})
        self.picture("custom_abc.png", 40, 40)
        self.mock.remove_model(100)
        await self.scanned()
        await self.check()
        cards = {card["file_name"]: card for card in await self.cards()}
        self.assertTrue(all(card["preview"] for card in cards.values()))
        self.assertEqual(cards[path.name]["nsfw_level"], 16)
        self.assertEqual(read_meta(str(unknown))["user"]["imported"], "unknown")

    async def test_damaged_picture_of_the_user_is_not_tried_for_ever(self):
        self.managed(seed=8, civitai={"customImages": [{"id": "abc"}]})
        self.picture("custom_abc.png").write_bytes(b"")
        await self.scanned()
        self.assertEqual((await self.check())["importing"], 1)
        self.assertEqual(await self.check(), {"updates": 0})
        self.assertEqual((await self.page.post("repair/estimate", {"category": "loras"}))["models"], 0)

    async def test_everything_deleted_by_hand(self):
        """No cover, no images, no copies, and CivitAI has nothing: there is nothing to do."""
        for n in range(2):
            sha = f"{n + 1:02d}" * 32
            for image in self.publish(100 + n, 1001 + n, images=2, seed=20 + n):
                image.meta = None
            self.managed(f"m{n}", 100 + n, 1001 + n, seed=8 + n, sha=sha)
            for k in range(2):
                self.picture(f"image_{k}.png", sha=sha)
        for n in range(2):
            self.mock.remove_model(100 + n)
        self.assertEqual(await self.refresh(), 2)
        for path in (*self.pictures.rglob("*.png"), *Path(self.root).glob("*.preview.*"),
                     *Path(self.env.models_dir, "lmp_examples").rglob("*.png")):
            path.unlink()
        self.assertEqual(await self.refresh(), 2)
        self.assertEqual({(card["examples"]["saved"], card["examples"]["removed"]) for card in await self.cards()}, {(0, 2)})
        self.assertEqual(await self.refresh(), 0)

    async def test_described_by_another_program(self):
        self.publish(images=1)
        path = self.managed(seed=8, civitai={})
        self.mock.remove_model(100)
        path.with_suffix(".civitai.info").write_text(json.dumps({
            "id": 1001, "modelId": 100, "name": "v1", "trainedWords": ["w"], "baseModel": "SDXL 1.0",
            "model": {"name": "Gone", "type": "LORA"}, "files": [], "images": []}), "utf-8")
        self.assertEqual([await self.refresh() for _ in range(2)], [1, 0])

    async def test_deleted_images_come_back_from_the_copies(self):
        """The file is noted as unknown to CivitAI. That says nothing about the copies."""
        self.publish(images=2)
        self.managed(seed=8)
        for n in range(2):
            self.picture(f"image_{n}.png", color=(n, 0, 0))
        self.mock.remove_model(100)
        await self.scanned()
        await self.check()
        self.assertEqual(len(self.saved()), 2)
        await self.page.post("info/100/delete-local", {"version_id": 1001})
        self.assertEqual(self.saved(), [])
        self.assertEqual((await self.page.post("repair/estimate", {"category": "loras"}))["models"], 1)
        await self.page.finished((await self.page.post("repair", {"category": "loras"}))["row_id"])
        self.assertEqual(len(self.saved()), 2)
        self.assertEqual((await self.page.post("repair/estimate", {"category": "loras"}))["models"], 0)

    async def test_pictures_that_were_listed_for_a_merged_copy(self):
        self.publish(images=1)
        first, second = self.managed("a"), self.managed("b")
        self.change(first, customImages=[{"id": "abc"}])
        self.picture("custom_abc.png", 40, 40)
        await self.scanned()
        await self.page.delete(ids=[entry_id(str(first))], keep=entry_id(str(second)))
        await self.check()
        self.assertEqual([bool(image.get("own")) for image in await self.shown()], [False, True])

    async def test_own_pictures_are_not_left_overs(self):
        self.publish(images=1)
        path = self.managed()
        self.change(path, customImages=[{"id": "abc"}])
        self.picture("custom_abc.png", 40, 40)
        await self.scanned()
        await self.check()
        info = await self.page.post("models/delete-info", {"ids": [entry_id(str(path))]})
        self.assertFalse(info["examples"][0]["default"])

    async def test_copy_that_cannot_be_written(self):
        self.publish(images=1)
        path = self.managed()
        self.change(path, customImages=[{"id": "abc"}])
        self.picture("custom_abc.png", 40, 40)
        await self.scanned()
        with mock.patch("lmp.examples.shutil.copyfile", side_effect=OSError(28, "full")), \
                self.assertLogs("lora_manager_plus", "WARNING"):
            await self.check()
        row = (await self.page.get("downloads"))["rows"][0]
        self.assertEqual((row["status"], row["error"]["params"]["missing"]), ("attention", 1))
        await self.page.post(f"downloads/{row['id']}/retry")
        await self.quiet()
        self.assertEqual(len(self.saved()), 2)

    async def test_address_that_is_no_text(self):
        self.publish(images=2)
        path = self.managed(seed=8)
        images = json.loads(path.with_suffix(".metadata.json").read_text("utf-8"))["civitai"]["images"]
        self.change(path, images=[{"url": "https://image.civitai.com/\ud83d"}, *images])
        self.mock.remove_model(100, keep_images=True)
        await self.scanned()
        await self.check()
        self.assertEqual(len(self.saved()), 2)

    async def test_pictures_of_the_user(self):
        self.publish(images=1)
        path = self.managed()
        about = json.loads(path.with_suffix(".metadata.json").read_text("utf-8"))
        about["civitai"]["customImages"] = [
            {"id": "abc123", "url": "", "nsfwLevel": 0, "width": 40, "height": 40, "type": "image",
             "meta": {"prompt": "my prompt"}, "hasMeta": True}, {"id": "../../x"}, {"id": 5}, "?"]
        path.with_suffix(".metadata.json").write_text(json.dumps(about), "utf-8")
        mine = self.picture("custom_abc123.png", 40, 40)
        await self.scanned()
        await self.check()
        official, own = await self.shown()
        self.assertEqual((official["online"], own["online"], own["own"]), (True, False, True))
        self.assertEqual(own["meta"]["prompt"], "my prompt")
        self.assertIn(mine.read_bytes(), [Path(self.env.models_dir, "lmp_examples", "100", "1001", name).read_bytes()
                                          for name in self.saved()])

        # They survive a later look for new images.
        self.mock.add_images(1001, 1)
        id = (await self.cards())[0]["id"]
        await self.page.finished((await self.page.post("repair", {"ids": [id]}))["row_id"])
        self.assertEqual(len(await self.shown()), 3)

    async def test_nobody_knows_it(self):
        path = self.managed(seed=8, civitai={}, favorite=True)
        await self.scanned()
        self.assertEqual((await self.check())["importing"], 1)
        meta = read_meta(str(path))
        self.assertEqual((meta["to_import"], meta["version_id"]), (False, None))
        self.assertTrue((await self.cards())[0]["favorite"])
        self.assertEqual(await self.check(), {"updates": 0})


class Files(unittest.TestCase):
    """What that program has left, without the rest of this one."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.model = self.base / "模型.safetensors"
        self.pictures = self.base / "examples"
        self.pictures.mkdir()
        self.settings = self.base / "settings.json"
        self.settings.write_text(json.dumps({"example_images_path": str(self.pictures)}), "utf-8")

    def write(self, **data):
        images = [{"url": f"https://image.civitai.com/x/{n:08}-0000-4000-8000-000000000000/original=true/{n}.jpeg",
                   "id": n, "type": "image", "width": 60, "height": 90, "nsfwLevel": 1} for n in range(1, 4)]
        civitai = {"id": 11, "modelId": 1, "trainedWords": ["a"], "images": images, "model": {"name": "M", "type": "LORA"}}
        self.model.with_suffix(".metadata.json").write_text(
            json.dumps({"sha256": SHA.upper(), "civitai": civitai, **data}), "utf-8")

    def saved(self):
        return older.saved([str(self.model)], 11, [str(self.settings)], every_address)

    def test_layouts(self):
        self.write()
        for folder in (self.pictures / SHA, self.pictures / "my library" / SHA):
            with self.subTest(folder):
                file = Path(helpers.make_png(str(folder / "image_1.png"), 60, 90))
                saved = self.saved()
                self.assertEqual((len(saved.images), list(saved.files.values())), (3, [str(file)]))
                self.assertEqual(saved.images[1]["image_id"], 2)
                self.assertIn(older.image_key(saved.images[1]), saved.files)
                file.unlink()
        self.assertEqual(self.saved().files, {})

    def test_wrong_file_under_a_name(self):
        """The author may have changed the order since. A picture is never shown with the prompt of another one."""
        self.write()
        helpers.make_png(str(self.pictures / SHA / "image_0.png"), 90, 60)
        (self.pictures / SHA / "image_1.png").write_bytes(b"<html>")
        (self.pictures / SHA / "image_2.mp4").write_bytes(b"\0\0\0\x18ftypmp42" + b"\0" * 40)
        self.assertEqual(self.saved().files, {})

    def test_smaller_copy(self):
        self.write()
        helpers.make_png(str(self.pictures / SHA / "image_0.png"), 40, 60)
        self.assertEqual(len(self.saved().files), 1)

    def test_odd_data(self):
        for data in ("[]", "{", '"x"', "[" * 100_000, json.dumps({"sha256": 5}), json.dumps({"civitai": {"id": "x"}}),
                     json.dumps({"civitai": {"id": 11, "modelId": True}})):
            self.model.with_suffix(".metadata.json").write_text(data, "utf-8")
            self.assertIsNone(self.saved(), data[:40])
        self.write(sha256="../../../secret")
        self.assertEqual(self.saved().files, {})
        for part in ({"images": {"0": 1}}, {"images": [None, 5, {"url": 7}, {"url": ""}]}, {"customImages": "x"},
                     {"files": [1, {"id": "x"}, {"id": 3, "hashes": 5}]}, {"model": 5, "creator": []},
                     {"trainedWords": {"a": 1}}, {"images": [{"url": "u", "nsfwLevel": [], "width": "5", "meta": []}]}):
            self.write(civitai={"id": 11, "modelId": 1, **part}, tags=7, usage_tips=[])
            self.assertIsNotNone(self.saved(), part)
            for fields in ({}, {"tags": None, "trained_words": None}):
                self.assertIsInstance(older.edits(older.read(str(self.model)), fields, {}, {}), dict)

    def test_settings(self):
        nodes = self.base / "custom_nodes"
        for name in ("ComfyUI-Lora-Manager", ".disabled/comfyui-lora-manager", "rgthree"):
            (nodes / name).mkdir(parents=True)
        with mock.patch.dict(os.environ, {older.FOLDER_ENV: str(self.base / "chosen"), "LOCALAPPDATA": str(self.base / "local"),
                                          "XDG_CONFIG_HOME": str(self.base / "local")}):
            files = [Path(path).relative_to(self.base).parent.as_posix() for path in older.settings_files([str(nodes)])]
        self.assertEqual(files[:3], ["chosen", "custom_nodes/ComfyUI-Lora-Manager",
                                     "custom_nodes/.disabled/comfyui-lora-manager"])
        self.assertEqual(len(files), 4)
        missing, relative, odd = (self.base / f"{n}.json" for n in range(3))
        missing.write_text(json.dumps({"example_images_path": str(self.base / "gone")}), "utf-8")
        relative.write_text(json.dumps({"example_images_path": "."}), "utf-8")
        odd.write_text("[1]", "utf-8")
        paths = [str(path) for path in (missing, relative, odd, self.base / "none.json", self.settings, self.settings)]
        self.assertEqual(older.example_folders(paths), [str(self.pictures)])


class Edits(unittest.TestCase):
    FIELDS = {"trained_words": ["a", "b"], "tags": ["x"], "base_model": "SDXL 1.0"}

    def edits(self, civitai=None, fields=FIELDS, **data):
        return older.edits({"civitai": civitai or {}, **data}, fields, {}, {})

    def test_nothing_changed(self):
        self.assertEqual(self.edits({"trainedWords": ["A", "b"], "baseModel": "SDXL 1.0", "model": {"tags": ["x", "old"]}},
                                    tags=["x", "old"], base_model="SDXL 1.0"), {})
        self.assertEqual(self.edits({"trainedWords": ["a"]}), {})  # the user may have deleted b, or it is new

    def test_changes(self):
        self.assertEqual(self.edits({"trainedWords": ["mine", "a"]})["trained_words"], ["mine", "a", "b"])
        self.assertEqual(self.edits(tags=["x", "mine"])["tags"], ["x", "mine"])
        self.assertEqual(self.edits({"baseModel": "Pony"}, base_model="Illustrious"), {"base_model": "Illustrious"})
        self.assertEqual(self.edits({"baseModel": "Pony"}, base_model="Pony"), {})  # CivitAI has corrected it


if __name__ == "__main__":
    unittest.main()
