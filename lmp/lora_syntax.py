"""Text of the LoRA list: `<lora:NAME:MODEL>` or `<lora:NAME:MODEL:CLIP>`. A line starting with // is switched off.

web/comfyui/lora_syntax.js does the same in the browser; tests/js/syntax_cases.json holds the cases for both.
"""

import os
import re
from dataclasses import dataclass

from .util import is_model_file

_TAG = re.compile(r"<lora:([^<>]+)>", re.IGNORECASE)
_NUMBER = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)")


@dataclass(slots=True)
class Entry:
    name: str
    strength_model: float = 1.0
    strength_clip: float = 1.0
    enabled: bool = True


def parse(text):
    entries = []
    for line in text.split("\n"):
        enabled = not line.lstrip().startswith("//")
        for tag in _TAG.finditer(line):
            # Only numbers at the end are strengths: on Linux a file name may hold a colon.
            parts = tag[1].split(":")
            numbers = []
            while len(parts) > 1 and len(numbers) < 2 and _NUMBER.fullmatch(parts[-1].strip()):
                numbers.insert(0, float(parts.pop()))
            name = ":".join(parts).strip()
            if name:
                model = numbers[0] if numbers else 1.0
                entries.append(Entry(name, model, numbers[1] if len(numbers) == 2 else model, enabled))
    return entries


def format(entries):
    return "\n".join(("" if entry.enabled else "// ") + format_tag(entry) for entry in entries)


def format_tag(entry):
    model, clip = _number(entry.strength_model), _number(entry.strength_clip)
    return f"<lora:{entry.name}:{model}>" if clip == model else f"<lora:{entry.name}:{model}:{clip}>"


def _number(value):
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def resolve(name, files):
    """Find a written name among ComfyUI's file names.

    Tried in this order, each first with exact case and then without: the whole path, the path
    without extension, the file name alone as it is written ("x.pt" can be x.pt.safetensors), the file
    name alone without its extension. Returns (file or None, True when several files fit).
    """
    wanted = name.replace("\\", "/")
    wanted_name = wanted.rpartition("/")[2]
    wanted_stem = os.path.splitext(wanted_name)[0] if is_model_file(wanted_name) else wanted_name

    def stem(path):
        return os.path.splitext(path)[0].rpartition("/")[2]

    rules = (
        (wanted, lambda path: path),
        (wanted, lambda path: os.path.splitext(path)[0]),
        (wanted_name, stem),
        (wanted_stem, stem),
    )
    contained = wanted_stem.casefold()  # in every path that fits: the rules need not look at the others
    paths = [(file, file.replace("\\", "/")) for file in files if contained in file.casefold()]
    for key, part in rules:
        for fold in (str, str.casefold):
            found = [file for file, path in paths if fold(part(path)) == fold(key)]
            if found:
                return found[0], len(found) > 1
    return None, False
