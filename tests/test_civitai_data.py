"""Pure functions: addresses, prompt data, the shapes for the page, and the description sanitizer."""

import json
import unittest

import helpers  # noqa: F401  (puts the project on sys.path)

from lmp import civitai
from lmp.sanitize import sanitize_html

UUID = "217179cb-87a0-4e96-8d77-e410f757aba0"
BASE = f"https://image.civitai.com/xG1nkqKTMzGDvpLrqFT7WA/{UUID}"


def raw_file(id, name, **fields):
    return {"id": id, "name": name, "type": "Model", "sizeKB": 1.5, "pickleScanResult": "Success",
            "virusScanResult": "Success", "metadata": {"format": "SafeTensor", "fp": None},
            "hashes": {"SHA256": "AB" * 32, "AutoV1": "29A40D2E"},
            "downloadUrl": "https://civitai.red/api/download/models/11?type=Model&format=SafeTensor", **fields}


def raw_model():
    return {
        "id": 1, "name": "Name", "type": "LORA", "nsfw": False, "nsfwLevel": 5, "tags": ["style"],
        "description": "<p>Hi</p>", "creator": {"username": "ann"}, "stats": {"downloadCount": 7, "thumbsUpCount": 3},
        "modelVersions": [
            {"id": 12, "name": "v2", "baseModel": "Pony", "publishedAt": "2026-03-01T00:00:00.000Z", "nsfwLevel": 9,
             "trainedWords": ["a, b,", " ", "c", "c"], "description": None, "paidAccess": None,
             "files": [raw_file(5, "n.json", type="Other"), raw_file(6, "b.safetensors"),
                       raw_file(7, "a.safetensors", primary=True)],
             "images": [{"id": 9, "url": f"{BASE}/original=true/9.jpeg", "type": "image", "nsfwLevel": 1, "width": 8,
                         "height": 9, "hasMeta": True}]},
            {"id": 11, "name": "v1", "baseModel": "SDXL 1.0", "nsfwLevel": 4, "files": [], "images": [],
             "paidAccess": {"permanent": False, "endsAt": "2027-01-13T08:33:40.047Z"}},
        ],
    }


class Addresses(unittest.TestCase):
    def test_parse_ref(self):
        cases = {
            "https://civitai.com/models/122359/detail-tweaker-xl": (122359, None),
            " civitai.red/models/122359?modelVersionId=135867&x=1 ": (122359, 135867),
            "https://www.civitai.green/models/1/a?a=b#c": (1, None),
            "https://civitai.com/api/download/models/135867?type=Model": (None, 135867),
            "https://civitai.red/api/v1/model-versions/135867": (None, 135867),
            "https://civitai.red/api/v1/models/122359": (122359, None),
            "urn:air:sdxl:lora:civitai:122359@135867": (122359, 135867),
            "civitai: 122359 @ 135867": (122359, 135867),
            "122359": (122359, None), "122359@135867": (122359, 135867),
        }
        for text, (model, version) in cases.items():
            self.assertEqual(civitai.parse_ref(text), {"model_id": model, "version_id": version}, text)
        for text in ("", None, "abc", "https://evil.example/models/1", "https://civitai.com.evil.example/models/1",
                     "https://evil.example/?u=civitai.com/models/1", "https://civitai.com/images/1", "12 34",
                     "urn:air:sdxl:lora:huggingface:1@2", "https://civitai.com/user/1", "9" * 5000, "1@" + "9" * 5000,
                     "https://civitai.com/models/" + "9" * 16, "https://civitai.com/api/download/models/" + "9" * 5000,
                     "https://civitai.com/model-versions/" + "9" * 5000):
            self.assertIsNone(civitai.parse_ref(text), text)
        self.assertEqual(civitai.parse_ref("https://civitai.com/models/1?modelVersionId=" + "9" * 5000),
                         {"model_id": 1, "version_id": None})

    def test_media_urls(self):
        for old in ("original=true", "width=450", "transcode=true,width=450"):
            image = civitai.media_urls({"url": f"{BASE}/{old}/9.jpeg", "type": "image"})
            self.assertEqual(image, {"url": f"{BASE}/original=true/9.jpeg", "type": "image",
                                     "thumb_url": f"{BASE}/anim=false,width=450,optimized=true/9.jpeg"})
        video = civitai.media_urls({"url": f"{BASE}/original=true/9.mp4", "type": "video"})
        self.assertEqual(video["url"], f"{BASE}/transcode=true,width=450/9.mp4")
        self.assertEqual(video["thumb_url"], f"{BASE}/anim=false,transcode=true,width=450,optimized=true/9.jpeg")
        self.assertEqual(civitai.original_url(video["url"]), f"{BASE}/original=true/9.mp4")
        other = "https://image.civitai.com/something/else.png"
        self.assertEqual(civitai.media_urls({"url": other}), {"url": other, "thumb_url": other, "type": "image"})
        self.assertEqual(civitai.media_urls({"url": None})["url"], "")

    def test_uuid(self):
        self.assertEqual(civitai.image_uuid(f"{BASE.upper()}/original=true/1.jpeg"), UUID)
        self.assertIsNone(civitai.image_uuid("https://image.civitai.com/1.jpeg"))


class Prompts(unittest.TestCase):
    def test_sampler_names(self):
        cases = {
            ("DPM++ 2M Karras", None): ("dpmpp_2m", "karras"), ("DPM++ 2M SDE", "Karras"): ("dpmpp_2m_sde", "karras"),
            ("DPM++ 2M SDE Heun Exponential", None): ("dpmpp_2m_sde_heun", "exponential"),
            ("Euler a", "Automatic"): ("euler_ancestral", None), ("Euler", "beta"): ("euler", "beta"),
            ("dpmpp_2m", "sgm_uniform"): ("dpmpp_2m", "sgm_uniform"),
            ("DPM++ SDE", "SGM Uniform"): ("dpmpp_sde", "sgm_uniform"),
            ("Restart", None): (None, None), (None, None): (None, None), ("DDIM", "Uniform"): ("ddim", "normal"),
        }
        for names, wanted in cases.items():
            self.assertEqual(civitai.comfy_names(*names), wanted, names)

    def test_meta(self):
        meta = civitai.image_meta({
            "Size": "896x1152", "seed": 1275506908, "Model": "Jugg", "steps": 30, "prompt": " a, <lora:x:1> ",
            "sampler": "DPM++ 2M SDE", "cfgScale": 5, "Schedule type": "Karras", "Hires steps": "15",
            "Hires upscale": "1.5", "Hires upscaler": "4x", "Denoising strength": "0.33", "clipSkip": 2,
            "resources": [{"name": "x"}]})
        self.assertEqual(meta, {
            "prompt": "a, <lora:x:1>", "negative_prompt": None, "steps": 30, "sampler": "DPM++ 2M SDE",
            "comfy_sampler": "dpmpp_2m_sde", "comfy_scheduler": "karras", "cfg_scale": 5.0, "seed": 1275506908,
            "width": 896, "height": 1152, "model": "Jugg", "clip_skip": 2, "denoise": 0.33, "hires_upscaler": "4x",
            "hires_upscale": 1.5, "hires_steps": 15})
        nested = civitai.image_meta({"id": 5, "meta": {"prompt": "x", "width": 8, "height": "9", "seed": 2 ** 63}})
        self.assertEqual((nested["prompt"], nested["width"], nested["height"], nested["seed"]), ("x", 8, 9, 2 ** 63))
        self.assertEqual(civitai.image_meta('{"prompt": "text"}')["prompt"], "text")
        for nothing in (None, {}, "", "{", [], 5, {"Size": "1x1"}, {"prompt": ""}, {"id": 1, "meta": None}):
            self.assertIsNone(civitai.image_meta(nothing), nothing)
        self.assertIsNone(civitai.image_meta('{"prompt": ' + "[" * 100_000))
        for size in (5, "9" * 5000 + "x1", "1x" + "9" * 5000):
            odd = civitai.image_meta(
                {"prompt": "x", "cfgScale": float("nan"), "steps": "many", "seed": True, "Size": size})
            self.assertEqual({odd["cfg_scale"], odd["steps"], odd["seed"], odd["width"], odd["height"]}, {None})
            json.dumps(odd, allow_nan=False)

    def test_image_json_is_the_same_from_every_endpoint(self):
        model = civitai.image_json({"id": 9, "url": f"{BASE}/original=true/9.jpeg", "type": "image", "nsfwLevel": 4,
                                    "width": 8, "height": 9, "hasMeta": True})
        version = civitai.image_json({"url": f"{BASE}/original=true/9.jpeg", "type": "image", "nsfwLevel": 4,
                                      "width": 8, "height": 9, "hasMeta": True, "meta": {"prompt": "p"}})
        listed = civitai.image_json({"id": 9, "url": f"{BASE}/original=true/{UUID}.jpeg", "type": "image", "width": 8,
                                     "height": 9, "nsfwLevel": "Mature", "browsingLevel": 4, "meta": {"prompt": "p"}})
        self.assertEqual((model["has_meta"], model["meta"]), (True, None))
        for image in (model, version, listed):
            self.assertEqual((image["image_id"], image["uuid"], image["nsfw_level"]), (9, UUID, 4))
        self.assertEqual(version["meta"], listed["meta"])
        self.assertEqual(set(model), {"image_id", "uuid", "url", "thumb_url", "type", "width", "height", "nsfw_level",
                                      "has_meta", "online", "saved", "meta"})
        self.assertIsNone(civitai.image_json({"url": f"https://image.civitai.com/{'9' * 5000}.jpeg"})["image_id"])


class Shapes(unittest.TestCase):
    def test_model_files(self):
        files = civitai.model_files(raw_model()["modelVersions"][0])
        self.assertEqual([file["id"] for file in files], [7, 6])
        self.assertEqual(files[1]["downloadUrl"], "https://civitai.red/api/download/models/11?fileId=6")
        bundle = {"files": [raw_file(1, "vae.safetensors", type="VAE"), raw_file(2, "m.ckpt", type="Pruned Model"),
                            raw_file(3, "data.zip", type="Training Data")]}
        self.assertEqual([file["id"] for file in civitai.model_files(bundle)], [2])
        self.assertEqual([file["id"] for file in civitai.model_files({"files": bundle["files"][:1]})], [1])
        self.assertEqual(civitai.model_files({}), [])

    def test_file_safety(self):
        for name, pickle, virus, wanted in (
                ("a.safetensors", "Success", "Success", "ok"), ("a.safetensors", "Pending", None, "ok"),
                ("a.safetensors", "Success", "Danger", "danger"), ("a.pt", "Success", "Success", "ok"),
                ("a.pt", "Pending", "Success", "unscanned"), ("a.ckpt", None, None, "unscanned"),
                ("a.CKPT", "Danger", "Success", "danger"), ("a.gguf", "Error", "Success", "ok")):
            file = raw_file(1, name, pickleScanResult=pickle, virusScanResult=virus)
            self.assertEqual(civitai.file_safety(file), wanted, (name, pickle, virus))

    def test_browse_cards(self):
        model = raw_model()
        card = civitai.browse_cards([model])[0]
        self.assertEqual(card, {
            "model_id": 1, "version_id": 12, "name": "Name", "version_name": "v2", "base_model": "Pony", "type": "LORA",
            "category": "loras", "creator": "ann", "nsfw_level": 1, "stats": {"downloads": 7, "likes": 3},
            "published_at": "2026-03-01T00:00:00.000Z", "tags": ["style"], "trained_words": ["a, b", "c"],
            "preview": {"url": f"{BASE}/original=true/9.jpeg", "type": "image", "width": 8, "height": 9,
                        "thumb_url": f"{BASE}/anim=false,width=450,optimized=true/9.jpeg"},
            "files": [{"id": 7, "name": "a.safetensors", "size": 1536, "format": "SafeTensor", "fp": None,
                       "primary": True, "safety": "ok"},
                      {"id": 6, "name": "b.safetensors", "size": 1536, "format": "SafeTensor", "fp": None,
                       "primary": False, "safety": "ok"}],
            "versions_count": 2, "paid": False})
        self.assertEqual([c["version_id"] for c in civitai.browse_cards([model], ["SDXL 1.0", "Pony"])], [12, 11])
        old = civitai.browse_cards([model], ["SDXL 1.0"])[0]
        self.assertEqual((old["version_id"], old["preview"], old["paid"], old["nsfw_level"]), (11, None, True, 4))
        self.assertEqual([c["version_id"] for c in civitai.browse_cards([model], ["Other"])], [12])
        self.assertEqual(civitai.browse_cards([{**model, "modelVersions": []}]), [])

    def test_model_info_and_meta_fields(self):
        raw = raw_model()
        info = civitai.model_info(raw)
        self.assertEqual((info["creator"], info["gone"], info["url"]), ("ann", None, "https://civitai.red/models/1"))
        version = info["versions"][0]
        self.assertEqual((version["images_count"], len(version["files"])), (1, 3))
        self.assertEqual(version["trained_words"], ["a, b", "c"])
        self.assertEqual(version["files"][2], {
            "id": 7, "name": "a.safetensors", "size": 1536, "type": "Model", "format": "SafeTensor", "fp": None,
            "sha256": "ab" * 32, "autov1": "29a40d2e", "primary": True, "safety": "ok"})
        self.assertIsNone(civitai.model_info({**raw, "creator": None})["creator"])
        self.assertEqual(civitai.meta_fields(raw, raw["modelVersions"][0], raw["modelVersions"][0]["files"][2]), {
            "sha256": "ab" * 32, "model_id": 1, "version_id": 12, "model_name": "Name", "version_name": "v2",
            "published_at": "2026-03-01T00:00:00.000Z", "trained_words": ["a, b", "c"], "tags": ["style"],
            "base_model": "Pony", "content_type": "LORA", "creator": "ann", "nsfw_level": 1, "file_id": 7})

    def test_categories(self):
        self.assertEqual(civitai.category_for_type("DoRA"), "loras")
        self.assertEqual(civitai.category_for_type("CLIP"), "text_encoders")
        self.assertIsNone(civitai.category_for_type("Workflows"))


class Sanitizer(unittest.TestCase):
    def test_formatting_stays(self):
        for html in ("<p>a <strong>b</strong><br>c</p>", "<ul><li>1</li><li>2</li></ul>", "<h2>字 &amp; &lt;x&gt;</h2>",
                     "<table><tbody><tr><td>1</td></tr></tbody></table>"):
            self.assertEqual(sanitize_html(html), html)

    def test_dangerous_things_go(self):
        cases = {
            '<p onclick="x()" style="a" class="b">t</p>': "<p>t</p>",
            "a<script>alert(1)</script>b": "ab", "a<style>p{}</style>b": "ab", "<script>never closed": "",
            '<iframe src="https://www.youtube.com/embed/x">text</iframe>z': "z",
            "<svg><g><p>in</p></g></svg>out": "out", "<svg/>out": "out", "<form><input value=1>in</form>": "in",
            '<a href="javascript:alert(1)">x</a>': "<a>x</a>", '<a href="java\tscript:alert(1)">x</a>': "<a>x</a>",
            '<a href="data:text/html,x">x</a>': "<a>x</a>", '<a href="/user/x">x</a>': "<a>x</a>",
            '<img src="x" onerror="alert(1)">': "", '<img src="https://evil.example/a.png">': "",
            '<img src="http://image.civitai.com/a.png">': "", '<img src="https://civitai.com.evil.example/a.png">': "",
            '<img src="https://image.c\u0131vitai.com/a.png">': "",
            "<!-- c --><?php x ?><!DOCTYPE html>t": "t",
            "&lt;script&gt;x&lt;/script&gt;": "&lt;script&gt;x&lt;/script&gt;",
        }
        for html, wanted in cases.items():
            self.assertEqual(sanitize_html(html), wanted, html)

    def test_links_and_pictures(self):
        self.assertEqual(
            sanitize_html('<a target="_top" href="https://x.org/?a=1&amp;b=%22">x</a>'),
            '<a href="https://x.org/?a=1&amp;b=%22" target="_blank" rel="noopener noreferrer nofollow">x</a>')
        self.assertEqual(sanitize_html(f'<img src="{BASE}/width=525/a.jpeg" width="525" height="1e9" alt=\'"q\' />'),
                         f'<img src="{BASE}/width=525/a.jpeg" alt="&quot;q" width="525">')
        self.assertEqual(sanitize_html('<img src="a"><img src="b">', {"a": "info/1/desc/a.png"}.get),
                         '<img src="info/1/desc/a.png" alt="">')

    def test_always_well_formed(self):
        self.assertEqual(sanitize_html("<div><b>a</div>c</b></i>"), "<div><b>a</b></div>c")
        self.assertEqual(sanitize_html("<p><em>a"), "<p><em>a</em></p>")
        self.assertEqual(sanitize_html("a < b <"), "a &lt; b &lt;")
        deep = sanitize_html("<div>" * 5000 + "x" + "</div>" * 5000)
        self.assertEqual((deep.count("<div>"), deep.count("</div>")), (100, 100))
        self.assertEqual(sanitize_html(None), "")
        self.assertEqual(sanitize_html(sanitize_html('<a href="https://x.org">x</a>')),
                         sanitize_html('<a href="https://x.org">x</a>'))


if __name__ == "__main__":
    unittest.main()
