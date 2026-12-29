# 运行环境与账号配置指南

本文件说明运行所需的 Python 环境与邮箱账号/凭据配置。所有命令在 Skill 安装目录下执行；不在该目录时用脚本的绝对路径。配置齐全时直接使用，不需要阅读全文；只有环境检查提示缺失或失败时查看对应小节。

## 运行环境（Python 3.9+）

- 用途：运行 `scripts/` 下全部脚本，支撑账号管理、查询邮件、查看内容、下载附件、发送、回复、转发、标记已读/未读与星标旗标、移动邮件，以及查看文件夹列表、新建文件夹与重命名文件夹。
- 版本与依赖：Python 3.9 及以上；Windows、macOS、Linux 均可。只用标准库，不需要 `pip install`。图形密码窗口优先用标准库 `tkinter`，解释器未带 tkinter 时自动改用系统原生弹窗，不要求额外安装。脚本带有版本护栏：低于 3.9 时返回 `PYTHON_VERSION_UNSUPPORTED`。
- 下载地址：https://www.python.org/downloads/ （文档：https://docs.python.org/3/ ）
- 查找可用的 Python：每次新会话首次执行前，按以下顺序寻找版本不低于 3.9 的 Python 3，后续命令都用它：
  1. 环境变量 `CHENGMAIL_PYTHON` 指向的解释器。
  2. `python3`、`python`，Windows 上再试 `py -3`；统一用 `-c "import sys; print(...) if sys.version_info >= (3, 9) else sys.exit(1)"` 检测，不能只看 `--version`（避免误用 Python 2 或过低的 Python 3）。
  3. 常见安装位置：macOS/Linux 查 `/opt/homebrew/bin/python3`、`/usr/local/bin/python3`、`/usr/bin/python3`、`~/.pyenv/shims/python3`、`~/miniconda3/bin/python3`、`~/anaconda3/bin/python3`；Windows 查 `%LOCALAPPDATA%\Programs\Python\Python3*\python.exe`、`C:\Python3*\python.exe`、`C:\Program Files\Python3*\python.exe`、`%USERPROFILE%\miniconda3\python.exe`、`%USERPROFILE%\anaconda3\python.exe`。
  4. 候选不止一个时优先选 `python -c "import tkinter"` 成功的那一个（弹窗体验更一致）；没带 tkinter 也不影响使用，脚本会自动改用系统原生弹窗（Windows 系统凭据窗口、macOS 系统对话框、Linux zenity/kdialog）。
  5. 刚装完 Python、当前终端仍提示找不到命令，说明 PATH 还没刷新：先重新打开终端或新开会话；仍找不到就直接使用解释器的绝对路径，或把绝对路径写入环境变量 `CHENGMAIL_PYTHON`（下一次“查找可用 Python”的第 1 步会优先使用它）。后续命令中的 `python` 换成该路径即可，不必等 PATH 生效：
     - Windows PowerShell：`$env:CHENGMAIL_PYTHON = "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"`，后续用 `& $env:CHENGMAIL_PYTHON scripts/...`
     - macOS / Linux：`export CHENGMAIL_PYTHON="/usr/local/bin/python3.12"`，后续用 `"$CHENGMAIL_PYTHON" scripts/...`
- 本机没有合格的 Python 时：
  1. 不执行任何脚本，也不伪造查询或发送结果，明确告诉用户“本次未执行”。
  2. 按系统给最短安装路径，先说清为什么需要（查信发信靠本地小程序），用户同意后可以代为执行安装命令，需要管理员权限时提醒用户确认：
     - Windows 10/11：`winget search Python.Python` 查可用版本，再 `winget install -e --id Python.Python.3.12`（可换成列出的较新版本）；winget 不可用则在 https://www.python.org/downloads/ 下载安装并勾选 “Add python.exe to PATH”；装完重新打开终端或新开会话。
     - macOS：有 Homebrew 运行 `brew install python`；没有则从 https://www.python.org/downloads/macos/ 下载安装包。系统自带的 `/usr/bin/python3` 可能低于 3.9，以检测结果为准。
     - Linux：Debian/Ubuntu 运行 `sudo apt update && sudo apt install -y python3`；Fedora 运行 `sudo dnf install -y python3`；Arch 运行 `sudo pacman -S --needed python`。多数桌面发行版已自带 Python 3.9+，但老版本要留意：Ubuntu 20.04 自带 3.8、Debian 10 自带 3.7，系统仓库里 `apt install python3` 装出来可能仍低于 3.9。装完先运行 `python3 -c "import sys; print(sys.version)"` 确认；仍不足时不要替换系统自带的 `/usr/bin/python3`（系统工具依赖它），改用 pyenv 或 Miniconda 另装 3.9+，或在 Ubuntu 上用 deadsnakes PPA（`sudo add-apt-repository ppa:deadsnakes/ppa && sudo apt install python3.12`）安装较新版本，再把新解释器的绝对路径设到 `CHENGMAIL_PYTHON`。
  3. 装好后重新运行“查找可用 Python”的检测与 `scripts/check_environment.py` 并继续。
  4. 用户不想安装时，改用网页邮箱 https://mail.chengmail.cn 手动处理，并说明这是手动方式、不是本 Skill 执行。
- 报错分类：
  - 找不到解释器或版本低于 3.9，或脚本返回 `PYTHON_VERSION_UNSUPPORTED`：属于环境缺失，按上一条处理。
  - 刚装完 Python 仍提示找不到命令：PATH 未刷新，按上面“查找可用的 Python”第 5 步重新打开终端，或直接用绝对路径 / 设置 `CHENGMAIL_PYTHON`。
  - 报 `No module named ...`（`tkinter` 除外）或脚本文件不存在：属于 Skill 包不完整或解释器损坏，建议重新获取或重装 Skill，不把它归因为“没装 Python”。
  - 脚本返回 `PROMPT_UNAVAILABLE`：图形弹窗与系统原生弹窗都打不开，改用 `--password-prompt console` 让用户在本机终端无回显输入。
  - 脚本返回 `PROMPT_TIMEOUT`：弹窗 180 秒内没有收到输入，提醒用户查看任务栏里的『美橙橙邮企业邮局 · 邮箱安全输入』窗口后重试，或改用 `--password-prompt console`。
  - 脚本正常结束并返回 `error_code`（如 `AUTH_FAILED`、`NETWORK_ERROR`）：属于业务失败，按错误速查表处理，不引导重装 Python。
- 所需权限：不需要系统管理员权限（只有安装 Python 时可能需要）；只需要读取 Skill 目录、读写 `~/.chengmail-enterprise-mail/`（可用 `CHENGMAIL_HOME` 覆盖）并访问网络。请勿把邮箱密码或授权码写入环境变量、脚本或配置文件。
- 验证方式：运行 `<解释器> scripts/check_environment.py`，输出 `status` 为 `ready` 且 `checks` 中 `python_version`、`stdlib_modules` 均为 `ready`。

## 邮箱账号与凭据

- 用途：支撑全部邮箱功能——保存多个邮箱账号与登录凭据、查询邮件列表、查看邮件内容、下载附件、发送、回复、转发邮件、经确认标记已读/未读、经确认添加或去除星标旗标、经确认把指定邮件移动到其他已有文件夹（不能移动到系统内置的已删除箱），以及只读查看全部邮件文件夹、经确认新建邮件文件夹（含子文件夹；收件箱、垃圾箱、已发送箱、已删除箱、草稿箱等内置名称不能用于新建）与经确认重命名非系统内置邮件文件夹。
- 适用邮箱：美橙橙邮企业邮局；IMAP `imap.chengmail.cn` 993 SSL / 143 STARTTLS；SMTP `smtp.chengmail.cn` 465 SSL / 587 STARTTLS。脚本只允许 TLS，不提供明文连接。
- 网页邮箱：https://mail.chengmail.cn
- 管理员后台：https://mail.chengmail.cn/adm （仅管理员账号可登录，用于创建/删除邮箱账号、修改网页登录密码、重置授权码、开关 IMAP/SMTP；具体菜单以页面实际为准）
- 开启 IMAP/SMTP 并确认用密码还是授权码：
  1. 打开 https://mail.chengmail.cn 并登录要保存的邮箱账号。
  2. 进入 **设置 → 账户与安全 → 账号安全**。
  3. 确认 IMAP 与 SMTP 均已勾选开启（两个都要开）。
  4. 查看该页是否开启授权码：开启了就填写客户端授权码；没有开启就填写网页登录密码。
- 所需权限：只需要该邮箱账号自身的 IMAP 与 SMTP 权限；不申请管理员权限、不索要管理员账号密码、不读取其他账号。
- 添加第一个账号：

     ```bash
     python scripts/mail_accounts.py add --email zhangsan@corp.com --name "张三"
     ```

     脚本弹出本地安全输入窗口；用户输入密码或授权码后，脚本依次验证 IMAP 与 SMTP 登录，两者都成功才写入系统凭据库和账号配置文件。
- 添加第二个及更多账号：重复 `add` 命令，换成对应邮箱地址与显示名。每个账号独立保存，互不影响。
- 设置默认账号：

     ```bash
     python scripts/mail_accounts.py default --email zhangsan@corp.com
     ```

- 查看已保存账号（不显示任何密码）：

     ```bash
     python scripts/mail_accounts.py list
     ```

- 自定义服务器（一般不需要）：先把服务器地址给用户确认，得到明确同意后再运行，并加 `--allow-custom-host`：

     ```bash
     python scripts/mail_accounts.py add --email user@other-domain.cn --imap-host imap.other-domain.cn --imap-port 993 --imap-security ssl --smtp-host smtp.other-domain.cn --smtp-port 465 --smtp-security ssl --allow-custom-host
     ```

     未加 `--allow-custom-host` 时脚本返回 `CUSTOM_HOST_UNCONFIRMED`，不弹密码窗口、不保存密码；确认通过的服务器会记入 `~/.chengmail-enterprise-mail/trusted-hosts.json` 白名单，同一台服务器后续添加账号不必重复确认。主机名只写域名（如 `imap.other-domain.cn`），不要带 `https://`、端口或路径。对已保存的非默认服务器账号运行 `set-password` 时同样需要先向用户确认并加 `--allow-custom-host`。
- 修改服务器、显示名或重新录入密码：已存在同名账号需要修改服务器或显示名时，在 `add` 时加 `--overwrite`；只改密码或授权码用 `set-password`。
- 密码输入窗口：弹窗标题为『美橙橙邮企业邮局 · 邮箱安全输入』，会自动置顶并闪烁任务栏，最长等待 180 秒；超时返回 `PROMPT_TIMEOUT`，提醒用户看任务栏后重试。本地弹窗打不开时，脚本会自动改用系统原生弹窗；两者都不可用（返回 `PROMPT_UNAVAILABLE`）时，让用户在本机终端运行同一命令并加 `--password-prompt console`，由终端无回显读取输入。
- 凭据存储：
  - 密码或授权码只保存在操作系统安全凭据库：Windows 凭据管理器（Windows 凭据）、macOS 钥匙串（通用密码）、Linux Secret Service（`secret-tool`）。
  - 凭据键名：`chengmail-enterprise-mail-universal:<邮箱地址>`，一个邮箱地址一条，互不共用；Windows 上可在“控制面板 → 凭据管理器 → Windows 凭据”里看到。凭据键名与状态目录均独立于本项目其他版本，删除本版本的账号不会影响其他版本保存的凭据；同样，删除其他版本的账号也不会影响本版本。
  - 非敏感配置保存在 `~/.chengmail-enterprise-mail/accounts.json`（设置环境变量 `CHENGMAIL_HOME` 时在它指向的目录下），只含邮箱地址、显示名、IMAP/SMTP 主机端口与安全方式、已发送文件夹名称、时间戳；不包含密码或授权码，用户可自行打开查看。同目录下的 `trusted-hosts.json` 只记录用户确认过的非默认服务器主机名，`sent-ledger.json` 只记录已发送邮件的内容指纹、主题、收件人、状态与 Message-ID（用于防止重复发送），都不含密码或授权码。
  - 密码或授权码不会出现在命令行参数、对话、日志、错误信息和正文文件中。
- 给用户的说法（对客户解释时照这个说，不堆术语）：
  - “邮箱地址和服务器设置存在这台电脑的一个小文件里，里面没有密码。”
  - “密码或授权码放在系统自带的保险箱里，不是明文文件；每个邮箱地址单独一把钥匙。”
  - “存了多个邮箱时，我每次会先问用哪个。”
- 验证方式：
  - 单个账号：`python scripts/mail_accounts.py verify --email zhangsan@corp.com`，返回 `verification.imap.ok`、`verification.smtp.ok` 为 `true`，并尝试识别已发送文件夹。
  - 环境检查：先运行 `python scripts/mail_accounts.py probe --out ~/.chengmail-enterprise-mail/probe.json --email zhangsan@corp.com`（输出文件已存在时默认拒绝覆盖，确认可覆盖再加 `--overwrite`），再运行 `python scripts/check_environment.py --probe-results ~/.chengmail-enterprise-mail/probe.json`。`status: ready` 表示环境与本机账号就绪且 IMAP、SMTP 登录均通过；`needs_setup` 表示缺少账号或凭据；`unavailable` 按 `checks` 中对应项修复。
- 认证失败（登录被拒）的排查顺序：
  1. 请用户登录 https://mail.chengmail.cn ，进入 **设置 → 账户与安全 → 账号安全**。
  2. 确认 IMAP 和 SMTP 已勾选开启。
  3. 该处开启了授权码的填写授权码；没有开启授权码的填写网页登录密码。
  4. 运行 `python scripts/mail_accounts.py set-password --email zhangsan@corp.com` 重新录入；新值验证通过才会替换旧值。
- 过期、权限、额度处理：
  - 在邮局修改了网页登录密码、重置或停用了授权码后，旧值失效：按上面的排查顺序确认开户状态，再用 `set-password` 录入新值。
  - 账号被限制登录或停用：需要邮局管理员在后台处理；`probe` 会记录 `permission_denied`。
  - 遇到频率限制或配额限制：稍后重试；`probe` 会记录 `quota_or_rate_limit`。
  - 连接失败、超时：检查网络与服务器地址；最多重试 1 次，仍失败则停止并说明。
  - 发信被拒：核对地址、附件总大小（默认上限 25MB，硬上限 50MB）、收件人数量（最多 50 个）、附件数量（最多 20 个，单个不超过 20MB）与发信频率限制；具体额度以邮局实际设置为准。
- 轮换和撤销：
  - 邮局里改密码或重置授权码：管理员在 https://mail.chengmail.cn/adm 办理（或在网页邮箱内修改网页登录密码，视邮局权限设置而定），然后运行 `python scripts/mail_accounts.py set-password --email zhangsan@corp.com` 把新值同步到这台电脑。
  - 同步只影响指定邮箱地址：凭据按键名逐条保存，其他账号不受影响；新值验证不通过时旧值保留不动。
  - 撤销本机保存：运行 `python scripts/mail_accounts.py remove --email zhangsan@corp.com --yes`，删除这台电脑上的账号记录并尽力删除系统凭据库中对应凭据；不会注销邮局里的邮箱账号，也不会删除服务器上的邮件。未加 `--yes` 时只提示、不执行。
  - 怀疑凭据泄露：立即在邮局修改密码或重置/停用授权码，再执行 `remove` 或 `set-password`，并确认本机凭据库里的旧条目已删除。
- 不归本 Skill 管的事：
  - 创建/删除邮箱账号、修改网页登录密码、重置授权码、开启或关闭 IMAP/SMTP：由管理员登录 https://mail.chengmail.cn/adm 办理；本 Skill 不接触管理员账号。
  - 删除、清空邮件、清空整个文件夹或删除、移动文件夹：脚本没有这些能力，引导用户登录 https://mail.chengmail.cn 手动操作。标记已读/未读与添加/去除星标只支持按 UID 批量确认后操作（`mark` 子命令，`--read`/`--unread`/`--flag`/`--unflag` 四选一，需 `--confirm-mark`，单次最多 100 封）；移动邮件只支持把指定 UID 的少量邮件（单次最多 20 封）移动到已存在的文件夹（`move` 子命令，需 `--confirm-move`，按 Message-ID 防重复复制，不能移动到系统内置的已删除箱，命中返回 `MOVE_TO_DELETED_BLOCKED`；服务器不支持 MOVE 或 UIDPLUS 时拒绝移动并引导网页邮箱；不移动整个文件夹、不做批量整理）。文件夹方面支持只读列出全部文件夹（`mailboxes`，中文名称按 IMAP 修改版 UTF-7 解码并标明父子层级）、经用户确认后新建一个文件夹（`create-mailbox`，需 `--confirm-create`，可用 `--parent` 建在已有文件夹下作为子文件夹，父文件夹必须已存在）以及经用户确认后重命名非系统内置文件夹（`rename-mailbox`，需 `--confirm-rename`，保留原层级，中文名称按修改版 UTF-7 编码）；收件箱、垃圾箱、已发送箱、已删除箱、草稿箱不能重命名，其他文件夹也不能改成这些内置名称；新建文件夹同样不能使用这些内置名称（含 `Sent`、`Drafts`、`Trash`、`Junk` 等常见英文别名）。
- 多账号说明：每个账号以邮箱地址为唯一键，凭据隔离存储。所有操作都用 `--account <邮箱地址>` 指定；只有一个账号时可省略。保存多个账号时：`list`/`read` 可用 `default` 子命令设置的默认账号（未设默认会返回 `ACCOUNT_AMBIGUOUS`）；`download`/`send`/`reply`/`forward`/`mark`/`move`/`create-mailbox`/`rename-mailbox` 即使设了默认账号也不会自动套用，省略 `--account` 会返回 `ACCOUNT_REQUIRED`（`mailboxes` 与 `list`/`read` 一样可用默认账号），必须先向用户确认账号再显式传入。账号间不会共享密码，也不会在输出中列出其他账号的凭据。
- 环境检查结果含义：`scripts/check_environment.py` 只做本地只读检查（Python 版本、标准库、系统凭据库、状态目录、已保存账号），不联网、不修改配置、不输出凭据；传入 `--probe-results` 时读取 `mail_accounts.py probe` 生成的脱敏登录探测结果。探测动作由 `mail_accounts.py probe` 执行（IMAP 登录 + NOOP，SMTP 登录），只向账号配置的服务器发起连接，结果文件只包含状态、原因码与 UTC 时间。
- 平台要求：Windows 凭据管理器无需额外安装；macOS 使用系统钥匙串接口（Security.framework，脚本通过 ctypes 调用，不把密码放进命令行参数）；Linux 需要安装 `secret-tool`（`libsecret-tools`）并运行桌面密钥环服务。凭据库不可用时脚本直接报 `VAULT_UNAVAILABLE` 并停止保存，不会退回到明文文件。
