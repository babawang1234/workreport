# 智报 ZhiBao · DESIGN.md

> 视觉系统参考 [VoltAgent/awesome-design-md](https://github.com/VoltAgent/awesome-design-md) 的 DESIGN.md 规范，
> 以 Stripe 体系为骨架（深海军蓝文字 + 电光靛蓝主色 + 顶部氛围渐变），针对中文阅读与「20 秒写完周报」的产品气质做了本地化调整。

## 1. Visual Theme & Atmosphere

- 关键词：可信、利落、有一点温度。
- 页面结构：顶部三分之一是柔和的渐变氛围层（奶油、淡粉、薰衣草、靛蓝），往下迅速回到纯白，让内容本身成为主角。
- 主色只用来"指路"：每屏最多一个实心靛蓝按钮，其余按钮都是白底描边。
- 面向职场人，不做炫技：动效只做位移与透明度，时长 200–700ms，尊重 `prefers-reduced-motion`。

## 2. Color Palette

| Token | 值 | 用途 |
|---|---|---|
| `--accent` | `#533AFD` | 主 CTA、链接强调、选中态 |
| `--accent-deep` | `#4434D4` | 渐变中段、按下态 |
| `--accent-ink` | `#2E2B8C` | 浅底上的深色文字 |
| `--accent-soft` | `#EFECFF` | 标签、浅色选中底 |
| `--ink` | `#0D253D` | 正文与标题（海军蓝，不用纯黑） |
| `--ink-2` | `#273951` | 次级标题 |
| `--muted` | `#64748D` | 辅助文字、说明 |
| `--line` | `#E3E8EE` | 卡片、表格描边 |
| `--line-strong` | `#D3DDE8` | 输入框、描边按钮 |
| `--surface-2` | `#F6F9FC` | 浅冷灰分区底 |
| `--cream` / `--cream-soft` | `#F5E9D4` / `#FBF6EC` | 暖调插入带，用于强调区块 |
| `--ok` / `--warn` / `--err` | `#0B8F63` / `#A9650B` / `#D32020` | 状态 |

渐变氛围层（仅页面上沿）：

```css
background:
  radial-gradient(38% 56% at 10% 22%, rgba(245,233,212,.95), transparent 72%),
  radial-gradient(34% 52% at 34% 6%,  rgba(255,214,234,.72), transparent 74%),
  radial-gradient(40% 58% at 62% 16%, rgba(185,185,249,.78), transparent 76%),
  radial-gradient(36% 52% at 88% 26%, rgba(124,92,251,.26), transparent 74%);
```

## 3. Typography

- 正文：系统中文栈（PingFang SC / HarmonyOS Sans SC / 微软雅黑），15px / 1.7。
- 展示字：`Smiley Display`（本地 woff2 子集），只用于首屏大标题与页头标题，weight 400。
- 中文适配：英文规范里的 300 细体在中文会发虚，标题统一用 400–600，靠字重差与字号差建立层级。
- 字距：展示标题 `-0.02em`，正文 0；数字统一 `font-variant-numeric: tabular-nums`。
- 标题层级：首屏 40–66px、页头 30px、卡片标题 15.5px、正文 13–15px、说明 12–12.5px。

## 4. Component Stylings

- 按钮：全站 `border-radius: 999px`，主按钮实心靛蓝，次按钮白底描边，内边距 `10px 20px`。
- 卡片：白底、1px `--line` 描边、`--r-lg`(16px) 圆角、32px 内边距、极轻阴影。
- 输入框：8px 圆角、`--line-strong` 描边、聚焦时 `0 0 0 4px var(--accent-ring)`。
- 标签/胶囊：999px，浅靛蓝底 + 深靛蓝字。
- 上传区：大号虚线拖拽框，成为 /write 页最显眼的元素。
- 汇总/推送等操作卡：与普通卡片同规格，不额外加重。

## 5. Layout Principles

- 基础间距 8px：4 / 8 / 12 / 16 / 24 / 32 / 64。
- 营销页容器约 1120–1200px；应用页两栏（左输入、右预览），移动端单列。
- 区块垂直留白 64–96px；卡片内部 24–32px。
- 每屏只放一个主行动点，次要操作降为 ghost 按钮或文字链接。

## 6. Depth & Elevation

- 三级阴影，靠尺寸而非黑度：`--sh-1` 贴边、`--sh-2` 悬停浮起、`--sh-3` 模态/重点卡。
- 卡片内加 `inset 0 1px 0 rgba(255,255,255,.92)` 高光，模拟纸面质感。
- 不使用彩色投影，唯一例外是主色光晕（`--glow`），且仅出现在首屏。

## 7. Do's and Don'ts

Do
- 用海军蓝(`--ink`)代替纯黑，长文更耐读。
- 主色只给最重要的那一个按钮。
- 数字、价格、字数一律等宽数字，方便纵向比较。
- 渐变只放在页面顶部，正文区保持纯白。

Don't
- 不要给每张卡都加渐变底或彩色描边。
- 不要用两种以上的强调色同屏。
- 不要用 300 字重渲染中文标题。
- 不要为了动效牺牲首屏可读性（首屏文字必须立即可见）。

## 8. Responsive Behavior

- 断点：1024px / 768px / 520px。
- 三列卡片 → 两列 → 单列；两栏应用 → 单列，输入区在前。
- 移动端按钮最小高度 44px，上传区保持整行宽度。
- 顶部导航折叠为「品牌 + 主按钮」，不做抽屉菜单。

## 9. Agent Prompt Guide

给 AI 的改版指令模板：

```
沿用 DESIGN.md：
- 主色 #533AFD，文字 #0D253D，描边 #E3E8EE，浅底 #F6F9FC
- 按钮 999px 胶囊；卡片 16px 圆角 + 1px 描边 + 32px 内边距
- 顶部只保留一层暖冷混合的氛围渐变，正文区纯白
- 中文标题 400–600 字重，展示标题字距 -0.02em
- 每屏一个实心主按钮，其余 ghost
- 数字使用 tabular-nums
不要新增装饰性图形，不要改信息结构。
```
