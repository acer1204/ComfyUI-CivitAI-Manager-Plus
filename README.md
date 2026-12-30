# LoRA Manager Plus for ComfyUI

在 ComfyUI 裡管理 LoRA 與其他模型：看得到封面、找得到檔案、從 CivitAI 下載時連範例圖一起存好，再一鍵加入工作流。

[English](#english)

## 畫面

![模型庫：封面卡片牆與資料夾](docs/library-zh.webp)

| 範例圖與生成資料 | 瀏覽 CivitAI |
|---|---|
| ![模型視窗：範例圖、提示詞與參數](docs/model-zh.webp) | ![瀏覽 CivitAI：搜尋並下載模型](docs/browse-zh.webp) |

| ComfyUI 裡的節點 | 在節點上搜尋並加入 LoRA |
|---|---|
| ![LoRA Loader Plus 節點：開關、強度與排序](docs/node-zh.webp) | ![從可搜尋的清單加入 LoRA](docs/node-add-zh.webp) |

<sub>畫面裡的模型是示範資料，圖片是為了示範另外生成的。</sub>

## 功能

- **模型庫**：封面卡片牆、資料夾、搜尋、收藏、標籤、備註、基礎模型篩選；改名、移動、刪除、設為封面、找重複檔案、檢查更新。支援 LoRA、Checkpoint、Diffusion model、Text encoder、VAE、Embedding、ControlNet、放大模型、CLIP Vision、Hypernetwork。
- **瀏覽 CivitAI**：用名稱、作者或標籤搜尋，按一下就下載，自動放進 `基礎模型/作者` 資料夾。中斷的下載會從斷點接續，完成後核對檔案內容。
- **範例圖一起存**：下載模型時，作者的全部範例圖和生成資料也會存到本機。之後沒有網路，或模型從 CivitAI 下架，都還看得到。
- **補齊資料與範例圖**：原本就在硬碟裡的模型，也能找回 CivitAI 的名稱、觸發詞、封面與範例圖。
- **節點「LoRA Loader Plus」**：一個節點載入多個 LoRA，直接在節點上搜尋、開關、調強度、排序。
- **從管理頁送到工作流**：LoRA 會加進節點的清單；範例圖的提示詞與參數可以直接套用到工作流。

## 安裝

1. 在 `ComfyUI/custom_nodes` 資料夾執行 `git clone https://github.com/acer1204/ComfyUI-CivitAI-Manager-Plus`
2. 重新啟動 ComfyUI

Windows 不需要另外安裝套件。Linux 與 macOS 請在 ComfyUI 的 Python 環境執行 `pip install -r requirements.txt`，刪除的檔案才能移到垃圾桶。

## 管理頁

按 ComfyUI 上方工具列的「LoRA 管理」，管理頁會開在新分頁；已經開著時會直接切過去。網址是 `http://127.0.0.1:8188/loras-plus`（埠號依你的 ComfyUI 設定）。

右上角的「EN／中文」可以切換語言，每台裝置各自記住。第一次打開時依瀏覽器的語言決定；節點的文字則跟著 ComfyUI 的語言設定。

第一次使用時，模型庫上方會出現「補齊資料與範例圖」，按一下就會處理這個類型裡還沒有資料的模型；數量多時會先告訴你大約要下載多少。進度在「下載」分頁。

## 節點

節點在分類 `LoRA Manager Plus` 裡，名稱是 `LoRA Loader Plus`。

| 輸入 | |
|---|---|
| `model` | 必接 |
| `clip` | 選接；不接時只套用模型的部分 |

| 輸出 | |
|---|---|
| `MODEL`、`CLIP` | 套用全部 LoRA 之後的結果 |
| `trigger_words` | 啟用中的 LoRA 的觸發詞，用逗號分隔 |
| `loaded_loras` | 實際套用的 LoRA，格式是 `<lora:名稱:強度>` |

- **加入 LoRA**：打開可搜尋的清單，先列出最近使用和收藏。
- **強度**：在數字上左右拖曳，或點一下直接輸入；按住 Shift 可微調。按「CLIP」可分開設定 CLIP 強度。
- **排序**：拖曳左邊的握把，或選取握把後按上下鍵。
- **文字**：直接編輯內容。每個 LoRA 寫成 `<lora:名稱:強度>` 或 `<lora:名稱:模型強度:CLIP 強度>`，行首加 `//` 表示停用。

從管理頁按「加入工作流」時：

- 工作流裡有節點就加進它的清單。有好幾個時，加進已經接好線的那一個；接好的不只一個時，會請你在管理頁點選。先選取節點，就會用選取的那一個。
- 還沒有節點時，會自動接在最後一個 LoRA 載入器或模型載入器後面。看不出該接在哪裡時，只新增節點，由你自己接線。
- 所有變更都能在 ComfyUI 按一次 Ctrl+Z 復原。

套用範例圖的提示詞時，會填進目前工作流的正向與負向提示詞框；分成兩段生成（例如 base 與 refiner）時，兩段會一起填好。看不出該填哪一個時，會請你點選。

## 設定

按管理頁右上角的「設定」：

| 設定 | 預設 |
|---|---|
| CivitAI 金鑰 | 空白；不少模型要有金鑰才能下載，也可以改用環境變數 `CIVITAI_API_TOKEN` |
| 成人內容 | 隱藏；可改為模糊或直接顯示 |
| 手機與外部網址 | 沒有密碼；見「從其他裝置使用」 |
| 儲存空間 | 顯示範例圖佔用的空間，並可清理已經沒有對應模型的範例圖 |

「進階」裡還有：

| 設定 | 預設 |
|---|---|
| 下載資料夾規則 | 基礎模型／作者；可改為不分資料夾或自訂 |
| 同時下載數 | 2 |
| 範例圖資料夾 | `models/lmp_examples` |
| 每頁數量 | 100 |
| Proxy | 空白 |

## 資料存放位置

- **模型資料**：放在模型旁邊的 `<檔名>.json`，和 CivitAI-Manager-Plus 共用同一種格式。也會讀取 `.metadata.json`、`.civitai.info` 和 A1111 的 `.json`，看不懂的欄位會原樣保留。
- **封面**：放在模型旁邊的 `<檔名>.preview.*`。
- **範例圖**：`models/lmp_examples/<模型編號>/<版本編號>/`。原圖保留生成資料，可以拖進 ComfyUI；裡面的 LoRA 可能要重新選擇。改選的資料夾裡如果已經有別的檔案，圖片會放進其中的 `lmp_examples` 子資料夾。
- **設定、收藏、索引**：`user/__lora_manager_plus/`。

## 從其他裝置使用

沒有設定密碼時，只有執行 ComfyUI 的這台電腦能修改；其他裝置只能瀏覽和加入工作流。在設定的「手機與外部網址」按「設定密碼」之後，每台裝置登入一次就能使用全部功能。

放在反向代理後面時，請設定密碼，並讓代理送出 `X-Forwarded-For`。這個標頭能讓程式分辨來自外面的連線；兩者都沒有的話，外面的連線可能被當成本機。

密碼只保護管理頁。**ComfyUI 本身沒有登入功能**，請不要直接把它的連接埠開放到網際網路。

## 和 CivitAI-Manager-Plus 的關係

[CivitAI-Manager-Plus](https://github.com/acer1204/CivitAI-Manager-Plus) 是同一位作者為 Stable Diffusion WebUI 寫的擴充功能。這個專案是 ComfyUI 版，兩邊可以共用同一個模型資料夾。

## 授權

[MIT](LICENSE)

---

<a id="english"></a>

# English

Manage LoRAs and other models inside ComfyUI: see covers, find files, download from CivitAI together with the example images, and add the result to your workflow with one click.

## Screenshots

![Library with cover cards and folders](docs/library-en.webp)

| Example images with their generation data | CivitAI browser |
|---|---|
| ![Model window with example images, prompt and parameters](docs/model-en.webp) | ![CivitAI browser](docs/browse-en.webp) |

| The node in ComfyUI | Search and add LoRAs on the node |
|---|---|
| ![LoRA Loader Plus node with switches, strengths and order](docs/node-en.webp) | ![Adding a LoRA from the searchable list](docs/node-add-en.webp) |

<sub>The models shown are made up, and the pictures were generated for this demo.</sub>

## Features

- **Library**: a wall of cover cards with folders, search, favorites, tags, notes and base model filters; rename, move, delete, choose a cover, find duplicate files, check for updates. Works for LoRA, checkpoint, diffusion model, text encoder, VAE, embedding, ControlNet, upscale model, CLIP vision and hypernetwork files.
- **CivitAI browser**: search by name, author or tag and download with one click into `base model/author` folders. Interrupted downloads continue where they stopped, and the finished file is checked.
- **Example images included**: a download also saves all example images of the author with their generation data. They stay available offline and after a model was removed from CivitAI.
- **Complete data and examples**: models that are already on your disk get their CivitAI name, trigger words, cover and example images too.
- **Node “LoRA Loader Plus”**: one node for any number of LoRAs. Search, switch, sort and set strengths on the node itself.
- **Send to the workflow**: the manager page adds LoRAs to the list of the node, and applies the prompt and parameters of an example image to your workflow.

## Installation

1. Run `git clone https://github.com/acer1204/ComfyUI-CivitAI-Manager-Plus` in `ComfyUI/custom_nodes`
2. Restart ComfyUI

Windows needs no extra packages. On Linux and macOS run `pip install -r requirements.txt` in the Python environment of ComfyUI, so that deleted files can go to the trash.

## Manager page

Press “LoRA Manager” in the top bar of ComfyUI. The page opens in a new tab, or comes to the front when it is already open. Its address is `http://127.0.0.1:8188/loras-plus` (with the port of your ComfyUI).

The button “中文 / EN” at the top right switches the language; each device remembers its own. On the first visit the language of the browser is used. The node follows the language setting of ComfyUI.

On first use the library offers to complete data and example images. One click handles all models of this type that have no data yet; when there are many, it tells you first how much there is to download. The progress is on the “Downloads” tab.

## Node

The node is called `LoRA Loader Plus`, in the category `LoRA Manager Plus`.

| Input | |
|---|---|
| `model` | required |
| `clip` | optional; without it only the model part is applied |

| Output | |
|---|---|
| `MODEL`, `CLIP` | the result with all LoRAs applied |
| `trigger_words` | trigger words of the LoRAs that are switched on, separated by commas |
| `loaded_loras` | the LoRAs that were applied, as `<lora:name:strength>` |

- **Add LoRA** opens a searchable list that starts with recently used LoRAs and favorites.
- **Strength**: drag a number sideways, or click it and type. Hold Shift for fine steps. “CLIP” sets the CLIP strength separately.
- **Order**: drag the grip on the left, or focus it and press the up and down keys.
- **Text** edits the content directly. A LoRA is written as `<lora:name:strength>` or `<lora:name:model strength:CLIP strength>`; `//` at the start of a line switches it off.

When you press “Add to workflow” on the manager page:

- An existing node gets it in its list. With several nodes, the one that is connected is used; when more than one is connected, you choose on the manager page. A node that you selected comes first.
- Without a node, a new one is connected behind the last LoRA loader or the model loader. If the right place is not clear, the node is only added and you connect it yourself.
- One Ctrl+Z in ComfyUI undoes every change.

The prompt of an example image goes into the positive and negative prompt boxes of your workflow. When the image is made in two stages (such as base and refiner), both are filled in. If the right box is not clear, you choose it.

## Settings

Press “Settings” at the top right of the manager page:

| Setting | Default |
|---|---|
| CivitAI key | empty; many models can only be downloaded with a key. The environment variable `CIVITAI_API_TOKEN` works too |
| Adult content | Hide; can be Blur or Show |
| Phones and external addresses | no password; see “Use from other devices” |
| Storage | shows the space used by example images, and can clean up those without a model |

“Advanced” has the rest:

| Setting | Default |
|---|---|
| Download folder rule | Base model / author; can be No sub-folders or Custom |
| Downloads at a time | 2 |
| Example image folder | `models/lmp_examples` |
| Models per page | 100 |
| Proxy | empty |

## Where data is stored

- **Model data**: `<file name>.json` beside the model, in the format of CivitAI-Manager-Plus. `.metadata.json`, `.civitai.info` and the `.json` of A1111 are read too, and unknown fields are kept.
- **Covers**: `<file name>.preview.*` beside the model.
- **Example images**: `models/lmp_examples/<model id>/<version id>/`. The original files keep their generation data and can be dragged into ComfyUI; LoRAs in them may have to be selected again. If you choose a folder that already contains other files, the images go into a subfolder `lmp_examples` of it.
- **Settings, favorites, index**: `user/__lora_manager_plus/`.

## Use from other devices

Without a password only the computer that runs ComfyUI can make changes. Other devices can browse and send to the workflow. After you press “Set password” under “Phones and external addresses” in the settings, each device logs in once and can do everything.

Behind a reverse proxy, set a password and let the proxy send `X-Forwarded-For`. This header tells connections from outside apart; without the header and without a password they may count as this computer.

The password protects the manager page only. **ComfyUI itself has no login**: do not open its port to the internet.

## Relation to CivitAI-Manager-Plus

[CivitAI-Manager-Plus](https://github.com/acer1204/CivitAI-Manager-Plus) is an extension for Stable Diffusion WebUI by the same author. This project is the ComfyUI version. Both can share one model folder.

## Licence

[MIT](LICENSE)
