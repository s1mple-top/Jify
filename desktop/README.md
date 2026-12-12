# Jify Desktop

Electron 外壳 + React 渲染层，直接驱动本仓库的 gateway，不复制任何 Agent 逻辑。

```
Electron 主进程
  ├─ spawn  .venv/bin/python -m cli gateway --host 127.0.0.1 --port <随机>
  │     └─ JIFY_DESKTOP_TOKEN=<随机 hex>，后端启动时登记为 admin 的 token
  ├─ 轮询直到 / 返回 200，再把 {baseUrl, token} 交给渲染进程
  └─ BrowserWindow 载入 dist/index.html（开发时载入 Vite dev server）
```

后端只监听回环地址，token 每次启动重新生成，只存在于这一个进程的内存里。

渲染层的两道边界：生产页面只允许停在 `dist/` 目录内（`will-navigate` 按
`file://…/dist/` 前缀放行，不再放行任意 `file://`）；生产构建的 CSP 由
`vite.config.ts` 的 `jify-csp-prod` 插件写入，收紧为 `script-src 'self'`，
不含 dev server 来源。开发态仍用 `index.html` 里那份宽松 CSP，因为 React
Refresh 的 preamble 是内联脚本。

## 命令

```bash
cd desktop
npm install          # 首次（Node 18 / 20 / 22+，.npmrc 已开 engine-strict）
npm run dev          # 开发：Vite + Electron 热更新
npm run build        # 产出 dist/
npm start            # 构建后以生产模式启动
npm run typecheck    # 渲染层类型检查

npm run smoke        # 冒烟：真实拉起后端，检查首屏、布局、历史会话
JIFY_SMOKE_CHAT=1 npm run smoke    # 额外跑一轮真实对话（需要可用模型）
npm run smoke:tools  # 用假模型跑通「思考 → 工具调用 → 审批 → 工具结果」全链路
```

Electron 二进制约 110MB，从 GitHub 拉取；网络不通时：

```bash
ELECTRON_MIRROR=https://npmmirror.com/mirrors/electron/ npm install
```

`smoke:tools` 会起一个 OpenAI 兼容的假模型（`tests/mock_model.py`），并把 HOME
指向临时目录，用一份独立的 config.yaml 与历史库，不碰真实配置。

Python 解释器默认取仓库根的 `.venv/bin/python`，可用 `JIFY_PYTHON` 覆盖。

## 当前覆盖（M1）

- 会话：列表 / 新建 / 切换（回填历史）/ 删除；当前会话在运行中拒绝删除并回执，
  避免后端已 shutdown 上下文、本端却因忙无法切走
- 流式：正文、思考折叠、工具卡片（结果可展开）、diff 逐行红绿
- 任务清单：`update_todos` 的进度只显示在侧栏底部的「本轮任务」概览（●◐○×），
  对话流里不重复渲染
- 审批：印章面板，Enter 放行 / Esc 拒绝 / 中断整轮
- 状态：输入框上方提示行（思考中 / 调用工具 / 输出中 / 压缩上下文中）
- 主题：纸 / 灰白 / 墨夜三档，顶栏切换并记住；窗口首帧底色与原生的下拉
  面板、滚动条一并跟随（`nativeTheme`），不会先闪一下纸色
- 顶栏：主题与语言切换、模型切换、运行状态灯

## 主题

颜色全部收敛成 `styles.css` 里 `:root` 的语义 token，组件规则不出现任何颜色
字面量。主题只是覆盖这块 token：

| 档位 | 选择器 | 说明 |
|---|---|---|
| 纸（默认） | 无 `data-theme` | 暖纸底，基线值即回退值 |
| 灰白 | `[data-theme='gray']` | 中性冷灰，只换底色系，重音色沿用 |
| 墨夜 | `[data-theme='night']` | 深底，前景色整套重配 |

墨夜不是把纸色反相——原前景色直接搬到深底上全部失效（实测正文 1.31、朱砂
2.70、靛蓝 1.90），所以那 53 个 token 是按深底逐个定的，正文 13.73、朱砂
5.53、靛蓝 6.74、青苔 8.50。

加主题的步骤：在 `:root` 里补一份完整 token（漏掉的会静默沿用纸色，暗色下
就是一块亮底），`src/lib/theme.ts` 的 `THEMES` 加一项，`THEME_BG` 与
`electron/main.js` 里那份同步加一行，再补 `theme.<id>` 的文案。`npm run
smoke` 会实际切三档并断言底色、前景色与整屏亮暗分布（`JIFY_SMOKE_THEME_SHOTS=1`
顺带存图）。

## 斜杠命令

输入 `/` 弹补全列表，方向键选、Tab 补全、Enter 执行、Esc 收起。
命令一律不经模型，未列出的命令会明确回执而不是当提问发出去。

| 命令 | 作用 |
|---|---|
| `/help` | 列出全部命令 |
| `/clear` | 清空当前会话上下文 |
| `/new` | 开新会话 |
| `/model [name]` | 列出 / 切换模型 |
| `/sessions` | 列出最近会话 |
| `/resume <id>` | 打开指定会话 |
| `/skill` | 列出已安装 skill |
| `/jify` | 分析当前项目生成 Jify.md |
| `/learn` | 回顾本次会话沉淀 skill |

CLI 里的 `/approve`、`/refresh_config`、`/back`、`/exit` 未移植：
前两个需要新的 ws 协议，后两个与桌面窗口生命周期冲突。未实现的命令
不在列表里，输入后回执「未知命令」，不会被误发。

## 图标

设计源 `assets/icon.svg`：**没有底板**，只有三条轨道、一个核、一颗在轨节点，
透明背景。三条椭圆同为 700×252、旋转角彼此差 60°，整体六重对称，包围盒天然
居中；短轴半径 126 > 核半径 62，轨道不会压到核，所以不需要纸色垫圈截断。

改完源文件需要重新导出（`sips` 读不了 SVG，得先借 Chromium 渲染）：

```bash
# 1) 用 electron 载入 svg 后 capturePage 得到 1024 PNG（transparent: true）
# 2) 缩放与打包
sips -z 512 512 icon-1024.png --out icon-512.png
#    按 16/32/64/128/256/512(@2x) 建 icon.iconset 后：
iconutil -c icns icon.iconset -o icon.icns
```

| 文件 | 用途 |
|---|---|
| `icon.svg` | 设计源，改轨道/配色只动这里 |
| `icon-1024.png` | 母版，打包与商店素材用 |
| `icon-512.png` | 开发期 `app.dock.setIcon()` 用（macOS 不是它就一直显示 Electron 原子图标） |
| `icon.icns` | 打包进 .app bundle 的正式图标（M3 用） |
| `icon-preview.png` | 各尺寸 + 浅色/深色 Dock 的效果预览 |

配色沿用界面那一套：朱砂 `#b04a33`、墨 `#6b6354`、靛蓝 `#3f6289`。

一处坑：**不要用 `stroke-dasharray` 做缺口**。缺口相位由路径长度决定，叠加
旋转后相位会漂，实测包围盒重心偏 180px，图标在 Dock 里是歪的。需要不闭合的
弧就用显式 `<path>` 采样点生成。

无底板图标在深色 Dock 上墨色那条会偏暗（对比度约 3:1），预览图里可以看到实际观感。

## 尚未覆盖

- 历史会话只回填正文，不回填当时的工具卡片与思考块（REST 只返回 role/content）
- 团队 worker 面板（`team_update` 事件已透传，界面留到 M2）
- 打包分发（M3）：Python 侧需要 PyInstaller 或内嵌 venv 方案
