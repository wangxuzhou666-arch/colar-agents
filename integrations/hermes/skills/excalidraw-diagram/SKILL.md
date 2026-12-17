---
name: excalidraw-diagram
description: "Colar 要看流程图、架构图、时序图、状态图这类「方框加箭头」的图时的默认出图法（2026-12-16 拍板，替代已删除的 archify）：AI 写 Mermaid 源稿 → 本地 Excalidraw CLI 转成 clean 风格（不是手绘）的可编辑 .excalidraw 场景加 PNG → CLI check 查布局 → open PNG。治四类实证坑：图太窄太长（check 报 diagram_aspect）· Mermaid 子图里的节点一旦和组外节点直连，子图的 direction 静默失效 · 长标签被折成「停/更」这样的断词 · 回环线和跨组线交叉，自动布局解决不了，只能在 .excalidraw 里手拖。Use when: Colar asks to draw or visualize a flow, process, plan, architecture, sequence, state machine or timeline as a picture to look at (画个流程图 / 出张图 / 用图看看) — not an interactive graph inside a website or product (that is React Flow), and not a data chart (that is dataviz)."
version: 1.0.0
source: session-derived (2026-12-16)
---

# excalidraw-diagram：Mermaid 转 Excalidraw clean 风格出图

## When to Use

**触发**

- 要「看」的方框加箭头图：流程、方案、架构分层、时序、状态机、类图 / ER、思维导图、时间线、甘特
- Colar 说「画个流程图」「出张图」「用图看看」「这个流程画出来」

**不触发**

- 网站或产品页面里要拖拽、展开收起的关系图 → React Flow（`feedback_relationship_graphs_use_reactflow.md`）
- 柱状图、折线图这类数据图 → `dataviz` skill
- 要多面板文字加图的整页讲解 → 不是本 skill，这里只给一张图加一句结论
- 饼图等类型：CLI 只能转成一张位图、不可编辑，动手前先说

## Procedure

### Step 1 — 定落点

产物放在相关材料旁边，不确定就问。纯演示可以放 scratchpad，但要告诉 Colar 那里会被清。

### Step 2 — 写 Mermaid 源稿 `<name>.mmd`

- 开头带 frontmatter 标题：`---\ntitle: ...\n---`
- 节点控制在 12 个左右，再多就分组
- **标签要短**：一行放得下（约 10 个汉字以内），细节放到回复里，不塞进框
- **方向**：5 步以内的线性流程用 `flowchart LR`；更长的用 `flowchart TB`，按阶段分 `subgraph`，每组写 `direction LR`
- **组间只用子图连子图**（`S1 -- 标签 --> S2`），不要让节点跨组直连。跨组的分支改写成组内节点（例：「有报错吗」菱形改成组内一个「报错的源记为盲区」节点）
- 判断用 `{}` 菱形。颜色交给 CLI 按语义自动上色，不手写 `style`
- 标签里有半角括号等特殊字符时，用双引号包起来：`A["文字 (注)"]`

### Step 3 — 转换并检查布局

```bash
D=<产物目录>; N=<文件名>
npx -y @excalidraw/cli mermaid "$D/$N.mmd" --style clean --out "$D/$N.excalidraw"
npx -y @excalidraw/cli check "$D/$N.excalidraw"
```

check 有 issue 就按它的 `message` 改 `.mmd` 重跑，直到 `"total": 0`。最多三轮，还不行就带着问题交付，在回复里说明。

### Step 4 — 出 PNG，看一次

```bash
npx -y @excalidraw/cli mermaid "$D/$N.mmd" --style clean --scale 2 --theme light --out "$D/$N.png"
```

Read 这张 PNG 看一次，查三样：断词、线交叉、文字溢出。断词就缩短标签重跑；线交叉先试一次调整结构，不行就在交付时说明可以手拖。

### Step 5 — 交付

- `open "$D/$N.png"`
- 回复列出三件产物的完整路径（`.mmd` 源稿、`.excalidraw` 可编辑场景、`.png`），加一句结论
- 告诉 Colar 怎么改：把 `.excalidraw` 拖进 excalidraw.com。本机没装 VS Code 的 Excalidraw 扩展（2026-12-16 查过）

## Pitfalls

| 坑 | 表现 | 解 |
|---|---|---|
| 图太窄太长 | 12 个节点 `TB` 排成一列，267×1779，check 报 `diagram_aspect` warning | `TB` 加分阶段子图，组内横排 |
| 子图 direction 静默失效 | 子图写了 `direction LR`，但组内节点和组外节点直连 → 仍然竖排，还更长（282×2129），不报错 | 组间只用子图连子图，跨组分支改成组内节点。改完 1763×1850，check 零问题 |
| 长标签断词 | 「硬事实体检：归档、停更、协议」被折成「停 / 更」「成 / 本」 | 标签压到一行，细节移出框外 |
| 回环线和跨组线交叉 | 菱形的「不对，改」回环和「假设对了」出组线交叉；clean 和手绘都一样 | 自动布局控制不了。交付时说明，要改就在 `.excalidraw` 里拖（箭头绑定在形状上，拖动后保持直角走线） |
| 要用本机浏览器 | CLI 靠已装的 Chrome / Edge / Firefox 量字和渲染，属于「无头浏览器」类负载 | 本机内存告警时走 `python3 ~/Desktop/colar-agents/scripts/heavy_slot.py run --label excalidraw -- <命令>`，或晚点跑；找不到浏览器用 `--browser-path` |
| 中文字体 | 中文正常显示（2026-12-16 实测，CLI 默认从镜像取 CJK 字体） | 离线时可能缺字，可用 `--fonts-url` 指本地字体目录（未实测） |

## Verification

1. `check` 结果 `"total": 0`，或剩下的 issue 已在回复里说明
2. PNG 看过一次，没有断词和文字溢出
3. 三件产物都在 Step 1 定的落点

## Why This Skill Exists

2026-12-16，Colar 删掉了 archify，原因是它出的图形态不是他想要的。之后用 `/search` 在 GitHub 找了 20 个画图工具做成候选卡，他问 Excalidraw 能不能让 AI 出图。我用 `/search` skill 自己的流程画样张，改了三轮才让 check 零问题，坑都记在上面。手绘和 clean 两版对比后，Colar 选了 clean，并拍板用 SOUL 规则加本 skill 两层固化。

选这条路的原因：布局交给 Mermaid 的排版，AI 只写文字，出图稳定；产物是可编辑的 `.excalidraw`，不是一次性图片；本地跑，免费，不用账号。代价是摆位不能精细控制。

## Related

- `feedback_relationship_graphs_use_reactflow.md`（colar-memory）：网站或产品里可拖拽的关系图走 React Flow，和本 skill 按「要不要交互」分界
- `dataviz` skill：数据图表
- CLI 文档：https://plus.excalidraw.com/docs/cli/mermaid
