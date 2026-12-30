"""The manager without ComfyUI: real services and routes, a made-up library and the mock CivitAI.

    python tests/devserver.py --port 8199 [--models 300] [--readonly] [--password X]

Everything lives in a temp folder that is removed at the end. The program needs Pillow; example videos need PyAV.
"""

import argparse
import asyncio
import colorsys
import io
import os
import shutil
import tempfile
from pathlib import Path
from random import Random

import helpers
from aiohttp import web
from mock_civitai import DEFAULT_META, MockCivitai

from lmp import sidecar
from lmp.services import Services

CLIENT = "dev-tab"
BASES = ("SDXL 1.0", "Illustrious", "Pony", "Flux.1 D", "SD 1.5", "Qwen")
AUTHORS = ("墨流工作室", "artist", "小林", "NightOwl_88", "Aurélie", None)
SUBJECTS = ("水彩風格", "夜景霓虹", "Film grain", "古典油畫", "Pixel art", "動漫眼睛細節", "Soft light", "漢服", "Cyber city",
            "極簡線條", "手部修正", "Vintage poster")
TAGS = ("style", "character", "clothing", "background", "風景", "concept", "detail", "photography", "anime", "tool")
SIZES = ((450, 675), (512, 512), (675, 450), (450, 800))
OTHER_TYPES = (("checkpoints", "Checkpoint"), ("embeddings", "TextualInversion"), ("vae", "VAE"),
               ("upscale_models", "Upscaler"))
SPEED = 1_500_000  # bytes per second of one download


class DevEnv(helpers.FakeEnv):
    """One ComfyUI tab is open. It accepts everything it is sent and prints it."""

    def __init__(self, base, port):
        super().__init__(base)
        self.port = port
        self.client_ids = [CLIENT]
        self.workflow = None

    def send(self, event, data, sid):
        print(f"to ComfyUI: {event} {data}", flush=True)
        if event == "lmp.loras":
            code = "loras_replaced" if data["mode"] == "replace" else "loras_added"
            params = {"count": len(data["entries"]), "title": "LoRA 載入器"}
        else:
            code, params = "prompt_applied", {"title": "KSampler", "set": ["prompt", "negative_prompt", *data["params"]]}
        answer = {"status": "done", "code": code, "params": params}
        asyncio.get_running_loop().call_later(0.3, self.workflow.ack, data["request_id"], answer)


# ---------------------------------------------------------------- what exists on CivitAI

def author_of(model_id):
    return AUTHORS[model_id // 5 % len(AUTHORS)]


def drawing(seed, size, text=""):
    """A picture that can be told from the others: a gradient, some shapes and a name."""
    from PIL import Image, ImageDraw

    rng = Random(seed)
    hue = rng.random()
    colors = [tuple(int(c * 255) for c in colorsys.hsv_to_rgb((hue + shift) % 1, 0.45, value))
              for shift, value in ((0, 0.85), (0.12, 0.35), (0.5, 0.95))]
    mask = Image.linear_gradient("L").rotate(rng.choice((0, 90, 180))).resize(size)
    image = Image.composite(Image.new("RGB", size, colors[1]), Image.new("RGB", size, colors[0]), mask)
    draw = ImageDraw.Draw(image)
    for _ in range(5):
        x, y, r = rng.randrange(size[0]), rng.randrange(size[1]), rng.randrange(20, size[0] // 3)
        draw.ellipse((x - r, y - r, x + r, y + r), outline=colors[2], width=rng.randrange(2, 14))
    draw.text((16, size[1] - 40), text, fill=(255, 255, 255), font_size=24)
    return image


def encoded(image, kind, **options):
    out = io.BytesIO()
    image.save(out, kind, **options)
    return out.getvalue()


def publish(mock, model_id, rng, file, versions=1, images=None, **more):
    """One model with everything a real one has. Returns the version whose first file is `file` (name, bytes)."""
    subject = SUBJECTS[model_id % len(SUBJECTS)]
    creator, base = author_of(model_id), BASES[model_id % len(BASES)]
    model = mock.add_model(
        model_id, f"{subject} {model_id}", creator=creator, tags=rng.sample(TAGS, 3),
        stats={"downloadCount": rng.randrange(200_000), "thumbsUpCount": rng.randrange(9_000)},
        description=f"<h3>{subject}</h3><p>建議強度 <b>0.6–0.9</b>。Works best with <code>{base}</code>.</p>"
                    "<ul><li>Steps 28</li><li>CFG 5.5</li></ul><p><a href=\"https://civitai.com/articles/1\">Guide</a></p>", **more)
    for back in range(versions):
        number = versions - back
        version = mock.add_version(
            model_id, model_id * 10 + number, f"v{number}.0", base, trained_words=[f"word{model_id}", "masterpiece"],
            published_at=f"2026-{12 - back:02}-{model_id % 27 + 1:02}T08:00:00.000Z", description="<p>Better hands.</p>")
        name, data = file
        if number > 1:
            name, data = name.replace(".safetensors", f" v{number}.safetensors"), data + bytes([number])
        mock.add_file(version.id, name, data=data)
        for i in range(rng.randrange(3, 9) if images is None else images):
            size = rng.choice(SIZES)
            level = 1 if rng.random() < 0.85 else rng.choice((2, 4, 8))
            meta = {**DEFAULT_META, "prompt": f"{subject}, word{model_id}, a quiet harbour at dawn, picture {i + 1}"}
            mock.add_images(version.id, 1, width=size[0], height=size[1], nsfw_level=level, meta=meta if i % 4 != 3 else None)
    model.nsfw = any(image.nsfw_level > 2 for version in model.versions for image in version.images[:1])
    return model.versions[-1]


def fill_civitai(mock):
    """What can be found and downloaded: 90 models, and a few where something is special. Returns the broken picture."""
    rng = Random(7)
    for i in range(90):
        size = rng.choice((200_000, 400_000, 1_500_000))
        publish(mock, 5000 + i, rng, (f"browse_{i}.safetensors", rng.randbytes(size)), versions=1 + (i % 5 == 0))
    special = {}
    for name, model_id in (("20 張範例圖", 6000), ("有影片", 6001), ("兩個檔案", 6002), ("需要登入", 6003), ("不安全的檔案", 6004),
                           ("一張圖一直失敗", 6005), ("很大的檔案", 6006), ("付費", 6007)):
        data = rng.randbytes(12_000_000 if model_id == 6006 else 1_300_000)
        special[model_id] = publish(mock, model_id, rng, (f"special_{model_id}.safetensors", data),
                                    images=20 if model_id == 6000 else 5)
        mock._models[model_id].name = f"特例：{name}"
        mock._models[model_id].creator = "artist"
        mock._models[model_id].stats.update(downloadCount=900_000 - model_id, thumbsUpCount=90_000 - model_id)
    mock.add_images(special[6000].id, 4, listed=False)
    mock.add_images(special[6001].id, 2, kind="video", width=320, height=480)
    mock.add_file(special[6002].id, "special_6002_fp16.safetensors", data=rng.randbytes(700_000), fp="fp16")
    mock.login_required.add(special[6003].id)
    special[6004].files[0].pickle = "Danger"
    special[6007].paid = True
    return special[6005].images[2].uuid


# ---------------------------------------------------------------- what is installed

def fill_library(env, mock, count):
    """Returns the ids {model_id: version_id} of the models with data."""
    rng = Random(3)
    known = {}
    for i in range(count):
        category, kind = ("loras", "LORA") if i % 8 else OTHER_TYPES[i // 8 % len(OTHER_TYPES)]
        model_id = 1000 + i
        stem = f"{SUBJECTS[i % len(SUBJECTS)]}_{i:03}"
        name = f"{stem}.safetensors"
        plain = i % 25 == 3                    # copied into the folder: CivitAI knows the file, we do not yet
        unknown = i % 25 == 4                  # nobody knows this file
        folder = "未整理" if plain or unknown else f"{BASES[model_id % len(BASES)]}/{author_of(model_id) or 'unknown'}"
        path = os.path.join(env.roots(category)[0], *folder.split("/"), name)
        size = 1_200_000 if i % 60 == 3 else rng.randrange(20_000, 60_000)
        helpers.make_model(path, {"__metadata__": {"ss_base_model_version": "sdxl_base_v1-0"}} if i % 3 else None, size, seed=i)
        os.utime(path, (1_750_000_000 + i * 86_400,) * 2)
        if unknown:
            continue
        with open(path, "rb") as f:
            version = publish(mock, model_id, rng, (name, f.read()), versions=1 + (i % 7 == 1), type=kind)
        if plain:
            continue
        model = mock._models[model_id]
        known[model_id] = version.id
        sidecar.write_civitai_meta(path, {
            "sha256": version.files[0].sha256.lower(), "model_id": model_id, "version_id": version.id, "model_name": model.name,
            "version_name": version.name, "published_at": version.published_at, "trained_words": version.trained_words,
            "tags": model.tags, "base_model": version.base_model, "content_type": kind, "creator": model.creator,
            "nsfw_level": 8 if i % 14 == 5 else 1, "file_id": version.files[0].id})
        if i % 9 == 2:
            sidecar.write_user_meta(path, {"notes": "強度 0.7 剛好\n配合寫實底模", "strength_model": 0.7})
        stem = os.path.splitext(path)[0]
        if i % 40 == 6:
            helpers.make_video(f"{stem}.preview.mp4", 320, 480, 20)
        elif i % 11 != 7:
            with open(f"{stem}.preview.webp", "wb") as f:
                f.write(encoded(drawing(i, SIZES[i % 9 % len(SIZES)], f"No. {i}"), "WEBP", quality=80))
    root = env.roots("loras")[0]
    source = next(Path(root).rglob("*.safetensors"))
    shutil.copy(source, os.path.join(root, "未整理", "copy of another file.safetensors"))
    os.makedirs(os.path.join(root, "空的資料夾"))
    return known


async def take_a_drive_away(services, env):
    """Six LoRAs that were seen once, on a drive that is no longer there."""
    drive = os.path.join(env._base, "外接硬碟")
    root = env.add_root("loras", os.path.join("外接硬碟", "loras"))
    for i in range(6):
        path = helpers.make_model(os.path.join(root, "旅行", f"離線模型_{i}.safetensors"), seed=900 + i)
        os.utime(path, (1_760_000_000,) * 2)
        with open(os.path.splitext(path)[0] + ".preview.webp", "wb") as f:
            f.write(encoded(drawing(900 + i, SIZES[0], f"offline {i}"), "WEBP"))
    await services.library.scan("loras")
    shutil.rmtree(drive)
    await services.library.scan("loras", force=True)


# ---------------------------------------------------------------- the program

async def serve(options, base):
    origin = f"http://127.0.0.1:{options.port}"
    mock = MockCivitai()
    mock.media_base = f"{origin}/pictures"  # the page may only show pictures of its own server
    await mock.start()
    env = DevEnv(base, options.port)
    print("making the library …", flush=True)
    known = await asyncio.to_thread(fill_library, env, mock, options.models)
    broken = await asyncio.to_thread(fill_civitai, mock)

    async def pictures(request):
        if request.match_info["uuid"] == broken and request.match_info["options"].startswith("original"):
            return web.Response(status=503)
        return await mock.serve_media(request)

    services = Services(env, base_url=mock.url, media_hosts=[origin, *mock.media_hosts])
    env.workflow = services.workflow
    app = helpers.comfy_app(services)
    app.router.add_get("/pictures/{token}/{uuid}/{options}/{file}", pictures)
    if options.readonly:
        @web.middleware
        async def from_another_device(request, handler):
            return await handler(request.clone(headers={**request.headers, "X-Forwarded-For": "10.0.0.7"}))

        app.middlewares.append(from_another_device)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.5)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", options.port).start()
    try:
        await services.ready()
        services.workflow.active(CLIENT)
        if options.password:
            await services.access.set_password(options.password, None)
        await take_a_drive_away(services, env)
        for model_id, version_id in list(known.items())[:40]:
            await services.examples.enqueue(model_id, version_id)
        await services.updates.check(category="loras").wait()
        while any(services.examples.state(id)["state"] in ("waiting", "running") for id in list(known.values())[:40]):
            await asyncio.sleep(0.1)
        mock.speed = SPEED
        print(f"ready: {origin}/loras-plus", flush=True)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        await services.close()
        await mock.stop()


def main():
    parser = argparse.ArgumentParser(description="The LoRA manager page without ComfyUI")
    parser.add_argument("--port", type=int, default=8199)
    parser.add_argument("--models", type=int, default=300, help="how many installed models (at least 30)")
    parser.add_argument("--readonly", action="store_true", help="answer as if the page were opened on another device")
    parser.add_argument("--password", help="ask for this password (6 characters or more)")
    options = parser.parse_args()
    options.models = max(30, options.models)
    with tempfile.TemporaryDirectory(prefix="lora-manager-dev-", ignore_cleanup_errors=True) as base:
        try:
            asyncio.run(serve(options, base))
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
