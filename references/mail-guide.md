# 命令参考与邮件协议约定

本文件列出橙邮AI助手（chengmail-enterprise-mail-universal）全部脚本的参数、JSON 输出、退出码以及 IMAP/SMTP 相关的边界约定。输出到标准输出的内容始终是 UTF-8 JSON（缩进 2 个空格）；错误也以 JSON 输出并带非零退出码。

## 通用约定

- 状态目录：`~/.chengmail-enterprise-mail/`（账号配置 `accounts.json`、已确认的服务器白名单 `trusted-hosts.json`、已发送防重记录 `sent-ledger.json`、环境探测 `probe.json`、草稿 `outbox/`）。这些文件都不保存密码或授权码。设置环境变量 `CHENGMAIL_HOME` 时改用该变量指向的目录（支持 `~` 开头）。
- 账号选择：`--account <邮箱地址>`。只有一个账号时可省略；保存多个账号时，`list`/`read` 使用默认账号（未设默认返回 `ACCOUNT_AMBIGUOUS`），而 `download`/`send`/`reply`/`forward`/`mark`/`move`/`create-mailbox`/`rename-mailbox` 即使设置过默认账号也会拒绝省略并返回 `ACCOUNT_REQUIRED`（`mailboxes` 与 `list`/`read` 一样可用默认账号）（`details.accounts` 列出已保存账号、`details.requires_account_confirmation` 为 `true`），必须先向用户确认账号再显式传入。
- 环境检查：`python scripts/check_environment.py [--probe-results ~/.chengmail-enterprise-mail/probe.json]`。只读、不联网，检查 Python 版本、标准库、系统凭据库、状态目录、已保存账号；传 `--probe-results` 时再读取 `mail_accounts.py probe` 生成的登录探测结果。输出 `status` 为 `ready`、`needs_setup` 或 `unavailable`，`checks` 逐项给出 `status`、`reason_code`、`detail`，退出码 0 仅表示 `ready`。
- 网络超时：`--timeout` 默认 30 秒。
- 密码输入窗口：默认最多等待 180 秒（`PASSWORD_PROMPT_TIMEOUT`）；弹窗会自动置顶并闪烁任务栏，超时返回 `PROMPT_TIMEOUT`（退出码 3），本次操作取消。
- 错误 JSON 结构：

```json
{
  "ok": false,
  "error_code": "AUTH_FAILED",
  "message": "IMAP 登录失败：[AUTHENTICATIONFAILED] Invalid credentials",
  "hint": "登录被拒绝：请登录 https://mail.chengmail.cn ，进入 设置 → 账户与安全 → 账号安全，确认 IMAP 和 SMTP 已勾选开启；这里开着授权码的填写授权码，没有开启授权码的填写网页登录密码。确认后运行 set-password 重新录入"
}
```

- 退出码：`0` 成功（含 dry-run 预览、部分收件人失败但其余已发送）；`2` 参数或输入错误；`3` 账号、配置或凭据库问题；`4` 认证失败；`5` 网络或服务器通信失败；`6` 指定邮件、附件或文件夹不存在；`130` 用户中断。

## 不在本 Skill 能力内的操作

| 用户要求 | 回复方式 |
|---|---|
| 创建或删除邮箱账号、修改网页登录密码、重置授权码、开关 IMAP/SMTP | 请用户用管理员账号登录 https://mail.chengmail.cn/adm 办理；本 Skill 不接触管理员账号，也不保存管理员密码 |
| 删除、清空邮件或清空整个文件夹 | 请用户登录 https://mail.chengmail.cn 在网页邮箱里勾选操作或清空文件夹；可以先列出候选邮件或该文件夹最近邮件供核对。脚本没有删除或清空邮件的子命令 |
| 删除邮件文件夹、移动整个邮件文件夹，新建或重命名系统内置文件夹，或用内置名称新建文件夹 | 请用户登录 https://mail.chengmail.cn 在网页邮箱的文件夹管理里操作；脚本支持列出文件夹（`mailboxes`）、经确认新建（`create-mailbox`）与经确认重命名非系统内置文件夹（`rename-mailbox`），不提供删除或移动整个文件夹；收件箱、垃圾箱、已发送箱、已删除箱、草稿箱不能重命名，也不能用于新建文件夹 |
| 移动整个文件夹、批量搬运大量邮件 | 请用户登录 https://mail.chengmail.cn 网页邮箱操作。只支持把指定 UID 的少量邮件（单次最多 20 封）移动到已存在的文件夹，按下方 `move` 先预览、确认后执行 |
| 把邮件移动到系统内置的已删除箱（如已删除箱、Trash、Deleted Items 等） | 等同于删除邮件，脚本拒绝并返回 `MOVE_TO_DELETED_BLOCKED`（退出码 2），不做任何移动；请用户改用其他自定义文件夹，或登录 https://mail.chengmail.cn 网页邮箱操作 |
| 该电脑没有可用的 Python | 引导安装 Python（https://www.python.org/downloads/ ，安装第一步勾选 “Add python.exe to PATH”）；装完仍提示找不到命令时，重新打开终端，或直接用解释器绝对路径 / 设置 `CHENGMAIL_PYTHON`；用户不想安装则改用网页邮箱；明确说明本次未执行任何操作 |

## 账号管理：scripts/mail_accounts.py

### add

```bash
python scripts/mail_accounts.py add --email zhangsan@corp.com --name "张三" [--imap-host H] [--imap-port P] [--imap-security ssl|starttls] [--smtp-host H] [--smtp-port P] [--smtp-security ssl|starttls] [--sent-mailbox 名称] [--allow-custom-host] [--password-prompt gui|console] [--overwrite] [--default] [--timeout 30]
```

流程：解析服务器（显式参数 > `assets/provider-presets.json` > 按邮箱域名自动探测）→ 检查服务器是否可信 → 本地弹窗输入密码或授权码 → IMAP 登录 + NOOP → SMTP 登录 → 成功后写入系统凭据库和 `accounts.json`。任何一个验证失败都不保存。

自定义服务器确认与白名单：

- 默认只信任 `assets/provider-presets.json` 中的 `imap.chengmail.cn` 与 `smtp.chengmail.cn`。使用 `--imap-host`、`--smtp-host` 覆盖或自动探测到其他服务器时，解析出的主机名只要不在预设或 `trusted-hosts.json` 白名单里，就必须加 `--allow-custom-host`；否则在弹密码窗口前返回 `CUSTOM_HOST_UNCONFIRMED`（退出码 2，`details.untrusted_hosts` 列出未确认主机、`details.confirm_flag` 为 `--allow-custom-host`），不收集、不发送任何凭据。
- 加 `--allow-custom-host` 并通过 IMAP/SMTP 验证后，主机名写入 `trusted-hosts.json`（`{version, hosts: {主机名: {approved_at}}}`），输出 `custom_hosts_approved`；之后同一服务器的新账号不必重复确认。
- 主机名只接受域名格式（字母、数字、连字符、点，最长 253 字符），带 `https://`、端口、路径或空格返回 `INVALID_HOST`。

成功输出：

```json
{
  "ok": true,
  "account": {
    "email": "zhangsan@corp.com",
    "display_name": "张三",
    "imap": {"host": "imap.chengmail.cn", "port": 993, "security": "ssl"},
    "smtp": {"host": "smtp.chengmail.cn", "port": 465, "security": "ssl"},
    "sent_mailbox": null,
    "created_at": "2026-12-25T02:10:05Z",
    "updated_at": "2026-12-25T02:10:05Z"
  },
  "verified": true,
  "verification": {
    "ok": true,
    "imap": {"ok": true, "host": "imap.chengmail.cn", "port": 993, "security": "ssl", "latency_ms": 182},
    "smtp": {"ok": true, "host": "smtp.chengmail.cn", "port": 465, "security": "ssl", "latency_ms": 215}
  },
  "credential_stored": "os-vault",
  "is_default": true,
  "account_count": 1
}
```

认证失败输出（退出码 4，未写入任何凭据）：

```json
{
  "ok": false,
  "error_code": "AUTH_FAILED",
  "message": "zhangsan@corp.com 登录验证未通过：IMAP 登录失败：[AUTHENTICATIONFAILED] Invalid credentials",
  "hint": "登录被拒绝：请登录 https://mail.chengmail.cn ，进入 设置 → 账户与安全 → 账号安全，确认 IMAP 和 SMTP 已勾选开启；这里开着授权码的填写授权码，没有开启授权码的填写网页登录密码。确认后运行 set-password 重新录入",
  "details": {"verification": {"ok": false, "imap": {"ok": false, "error_code": "AUTH_FAILED", "message": "IMAP 登录失败：[AUTHENTICATIONFAILED] Invalid credentials", "hint": "登录被拒绝：请登录 https://mail.chengmail.cn ，进入 设置 → 账户与安全 → 账号安全，确认 IMAP 和 SMTP 已勾选开启；这里开着授权码的填写授权码，没有开启授权码的填写网页登录密码。确认后运行 set-password 重新录入"}, "smtp": {"ok": false, "skipped": true, "message": "IMAP 未通过，未继续验证 SMTP"}}}
}
```

### set-password

```bash
python scripts/mail_accounts.py set-password --email zhangsan@corp.com [--password-prompt gui|console] [--allow-custom-host]
```

重新弹窗输入并通过 IMAP + SMTP 验证后替换系统凭据库中的旧凭据；验证失败不替换旧凭据。若该账号保存的是非默认服务器且未在白名单中，未加 `--allow-custom-host` 时返回 `CUSTOM_HOST_UNCONFIRMED`，不弹窗也不替换凭据；向用户确认服务器地址后加该参数重试，通过后写入白名单。

```json
{
  "ok": true,
  "account": "zhangsan@corp.com",
  "verified": true,
  "verification": {"ok": true, "imap": {"ok": true, "host": "imap.chengmail.cn", "port": 993, "security": "ssl", "latency_ms": 164}, "smtp": {"ok": true, "host": "smtp.chengmail.cn", "port": 465, "security": "ssl", "latency_ms": 201}},
  "credential_stored": "os-vault",
  "previous_credential_replaced": true
}
```

### list

```bash
python scripts/mail_accounts.py list
```

```json
{
  "ok": true,
  "default_account": "zhangsan@corp.com",
  "count": 2,
  "accounts": [
    {"email": "lisi@corp.com", "display_name": "李四", "imap": {"host": "imap.chengmail.cn", "port": 993, "security": "ssl"}, "smtp": {"host": "smtp.chengmail.cn", "port": 465, "security": "ssl"}, "sent_mailbox": null, "created_at": "2026-12-25T02:20:00Z", "updated_at": "2026-12-25T02:20:00Z"},
    {"email": "zhangsan@corp.com", "display_name": "张三", "imap": {"host": "imap.chengmail.cn", "port": 993, "security": "ssl"}, "smtp": {"host": "smtp.chengmail.cn", "port": 465, "security": "ssl"}, "sent_mailbox": null, "created_at": "2026-12-25T02:10:05Z", "updated_at": "2026-12-25T02:10:05Z"}
  ],
  "vault_available": true,
  "state_file": "C:\\Users\\demo\\.chengmail-enterprise-mail\\accounts.json"
}
```

实际输出中 `state_file` 为本机状态目录的真实路径。此命令永远不读取或输出密码。

### default

```bash
python scripts/mail_accounts.py default --email lisi@corp.com
```

输出：`{"ok": true, "default_account": "lisi@corp.com"}`。

### verify

```bash
python scripts/mail_accounts.py verify --email zhangsan@corp.com
```

```json
{
  "ok": true,
  "account": "zhangsan@corp.com",
  "verification": {
    "ok": true,
    "imap": {"ok": true, "host": "imap.chengmail.cn", "port": 993, "security": "ssl", "latency_ms": 173},
    "smtp": {"ok": true, "host": "smtp.chengmail.cn", "port": 465, "security": "ssl", "latency_ms": 190},
    "sent_mailbox": "Sent"
  }
}
```

验证失败时返回与 `add` 相同结构的错误 JSON；`sent_mailbox` 为 `null` 表示未自动识别到已发送文件夹，不影响查询与发送，只是保存副本会失败。

### remove

```bash
python scripts/mail_accounts.py remove --email lisi@corp.com --yes
```

不加 `--yes` 会返回 `CONFIRM_REQUIRED` 且不做任何修改。加 `--yes` 后删除本机账号配置并尝试删除系统凭据库中的对应条目，不触碰邮件服务器。

```json
{
  "ok": true,
  "removed": "lisi@corp.com",
  "vault_credential_deleted": true,
  "remaining_accounts": ["zhangsan@corp.com"],
  "default_account": "zhangsan@corp.com"
}
```

### probe

```bash
python scripts/mail_accounts.py probe --out ~/.chengmail-enterprise-mail/probe.json [--email zhangsan@corp.com] [--overwrite]
```

执行与 `verify` 相同的最小登录验证，并写出环境检查器需要的脱敏探测结果：

```json
{
  "version": 1,
  "target": "imap-smtp-login",
  "status": "ready",
  "reason_code": "ok",
  "checked_at": "2026-12-25T02:30:00Z"
}
```

`status` 取值：`ready`（登录通过）、`missing`（尚未保存账号或凭据，原因如 `account_not_configured`、`credential_missing`）、`unavailable`（有配置但验证失败：`auth_expired_or_invalid`、`permission_denied`、`quota_or_rate_limit`、`network_or_timeout`、`version_incompatible`、`configuration_invalid`、`service_error`、`probe_failed` 等）。文件不含密码、授权码或邮箱地址。`--out` 指向目录或已存在的普通文件时默认拒绝写入并返回 `INVALID_INPUT`；确认需要覆盖已有文件时加 `--overwrite`。

## 邮件操作：scripts/mail_ops.py

### list

```bash
python scripts/mail_ops.py list [--account 邮箱] [--mailbox INBOX] [--limit 10] [--unread] [--from 关键词] [--subject 关键词] [--text 关键词] [--since 2026-12-01] [--before 2026-12-26]
```

```json
{
  "ok": true,
  "account": "zhangsan@corp.com",
  "mailbox": "INBOX",
  "total_matched": 37,
  "limit": 3,
  "order": "internal_date_desc",
  "messages": [
    {
      "uid": 4821,
      "internal_date": "2026-12-25T10:12:00+08:00",
      "size": 182340,
      "from": [{"name": "王敏", "address": "wangmin@partner.cn"}],
      "to": [{"name": "张三", "address": "zhangsan@corp.com"}],
      "subject": "关于下周三发货安排的确认",
      "message_id": "<20261225021200.abc123@partner.cn>"
    },
    {
      "uid": 4818,
      "internal_date": "2026-12-25T09:40:00+08:00",
      "size": 9821,
      "from": [{"name": "财务部", "address": "finance@corp.com"}],
      "to": [{"name": "张三", "address": "zhangsan@corp.com"}],
      "subject": "11 月报销单审核结果",
      "message_id": "<20261225014000.def456@corp.com>"
    },
    {
      "uid": 4815,
      "internal_date": "2026-12-24T18:05:00+08:00",
      "size": 24510,
      "from": [{"name": "", "address": "newsletter@vendor.example"}],
      "to": [{"name": "张三", "address": "zhangsan@corp.com"}],
      "subject": "December product update",
      "message_id": "<20261224100500.ghi789@vendor.example>"
    }
  ]
}
```

说明：`uid` 只在同一文件夹内唯一；`internal_date` 是 IMAP 服务器记录的到达时间，按它倒序。`--limit` 范围 1–100。关键词语句中的 `--from`、`--subject`、`--text` 支持中文。服务器声明 `SORT` 能力（RFC 5256）时用 `UID SORT (REVERSE ARRIVAL)` 按到达时间倒序取前 N 个 UID；不支持时回退为 `UID SEARCH` 后取最近 `max(3 × limit, 30)` 个 UID 再按到达时间排序，若邮箱里 UID 与到达时间严重倒挂，很早的归档邮件可能落在该窗口之外。

### read

```bash
python scripts/mail_ops.py read --account zhangsan@corp.com --uid 4821 [--mailbox INBOX] [--max-chars 20000] [--max-bytes 52428800]
```

```json
{
  "ok": true,
  "account": "zhangsan@corp.com",
  "uid": 4821,
  "mailbox": "INBOX",
  "size": 182340,
  "headers": {
    "from": [{"name": "王敏", "address": "wangmin@partner.cn"}],
    "to": [{"name": "张三", "address": "zhangsan@corp.com"}],
    "cc": [{"name": "采购部", "address": "purchase@corp.com"}],
    "reply_to": [],
    "subject": "关于下周三发货安排的确认",
    "date": "Thu, 25 Dec 2026 10:12:00 +0800",
    "message_id": "<20261225021200.abc123@partner.cn>",
    "in_reply_to": "<20261224080000.xyz999@corp.com>",
    "references": "<20261224080000.xyz999@corp.com>"
  },
  "body_text": "张经理，您好：\n\n下周三的出货计划已确认，请查收附件清单。如有变化请周二中午前告知。\n\n王敏",
  "body_format": "text/plain",
  "body_chars_total": 61,
  "truncated": false,
  "attachments": [
    {"index": 1, "filename": "发货清单.xlsx", "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "size": 42118},
    {"index": 2, "filename": "合同扫描件.pdf", "content_type": "application/pdf", "size": 1204551}
  ]
}
```

说明：读取使用 `BODY.PEEK[]`，不会把邮件标记为已读。只有纯 HTML 正文时 `body_format` 为“text/html 已转为纯文本”，正文由脚本去标签得到。附件只列出 `Content-Disposition: attachment` 或带文件名且未标记为内联的部件；内嵌签名图片不列为附件。`truncated: true` 时 `body_chars_total` 是全文长度。

### download

```bash
python scripts/mail_ops.py download --account zhangsan@corp.com --uid 4821 --all --out "~/Downloads/chengmail-enterprise-mail-4821"
python scripts/mail_ops.py download --account zhangsan@corp.com --uid 4821 --index 2 --out "~/Downloads/chengmail-enterprise-mail-4821" --confirm-download
```

不带 `--confirm-download` 只输出计划，不创建目录或文件：

```json
{
  "ok": true,
  "dry_run": true,
  "requires_confirmation": true,
  "account": "zhangsan@corp.com",
  "uid": 4821,
  "mailbox": "INBOX",
  "out_dir": "D:\\Users\\demo\\Downloads\\chengmail-enterprise-mail-4821",
  "out_dir_exists": false,
  "items": [
    {"index": 1, "filename": "发货清单.xlsx", "saved_name": "发货清单.xlsx", "bytes": 42118, "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
    {"index": 2, "filename": "合同扫描件.pdf", "saved_name": "合同扫描件.pdf", "bytes": 1204551, "content_type": "application/pdf"}
  ],
  "next_step": "向用户展示目标目录、文件名和大小并取得明确同意后，重新运行相同命令并追加 --confirm-download"
}
```

加 `--confirm-download` 后写入文件：

```json
{
  "ok": true,
  "dry_run": false,
  "account": "zhangsan@corp.com",
  "uid": 4821,
  "mailbox": "INBOX",
  "out_dir": "D:\\Users\\demo\\Downloads\\chengmail-enterprise-mail-4821",
  "saved": [
    {"index": 1, "filename": "发货清单.xlsx", "path": "D:\\Users\\demo\\Downloads\\chengmail-enterprise-mail-4821\\发货清单.xlsx", "bytes": 42118, "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
    {"index": 2, "filename": "合同扫描件.pdf", "path": "D:\\Users\\demo\\Downloads\\chengmail-enterprise-mail-4821\\合同扫描件.pdf", "bytes": 1204551, "content_type": "application/pdf"}
  ]
}
```

附件名规则：去掉路径分隔符与控制字符，替换 Windows 非法字符 `<>:"|?*`，规避 `CON`、`NUL` 等保留名，超长文件名截断且保留扩展名；同名文件不覆盖，自动改成 `合同扫描件 (1).pdf`。

### send

```bash
python scripts/mail_ops.py send --account zhangsan@corp.com --to wangmin@partner.cn --cc assistant@corp.com --subject "关于下周三发货安排的确认" --body-file ~/.chengmail-enterprise-mail/outbox/draft-20261225-101500.txt --attach ~/Downloads/发货清单.xlsx [--html] [--confirm-send] [--allow-duplicate] [--no-save-sent] [--sent-mailbox Sent] [--max-send-bytes 26214400]
```

正文格式：默认纯文本（`html: false`，推荐）；只有显式加 `--html` 才按 HTML 发送，此时只发 HTML 正文、没有纯文本副本，正文文件里只写简单标签（`<p>`、`<br>`、`<b>`、`<ul>`、`<table>`），不放图片、脚本和外部样式。

附件：`--attach` 可重复 0 次到多次，不带附件就不传；路径带空格的用引号包住。预览输出的 `attachments` 列出每个附件的文件名与字节数，`estimated_bytes` 是估算的整封大小；超过 `--max-send-bytes`（默认 26214400，即 25MB，上限 52428800）会在预览阶段报 `MESSAGE_TOO_LARGE`，不发送。

发送限额：收件人 + 抄送 + 密送合计最多 50 个地址（`TOO_MANY_RECIPIENTS`）；附件最多 20 个（`TOO_MANY_ATTACHMENTS`）；单个附件不超过 20MB（`ATTACHMENT_TOO_LARGE`）；整封默认 25MB、`--max-send-bytes` 最高 50MB；正文文件不超过 200000 字符（`BODY_TOO_LONG`）。

不带 `--confirm-send` 只校验并返回预览，不连接 SMTP：

```json
{
  "ok": true,
  "dry_run": true,
  "requires_confirmation": true,
  "account": "zhangsan@corp.com",
  "commit_flag": "--confirm-send",
  "from": {"name": "张三", "address": "zhangsan@corp.com"},
  "to": [{"name": "", "address": "wangmin@partner.cn"}],
  "cc": [{"name": "", "address": "assistant@corp.com"}],
  "bcc": [],
  "subject": "关于下周三发货安排的确认",
  "html": false,
  "body_chars": 128,
  "body_excerpt": "王经理，您好：\n\n关于下周三的出货安排，我们已按确认的清单备货完毕，计划周二下午发出……",
  "attachments": [{"filename": "发货清单.xlsx", "bytes": 42118}],
  "estimated_bytes": 61820
}
```

加 `--confirm-send` 后发送，成功输出：

```json
{
  "ok": true,
  "dry_run": false,
  "sent": true,
  "account": "zhangsan@corp.com",
  "message_id": "<20261225021500.987654@corp.com>",
  "accepted_recipients": ["wangmin@partner.cn", "assistant@corp.com"],
  "failed_recipients": [],
  "sent_saved": true,
  "sent_mailbox": "Sent",
  "sent_save_method": "appended",
  "to": [{"name": "", "address": "wangmin@partner.cn"}],
  "cc": [{"name": "", "address": "assistant@corp.com"}],
  "bcc": [],
  "subject": "关于下周三发货安排的确认",
  "attachments": [{"filename": "发货清单.xlsx", "bytes": 42118}]
}
```

部分收件人被拒收但仍成功发送其余收件人：

```json
{
  "ok": true,
  "dry_run": false,
  "sent": true,
  "account": "zhangsan@corp.com",
  "message_id": "<20261225021500.987654@corp.com>",
  "accepted_recipients": ["wangmin@partner.cn"],
  "failed_recipients": [{"address": "bad@partner.cn", "code": 550, "message": "5.1.1 User unknown"}],
  "warnings": ["部分收件人被拒收；其余收件人已正常发送，无需整封重发"],
  "sent_saved": true,
  "sent_mailbox": "Sent",
  "sent_save_method": "appended",
  "to": [{"name": "", "address": "wangmin@partner.cn"}],
  "cc": [],
  "bcc": [{"name": "", "address": "bad@partner.cn"}],
  "subject": "关于下周三发货安排的确认",
  "attachments": []
}
```

全部收件人被拒收时返回 `ALL_RECIPIENTS_REFUSED`（退出码 5，`details.failed_recipients` 列出原因），不执行 `DATA`，邮件未发送。`sent_saved: false` 表示邮件已发出但未能保存到已发送文件夹，会带 `sent_save_warning`；这不代表没发出，不要据此重发，先核对已发送文件夹或网页邮箱。

已发送去重与重复发送拦截：

- 保存副本前先以只读方式打开已发送文件夹，用 `UID SEARCH HEADER Message-ID "<本次 Message-ID>"` 检查是否已有同一封邮件（服务器可能已自动保存）；找到就跳过 `APPEND`，返回 `sent_saved: true`、`sent_save_method: "already_present"` 和 `sent_save_note`。未找到时按 0.5 秒间隔最多再查 5 次（约 2 秒窗口），然后 `APPEND` 一次，返回 `sent_save_method: "appended"`。均查不到或搜索失败时按普通流程 `APPEND`。若邮局服务器在 2 秒后才异步保存副本，或自动保存到 `find_sent_mailbox` 识别结果之外的文件夹，可能出现两封副本；上线前需用真实账号实际发送一封带唯一主题的邮件核对已发送文件夹数量，出现重复时发送可加 `--no-save-sent` 只依赖服务器自动保存，或用 `--sent-mailbox` 指定服务器实际保存的文件夹。
- 发送前把“账号 + 收件人（To/Cc/Bcc 全部地址）+ 主题 + 正文哈希 + 附件名与内容哈希”算出内容指纹，记录到 `sent-ledger.json`（只存指纹、主题、收件人、状态、时间与 Message-ID，不存正文与密码）。
- 相同内容再次加 `--confirm-send`：上次已成功（`sent`）返回 `DUPLICATE_SEND_BLOCKED`（退出码 2，`details.previous_message_id`、`details.previous_sent_at`），不连接 SMTP、不重发；上次仍为未完成（`pending`，如 `DATA` 发出后连接中断）返回 `SEND_STATE_UNKNOWN`（退出码 5），先核对已发送文件夹。用户核对后确认要再发一封才加 `--allow-duplicate`。
- `pending` 只在 SMTP 连接、登录、发件人校验和收件人全部通过之后、执行 `DATA` 之前写入：连接失败（`NETWORK_ERROR`）或登录失败（`AUTH_FAILED`、`SMTP_AUTH_UNSUPPORTED`）发生在写入前，不会留下 `pending`，网络或密码修好后可直接重试；`DATA` 之前明确被拒（`SENDER_REFUSED`、`ALL_RECIPIENTS_REFUSED`、`SMTP_SEND_FAILED`）会清除 `pending`，修正后同样可直接重试。只有 `DATA` 阶段连接中断等无法确定是否送达的情况才保留 `pending`。

### reply

```bash
python scripts/mail_ops.py reply --account zhangsan@corp.com --uid 4821 --body-file ~/.chengmail-enterprise-mail/outbox/reply-20261225-103000.txt [--all] [--no-quote] [--attach 路径] [--confirm-send] [--allow-duplicate] [--no-save-sent] [--sent-mailbox Sent]
```

不带 `--confirm-send` 的预览输出：

```json
{
  "ok": true,
  "dry_run": true,
  "requires_confirmation": true,
  "account": "zhangsan@corp.com",
  "commit_flag": "--confirm-send",
  "reply": {
    "in_reply_to_uid": 4821,
    "mailbox": "INBOX",
    "to": [{"name": "王敏", "address": "wangmin@partner.cn"}],
    "cc": [{"name": "采购部", "address": "purchase@corp.com"}],
    "subject": "Re: 关于下周三发货安排的确认",
    "in_reply_to": "<20261225021200.abc123@partner.cn>",
    "references": "<20261224080000.xyz999@corp.com> <20261225021200.abc123@partner.cn>",
    "quote_included": true,
    "reply_all": true
  },
  "from": {"name": "张三", "address": "zhangsan@corp.com"},
  "to": [{"name": "王敏", "address": "wangmin@partner.cn"}],
  "cc": [{"name": "采购部", "address": "purchase@corp.com"}],
  "bcc": [],
  "subject": "Re: 关于下周三发货安排的确认",
  "html": false,
  "body_chars": 214,
  "body_excerpt": "王敏，您好：\n\n收到，下周三的出货计划没有变化，我们会按清单备货……\n\n在 Thu, 25 Dec 2026 10:12:00 +0800，王敏 <wangmin@partner.cn> 写道：",
  "attachments": [],
  "estimated_bytes": 20480
}
```

加 `--confirm-send` 后输出发送结果，结构与 `send` 相同，并把 `reply` 对象并入（`reply_all` 为布尔值 `true` 或 `false`）。

回复规则：收件人取 `Reply-To`，没有则取 `From`；`--all` 时把原邮件的 `From`、`To`、`Cc` 去重后加入抄送，排除自己的邮箱地址与主收件人（原邮件 `Reply-To` 与 `From` 不同时，原 `From` 发件人会进入抄送，保证原作者也能收到）；主题已有 `Re:` 前缀时不重复添加；原邮件有 `Message-ID` 时自动写入 `In-Reply-To` 与 `References`；默认在正文后附加原邮件纯文本引用（超过 12000 字符截断并注明），`--no-quote` 不引用。主收件人 + 抄送合计超过 50 个地址时返回 `TOO_MANY_RECIPIENTS`，不发送。

`reply` 与 `send`、`forward` 共用同一套已发送去重与重复发送拦截：相同内容再次确认发送会返回 `DUPLICATE_SEND_BLOCKED` 或 `SEND_STATE_UNKNOWN`，确认后用 `--allow-duplicate`。

### forward

```bash
python scripts/mail_ops.py forward --account zhangsan@corp.com --uid 4821 --to lisi@corp.com --cc assistant@corp.com [--subject 主题] [--body-file 附言.txt] [--attach 路径] [--no-original-attachments] [--confirm-send] [--allow-duplicate] [--no-save-sent] [--sent-mailbox Sent] [--max-bytes 52428800] [--max-send-bytes 26214400] [--mailbox INBOX]
```

转发规则：主题默认加 `Fwd: ` 前缀，原主题已有 `Fwd:`、`Fw:`、`转发:` 前缀时不重复添加，`--subject` 可整体覆盖；`--body-file` 可选，内容作为附言放在转发内容之前；自动生成“---------- 转发的邮件 ----------”区块（发件人、日期、主题、收件人、抄送）并附原邮件纯文本正文（超过 12000 字符截断并注明）。默认带上原邮件全部附件并清洗文件名；`--no-original-attachments` 不带原附件；`--attach` 追加额外附件。原附件与新增附件合计仍受 20 个、单个 20MB、整封默认 25MB（最高 50MB）限制；原附件单个超过 20MB 时返回 `ATTACHMENT_TOO_LARGE` 并提示用 `--no-original-attachments`。原邮件不存在返回 `MESSAGE_NOT_FOUND`。

不带 `--confirm-send` 只预览（不连接 SMTP）：

```json
{
  "ok": true,
  "dry_run": true,
  "requires_confirmation": true,
  "account": "zhangsan@corp.com",
  "commit_flag": "--confirm-send",
  "forward": {
    "source_uid": 4821,
    "mailbox": "INBOX",
    "original_subject": "关于下周三发货安排的确认",
    "subject": "Fwd: 关于下周三发货安排的确认",
    "original_attachments_included": 2,
    "original_attachments_skipped": 0,
    "attached_files": [{"filename": "补充说明.txt", "bytes": 512}],
    "quote_included": true
  },
  "from": {"name": "张三", "address": "zhangsan@corp.com"},
  "to": [{"name": "", "address": "lisi@corp.com"}],
  "cc": [{"name": "", "address": "assistant@corp.com"}],
  "bcc": [],
  "subject": "Fwd: 关于下周三发货安排的确认",
  "html": false,
  "body_chars": 512,
  "body_excerpt": "李四，您好：……",
  "attachments": [{"filename": "发货清单.xlsx", "bytes": 42118}, {"filename": "合同.pdf", "bytes": 2048}, {"filename": "补充说明.txt", "bytes": 512}],
  "estimated_bytes": 90210
}
```

加 `--confirm-send` 后结构与 `send` 成功输出相同（含 `accepted_recipients`、`failed_recipients`、`sent_saved`、`sent_save_method`、`to`、`cc`、`bcc`、`subject`、`attachments`），并附带 `forward` 对象；转发正文始终按纯文本发送，不提供 `--html`。

### mark

```bash
python scripts/mail_ops.py mark --account zhangsan@corp.com --uid 4821 [--uid 4822] (--read | --unread | --flag | --unflag) [--mailbox INBOX] [--confirm-mark]
```

`--read`（标记已读）、`--unread`（标记未读）、`--flag`（添加星标，IMAP `\Flagged`）、`--unflag`（去除星标）必须四选一；`--uid` 可重复，自动去重，一次最多 100 封（`TOO_MANY_UIDS`）。多账号时即使有默认账号也必须显式 `--account`（`ACCOUNT_REQUIRED`）。预览（不带 `--confirm-mark`）以只读方式打开文件夹，不改任何状态：

```json
{
  "ok": true,
  "dry_run": true,
  "requires_confirmation": true,
  "account": "zhangsan@corp.com",
  "mailbox": "INBOX",
  "action": "mark_read",
  "commit_flag": "--confirm-mark",
  "count": 2,
  "items": [
    {"uid": 4821, "subject": "关于下周三发货安排的确认", "from": [{"name": "王敏", "address": "wangmin@partner.cn"}], "currently_seen": false, "already_in_state": false},
    {"uid": 4822, "subject": "会议纪要", "from": [{"name": "李四", "address": "lisi@corp.com"}], "currently_seen": true, "already_in_state": true}
  ],
  "next_step": "向用户展示要标记的邮件（主题、发件人、当前已读/未读状态）并取得明确同意后，重新运行相同命令并追加 --confirm-mark"
}
```

星标操作时 `action` 为 `add_flag`（`--flag`）或 `remove_flag`（`--unflag`），`items` 每项还会包含 `currently_flagged`（是否已加星标），`already_in_state` 按目标星标状态计算，`next_step` 中展示的是当前星标状态。上面是 `--read` 的预览示例，`--flag` 的预览示例如下：

```json
{
  "ok": true,
  "dry_run": true,
  "requires_confirmation": true,
  "account": "zhangsan@corp.com",
  "mailbox": "INBOX",
  "action": "add_flag",
  "commit_flag": "--confirm-mark",
  "count": 2,
  "items": [
    {"uid": 4821, "subject": "关于下周三发货安排的确认", "from": [{"name": "王敏", "address": "wangmin@partner.cn"}], "currently_seen": false, "already_in_state": false, "currently_flagged": false},
    {"uid": 4822, "subject": "会议纪要", "from": [{"name": "李四", "address": "lisi@corp.com"}], "currently_seen": true, "already_in_state": true, "currently_flagged": true}
  ],
  "next_step": "向用户展示要标记的邮件（主题、发件人、当前星标状态）并取得明确同意后，重新运行相同命令并追加 --confirm-mark"
}
```

任一 UID 不存在时整批拒绝并返回 `MESSAGE_NOT_FOUND`（退出码 6，`details.missing_uids` 列出缺失 UID），不做任何修改。加 `--confirm-mark` 后可写打开文件夹，对需要改动的邮件执行 `UID STORE <uid> +FLAGS.SILENT (\Seen)`（标记已读）/ `-FLAGS.SILENT (\Seen)`（标记未读），或 `+FLAGS.SILENT (\Flagged)`（添加星标）/ `-FLAGS.SILENT (\Flagged)`（去除星标），已处于目标状态的跳过不改：

```json
{
  "ok": true,
  "dry_run": false,
  "account": "zhangsan@corp.com",
  "mailbox": "INBOX",
  "action": "mark_read",
  "updated_uids": [4821],
  "unchanged_uids": [4822],
  "failed": []
}
```

部分邮件修改失败时整体仍为 `ok: true`，失败项列入 `failed` 并带 `warnings`；全部失败返回 `MARK_FAILED`（退出码 5）。文件夹无法以可写方式打开返回 `MAILBOX_READ_WRITE_FAILED`（退出码 6），建议到网页邮箱操作。`mark` 只修改 `\Seen` 或 `\Flagged` 标记，不删除、不移动、不清理邮件。

### move

```bash
python scripts/mail_ops.py move --account zhangsan@corp.com --uid 4821 [--uid 4822] --to-mailbox 归档 [--mailbox INBOX] [--confirm-move]
```

把指定 UID 的邮件从源文件夹移动到已存在的目标文件夹。`--uid` 可重复，自动去重，一次最多 20 封（`TOO_MANY_UIDS`）；源文件夹与目标文件夹不能相同（`INVALID_INPUT`）；多账号时即使有默认账号也必须显式 `--account`（`ACCOUNT_REQUIRED`）。脚本不会创建目标文件夹，找不到返回 `MAILBOX_NOT_FOUND`（`details.field` 为 `to_mailbox` 或 `mailbox`）。目标文件夹不能是系统内置的已删除箱（按 `special_use` 的 `\Trash` 与名称如 `已删除箱`、`Trash`、`Deleted Items` 等识别），命中返回 `MOVE_TO_DELETED_BLOCKED`（退出码 2），不做任何移动。

预览（不带 `--confirm-move`）以只读方式打开源文件夹与目标文件夹，不改任何状态：

```json
{
  "ok": true,
  "dry_run": true,
  "requires_confirmation": true,
  "account": "zhangsan@corp.com",
  "from_mailbox": "INBOX",
  "to_mailbox": "归档",
  "commit_flag": "--confirm-move",
  "count": 2,
  "items": [
    {"uid": 4821, "message_id": "<20261225021200.abc123@partner.cn>", "subject": "关于下周三发货安排的确认", "from": [{"name": "王敏", "address": "wangmin@partner.cn"}], "already_in_target": false, "will_copy": true},
    {"uid": 4822, "message_id": "<20261225021200.def456@partner.cn>", "subject": "会议纪要", "from": [{"name": "李四", "address": "lisi@corp.com"}], "already_in_target": true, "will_copy": false}
  ],
  "skipped_missing_uids": [],
  "next_step": "向用户展示要移动的邮件（主题、发件人）、源文件夹和目标文件夹并取得明确同意后，重新运行相同命令并追加 --confirm-move"
}
```

幂等与防重复复制规则：

- 移动前在目标文件夹按每封邮件的 `Message-ID` 执行 `UID SEARCH HEADER Message-ID`，统计目标文件夹已有副本数：已有副本的邮件跳过复制，只清理源文件夹里的这一封；源文件夹里同一 `Message-ID` 有多封时按目标已有数量逐封抵扣，不会少搬也不会重复复制。
- 服务器支持 `MOVE` 能力时用 `UID MOVE <uid> "<目标文件夹>"` 原子移动；否则用 `UID COPY` 复制到目标文件夹，再 `UID STORE <uid> +FLAGS.SILENT (\Deleted)`，并用 `UID EXPUNGE <uid>` 只清除这一封。服务器既不支持 `MOVE` 也不支持 `UIDPLUS` 时直接拒绝并返回 `MOVE_UNSUPPORTED`（退出码 2），不做任何写入，也不使用 `EXPUNGE` 清除当前文件夹里其他已标记 `\Deleted` 的邮件。
- 复制成功但清理源文件夹失败时，该封记入 `failed`（`stage: "remove_source"`），源邮件仍在并带 `\Deleted` 标记；重跑同一命令会检测到目标文件夹已有副本，只补做清理，不会再次复制。
- 源文件夹里已不存在的 UID 放入 `skipped_missing_uids` 并给 `warnings`，不报错；全部 UID 都已不存在时返回 `ok: true`、`count: 0`，便于重复执行同一命令。
- 邮件缺少 `Message-ID` 时无法安全核对目标副本，整批拒绝并返回 `MOVE_UNSUPPORTED`（退出码 2，`details.uids` 列出），不做任何移动；服务器既不支持 `MOVE` 也不支持 `UIDPLUS` 时（`details.capabilities` 列出服务器能力）同样返回 `MOVE_UNSUPPORTED`（退出码 2），不做任何写入。
- 目标文件夹是系统内置的已删除箱时（`special_use` 为 `\Trash`，或名称是 `已删除箱`、`Trash`、`Deleted`、`Deleted Items`、`已删除` 等内置别名），在预览与确认阶段都直接拒绝并返回 `MOVE_TO_DELETED_BLOCKED`（退出码 2，`details` 给出 `field: "to_mailbox"`、`to_mailbox`、`resolved_mailbox`、`special_use`），不做任何写入，也不发送 `MOVE`、`COPY`、`STORE` 或 `EXPUNGE`；从已删除箱移出到其他文件夹不受限制。
- 全部邮件移动失败且没有任何成功或已跳过项时返回 `MOVE_FAILED`（退出码 5，`details.failed` 列出阶段与原因）；目标文件夹查重搜索失败返回 `MOVE_DEDUPE_FAILED`（退出码 5），此时不会移动任何邮件。

加 `--confirm-move` 后成功输出：

```json
{
  "ok": true,
  "dry_run": false,
  "account": "zhangsan@corp.com",
  "from_mailbox": "INBOX",
  "to_mailbox": "归档",
  "count": 2,
  "moved": [
    {"uid": 4821, "message_id": "<20261225021200.abc123@partner.cn>", "action": "moved"},
    {"uid": 4822, "message_id": "<20261225021200.def456@partner.cn>", "action": "source_removed_already_in_target"}
  ],
  "skipped_missing_uids": [],
  "failed": []
}
```

部分失败时整体仍为 `ok: true`，失败项列入 `failed` 并带 `warnings`。`move` 仅搬运指定 UID 的邮件，不删除邮件内容，不把邮件移入系统内置的已删除箱，不移动整个文件夹，也不支持清空文件夹。

### mailboxes

```bash
python scripts/mail_ops.py mailboxes [--account zhangsan@corp.com]
```

只读列出邮箱里全部邮件文件夹，执行 `LIST "" "*"`，不选中、不修改任何文件夹。`--account` 省略规则与 `list`/`read` 相同（单账号可省略；多账号且未设默认返回 `ACCOUNT_AMBIGUOUS`）。

输出：

```json
{
  "ok": true,
  "account": "zhangsan@corp.com",
  "delimiter": "/",
  "count": 4,
  "mailboxes": [
    {"name": "INBOX", "raw": "INBOX", "depth": 0, "parent": null, "selectable": true, "special_use": null, "has_children": false, "flags": ["hasnochildren"]},
    {"name": "已发送", "raw": "&XfJT0ZAB-", "depth": 0, "parent": null, "selectable": true, "special_use": "sent", "has_children": false, "flags": ["hasnochildren", "sent"]},
    {"name": "归档", "raw": "&X1JoYw-", "depth": 0, "parent": null, "selectable": false, "special_use": null, "has_children": true, "flags": ["haschildren", "noselect"]},
    {"name": "归档/2026", "raw": "&X1JoYw-/2026", "depth": 1, "parent": "归档", "selectable": true, "special_use": null, "has_children": false, "flags": ["hasnochildren"]}
  ],
  "special_mailboxes": {"sent": "已发送"}
}
```

约定：

- 文件夹名按 IMAP 修改版 UTF-7 解码后放在 `name`，中文、日文、带 `&` 的名称都能正确显示；`raw` 是服务器返回的原始编码名，用于精确匹配，不直接展示给用户。
- `LIST` 响应里以字面量形式（`{n}` + 独立字节串）返回的文件夹名同样能解析。
- `delimiter` 取自 `LIST` 响应的层级分隔符（`NIL` 时为 `null`）；`depth` 为层级深度（顶层为 0），`parent` 为上级文件夹完整名称，没有上级时为 `null`；`has_children` 对应 `\HasChildren`，`selectable: false` 对应 `\Noselect`。
- `special_use` 取 `\Sent`、`\Drafts`、`\Trash`、`\Junk`、`\Archive`、`\All`、`\Flagged`、`\Important` 之一（小写，其余为 `null`）；`special_mailboxes` 汇总每种特殊用途对应的文件夹名。
- 排序固定：`INBOX` 在最前，其余按名称不区分大小写排序。
- 文件夹列表获取失败返回 `MAILBOX_LIST_FAILED`（退出码 5）。

### create-mailbox

```bash
python scripts/mail_ops.py create-mailbox --account zhangsan@corp.com --name 月报 [--parent 归档] [--confirm-create]
```

新建一个邮件文件夹。多账号时即使有默认账号也必须显式 `--account`（`ACCOUNT_REQUIRED`）。默认只预览，必须经用户确认后加 `--confirm-create` 才真正执行 `CREATE`。新建文件夹同样不能使用系统内置文件夹名称（收件箱、垃圾箱、已发送箱、已删除箱、草稿箱及其常见中英文别名），命中时返回 `BUILTIN_MAILBOX_PROTECTED`，不创建任何文件夹。

规则：

- 顶层文件夹：不传 `--parent`，`--name` 写单层名称，例如 `待办事项`。
- 子文件夹：用 `--parent` 指定已存在的父文件夹，`--name` 只写单层名称；最终完整名称为 `父文件夹<分隔符>名称`（如 `归档/月报`），按 `父文件夹 raw + 分隔符 + 修改版 UTF-7 编码的子名称` 发送 `CREATE`。`--parent` 不存在返回 `MAILBOX_NOT_FOUND`（`details.field` 为 `parent`，退出码 6）。
- 如果 `--name` 里带了分隔符（如 `归档/2026`）且未传 `--parent`，脚本自动拆成父路径和子名称，并核对父路径已存在；父路径不存在同样返回 `MAILBOX_NOT_FOUND`（`details.field` 为 `parent`）。传了 `--parent` 时 `--name` 不允许再含分隔符（`INVALID_INPUT`）。
- 服务器 `LIST` 没有给出分隔符（`NIL`）时不能建子文件夹，返回 `SUBFOLDER_UNSUPPORTED`（退出码 2）。
- 名称校验：不能为空、不能是 `INBOX`、不能含换行或控制字符、最长 100 个字符（`INVALID_INPUT`，退出码 2）；子名称不能包含分隔符。系统内置文件夹名称不能用于新建：收件箱、垃圾箱、已发送箱、已删除箱、草稿箱及其常见中英文别名（如 `Sent`、`Sent Items`、`Drafts`、`Trash`、`Junk`、`Spam`、`已发送`、`草稿`、`已删除` 等，按不区分大小写匹配）返回 `BUILTIN_MAILBOX_PROTECTED`（退出码 2），不执行任何写入；`--parent` 下的子文件夹同样不能使用这些名称。
- 目标文件夹已存在（按原始名或解码名精确匹配）返回 `MAILBOX_EXISTS`（退出码 3），不重复创建；`CREATE` 返回错误且提示已存在时也归为 `MAILBOX_EXISTS`。

预览（不带 `--confirm-create`）不执行 `CREATE`：

```json
{
  "ok": true,
  "dry_run": true,
  "requires_confirmation": true,
  "account": "zhangsan@corp.com",
  "action": "create_mailbox",
  "mailbox": {"name": "归档/月报", "raw": "&X1JoYw-/&ZwhipQ-", "parent": "归档", "delimiter": "/", "is_subfolder": true},
  "commit_flag": "--confirm-create",
  "next_step": "向用户说明将新建邮件文件夹『归档/月报』（位于『归档』下）；取得明确同意后，重新运行相同命令并追加 --confirm-create"
}
```

加 `--confirm-create` 后执行前会重新拉取文件夹列表再确认一次不存在，然后发送 `CREATE`，创建后再查询列表确认：

```json
{
  "ok": true,
  "dry_run": false,
  "account": "zhangsan@corp.com",
  "action": "create_mailbox",
  "created": true,
  "verified": true,
  "mailbox": {"name": "归档/月报", "raw": "&X1JoYw-/&ZwhipQ-", "parent": "归档", "delimiter": "/", "is_subfolder": true}
}
```

错误：`MAILBOX_EXISTS`（3）、`MAILBOX_NOT_FOUND`（6）、`SUBFOLDER_UNSUPPORTED`（2）、`BUILTIN_MAILBOX_PROTECTED`（2）、`INVALID_INPUT`（2）、`MAILBOX_CREATE_FAILED`（5）。脚本不提供删除或移动邮件文件夹的子命令，绝不发送 `DELETE`；重命名只通过 `rename-mailbox` 处理。新建和重命名都不能使用系统内置文件夹名称，也都不能作用于系统内置文件夹。

### rename-mailbox

```bash
python scripts/mail_ops.py rename-mailbox --account zhangsan@corp.com --name 项目 --new-name 客户项目 [--confirm-rename]
```

重命名一个非系统内置邮件文件夹，保留它原来所在的层级（顶层仍是顶层，子文件夹仍在原父文件夹下）。多账号时即使有默认账号也必须显式 `--account`（`ACCOUNT_REQUIRED`）。默认只预览，必须经用户确认后加 `--confirm-rename` 才真正执行 `RENAME`。

规则：

- `--name` 是现有文件夹名称，可用展示名（如 `项目`、`归档/2026`）或服务器 `raw` 名称；找不到返回 `MAILBOX_NOT_FOUND`（`details.field` 为 `mailbox`，退出码 6）。
- 系统内置文件夹不能重命名：`INBOX` / 收件箱、已发送箱（`\Sent` 标记及 `Sent`、`Sent Items`、`Sent Messages`、`已发送` 等名称）、草稿箱（`\Drafts` 等）、已删除箱（`\Trash` 等）、垃圾箱（`\Junk` 等），返回 `BUILTIN_MAILBOX_PROTECTED`（退出码 2），不执行任何写入。
- 新名称 `--new-name` 只写单层名称，不能包含层级分隔符（`INVALID_INPUT`）；也不能是上述系统内置名称（`BUILTIN_MAILBOX_PROTECTED`）；为空、含控制字符或超过 100 个字符返回 `INVALID_INPUT`；与原名称完全相同返回 `INVALID_INPUT`。
- 中文新名称按 IMAP 修改版 UTF-7 编码，`&` 编码为 `&-`；已有父文件夹的 `raw` 前缀保持不变，只替换最后一级编码。`from_mailbox.raw` 与 `to_mailbox.raw` 是编码后的名称，展示用 `from_mailbox.name` 与 `to_mailbox.name`。
- 目标文件夹已存在（按原始名或解码名比较，不区分大小写）返回 `MAILBOX_EXISTS`（退出码 3），不覆盖也不合并。
- 重命名父文件夹时，其下子文件夹由服务器随父级一起改名，`renames_children: true` 会在预览与结果中标出。
- `RENAME` 被服务器拒绝返回 `MAILBOX_RENAME_FAILED`（退出码 5），不会声称成功。

预览（不带 `--confirm-rename`）不执行 `RENAME`：

```json
{
  "ok": true,
  "dry_run": true,
  "requires_confirmation": true,
  "account": "zhangsan@corp.com",
  "action": "rename_mailbox",
  "from_mailbox": {"name": "项目 & 计划", "raw": "&mHl27g- &- &i6FSEg-"},
  "to_mailbox": {"name": "客户 & 方案", "raw": "&W6JiNw- &- &ZbloSA-", "parent": null, "delimiter": "/", "is_subfolder": false},
  "renames_children": false,
  "commit_flag": "--confirm-rename",
  "next_step": "向用户说明将把邮件文件夹『项目 & 计划』重命名为『客户 & 方案』；取得明确同意后，重新运行相同命令并追加 --confirm-rename"
}
```

加 `--confirm-rename` 后执行前会重新拉取文件夹列表再次确认源文件夹仍在且目标名称未被占用，然后发送 `RENAME`，改名后再查询列表确认：

```json
{
  "ok": true,
  "dry_run": false,
  "account": "zhangsan@corp.com",
  "action": "rename_mailbox",
  "renamed": true,
  "verified": true,
  "from_mailbox": {"name": "项目 & 计划", "raw": "&mHl27g- &- &i6FSEg-"},
  "to_mailbox": {"name": "客户 & 方案", "raw": "&W6JiNw- &- &ZbloSA-", "parent": null, "delimiter": "/", "is_subfolder": false},
  "renames_children": false
}
```

错误：`MAILBOX_NOT_FOUND`（6）、`MAILBOX_EXISTS`（3）、`BUILTIN_MAILBOX_PROTECTED`（2）、`INVALID_INPUT`（2）、`MAILBOX_RENAME_FAILED`（5）。

## IMAP 与 SMTP 约定

- 连接安全：只支持 TLS。`ssl` 用于 993（IMAP）与 465（SMTP）；`starttls` 用于 143 与 587。不支持明文连接，避免密码或授权码裸露在网络上。
- RFC 2971 ID：IMAP 登录成功后发送一次 `ID ("name" "Chengmail-Enterprise-Mail" ...)`，部分邮局要求此命令；发送失败只忽略，不阻断登录和后续操作。
- 能力刷新：IMAP 登录成功后主动发送一次 `CAPABILITY` 并更新连接能力列表，让服务器实际支持的 `SORT`、`MOVE` 等能力生效；`CAPABILITY` 失败只忽略并保留原有能力，不阻断登录与后续操作（排序回退 `SEARCH` 窗口，移动按能力走 `COPY` + `UID EXPUNGE` 或拒绝）。
- 不改变邮件状态：列表、查看、下载以及 `mark`、`move` 预览均用只读方式（`EXAMINE`、`BODY.PEEK`），不会把未读改成已读，也不会搬动邮件。只有 `mark --confirm-mark` 才以可写方式打开文件夹并用 `UID STORE` 修改 `\Seen` 或 `\Flagged` 标记；只有 `move --confirm-move` 才以可写方式打开源文件夹并执行复制、移动或清除源副本。
- 排序依据：使用 `INTERNALDATE`（到达时间），缺失时退回邮件头 `Date`；服务器支持 `SORT` 时用 `UID SORT (REVERSE ARRIVAL) UTF-8 <搜索条件>` 取顺序，没有任何筛选条件时搜索条件为 `ALL`（RFC 5256 要求 `SORT` 至少带一个 search-key），不支持时回退到最近 UID 窗口再按到达时间与 UID 排序。
- 文件夹名：用户传入的中文文件夹名按 IMAP 修改版 UTF-7 编码后再加引号传输（任务要求的 `&` 会编码为 `&-`），选中文件夹前先按 `LIST` 结果匹配服务器上的精确名称；`LIST` 返回的名称按修改版 UTF-7 解码后用于展示与识别，并保留原始编码名用于精确匹配；`LIST` 响应中的字面量名称（`{n}` + 独立字节串）也能解析；`mailboxes` 输出分隔符、父子层级、`\Noselect` 与 `\Sent`/`\Drafts`/`\Trash`/`\Junk`/`\Archive` 等特殊用途。
- 已发送文件夹识别顺序：先看 `\\Sent` 特殊用途标记；其次匹配 `Sent`、`Sent Messages`、`Sent Items`、`Sent Mail`、`已发送`、`已发送邮件`、`发件箱`；找不到时 `sent_saved: false`，可用 `--sent-mailbox` 指定。发送成功后保存副本前先按本次 `Message-ID` 在已发送文件夹里 `UID SEARCH HEADER Message-ID` 查重：已有同一封（服务器自动保存）就跳过 `APPEND`（`sent_save_method: "already_present"`），没有才 `APPEND` 一次（`sent_save_method: "appended"`）；保存失败不影响已发出的邮件，但必须如实告知用户。
- 中文搜索：关键词含非 ASCII 字符时按 `CHARSET UTF-8` 发起 `UID SEARCH`，服务器拒绝时改用 `GB18030` 重试，都失败返回 `SEARCH_UNSUPPORTED`。日期条件使用 `SINCE`/`BEFORE DD-Mon-YYYY`，`--since` 含当天、`--before` 不含当天。
- 收件人处理：SMTP 逐地址 `RCPT TO`，250/251 记为接受，其余记为拒收并附服务器响应。只要有一个收件人接受就继续 `DATA`，整体 `ok: true` 并在 `failed_recipients` 单独上报；全部拒收则不发送 DATA，返回 `ALL_RECIPIENTS_REFUSED`。重复地址在 `To`、`Cc`、`Bcc` 间自动去重。
- 发件人信封：SMTP 信封发件人使用账号邮箱地址；`From` 头显示名为账号的 `display_name`，无显示名时只用邮箱地址。
- 邮件头与正文编码：主题、显示名使用 RFC 2047 编码；正文与附件使用 UTF-8 + Base64；中文附件名使用 RFC 2231 编码。`Bcc` 不写入邮件头，只参与投递。发送、回复与转发的邮件都会带 `User-Agent: ChengmailAgent` 邮件头（额外邮件头不能覆盖它）。
- 发送大小上限：单封邮件（含附件编码后）默认 25MB，`--max-send-bytes` 可调但最高 50MB；单附件上限 20MB，附件数上限 20 个，收件人合计最多 50 个。正文文件上限 200000 字符。读取与下载单封邮件默认上限 50MB，`--max-bytes` 可调但最高 100MB。列表一次最多 100 条；正文一次默认 20000 字符，`--max-chars` 最高 500000。
- 回复线程：原邮件没有 `Message-ID` 时只发送回复，不写线程头。
- 转发：`From` 使用当前账号，主题按 `Fwd:` 规则生成，不写 `In-Reply-To`/`References`（属于新邮件线程）；原邮件内容以纯文本引用并附附件。
- 重复发送拦截：`send`/`reply`/`forward` 在 `--confirm-send` 时先计算内容指纹并检查 `sent-ledger.json`；连接、登录、发件人与收件人校验均通过后、执行 `DATA` 之前才写入 `pending`，成功后改为 `sent`；连接或登录阶段失败不写记录，`DATA` 前明确未发出的失败清除记录，`--allow-duplicate` 跳过拦截。记录最多保留最近 200 条，只存指纹、主题、收件人、状态、时间与 Message-ID。
- 已发送查重窗口：保存副本前在已发送文件夹按 `Message-ID` 最多查 5 次、间隔 0.5 秒（约 2 秒）；若服务器把副本保存到其他文件夹，可用 `--sent-mailbox` 指定；不需要客户端保存副本时加 `--no-save-sent`。
- 标记已读/未读与星标旗标：通过 `UID STORE` 的 `+FLAGS.SILENT` / `-FLAGS.SILENT` 只处理 `\Seen` 或 `\Flagged`，不发 `EXPUNGE`，不删除、不移动邮件；单次最多 100 封。
- 新建文件夹：经用户确认（`--confirm-create`）后发送 `CREATE "<父文件夹 raw><分隔符><修改版 UTF-7 编码子名称>"`；父文件夹必须已存在，服务器须提供层级分隔符；创建前重新检查是否已存在，创建后重新 `LIST` 核对。不发送 `DELETE`，也不删除任何文件夹。
- 重命名文件夹：经用户确认（`--confirm-rename`）后发送 `RENAME "<原 raw>" "<新 raw>"`；保留原父文件夹，只替换最后一级编码（修改版 UTF-7，`&` 编码为 `&-`）；源文件夹不存在、目标已存在、源或目标是内置文件夹都会在写入前拒绝（内置文件夹返回 `BUILTIN_MAILBOX_PROTECTED`）；改名后重新 `LIST` 核对。不发送 `DELETE`，也不改变文件夹层级。
- 移动邮件：按 `Message-ID` 在目标文件夹查重，已有副本时不重复复制；支持 `MOVE` 扩展时用 `UID MOVE`，否则 `UID COPY` + `UID STORE +FLAGS.SILENT (\Deleted)` + `UID EXPUNGE <uid>`；服务器既不支持 `MOVE` 也不支持 `UIDPLUS` 时拒绝并返回 `MOVE_UNSUPPORTED`，绝不调用无参数的 `EXPUNGE` 以免顺带清掉其他已标记 `\Deleted` 的邮件；目标文件夹是系统内置的已删除箱（`\Trash` 或内置名称）时在预览与确认前直接拒绝并返回 `MOVE_TO_DELETED_BLOCKED`，不发送任何写入命令；只搬运指定 UID，不删除邮件内容，不移动整个文件夹，也不支持清空文件夹。
- 防注入：收件人地址、主题、附件文件名和额外邮件头都会拒绝换行符，防止邮件头注入。

## 常见错误码与处理

| error_code | 退出码 | 含义 | 处理 |
|---|---:|---|---|
| `INVALID_EMAIL`、`INVALID_INPUT`、`INVALID_DATE`、`INVALID_PORT` | 2 | 参数格式错误 | 按提示修正参数后重试 |
| `TLS_REQUIRED` | 3 | 安全方式不是 ssl 或 starttls | 改用 ssl 或 starttls |
| `MAIL_SERVER_UNKNOWN`、`PRESET_INVALID` | 3 | 无服务器预设且自动探测失败 | 用 `--imap-host`、`--smtp-host` 指定，或修复 `assets/provider-presets.json` |
| `ACCOUNT_EXISTS` | 3 | 账号已存在且未加 `--overwrite` | 改密码用 `set-password`；改配置用 `--overwrite` |
| `ACCOUNT_NOT_FOUND` | 3 | 没有该账号 | 先 `add` 添加账号 |
| `ACCOUNT_AMBIGUOUS` | 2 | 多账号且未设默认账号、未指定 `--account` | 指定邮箱地址，或设置默认账号 |
| `ACCOUNT_REQUIRED` | 2 | 多账号下 `download`/`send`/`reply`/`forward`/`mark`/`move`/`create-mailbox`/`rename-mailbox` 未显式指定 `--account`（即使有默认账号）；`details.accounts` 列出账号、`details.requires_account_confirmation` 为 `true` | 先向用户确认用哪个账号，再带 `--account <邮箱地址>` 重试 |
| `CUSTOM_HOST_UNCONFIRMED` | 2 | `add` 或 `set-password` 使用了不在预设/白名单中的非默认服务器且未加 `--allow-custom-host`；`details.untrusted_hosts` 列出待确认主机 | 先向用户确认服务器地址，同意后追加 `--allow-custom-host` 重试；不弹窗、不保存凭据 |
| `INVALID_HOST` | 2 | 服务器主机名格式不正确（带协议、端口、路径或空格） | 只填写主机名，例如 `imap.chengmail.cn` |
| `HOST_ALLOWLIST_INVALID` | 3 | `trusted-hosts.json` 损坏或不是普通文件 | 修复或移除该文件后重新确认自定义服务器 |
| `DUPLICATE_SEND_BLOCKED` | 2 | 相同内容的邮件此前已发送成功，本次未重发；`details.previous_message_id`、`details.previous_sent_at` | 不要直接重发；先核对已发送文件夹或网页邮箱，确认要再发一封才加 `--allow-duplicate` |
| `SEND_STATE_UNKNOWN` | 5 | 相同内容的上一次发送状态未确认（`pending`），可能已发出 | 先核对已发送文件夹和网页邮箱；确认未发出后再加 `--allow-duplicate` 重试 |
| `SEND_LEDGER_INVALID` | 3 | `sent-ledger.json` 损坏或不是普通文件 | 修复或移除该文件；移除后失去历史重复发送保护 |
| `SEND_LEDGER_WRITE_FAILED` | 3 | 写入本机发送记录失败（权限或磁盘空间）；此时尚未执行 `DATA`，邮件未发送，也不会留下 `pending` 记录 | 检查状态目录权限与磁盘空间后直接重试，无需 `--allow-duplicate` |
| `TOO_MANY_UIDS`、`MARK_FAILED` | 2 / 5 | 一次标记超过 100 封或移动超过 20 封，或全部邮件标记失败 | 标记已读/未读与添加/去除星标每次不超过 100 封，移动每次不超过 20 封；稍后重试或到网页邮箱操作 |
| `MOVE_FAILED`、`MOVE_DEDUPE_FAILED`、`MOVE_UNSUPPORTED` | 5 / 5 / 2 | 全部邮件移动失败；目标文件夹查重搜索失败（未移动任何邮件）；邮件缺少 `Message-ID` 无法防重，或服务器既不支持 `MOVE` 也不支持 `UIDPLUS` 无法安全移动（均未做任何写入） | 稍后重试或到网页邮箱 https://mail.chengmail.cn 手动移动；半途失败后重跑同一命令不会重复复制目标文件夹里已有的邮件 |
| `MOVE_TO_DELETED_BLOCKED` | 2 | 试图把邮件移动到系统内置的已删除箱（如已删除箱、Trash、Deleted Items 等，按 `special_use` 与名称识别）；未移动任何邮件 | 说明不能移到已删除箱（等同于删除邮件）；改用其他自定义文件夹，或登录 https://mail.chengmail.cn 网页邮箱操作 |
| `MAILBOX_READ_WRITE_FAILED` | 6 | 文件夹无法以可写方式打开，不能修改已读/未读或星标状态、也不能移动邮件 | 确认文件夹存在且有写权限，或登录 https://mail.chengmail.cn 手动操作 |
| `MAILBOX_LIST_FAILED` | 5 | 获取邮件文件夹列表失败 | 稍后重试，或登录 https://mail.chengmail.cn 网页邮箱查看文件夹 |
| `MAILBOX_EXISTS` | 3 | 目标邮件文件夹已存在（`create-mailbox` 或 `rename-mailbox` 都不会覆盖） | 直接使用已有文件夹，或换一个名称 |
| `MAILBOX_CREATE_FAILED`、`MAILBOX_RENAME_FAILED` | 5 | 服务器拒绝或新建/重命名文件夹失败 | 稍后重试，或登录 https://mail.chengmail.cn 网页邮箱手动操作 |
| `BUILTIN_MAILBOX_PROTECTED` | 2 | 试图重命名系统内置文件夹（收件箱、垃圾箱、已发送箱、已删除箱、草稿箱）、把文件夹改成这些内置名称，或新建这些内置名称的文件夹 | 说明内置文件夹不能被重命名、改名占用或用于新建；换一个普通名称，或改用网页邮箱 |
| `SUBFOLDER_UNSUPPORTED` | 2 | 服务器不支持文件夹层级（分隔符为 `NIL`）却要创建子文件夹 | 改用单层名称创建，或到网页邮箱操作 |
| `PROMPT_UNAVAILABLE`、`CANCELLED` | 3 / 2 | 本地弹窗打不开或用户取消输入；弹窗依次尝试 tkinter、系统原生弹窗（Windows 系统凭据窗口 / macOS 系统对话框 / Linux zenity、kdialog） | 都打不开时改为终端 `--password-prompt console`；取消时不保存任何内容 |
| `PROMPT_TIMEOUT` | 3 | 本地密码输入窗口 180 秒内没有收到输入；弹窗已尝试置顶并闪烁任务栏，本次操作取消、未保存任何内容 | 提醒用户查看任务栏里的『美橙橙邮企业邮局 · 邮箱安全输入』窗口后重新执行；仍看不到改用 `--password-prompt console` |
| `VAULT_UNAVAILABLE`、`VAULT_ERROR` | 3 | 系统凭据库不可用或读写失败 | 修复系统凭据库后重试，不接受明文存储 |
| `CONFIG_INVALID`、`STATE_DIR_INVALID` | 3 | `accounts.json` 损坏或状态目录异常 | 修复文件或移除损坏文件后重新 `add` |
| `AUTH_FAILED`、`CREDENTIAL_MISSING` | 3 / 4 | 登录被拒或凭据缺失 | 登录 https://mail.chengmail.cn → 设置 → 账户与安全 → 账号安全，确认勾选 IMAP 和 SMTP；开了授权码填授权码，没开填网页登录密码；再用 `set-password` 重新录入，不反复重试旧凭据 |
| `SMTP_AUTH_UNSUPPORTED` | 4 | SMTP 服务器不支持 AUTH | 核对 SMTP 地址端口，联系邮局管理员 |
| `NETWORK_ERROR` | 5 | 连接失败、超时或 TLS 错误 | 检查网络与服务器设置，最多重试 1 次 |
| `IMAP_ERROR`、`SMTP_ERROR`、`FETCH_FAILED` | 5 | 服务器协议错误 | 稍后重试或核对服务器设置 |
| `SEARCH_UNSUPPORTED` | 5 | 关键词检索被服务器拒绝 | 去掉关键词，改用发件人/日期/未读筛选 |
| `MAILBOX_NOT_FOUND` | 6 | 文件夹不存在（`move` 的 `details.field` 为 `mailbox` 表示源文件夹、`to_mailbox` 表示目标文件夹；`create-mailbox` 为 `parent` 表示父文件夹；`rename-mailbox` 为 `mailbox` 表示要重命名的文件夹） | 收件箱用 `INBOX`，或先用 `mailboxes` 核对文件夹名称；移动的目标文件夹与新建子文件夹的父文件夹需已存在 |
| `MESSAGE_NOT_FOUND` | 6 | 该文件夹没有此 UID | 重新 `list` 获取最新 UID |
| `MESSAGE_TOO_LARGE`、`ATTACHMENT_TOO_LARGE`、`BODY_TOO_LONG` | 2 | 超出大小上限（`--max-bytes`/`--max-send-bytes` 的硬上限分别为 100MB/50MB） | 在上限内调整，或压缩拆分附件；超过硬上限时改到网页邮箱操作 |
| `TOO_MANY_RECIPIENTS`、`TOO_MANY_ATTACHMENTS` | 2 | 收件人合计超过 50 个或附件超过 20 个 | 请用户精简收件人，或把多个附件打包成一个后重试 |
| `ATTACHMENT_NOT_FOUND` | 6 / 2 | 附件不存在或未指定下载范围 | 先 `read` 查看附件清单，再指定 `--index`、`--name` 或 `--all` |
| `BODY_FILE_NOT_FOUND`、`BODY_FILE_INVALID`、`BODY_EMPTY` | 2 | 正文文件问题 | 用 UTF-8 文本写入非空正文后重试 |
| `SENDER_REFUSED`、`ALL_RECIPIENTS_REFUSED`、`SMTP_SEND_FAILED` | 5 | 发件人被拒、全部收件人被拒或内容被拒 | 邮件未发送；按服务器响应修正后重试 |
| `NO_REPLY_ADDRESS` | 2 | 原邮件没有可用回复地址 | 无法回复该邮件，说明原因 |
| `CONFIRM_REQUIRED` | 2 | `remove` 未加 `--yes` | 向用户确认后再加 `--yes` |
| `FILE_WRITE_FAILED` | 5 | 下载目录不可写或创建失败 | 更换可写目录后重试 |
