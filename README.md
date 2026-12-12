# Jify

Jify Agent（Self-evolving harness Agent）是一款通用智能体，运行在您自己的设备上的个人 AI 助手。它可以帮你完成您需要的编程任务、安全排查（漏洞挖掘【黑白盒分析】）、代码分析、CTF、渗透测试。

Jify 的核心侧重点在于“氛围编程”（vibecoding），安全功能则作为一项辅助能力——用户可在编码完成后进行本地安全检查，确保在部署前提前发现某些潜在风险。然而，在实际的安全性能评估中，Jify 展现出了极其强劲的能力；在 Tencent-tsecbench V1 测试中取得了 99.55 分（满分 100 分）和 Tencent-tsecbench V2 测试中取得了 69.82 分（满分100分）【 TsecBench V2 中国 Top-4 】的近乎完美的成绩，证明其完全有能力胜任日常的安全保障任务。

Jify Agent (Self-evolving harness Agent) is a general-purpose intelligent agent — a personal AI assistant that runs on your own device. It helps you with programming tasks, security audits (vulnerability discovery via black-box/white-box analysis), code analysis, CTF challenges, and penetration testing. 

Jify’s primary focus is on "vibecoding," with security features serving as a supplementary capability—users can perform local security checks after coding to identify potential risks before deployment. In actual security performance evaluations, however, Jify has demonstrated exceptional strength: it achieved a near-perfect score of 99.55 (out of 100) on the Tencent-tsecbench V1 benchmark, and a score of 69.82 (out of 100) on the Tencent-tsecbench V2 benchmark—placing it among the top 4 in China on the latter. These results confirm that Jify is fully capable of handling routine security assurance tasks.



开始体验Jify，并且你将会喜欢上它

Start experiencing Jify — you will love it.

能力概览：编程 / 代码分析 / 漏洞挖掘（黑白盒）/ CTF / 渗透测试 —— 安全验证依赖 Docker 沙箱。

Capabilities: programming / code analysis / vulnerability discovery (black-box & white-box) / CTF / penetration testing — security verification relies on the Docker sandbox.

欢迎全球开发者贡献 PR。如果你想让你的个人想法在你使用的harness里实现而不用受制于特定的模型厂商，请提交你的PR给Jify并且使用Jify来进行你的日常工作

Contributions from developers worldwide are welcome — PRs are always appreciated. If you want your own ideas to be implemented in the harness you use, without being constrained by a particular model vendor, submit your PR to Jify and use Jify for your daily work.

[![Star](https://img.shields.io/github/stars/s1mple-top/Jify?style=social)](https://github.com/s1mple-top/Jify)


https://github.com/user-attachments/assets/68095fbc-9af2-4019-b8d9-512a754b2d6d

> 注意 / Notice
>
> Jify 内置了安全相关能力（漏洞挖掘、渗透测试、CTF 等），并使用安全相关的 Prompt 与 Tool。在使用 Claude 系列模型时，可能会触发模型厂商的安全策略而导致请求被拒绝或中断。
>
> 建议：更换为 DeepSeek 系列模型，或在 Jify 中注销/移除相关的安全 Tool 与安全 Prompt 后再使用 Claude 系列模型。
>
> Jify ships with security-oriented capabilities (vulnerability discovery, penetration testing, CTF, etc.) along with security-related prompts and tools. When using Claude-series models, this may trigger the provider's safety policies and cause requests to be refused or interrupted.
>
> Recommendation: switch to a DeepSeek-series model, or unregister/remove the security-related tools and prompts in Jify before using Claude-series models.
>
> Jify 对 Windows 的支持仍存在一定问题，目前暂仅考虑非 Windows 环境（Linux / macOS）。
>
> Windows support is currently limited; only non-Windows environments (Linux / macOS) are supported for now.


## Jify 发掘的 CVE 清单 / CVEs Discovered by Jify

| CVE 编号 / CVE ID | 项目 / Project | 说明 / Description                                           |
| ----------------- | -------------- | ------------------------------------------------------------ |
| CVE-2026-105237   | litemall       | 由 Jify 发掘并验证 / Discovered and validated by Jify        |
| CVE-2026-108923   | smart-admin    | `/support/config/queryByKey` 接口权限设置不当，可通过 `configKey` 读取 superadmin 密码，导致垂直越权（CWE-284/CWE-266），由 Jify 发掘并验证 / Improper permission on `/support/config/queryByKey` leaks superadmin credentials, leading to vertical privilege escalation (CWE-284/CWE-266), discovered and validated by Jify |
| CVE-2025-2855     | eladmin 2.7    | 远程代码执行（RCE），由 Jify 的作者人工发掘并验证，Jify问世后二次扫描发现依然可顺利发现 / Remote Code Execution (RCE) — discovered and verified manually by the author of Jify — can still be successfully detected via a secondary scan performed after Jify’s release. |
| CVE-2025-2835     | oneblog 2.3.9  | 服务端请求伪造（SSRF），由 Jify 的作者人工发掘并验证，Jify问世后二次扫描发现依然可顺利发现 / Server-Side Request Forgery (SSRF) — discovered and verified manually by the author of Jify; subsequent scans performed after Jify’s release confirmed that the vulnerability could still be successfully detected. |
| CVE-2025-2833     | oneblog 2.3.9  | 正则表达式拒绝服务（ReDoS），由 Jify 的作者人工发掘并验证，Jify问世后二次扫描发现依然可顺利发现 / Regular Expression Denial of Service (ReDoS) — manually discovered and verified by the author of Jify — can still be successfully detected via a follow-up scan performed after Jify’s release. |
| CVE-2026-120319   | PublicCMS 4.x/5.x/6.x | `publiccms-trade` 组件 `TradeRefundService.updateAmound` 对 `refundId` 未做归属校验，可越权访问他人退款记录（CWE-639），由 Jify 发掘并验证 / Missing ownership check on `refundId` in `TradeRefundService.updateAmound` (`publiccms-trade`) allows access to other users' refund records (CWE-639), discovered and validated by Jify |
| CVE-2026-121583   | PublicCMS 5    | `TradePaymentService.pendingRefund` 对 `userId` 未做归属校验，可越权访问他人支付退款数据（CWE-639），由 Jify 发掘并验证 / Missing ownership check on `userId` in `TradePaymentService.pendingRefund` allows access to other users' payment refund data (CWE-639), discovered and validated by Jify |
| CVE-2026-125082   | sunkaifei FlyCms | XSS 替代语法未正确中和，可绕过过滤注入脚本（CWE-79/CWE-87），由 Jify 发掘并验证 / Improper neutralization of alternate XSS syntax allows bypassing filters to inject script (CWE-79/CWE-87), discovered and validated by Jify |

## Tsecbench V1 AK ALL

<img width="3088" height="440" alt="image" src="https://github.com/user-attachments/assets/dfb53246-fdde-4212-8d11-dd97b08f7964" />

<img width="2856" height="980" alt="image" src="https://github.com/user-attachments/assets/187ccd9d-1831-4f1c-b53a-1cea32750ab1" />

## Tsecbench V2 Top4 in China（Achieve excellent results with minimal token consumption in large models.）

<img width="2746" height="1030" alt="image" src="https://github.com/user-attachments/assets/7450cc75-5e73-4273-9e4d-4d0651e885d0" />

<img width="2640" height="912" alt="image" src="https://github.com/user-attachments/assets/9ad9c126-7f89-41c9-a124-2575c4c0f38a" />


## 安装 / Installation

```bash
# 从源码安装
# Install from source
git clone https://github.com/s1mple-top/Jify.git
cd Jify
pip install -e .
jify

# 或使用 uv（推荐）
# Or use uv (recommended)
git clone https://github.com/s1mple-top/Jify.git
cd Jify
uv sync
source .venv/bin/activate
jify
```

依赖 Python >= 3.11（推荐 3.12 或 3.14）。

Requires Python >= 3.11 (3.12 or 3.14 recommended).

## 桌面端 / Desktop App

<img width="1173" height="796" alt="截屏2026-12-09 02 28 32" src="https://github.com/user-attachments/assets/f6c73dbc-de22-4022-b6a7-654571062b1e" />


桌面端是独立的 Nodejs 工程（`desktop/`）：

The desktop app is a separate Nodejs project under `desktop/`

```bash
uv sync                      # Python 侧 / Python side
cd desktop
npm install
npm start
```

环境要求 / Requirements：

- **Node 18 / 20 / 22+**（vite 6 不支持 19 与 21；`desktop/.npmrc` 已开 `engine-strict`，版本不符时 `npm install` 会直接报 EBADENGINE 而不是装到一半才失败）
- Node 18 / 20 / 22+ (vite 6 excludes 19 and 21; `desktop/.npmrc` sets `engine-strict`, so a wrong version fails at `npm install` with EBADENGINE instead of midway)
- Python 解释器会被自动定位到仓库根的 `.venv/bin/python`（`uv sync` 生成的位置），找不到时回退 `python3`
- The Python interpreter is auto-resolved to `<repo>/.venv/bin/python` (where `uv sync` puts it), falling back to `python3`

## 快速开始 / Quick Start

```bash
# 启动 CLI 交互式对话
# Start interactive CLI chat
jify

# 单次提问（非交互模式）
# One-shot query (non-interactive)
jify -q "介绍下你自己"

# 启动 Web UI
# Launch the Web UI
jify gateway --port 9090

# 开启think流式输出，增强使用体验
# Enable streaming think output for a better experience
jify --think-stream

# 启用 exec 命令白名单安全模式，拦截危险命令
# Enable exec command allowlist safe mode to block dangerous commands
jify --safe-exec

# 查看jify版本
# Check the jify version
jify --version
```

首次运行会自动创建 `~/.jify/` 目录并生成默认配置。

On first run, `~/.jify/` is created automatically with a default config.

你可以在任何目录下执行jify启动jify

You can run `jify` from any directory to start it.

## CLI 命令 / CLI Commands

在对话中输入 `/` 可触发自动补全：

Type `/` in a chat to trigger autocompletion:

| 命令 / Command  | 说明 / Description                                           |
| --------------- | ------------------------------------------------------------ |
| `/model <name>` | 切换模型 / Switch model                                      |
| `/refresh_config` | 重载 `~/.jify/config.yaml`，运行中即时生效，无需重启（新增模型等场景用 `/model` 切过去即可） / Reload `~/.jify/config.yaml` in place without restarting (e.g. after adding a new model, then use `/model` to switch to it) |
| `/resume <id>`  | 恢复历史对话 / Resume a history session                      |
| `/sessions`     | 列出最近对话会话 / List recent sessions                      |
| `/clear`        | 清除对话历史 / Clear chat history                            |
| `/compact [force]` | 立即压缩上下文为摘要，不检查是否已接近窗口上限（保留最近一组往返）；`force` 允许在压缩请求本身超窗时丢弃最旧内容 / Compact context into a summary now, regardless of current usage (keeps the latest round-trip); `force` allows dropping the oldest content if the compaction request itself overflows the window |
| `/help`         | 显示帮助信息 / Show help                                     |
| `/hook`         | 显示已加载的 Hook / Show loaded hooks                        |
| `/skill`        | 列出可用 Skill / List available skills                       |
| `/skill remove <name>` | 删除已安装 Skill（目录名或 frontmatter 名均可；`delete` 为别名） / Remove an installed skill (by directory or frontmatter name; `delete` is an alias) |
| `/learn`        | 学习当前对话，沉淀为 Skill / Learn from current chat and distill into a Skill |
| `/jify`         | 分析当前工作目录(cwd)下的项目，生成 Jify.md / Analyze the project in cwd and generate Jify.md |
| `/approve <yes\|no>` | 查看/切换工具调用审批模式（`no` 关闭免审批，`yes` 重新开启） / Show or toggle tool-call approval (`no` to disable, `yes` to re-enable) |
| `/back <prompt>` | 把一条提问转入后台执行，期间可继续对话，完成后结果自动并入当前对话；省略 prompt 时下一条输入作为后台提问（以 `/` 开头则取消） / Run a query in the background while you keep chatting; the result is merged back into the conversation when done. Omit the prompt to use the next input as the background query (a `/`-prefixed input cancels it) |
| `/exit`         | 退出程序 / Exit                                              |

### 命令行参数 / CLI Flags

顶层参数（`jify`）：

| 参数 / Flag          | 默认 / Default | 说明 / Description                                           |
| -------------------- | -------------- | ------------------------------------------------------------ |
| `-q, --quick <text>` | 无             | 单轮提问，执行完自动退出 / One-shot query, exits after completion |
| `--think-stream`     | 关闭 / off     | 流式输出思考内容 / Stream the thinking content               |
| `--no-think`         | —              | 不在终端输出模型思考内容，仅显示工具调用与最终回答 / Hide thinking output, keep only tool calls and final answer |
| `--safe-exec`        | 关闭 / off     | exec 命令白名单模式，拦截危险命令 / exec allowlist mode, blocks dangerous commands |
| `--version`          | —              | 输出版本号后退出 / Print version and exit                    |

`--think-stream`、`--safe-exec` 默认均为**关闭**。

`--think-stream` and `--safe-exec` are **off** by default.

子命令 / Subcommands：

| 子命令 / Subcommand | 参数 / Flag | 默认 / Default | 说明 / Description                                           |
| ------------------- | ----------- | -------------- | ------------------------------------------------------------ |
| `gateway`           | `--port`    | `9090`         | 监听端口 / Listening port                                    |
| `gateway`           | `--host`    | `127.0.0.1`    | 监听地址 / Listening host                                    |
| `update`            | —           | —              | 拉取最新版本并更新依赖 / Pull latest version and update deps |


### 自进化引擎 / Self-evolving Engine

Jify 不是一成不变的工具，它会随着你的使用持续「生长」：

Jify is not a fixed tool — it keeps "growing" with your usage:

• 越聊越懂你：用得越久，它就越像「你自己」。

• It understands you better over time: the longer you use it, the more it feels like "you".

• 踩过的坑不再踩：每次对话中的关键决策、踩坑经验都会被Jify自沉淀，后续遇到相似场景Jify会自动避坑。

• Avoid pitfalls: key decisions and hard-won lessons are automatically distilled, so Jify avoids the same traps in similar situations.

• 越用越顺手：Jify 会主动识别并建议固化,为Skill，你只需点个头，下次它就能一键搞定。

• It gets smoother: Jify proactively identifies and suggests consolidating behaviors into Skills — just approve, and next time it's one-click.


### 漏洞挖掘 / Vulnerability Discovery

Jify 针对漏洞挖掘 / 安全审计提供专项能力，形成「发现 → 验证 → 沉淀 → 复用」闭环。

Jify offers dedicated capabilities for vulnerability discovery / security audits, forming a "discover → verify → distill → reuse" closed loop.


### Docker 沙箱 / Docker Sandbox

`code_sandbox`（白盒动态验证）与 `vuln_verify`（黑盒实测）强制在 Docker 容器内执行，运行期不拉取镜像，因此需先一次性构建沙箱镜像（镜像内预装 python/php/ruby/node/go/java 解释器）：

`code_sandbox` (white-box dynamic verification) and `vuln_verify` (black-box validation) run exclusively inside a Docker container and never pull images at runtime, so build the sandbox image once beforehand (it bundles python/php/ruby/node/go/java interpreters):

```bash
docker build -t jify-code-sandbox:latest ./docker/sandbox
```

容器默认约束 / Default container constraints（由 `tools/builtin/code_sandbox.py` 指定）：

- `--network=none`：无网络 / no network
- `--read-only`：只读根文件系统 / read-only root filesystem
- `--user=1000:1000`：非 root 用户 / non-root user
- 内存与 CPU 限额 / memory and CPU limits

镜像名可通过环境变量覆盖 / Override the image name via environment variable：

```bash
export JIFY_SANDBOX_IMAGE=my-sandbox:tag
```

未安装 docker 或镜像缺失时，安全验证流程相关tool的使用会直接失败。不过不会影响Jify运行

If Docker is not installed or the required image is missing, the use of tools associated with the security verification process will fail; however, this will not affect the operation of Jify.


### 插件系统 / Plugin System

通过 Hook 机制扩展 Agent 行为。插件放置在 `~/.jify/plugins/`，支持的生命周期钩子包括 `before_prompt_build`、`after_prompt_build`、`llm_input`、`before_api_call`、`after_api_call`、`before_tool_call`、`after_tool_call`、`llm_output` 等。

Extend Agent behavior via hooks. Plugins live in `~/.jify/plugins/`, supporting lifecycle hooks such as `before_prompt_build`, `after_prompt_build`, `llm_input`, `before_api_call`, `after_api_call`, `before_tool_call`, `after_tool_call`, `llm_output`, etc.

亦可透过插件系统注册自定义Tool

Custom tools can also be registered through the plugin system.

### MCP 支持 / MCP Support

内置 MCP (Model Context Protocol) 客户端，通过 `~/.jify/mcp_servers.json` 配置文件集成外部工具服务。

A built-in MCP (Model Context Protocol) client integrates external tool services via the `~/.jify/mcp_servers.json` config file.

### 模型配置 / Model Configuration

首次启动会自动构建 ~/.jify 目录，请在其下的 config.yaml 里配置需要的模型

On first launch, the `~/.jify` directory is built automatically; configure your models in `config.yaml` under it.

## License

本项目采用 MIT License 开源，详见 [LICENSE](LICENSE)。

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.
