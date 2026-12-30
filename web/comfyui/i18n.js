// Texts of the ComfyUI side in Traditional Chinese and English, chosen by the language setting of ComfyUI.

import { app } from "../../scripts/app.js";

const TEXTS = {
  open_manager: ["LoRA 管理", "LoRA Manager"],
  open_manager_tip: ["開啟 LoRA Manager Plus", "Open LoRA Manager Plus"],
  popup_blocked: ["瀏覽器擋住了新分頁，請允許這個網站開啟彈出視窗", "The browser blocked the new tab. Allow pop-ups for this site."],

  loras_added: ["已加入 {count} 個 LoRA 到「{title}」", "Added {count} LoRA to “{title}”"],
  loras_replaced: ["「{title}」已換成 {count} 個 LoRA", "“{title}” now has {count} LoRA"],
  loras_off: ["已寫入「{title}」，但這個節點停用中或沒有接線，不會生效",
    "“{title}” was updated, but it is switched off or not connected, so it has no effect"],
  node_inserted: ["已在「{after}」後面接上「{title}」", "Added “{title}” behind “{after}”"],
  node_unconnected: ["已新增「{title}」，但還沒接線：請接上 MODEL", "Added “{title}”, but it is not connected: connect MODEL"],
  widget_linked: ["「{title}」的清單由連線提供，無法寫入", "The list of “{title}” comes from a link and cannot be changed"],
  prompt_applied: ["已套用到「{title}」：{set}", "Applied to “{title}”: {set}"],
  choose_node: ["有好幾個節點可以放，所以沒有加入。請先點選要用的節點，再到 LoRA 管理頁按一次",
    "Several nodes could take it, so nothing was added. Select the node, then send it again from the LoRA manager."],
  no_prompt_target: ["這個工作流找不到提示詞欄位，沒有套用", "This workflow has no prompt field, so nothing was applied"],
  internal: ["套用失敗，詳細原因在瀏覽器主控台", "This failed. The browser console has the details."],
  undo_hint: ["按 Ctrl+Z 可復原", "Ctrl+Z undoes it"],
  prompt: ["提示詞", "prompt"],
  negative_prompt: ["反向提示詞", "negative prompt"],
  seed: ["種子", "seed"],
  steps: ["步數", "steps"],
  cfg_scale: ["CFG", "CFG"],
  comfy_sampler: ["取樣器", "sampler"],
  comfy_scheduler: ["排程器", "scheduler"],
  separator: ["、", ", "],

  add_lora: ["加入 LoRA", "Add LoRA"],
  edit_text: ["文字", "Text"],
  edit_text_tip: ["用文字編輯清單", "Edit the list as text"],
  clip_tip: ["分開設定 CLIP 強度", "Set the CLIP strength separately"],
  clip_in_use: ["有 LoRA 的 CLIP 強度不同", "A LoRA has its own CLIP strength"],
  empty_list: ["還沒有 LoRA", "No LoRA yet"],
  linked_list: ["清單由連線提供", "The list comes from a link"],
  row_on: ["啟用", "On"],
  row_move: ["拖曳排序，或用上下鍵", "Drag to sort, or use the up and down keys"],
  row_remove: ["移除", "Remove"],
  row_missing: ["找不到這個檔案", "This file was not found"],
  row_several: ["有多個同名檔案", "several files have this name"],
  strength_model: ["模型強度：左右拖曳或點一下輸入", "Model strength: drag sideways or click to type"],
  strength_clip: ["CLIP 強度：左右拖曳或點一下輸入", "CLIP strength: drag sideways or click to type"],

  search: ["搜尋名稱、標籤、觸發詞", "Search name, tag, trigger word"],
  recent: ["最近使用", "Recently used"],
  favorites: ["收藏", "Favorites"],
  all: ["全部", "All"],
  loading: ["載入中…", "Loading…"],
  nothing_found: ["找不到符合的 LoRA", "No LoRA found"],
  scanning: ["正在掃描模型資料夾，清單可能還不完整", "Scanning the model folders, the list may be incomplete"],
  login_needed: ["請先開啟 LoRA 管理頁登入", "Open the LoRA manager page and log in first"],
  load_failed: ["清單載入失敗", "The list could not be loaded"],
};

export function t(key, values = {}) {
  const chinese = String(app.extensionManager?.setting.get("Comfy.Locale") ?? "").startsWith("zh");
  return TEXTS[key][chinese ? 0 : 1].replace(/\{(\w+)\}/g, (_, name) => values[name]);
}
