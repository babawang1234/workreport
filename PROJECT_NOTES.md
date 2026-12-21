# 智报（zhibaozb.top）项目交接备忘

> 本文档用于换电脑 / 新会话后快速恢复上下文。最后更新：2026-11-24。

## 产品定位

智报 = AI 写周报（日报 / 周报 / 月报 / 季度总结），聚焦「写汇报」这一个垂直场景，不是泛 AI 聊天工具。

**付费理由（与免费大模型的差异）**：不拼"谁写得好"，拼"谁记得你、谁替你干活"——
确定性（不编数据）、岗位贴合（13 岗位话术）、成品交付（导出 Word）、记忆连续性（历史报告衔接）。

## 技术架构

- 后端：FastAPI，入口 `webapp/main.py`；营销页为静态 HTML，在 `docs/`（`docs/index.html` 是官网首页）
- 模型：OpenAI 兼容接口，线上用智谱 `glm-4-flash`（见 `render.yaml`），可换成 deepseek / 千问 / kimi / 豆包
- 语音识别：智谱 `glm-asr-2512`，复用 `LLM_API_KEY`（`LLM_BASE_URL` 为智谱时自动生效，无需单独配 `ASR_API_KEY`）
- 核心壁垒：`core/prompts.py`（13 岗位四维话术 focus/style/vocab/avoid + 四模块结构 + 不编数据【待补充】约束）
- 账号体系：兑换码 `code` 就是账号；`reports` 表已按 `code` 存历史报告（`core/store.py`）
- 生成接口：`webapp/main.py` 的 `api_generate`；微调 `api_refine`；语音 `api_transcribe`

## 已完成（截至 2026-11-25）

- 语音输入：按住说话转文字，含采样率优化（16kHz）、提示音 + 振动、识别后自动生成开关、按钮 UI 升级（更大/光泽/动画）
- 首页「特点与优势」模块（精简为一行图标 + 短词）
- 全站标题字体统一（字重 700 / 字距 -0.018em）
- 记忆衔接：写周报自动衔接上一期计划（`link_prev` + `plan_section_of`），报告页一键汇总月报 / 季度总结（`/api/aggregate`）
- 文件上传提炼：Word / Excel / PPT / PDF / 截图 / 网页链接 → 自动转成素材写入输入框（`core/extract.py`、`/api/extract`、`/api/extract-url`）
  - 导入前可选「提炼字数」：精简 200 / 标准 400 / 详细 800 / 不提炼，服务端用 `build_summarize_prompt` 按字数上限归纳成要点清单
  - 导入后先进预览框（可编辑），再选择「采用并填入 / 按当前字数重试（`/api/summarize`）/ 取消」，不会直接污染输入框
  - 试用用户（未激活）也可导入素材；文件上限 100MB，支持拖拽与多选，大图前端自动压缩；导入接口按 IP 限流 40 次/10 分钟
  - 多文件逐个上传分析：每个文件独立显示进度条与总结预览，可分别编辑后一次填入输入框
  - 素材分析规范放在 `core/skills/material_summary.md`（核心结论 + 关键成果/数据/风险/下一步），改这个文件即可调整总结风格
- 全站免费：`FREE_MODE=1`（默认）时，每个浏览器自动创建 `FREE-xxxx` 无限次账号，无需激活；`/buy`、`/activate` 跳 `/write`，下单接口直接拒绝。设 `FREE_MODE=0` 可恢复兑换码收费流程
- 限流：生成 30 次/小时/IP（`_GEN_LIMIT`），导入 40 次/10 分钟/IP，避免免费模式被刷爆模型额度
- 群推送：报告详情页「推送到群」支持飞书 / 钉钉 / 企业微信官方群机器人 Webhook（`core/push.py`、`/api/push`）
- 智能整理：「智能整理粘贴内容」走 `/api/organize`（`build_organize_prompt`）按四段式归类去噪，失败时回退本地规则 `organizeBrief`
  - 白名单域名校验防 SSRF；飞书/钉钉支持加签；企业微信 markdown 超 4096 字节自动截断
  - Webhook 只存浏览器 localStorage，不落服务器；个人微信 / QQ 无官方接口，不做
- 管理员测试账号：登录后台后访问 `/write`、`/reports` 自动按固定测试码（默认 `ADMIN-ZB2026`，可用 `TEST_CODE` 覆盖）计无限额度，报告可正常保存、查看、删除
- 变现位（免费站的收入入口）：`promo_units` / `promo_clicks` 两张表，后台 `/zb-manage-2026/promo` 增删启停推广位并看曝光/点击/CTR
  - 前台 `GET /api/promo?placement=write|home|report` 取该位置最多 3 条（按权重排），渲染到 `#promo-write` / `#promo-home` / `#promo-report`；点击统一走 `/go/{id}` 计点击后 302 跳转
  - 位置可填 `write`（生成结果下方）、`report`（报告详情底部）、`home`（首页范文与 FAQ 之间）
  - 广告联盟：设置环境变量 `ADSENSE_CLIENT=ca-pub-xxxx` 才会在写页/报告页注入 AdSense；不设则不出现任何广告占位
  - 合规：页脚「隐私说明」→ `/privacy`；首次访问有同意条，只有选「全部允许」(`localStorage.zb_consent=all`) 才请求 `/api/promo`，否则不加载任何推广
- 赞赏：`/tip` 页有收款码（默认 `private/qr/wechat_qr.png`、`private/qr/alipay_qr.png`，可用 `WECHAT_QR` / `ALIPAY_QR` 覆盖），页脚与首页页脚有「赞赏支持」低调入口
  - 收款码默认不显示：页面只给按钮，点击后前端 fetch `/api/tip/qr/{channel}` 拿图片；图片不在公开静态目录（旧 `assets/*_qr.png` 路径已 404），返回时 `no-store` + `noindex`
  - 赞赏不换任何功能、站内不接触支付信息；`tip_events` 只记访问量与展开次数，后台首页「赞赏页访问」显示总数、今日数与收款码展开次数

## 待办（下一步，按优先级）

1. 用真实群机器人 Webhook 试发一次，确认群内收到报告（代码侧已验证官方接口返回与错误透传）
2. 继续 SEO 长尾页与收录观察


## 部署要点

- 平台：Render，serviceId `srv-dc1vvbks728c73djvie0`，域名 zhibaozb.top，GitHub 仓库 `babawang1234/workreport`
- 改代码后流程：`git push` → Render 后台 → Manual Deploy → Deploy latest commit（手动部署，push 不自动触发）
- 线上依赖以 `requirements-web.txt` 为准（`render.yaml` 的 buildCommand），本地依赖见 `requirements.txt`；新增服务端依赖两个文件都要补
- 语音录音仅在 HTTPS 下可用；iOS 微信内核不支持 Web 录音，需提示用户改用系统浏览器
