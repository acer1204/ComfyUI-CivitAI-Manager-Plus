import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { fileName, findEntry, format, matchCards, merge, parse, stripLoras } from "../../web/comfyui/lora_syntax.js";

const cases = JSON.parse(readFileSync(new URL("./syntax_cases.json", import.meta.url), "utf8"));
const entry = ([name, strength_model, strength_clip, enabled]) => ({ name, strength_model, strength_clip, enabled });

test("parse", () => {
  for (const [text, expected] of cases.parse) assert.deepEqual(parse(text), expected.map(entry), text);
});

test("format", () => {
  for (const [entries, expected] of cases.format) assert.equal(format(entries.map(entry)), expected);
  for (const [text] of cases.parse) assert.deepEqual(parse(format(parse(text))), parse(text), text);
});

const card = (file) => {
  const path = file.replaceAll("\\", "/").split("/");
  return { file, file_name: path.pop(), folder: path.join("/") };
};

test("matchCards finds what the node will load", () => {
  for (const [name, files, found, ambiguous] of cases.match) {
    const cards = matchCards(files.map(card), name);
    assert.equal(cards[0]?.file ?? null, found, name);
    assert.equal(cards.length > 1, ambiguous, name);
  }
});

test("matchCards: one path below two model folders is one file", () => {
  assert.equal(matchCards([card("a/style.pt"), card("a\\style.pt")], "style").length, 1);
});

test("merge", () => {
  const entries = parse("<lora:a:1>\n// <lora:dir/b:0.5>");
  const added = [{ name: "dir\\B.safetensors", strength_model: 0.7 }, { name: "c" }, { name: "a", strength_model: 0, strength_clip: 0.5 }];
  assert.equal(format(merge(entries, added)), "<lora:a:0:0.5>\n<lora:dir/b:0.7>\n<lora:c:1>");
  assert.equal(format(entries), "<lora:a:1>\n// <lora:dir/b:0.5>");
});

test("names are compared without extension, case and kind of slash", () => {
  const entries = parse("<lora:Dir\\Style.v1.safetensors:1>");
  assert.equal(findEntry(entries, "dir/style.v1"), entries[0]);
  assert.equal(findEntry(entries, "style.v1"), undefined);
  assert.equal(fileName("Dir\\Style.v1.safetensors"), "Style.v1.safetensors");
});

test("stripLoras", () => {
  assert.equal(stripLoras("a cat, <lora:x y:0.8>, night"), "a cat, night");
  assert.equal(stripLoras("<lora:x:1> a cat\n<lora:y:1:0.5>"), "a cat");
  assert.equal(stripLoras("a, , cat "), "a, , cat ");
  assert.equal(stripLoras("<lora:x:1>"), "");
});
