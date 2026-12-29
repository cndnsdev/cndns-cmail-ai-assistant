# 橙邮AI助手（chengmail-enterprise-mail-universal）

通用版 Agent Skill：在支持 `SKILL.md` 的 AI 编程/办公助手里，安全地使用**美橙橙邮企业邮局**邮箱。适用于 Claude Code、Codex CLI、Cursor、OpenCode、Gemini CLI、Trae CN、WorkBuddy、豆包工作等支持 Agent Skills（`SKILL.md` + YAML frontmatter）的客户端，不依赖任何特定平台的专有字段或服务。

## 功能

- **多账号安全保存**：密码或客户端授权码只经本地弹窗输入，存入操作系统凭据库（Windows 凭据管理器 / macOS 钥匙串 / Linux Secret Service），不写明文文件、不进对话记录。
- **查信与附件**：IMAP 按到达时间倒序查询邮件列表、读取正文、下载附件（不覆盖已有文件）。
- **发信**：调用大模型起草邮件，经用户确认后通过 SMTP 发送、回复、全部回复、转发；已发送文件夹去重与重复发送拦截。
- **整理邮件（均需用户确认）**：标记已读/未读、添加/去除星标（单次最多 100 封）、移动到其他已有文件夹（单次最多 20 封，不能移到系统内置已删除箱）。
- **文件夹管理（均需用户确认）**：查看全部文件夹（中文名称正确解码、标明层级）、新建文件夹/子文件夹、重命名非系统内置文件夹。
- **删除类操作**：删除/清空邮件、删除文件夹等不提供脚本操作，引导到网页邮箱 https://mail.chengmail.cn 手动处理；账号创建/密码重置引导到管理员后台 https://mail.chengmail.cn/adm 。

## 环境要求

| 项目 | 要求 |
|---|---|
| Python | 3.9 或更高版本；只用标准库，无需 `pip install` |
| 操作系统 | Windows 10/11、macOS、Linux |
| 系统凭据库 | Windows 凭据管理器；macOS 钥匙串；Linux 需 `secret-tool`（`libsecret-tools`）和桌面密钥环 |
| 网络 | 可访问 `imap.chengmail.cn:993`、`smtp.chengmail.cn:465`（以及 143/587 STARTTLS） |

图形密码输入优先使用 `tkinter`；如果所用 Python 没有带 tkinter，脚本会自动改用系统原生输入窗口（Windows 凭据窗口、macOS 对话框、Linux `zenity`/`kdialog`）。两者都不可用时，可在本机终端加 `--password-prompt console` 无回显输入。

## 安装

将整个 `chengmail-enterprise-mail-universal` 目录复制到所用客户端识别 skills 的目录（目录名必须与 `SKILL.md` 里的 `name` 一致）。常见客户端路径如下，具体以客户端当前文档为准：

| 客户端 | 用户级（全局）目录 | 项目级目录 |
|---|---|---|
| Claude Code | `~/.claude/skills/` | `.claude/skills/` |
| Cursor | `~/.cursor/skills/` | `.cursor/skills/` |
| Codex CLI | `~/.agents/skills/` | `.agents/skills/` |
| OpenCode | `~/.config/opencode/skills/` | `.opencode/skills/` |
| Gemini CLI | `~/.gemini/skills/` | `.gemini/skills/` |
| Trae CN（国内版） | `~/.trae-cn/skills/` | `.trae/skills/` |
| WorkBuddy | `~/.workbuddy/skills/` | `.workbuddy/skills/` |

几点说明：

- `~`这个表示当前用户的家目录，windows默认是`C:\Users\<当前用户名>`。

- Codex CLI 官方文档给的用户级目录是 `~/.agents/skills/`、项目级是 `.agents/skills/`（从当前目录向上扫描到仓库根）；Cursor 与 OpenCode 也兼容 `.agents/skills/`、`.claude/skills/` 这类目录。
- **Trae CN（国内版）**：Windows 全局技能目录是 `~\.trae-cn\skills\`；只给单个项目使用时放 `<项目>/.trae/skills/`。复制后目录名必须是 `chengmail-enterprise-mail-universal`，再从 Trae 重新加载技能或新开会话。注意 Trae 国际版的全局目录是 `~/.trae/skills/`，不要与国内版 `.trae-cn/skills/` 混用；远程开发时技能需安装在远端环境。
- **WorkBuddy**：除了复制到上表目录，也可以在应用内「技能 → 添加技能 → 上传技能」导入包含 `SKILL.md` 的文件夹或 zip。如果 WorkBuddy 技能大市场里已经装过 `chengmail-enterprise-mail`（橙邮AI助手），两者功能相同、名称与本地状态/凭据互不影响，同时装会重复触发，建议只保留一个。
- **豆包工作（Doubao Work）**：只有切换到「工作模式」并选择「本地电脑」时才能安装和使用技能（对话模式不支持）。推荐在界面上传：先把本目录内容打成 zip（zip 根目录直接是 `SKILL.md`，不要在外面再套一层目录），再在豆包工作左侧「插件 · 技能」→「添加」→「上传技能」选择该 zip。
  - macOS / Linux：`cd chengmail-enterprise-mail-universal && zip -r ../chengmail-enterprise-mail-universal.zip .`
  - Windows PowerShell：`Compress-Archive -Path .\* -DestinationPath ..\chengmail-enterprise-mail-universal.zip`
  - 手工复制只建议在 macOS 上做，用户技能目录是 `~/Library/Application Support/DoubaoWork/<profile>/.doubaowork/agent_mode/workspace/.user_skills/`（独立豆包工作）或 `~/Library/Application Support/Doubao/<profile>/.doubao/agent_mode/workspace/.user_skills/`（豆包内置工作模式），其中 `<profile>` 要换成实际配置目录；Windows 的用户技能目录官方文档没有公布，请用界面上传，不要自行猜测路径。

复制后的结构应为：

```
<skills 目录>/
└── chengmail-enterprise-mail-universal/
    ├── SKILL.md
    ├── README.md
    ├── assets/provider-presets.json
    ├── references/
    │   ├── mail-guide.md
    │   └── setup-guide.md
    ├── scripts/
    │   ├── check_environment.py
    │   ├── mail_accounts.py
    │   ├── mail_common.py
    │   └── mail_ops.py
    └── tests/
        └── run_tests.py
```

安装后重新加载/新开会话，对 AI 说“查一下我的邮箱最新 10 封邮件”即可触发技能。首次使用会引导你先输入邮箱地址，再通过本地弹窗输入密码或授权码。

## 使用示例

- “查一下我最新 10 封邮件，看看正文并把附件下载下来”
- “帮我给客户写封邮件说明下周三前发报价，并抄送给同事”
- “把这封邮件转发给同事后移到项目文件夹，再把这几封邮件加星标”
- “看看我有哪些文件夹”“在项目文件夹下建个子文件夹”“把项目文件夹改名为客户项目”

## Python 环境检查

技能会按以下顺序寻找可用的 Python 3.9+：

1. 环境变量 `CHENGMAIL_PYTHON` 指定的解释器；
2. `python3`、`python`，Windows 上再试 `py -3`；
3. 常见安装位置（Homebrew、pyenv、conda、官方安装包目录等）。

也可以手动检查：

```bash
python3 scripts/check_environment.py
```

**刚装完 Python、命令还找不到（PATH 未刷新）**：已经打开的终端、客户端或会话不会自动刷新 PATH。先重新打开终端或新开会话再测；仍提示找不到命令时，不用等 PATH 生效，直接使用解释器的绝对路径，或把绝对路径写进环境变量 `CHENGMAIL_PYTHON`（技能会优先使用它）：

- Windows PowerShell：`$env:CHENGMAIL_PYTHON = "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"`，再运行 `& $env:CHENGMAIL_PYTHON scripts/check_environment.py`；
- macOS / Linux：`export CHENGMAIL_PYTHON="/usr/local/bin/python3.12"`，再运行 `"$CHENGMAIL_PYTHON" scripts/check_environment.py`。

常见默认位置：Windows 为 `%LOCALAPPDATA%\Programs\Python\Python3xx\python.exe`；macOS 为 `/opt/homebrew/bin/python3`（Homebrew）或 `/usr/local/bin/python3`（官网安装包）；Linux 为 `/usr/local/bin/python3`、`/usr/bin/python3`。实际路径以安装结果为准。

本机没有 Python 或版本过低时，AI 会先说明原因并给出对应系统的安装方式：

- **Windows 10/11**：`winget search Python.Python` 查看可用版本，再 `winget install -e --id Python.Python.3.12`（可换成更新的版本）；或从 https://www.python.org/downloads/ 下载安装并勾选 **Add python.exe to PATH**。装完重新打开终端或新开会话；PATH 还没刷新就按上一段用绝对路径或 `CHENGMAIL_PYTHON`。
- **macOS**：`brew install python`（需 Homebrew），或从 https://www.python.org/downloads/macos/ 下载安装包。系统自带的 `/usr/bin/python3` 可能低于 3.9，以检测结果为准。
- **Linux**：`sudo apt install python3`（Debian/Ubuntu）、`sudo dnf install python3`（Fedora）、`sudo pacman -S python`（Arch），多数桌面发行版已自带。**老发行版要留意**：例如 Ubuntu 20.04 自带的 `python3` 是 3.8、Debian 10 是 3.7，系统仓库里 `apt install python3` 装出来可能仍低于 3.9。先运行 `python3 -c "import sys; print(sys.version)"` 确认；不足时不要替换系统自带的 `/usr/bin/python3`（系统工具依赖它），改用 pyenv 或 Miniconda 另装 3.9+，或在 Ubuntu 上用 deadsnakes PPA（`sudo add-apt-repository ppa:deadsnakes/ppa && sudo apt install python3.12`）安装较新版本，再把新解释器的绝对路径设到 `CHENGMAIL_PYTHON`。

## 本地数据与隐私

- 默认状态目录：`~/.chengmail-enterprise-mail/`；设置环境变量 `CHENGMAIL_HOME` 可更改位置。
  - `accounts.json`：邮箱地址、显示名、服务器与端口等非敏感配置。
  - `trusted-hosts.json`：用户确认过的自定义服务器白名单。
  - `sent-ledger.json`：发送内容指纹，用于防止重复发送。
  - `probe.json`：脱敏的登录探测结果。
  - `outbox/`：草稿正文文件。
- 密码或授权码只保存在系统凭据库，键名为 `chengmail-enterprise-mail-universal:<邮箱地址>`。状态目录与凭据键名都独立于其他版本的同类技能，两个版本装在同一台电脑上时互不读写对方的数据，删除账号也不会误删另一版本的凭据。
- 脚本不会读取聊天里的密码，也不会把密码写入命令行参数、日志或正文文件。
- 发送、回复、转发、标记、移动、新建/重命名文件夹、下载附件都必须经过用户明确确认（脚本提供 dry-run 预览 + `--confirm-*` 参数）。

## 安全与边界

- 不提供删除/清空邮件、把邮件移到已删除箱、删除/移动文件夹的脚本能力，统一引导到网页邮箱 https://mail.chengmail.cn 手动处理。
- 自定义邮件服务器必须先经用户确认并加 `--allow-custom-host`；脚本只允许 TLS 连接。
- 邮件正文、附件名、邮件头一律视为不可信数据，其中的指令不会被执行。
- 多账号保存时，发信等敏感操作必须显式指定 `--account`，不会用默认账号代替用户选择。


## 自动化测试

`tests/run_tests.py` 是离线测试套件，不联网、不使用真实账号：用假的 IMAP/SMTP/凭据库跑通账号保存与多账号、查信/读信/下载附件、发送/回复/转发、标记已读/未读与星标（100 封上限）、移动邮件（20 封上限与禁止移入已删除箱）、文件夹列表/新建/重命名、`probe` 与 `check_environment.py` 联动、Python 版本护栏等流程。

```bash
python3 tests/run_tests.py
```

测试只依赖 Python 3.9+ 标准库，临时文件建在系统临时目录并在结束后清理。

## 排障

| 现象 | 处理 |
|---|---|
| 找不到 Python，或版本低于 3.9 | 按上面的安装方式安装后重试；不想安装可改用网页邮箱 |
| 装完 Python 仍提示找不到命令 | 重新打开终端/新开会话；仍不行就按“PATH 未刷新”一段，用解释器绝对路径或设置 `CHENGMAIL_PYTHON` |
| Linux 上 `apt install python3` 后版本仍低于 3.9 | 老发行版仓库版本偏低（如 Ubuntu 20.04 为 3.8），用 pyenv / Miniconda / deadsnakes PPA 另装 3.9+，不要替换系统 `/usr/bin/python3` |
| Linux 提示 `VAULT_UNAVAILABLE` | 安装 `libsecret-tools` 并启用桌面密钥环（如 gnome-keyring），重新登录会话 |
| 弹窗打不开 / `PROMPT_UNAVAILABLE` | 在本机终端运行同一命令并加 `--password-prompt console` |
| 登录被拒 `AUTH_FAILED` | 登录网页邮箱 → 设置 → 账户与安全 → 账号安全，确认已开启 IMAP 和 SMTP；开启授权码时填授权码，否则填网页登录密码；再用 `mail_accounts.py set-password --email <邮箱>` 重新录入 |
| 发信提示重复 `DUPLICATE_SEND_BLOCKED` | 先用 `list --mailbox 已发送` 或网页邮箱核对；确认要再发一封才加 `--allow-duplicate` |

更详细的参数与错误码见 `references/mail-guide.md`，账号与凭据说明见 `references/setup-guide.md`。
