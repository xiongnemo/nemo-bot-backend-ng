---
name: gpt_image_prompting
description: "GPT-Image 2.5 / 2.6（Sunburst & Flare）专业生图与改图提示词工程手册。当需要用 image_gen 生成海报、含精确中文字体的配图、信息图、UI原型、商业摄影、写实照片、二次元/多格分镜，或基于参考图进行精准局部修改/多图融合时，先调用本技能获取最佳 Prompt 写法、参数选择与避坑指南。"
requires_superuser: false
---

# GPT-Image 2.5 / 2.6（Sunburst & Flare）生图与改图指南

> 参考来源：OpenAI GPT-Image Prompting Guide / `openai/skills` (`imagegen`) / `wuyoscar/GPT-Image2-Skill` (`craft.md` & `models.md`)，适配本 Bot 的 `image_gen` 工具。

## 1. 调用前判断（执行纪律）
- **区分意图**：
  - 用户只问“怎么写提示词 / 给几个灵感” → 直接回答，**不要调用 `image_gen`**。
  - 用户给了逐字直出的完整 Prompt → 保持原意，不要胡乱大改。
  - 有参考图或修改指令 → 传入 `image_urls` 进入**改图模式**（`/v1/images/edits`）。
  - 纯文字创作 → 不传 `image_urls` 进入**文生图模式**（`/v1/images/generations`）。
- **单次单图原则**：普通请求一次只调用 1 次 `image_gen`；若审核拒绝或参数报错，如实反馈给用户，不要静默反复重试烧额度。

## 2. 参数解耦（规格交给 API 参数，别浪费 Prompt）
不要在 Prompt 里写 “4K / 高清 / 透明背景” 来赌模型理解，直接传给 `image_gen` 对应参数：

| 参数 | 推荐取值 | 选择策略 |
|---|---|---|
| `fast` | `false`（默认 Sunburst） / `true`（Flare） | 精修成品、文字海报、信息图、精准改图用 `false`（Sunburst）；快速草稿/轻量玩梗可用 `true`（Flare）。 |
| `quality` | `low` / `medium` / `high` / `xhigh` / `max` / `auto` | 日常配图 `medium`（默认）；草稿/表情包 `low`；**密集中文海报、信息图、精细商业图用 `high`（仅极高要求才用 `xhigh`）**。 |
| `complexity` | `low` / `medium` / `high`（2.6 规划深度，独立于画质） | 简单单主体/轻量局部改图用 `low`；多区域信息图/复杂文字排版用 `medium` 或 `high`（若底层为 2.5 会自动忽略）。 |
| `size` | `auto` / `1024x1024` / `1536x1024` / `1024x1536` / 自定义 `WIDTHxHEIGHT`（16 倍数） | 头像/表情/方图 `1024x1024`；横屏壁纸/演示图/风景 `1536x1024`；海报/手机壁纸/立绘 `1024x1536`。 |
| `background` | `auto` / `opaque` / `transparent` | 贴纸、头像挂件、Logo、抠图素材设为 `transparent`（必须配 PNG/WebP，不可配 JPEG）。 |
| `output_format` | `png`（默认）/ `jpeg` / `webp` / `gif`（2.6 原生动画） | 默认 `png` 通用最佳；需要 2.6 原生动图时再传 `gif`。 |

## 3. 黄金五段式 Prompt 结构（从宏观布局到微观细节）
GPT-Image 2.5/2.6 是**规格驱动（spec-driven）**模型，按以下顺序组织 Prompt 效果远胜堆砌玄学形容词：

1. **用途与画幅布局（Intended Use & Layout）**：开篇先定作品类型与版式，分配画面空间，例如：
   - `Design a 3:4 vertical event poster...`
   - `Landscape 16:9 infographic divided into three clean columns...`
   - `A square 3x3 chibi expression sheet...`
2. **场景、机位与光线（Scene, Camera & Lighting）**：只选**一个**主导拍摄/绘画语境（避免镜头参数互相打架）：
   - 写实抓拍：`RAW, unprocessed iPhone candid photo`, `eye-level 28mm lens`, `natural morning window light`
   - 商业静物：`low three-quarter hero angle`, `directional softbox with crisp specular highlights`
3. **主体与构图位置（Subject & Placement）**：明确主体的尺寸占比、朝向、姿态、所处区域（如居左/居中留白）。
4. **具象细节、材质与精确文字（Concrete Nouns, Materials & Exact Text）**：
   - **用 5~12 个具象道具代替空洞形容词**：别写 `a stunning convenience store at night`，改写 `convenience store entrance at night with glowing neon signage, glass door reflections, promotional stickers on the freezer, wet asphalt, parked shared bicycles, umbrella stand`。
   - **把材质、光照、配色拆开写**：如 `brushed matte aluminum`, `warm amber rim light`, `muted sage green and cream palette`。
5. **定向负向约束（Targeted Avoid-line）**：只针对容易跑偏的强先验写 2~4 条简短禁用项，例如 `no watermarks, no fake brand logos, no unreadable microtext, no garbled characters`。

## 4. 中文文字与海报排版铁律
- **逐字双引号**：图中需要出现的每一段文字都用 `"..."` 包裹，保持用户原文一字不改，不擅自翻译或缩写。
- **显式声明语种与可读性**：中文密集排版务必加上 `Simplified Chinese`（或 `Traditional Chinese`），并要求 `Exact readable text: "..."`，辅以 `crisp typography, legible from a distance, neat alignment, no garbled characters, no random English or pinyin`。
- **定义视觉层级**：明确“主标题最大 → 副标题 → 核心数据/卖点模块 → 底部小字”，防止画面所有文字一样大变成平铺横幅。

## 5. 图生图 / 精准改图与多图融合铁律（`image_urls`）
- **手术刀式改图（Surgical Edit）**：第一句点明改动目标，紧接着**显式锁死必须保留的不变量**：
  - 模板：`Change ONLY [具体修改内容]. Keep everything else identical to the reference image: preserve the subject's face, hairstyle, pose, original composition, lighting direction, and all existing text unchanged.`
- **多图参考按序号分配角色**（传入多张 `image_urls` 时）：
  - 明确声明：`Image 1: primary subject and pose; Image 2: art style and color palette reference; Image 3: logo/prop to place on the cup.`
  - 清晰写出融合规则：把 Image 2 的画风应用到 Image 1 的主体上，保留 Image 1 的构图与面部特征。
- **每轮重复不变量**：多轮连续改图时，每一轮都重新强调不可漂移的关键特征（人脸、文字、Logo、构图）。

## 6. 高阶场景速查模板
- **信息图 / 科普拆解图（Fixed-Region Schema）**：先命名图谱类型（如 `museum catalog disassembly infographic`），再逐区定义 `top header / left exploded diagram / right key specs / bottom legend`，给出编号标注文字。
- **商业产品 / 美食大片（JSON 规格式 Prompt）**：面对多材质 + 粒子飞溅 + 复杂布光时，直接用紧凑 JSON 结构分块写 `GLOBAL_SETTINGS / ENVIRONMENT / CORE_ASSETS / MOTION_DETAILS / AVOID`，可控性极高。
- **多格漫画 / 表情包九宫格 / 角色三视图**：明确格子数量（如 `3x3 grid`, `4-panel manga strip`, `front/side/back character reference sheet`），给每一格分配动作或表情，并强制要求全格统一画风、服装细节与配色。
- **UI / 仪表盘原型**：别只写 `modern clean UI`，要写出具体导航栏、卡片标题、真实感数字（如 `"Total Balance $12,480.36"`）、图表类型与按钮文案。

## 7. 出图后的回复规范
- `image_gen` 调用成功后，系统会自动把生成的图片随你的回复发出，**绝对不要问用户“要不要看图”**。
- 结合当前激活角色的人格口吻自然回应即可（简短点评或接梗）。
