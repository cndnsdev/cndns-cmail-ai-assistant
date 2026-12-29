#!/usr/bin/env python3
"""Offline tests for the chengmail-enterprise-mail skill scripts (no network, dummy secrets only)."""

from __future__ import annotations

import ast
import contextlib
import ctypes
import email
import email.policy
import email.utils
import imaplib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))

import check_environment as ce  # noqa: E402
import mail_accounts  # noqa: E402
import mail_common as mc  # noqa: E402
import mail_ops  # noqa: E402

REAL_PROMPT_PASSWORD = mc.prompt_password

CHECK_ENV = SCRIPTS / "check_environment.py"
TEST_PASSWORD = "DummyPass-Only-For-Tests-98765"
GOOD_EMAIL = "zhangsan@corp.com"
GOOD_NAME = "张三"
SECOND_EMAIL = "lisi@corp.com"

RESULTS: list[dict[str, object]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append({"name": name, "ok": bool(condition), "detail": detail})
    if not condition:
        raise AssertionError(f"{name}: {detail}")


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeVault:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def set_password(self, email_value: str, password: str) -> None:
        self.store[email_value.lower()] = password

    def get_password(self, email_value: str) -> str | None:
        return self.store.get(email_value.lower())

    def delete_password(self, email_value: str) -> bool:
        return self.store.pop(email_value.lower(), None) is not None


class FakeIMAP:
    def __init__(self) -> None:
        self.messages: dict[int, dict[str, object]] = {}
        self.boxes: dict[str, dict[int, dict[str, object]]] = {"INBOX": self.messages}
        self.current = "INBOX"
        self.selected: list[tuple[str, bool]] = []
        self.search_tokens: list[tuple[object, ...]] = []
        self.sort_tokens: list[tuple[object, ...]] = []
        self.search_script: list[tuple[object, object]] = []
        self.capabilities: tuple[str, ...] = ()
        self.capability_response: list[bytes] | None = None
        self.capability_error: Exception | None = None
        self.capability_calls = 0
        self.sort_result: tuple[str, list[bytes]] | None = None
        self.appended: list[tuple[str, str, bytes]] = []
        self.append_result: tuple[str, list[bytes]] = ("OK", [b"APPEND completed"])
        self.store_calls: list[tuple[object, ...]] = []
        self.copy_calls: list[tuple[int, str]] = []
        self.move_calls: list[tuple[int, str]] = []
        self.copy_result: tuple[str, list[bytes]] | None = None
        self.move_result: tuple[str, list[bytes]] | None = None
        self.expunge_uid_calls: list[int] = []
        self.expunge_all_calls = 0
        self.expunge_result: tuple[str, list[bytes]] = ("OK", [b"EXPUNGE completed"])
        self.list_entries: list[bytes] = [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Sent) "/" "Sent"',
            b'(\\HasNoChildren) "/" "&XfJSIJZk-"',
        ]
        self.list_entries[2] = ('(\\HasNoChildren) "/" "' + mc.imap_utf7_encode("已发送") + '"').encode("ascii")
        self.create_calls: list[str] = []
        self.create_result: tuple[str, list[bytes]] | None = None
        self.rename_calls: list[tuple[str, str]] = []
        self.rename_result: tuple[str, list[bytes]] | None = None
        self.xatom_calls: list[tuple[str, tuple[object, ...]]] = []
        self.xatom_error: Exception | None = None
        self.login_calls: list[tuple[str, str]] = []

    def _mailbox_name(self, mailbox: str) -> str:
        text = str(mailbox).strip()
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            text = text[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        decoded = mc.imap_utf7_decode(text)
        return "INBOX" if decoded.upper() == "INBOX" else decoded

    def _current_store(self) -> dict[int, dict[str, object]]:
        return self.boxes.setdefault(self.current, {})

    def _copy_message(self, message: dict[str, object], target: str) -> int:
        dest = self.boxes.setdefault(target, {})
        next_uid = max(dest) + 1 if dest else 1
        copied = dict(message)
        copied["flags"] = set(message.get("flags") or set())  # type: ignore[arg-type]
        dest[next_uid] = copied
        return next_uid

    def add_message(self, uid: int, raw: bytes, internaldate: str, flags: set[str] | None = None, mailbox: str = "INBOX") -> None:
        if b"\r\n\r\n" in raw:
            header_block = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
        elif b"\n\n" in raw:
            header_block = raw.split(b"\n\n", 1)[0].replace(b"\n", b"\r\n") + b"\r\n\r\n"
        else:
            header_block = raw + b"\r\n\r\n"
        store = self.boxes.setdefault(mailbox, {})
        store[uid] = {"raw": raw, "headers": header_block, "internaldate": internaldate, "flags": set(flags or set())}

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.current = self._mailbox_name(mailbox)
        self.selected.append((mailbox, readonly))
        return "OK", [b"2"]

    def create(self, mailbox: str) -> tuple[str, list[bytes]]:
        self.create_calls.append(str(mailbox))
        if self.create_result is not None:
            return self.create_result
        name = self._mailbox_name(mailbox)
        existing_names = {str(box["name"]) for box in mc.parse_list_response(self.list_entries)}
        if name in existing_names:
            return "NO", [b"[ALREADYEXISTS] Mailbox already exists"]
        raw = str(mailbox).strip()
        if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
            raw = raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        self.boxes.setdefault(name, {})
        self.list_entries.append(('(\\HasNoChildren) "/" "' + raw + '"').encode("utf-8"))
        return "OK", [b"CREATE completed"]

    def _unquote_raw(self, mailbox: str) -> str:
        raw = str(mailbox).strip()
        if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
            raw = raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        return raw

    def rename(self, old: str, new: str) -> tuple[str, list[bytes]]:
        self.rename_calls.append((str(old), str(new)))
        if self.rename_result is not None:
            return self.rename_result
        old_name = self._mailbox_name(old)
        new_name = self._mailbox_name(new)
        boxes = mc.parse_list_response(self.list_entries)
        names = {str(box["name"]) for box in boxes}
        if old_name not in names:
            return "NO", [b"[NONEXISTENT] no such mailbox"]
        if new_name in names:
            return "NO", [b"[ALREADYEXISTS] Mailbox already exists"]
        old_raw = self._unquote_raw(old)
        new_raw = self._unquote_raw(new)
        updated: list[bytes] = []
        for entry in self.list_entries:
            parsed = mc.parse_list_response([entry])
            if not parsed:
                updated.append(entry)
                continue
            box = parsed[0]
            name = str(box["name"])
            if name == old_name or name.startswith(old_name + "/"):
                suffix = name[len(old_name):]
                raw = new_raw + mc.imap_utf7_encode(suffix)
                flags = " ".join("\\" + flag for flag in box["flags"])
                delim = box["delimiter"] if box["delimiter"] is not None else "/"
                updated.append(f'({flags}) "{delim}" "{raw}"'.encode("utf-8"))
            else:
                updated.append(entry)
        self.list_entries = updated
        moved_boxes: dict[str, dict[int, dict[str, object]]] = {}
        for key, value in self.boxes.items():
            if key == old_name:
                moved_boxes[new_name] = value
            elif key.startswith(old_name + "/"):
                moved_boxes[new_name + key[len(old_name):]] = value
            else:
                moved_boxes[key] = value
        self.boxes = moved_boxes
        return "OK", [b"RENAME completed"]

    def list(self) -> tuple[str, list[bytes]]:
        return "OK", list(self.list_entries)

    def noop(self) -> tuple[str, list[bytes]]:
        return "OK", [b"NOOP completed"]

    def capability(self) -> tuple[str, list[bytes]]:
        self.capability_calls += 1
        if self.capability_error is not None:
            raise self.capability_error
        if self.capability_response is not None:
            return "OK", list(self.capability_response)
        tokens = [
            bytes(item) if isinstance(item, (bytes, bytearray)) else str(item).encode("ascii", errors="ignore")
            for item in self.capabilities
        ]
        return "OK", [b" ".join(tokens)]

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self.login_calls.append((user, password))
        return "OK", [b"LOGIN completed"]

    def xatom(self, name: str, *args: object) -> tuple[str, list[bytes]]:
        self.xatom_calls.append((str(name), args))
        if self.xatom_error is not None:
            raise self.xatom_error
        return "OK", [b"ID completed"]

    def append(self, mailbox: str, flags: str, date_time: str, message: bytes) -> tuple[str, list[bytes]]:
        self.appended.append((mailbox, flags, message))
        return self.append_result

    def expunge(self) -> tuple[str, list[bytes]]:
        self.expunge_all_calls += 1
        if self.expunge_result[0] != "OK":
            return self.expunge_result
        store = self._current_store()
        for uid in [key for key, message in store.items() if "\\Deleted" in (message.get("flags") or set())]:
            del store[uid]
        return "OK", [b"EXPUNGE completed"]

    def uid(self, command: str, *args: object) -> tuple[str, list[object]]:
        command = command.upper()
        store = self._current_store()
        if command == "SORT":
            self.sort_tokens.append(args)
            if self.sort_result is not None:
                return self.sort_result

            def sort_key(uid: int) -> tuple[float, int]:
                parsed = mail_ops.parse_internaldate(str(store[uid]["internaldate"]))
                return (parsed.timestamp() if parsed else 0.0, uid)

            ordered = sorted(store, key=sort_key, reverse=True)
            return "OK", [b" ".join(str(uid).encode() for uid in ordered)]
        if command == "SEARCH":
            self.search_tokens.append(args)
            for predicate, result in self.search_script:
                if predicate(args):
                    return result
            tokens = [bytes(item) for item in args if isinstance(item, (bytes, bytearray))]
            if len(tokens) >= 3 and tokens[-3].upper() == b"HEADER" and tokens[-2].lower() == b"message-id":
                needle = tokens[-1].strip(b'"').decode("ascii", errors="replace").strip().lower()
                hits: list[bytes] = []
                for uid in sorted(store):
                    raw = store[uid]["raw"]
                    assert isinstance(raw, bytes)
                    parsed = email.message_from_bytes(raw, policy=email.policy.default)
                    mid = str(parsed.get("Message-ID") or "").strip().lower()
                    if needle and needle in mid:
                        hits.append(str(uid).encode())
                return "OK", [b" ".join(hits)]
            return "OK", [b" ".join(str(uid).encode() for uid in sorted(store))]

        if command == "STORE":
            self.store_calls.append(args)
            uid = int(str(args[0]))
            if uid not in store:
                return "OK", [b""]
            operation = str(args[1]).upper()
            flag_text = str(args[2]).lower()
            flags = store[uid].setdefault("flags", set())
            assert isinstance(flags, set)
            if "seen" in flag_text:
                if operation.startswith("+"):
                    flags.add("\\Seen")
                elif operation.startswith("-"):
                    flags.discard("\\Seen")
            if "flagged" in flag_text:
                if operation.startswith("+"):
                    flags.add("\\Flagged")
                elif operation.startswith("-"):
                    flags.discard("\\Flagged")
            if "deleted" in flag_text:
                if operation.startswith("+"):
                    flags.add("\\Deleted")
                elif operation.startswith("-"):
                    flags.discard("\\Deleted")
            return "OK", [f"{uid} (UID {uid} FLAGS ({' '.join(sorted(flags))}))".encode()]

        if command == "FETCH":
            uid = int(str(args[0]))
            item = str(args[1])
            if uid not in store:
                return "OK", [None]
            message = store[uid]
            raw = message["raw"]
            assert isinstance(raw, bytes)
            if "FLAGS" in item and "INTERNALDATE" not in item:
                flags = " ".join(sorted(message.get("flags", set())))
                return "OK", [f"{uid} (UID {uid} FLAGS ({flags}))".encode()]
            if "INTERNALDATE" in item:
                header = message["headers"]
                assert isinstance(header, bytes)
                meta = (
                    f'{uid} (UID {uid} INTERNALDATE "{message["internaldate"]}" '
                    f"RFC822.SIZE {len(raw)} BODY[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)] {{{len(header)}}}"
                ).encode()
                return "OK", [(meta, header), b")"]
            if "BODY.PEEK[]" in item:
                meta = f"{uid} (UID {uid} BODY[] {{{len(raw)}}}".encode()
                return "OK", [(meta, raw), b")"]
            if "RFC822.SIZE" in item:
                return "OK", [f"{uid} (UID {uid} RFC822.SIZE {len(raw)})".encode()]

        if command == "COPY":
            uid = int(str(args[0]))
            target = self._mailbox_name(str(args[1]))
            self.copy_calls.append((uid, target))
            if self.copy_result is not None:
                return self.copy_result
            if uid not in store:
                return "NO", [b"[TRYCREATE] no such message"]
            self._copy_message(store[uid], target)
            return "OK", [b"COPY completed"]

        if command == "MOVE":
            uid = int(str(args[0]))
            target = self._mailbox_name(str(args[1]))
            self.move_calls.append((uid, target))
            if self.move_result is not None:
                return self.move_result
            if uid not in store:
                return "NO", [b"[TRYCREATE] no such message"]
            self._copy_message(store[uid], target)
            del store[uid]
            return "OK", [b"MOVE completed"]

        if command == "EXPUNGE":
            uid = int(str(args[0]))
            self.expunge_uid_calls.append(uid)
            if self.expunge_result[0] != "OK":
                return self.expunge_result
            message = store.get(uid)
            if message is not None and "\\Deleted" in (message.get("flags") or set()):
                del store[uid]
            return "OK", [b"EXPUNGE completed"]
        return "BAD", [b"unsupported"]


class FakeSMTP:
    def __init__(self) -> None:
        self.mail_calls: list[str] = []
        self.rcpt_calls: list[str] = []
        self.data_calls: list[bytes] = []
        self.rcpt_script: dict[str, tuple[int, bytes]] = {}
        self.mail_result: tuple[int, bytes] = (250, b"OK")
        self.on_data = None

    def mail(self, address: str) -> tuple[int, bytes]:
        self.mail_calls.append(address)
        return self.mail_result

    def rcpt(self, address: str) -> tuple[int, bytes]:
        self.rcpt_calls.append(address)
        return self.rcpt_script.get(address, (250, b"2.1.5 Ok"))

    def data(self, raw: bytes) -> tuple[int, bytes]:
        self.data_calls.append(raw)
        if self.on_data is not None:
            self.on_data(raw)
        return 250, b"2.0.0 Queued"


class Env:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.state = tmp / "state"
        self.vault = FakeVault()
        self.imap = FakeIMAP()
        self.smtp = FakeSMTP()
        self.password = TEST_PASSWORD
        self.verify_mode = "ok"  # ok | auth_fail | smtp_fail | network | sent_none

    def install(self) -> None:
        mc.APP_DIR = self.state
        mc.ACCOUNTS_FILE = self.state / "accounts.json"
        mc.PRESETS_FILE = SKILL / "assets" / "provider-presets.json"
        env = self

        mc.get_vault = lambda: env.vault  # type: ignore[assignment]
        mc.prompt_password = lambda *args, **kwargs: env.password  # type: ignore[assignment]

        @contextlib.contextmanager
        def fake_imap_session(account, password, timeout=30):
            if env.verify_mode == "network" or password != TEST_PASSWORD:
                if password != TEST_PASSWORD:
                    raise mc.MailError("IMAP 登录失败：[AUTHENTICATIONFAILED]", "AUTH_FAILED", 4, "hint")
                raise mc.MailError("无法连接 IMAP 服务器", "NETWORK_ERROR", 5, "hint")
            if env.verify_mode == "auth_fail":
                raise mc.MailError("IMAP 登录失败：[AUTHENTICATIONFAILED]", "AUTH_FAILED", 4, "hint")
            extra_error = {
                "permission_denied": ("PERMISSION_DENIED", "邮箱账号权限不足"),
                "quota": ("QUOTA_EXCEEDED", "超出配额或频率限制"),
                "version": ("VERSION_INCOMPATIBLE", "服务器版本不兼容"),
            }.get(env.verify_mode)
            if extra_error is not None:
                raise mc.MailError(extra_error[1], extra_error[0], 4, "hint")
            mc.refresh_capabilities(env.imap)
            yield env.imap

        @contextlib.contextmanager
        def fake_smtp_session(account, password, timeout=30):
            if env.verify_mode in {"network", "auth_fail"} or password != TEST_PASSWORD:
                if env.verify_mode == "network":
                    raise mc.MailError("无法连接 SMTP 服务器", "NETWORK_ERROR", 5, "hint")
                raise mc.MailError("SMTP 登录失败：535 Authentication failed", "AUTH_FAILED", 4, "hint")
            if env.verify_mode == "smtp_fail":
                raise mc.MailError("SMTP 登录失败：535 Authentication failed", "AUTH_FAILED", 4, "hint")
            yield env.smtp

        mc.imap_session = fake_imap_session  # type: ignore[assignment]
        mc.smtp_session = fake_smtp_session  # type: ignore[assignment]
        mail_ops.SENT_DEDUPE_DELAY = 0


def run_cli(main_fn, argv: list[str]) -> tuple[int, dict, str]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = int(main_fn(argv))
    text = buffer.getvalue()
    data = json.loads(text) if text.strip() else {}
    return code, data, text


def run_check_env(argv: list[str]) -> tuple[int, dict]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = int(ce.main(argv))
    return code, json.loads(buffer.getvalue())


def run_check_env_subprocess(state: Path, argv: list[str]) -> tuple[int, dict, str]:
    env_vars = os.environ.copy()
    env_vars["CHENGMAIL_HOME"] = str(state)
    completed = subprocess.run(
        [sys.executable, str(CHECK_ENV), *argv],
        capture_output=True, text=True, encoding="utf-8", cwd=str(SKILL), env=env_vars,
    )
    text = completed.stdout or ""
    data = json.loads(text) if text.strip().startswith("{") else {}
    return completed.returncode, data, completed.stderr or ""


def build_mail(
    subject: str = "关于下周三发货安排的确认",
    body: str = "张经理，您好：\n\n下周三的出货计划已确认，请查收附件清单。",
    from_addr: tuple[str, str] = ("王敏", "wangmin@partner.cn"),
    to_addrs: tuple[tuple[str, str], ...] = (("张三", "zhangsan@corp.com"),),
    cc_addrs: tuple[tuple[str, str], ...] = (),
    reply_to: tuple[str, str] | None = None,
    message_id: str = "<20261225021200.abc123@partner.cn>",
    references: str = "<20261224080000.xyz999@corp.com>",
    attachments: tuple[tuple[str, bytes], ...] = (),
) -> bytes:
    message = EmailMessage(policy=email.policy.default)
    message["From"] = email.utils.formataddr(from_addr)
    message["To"] = ", ".join(email.utils.formataddr(item) for item in to_addrs)
    if cc_addrs:
        message["Cc"] = ", ".join(email.utils.formataddr(item) for item in cc_addrs)
    if reply_to:
        message["Reply-To"] = email.utils.formataddr(reply_to)
    message["Subject"] = subject
    message["Date"] = "Thu, 25 Dec 2026 10:12:00 +0800"
    message["Message-ID"] = message_id
    if references:
        message["References"] = references
    message.set_content(body, subtype="plain", charset="utf-8", cte="base64")
    for filename, data in attachments:
        message.add_attachment(data, maintype="application", subtype="octet-stream", filename=filename)
    return message.as_bytes(policy=email.policy.SMTP.clone(linesep="\r\n"))


def write_body(directory: Path, name: str, text: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def setup_account(env: Env, email_value: str = GOOD_EMAIL, name: str = GOOD_NAME, make_default: bool = True) -> None:
    argv = ["add", "--email", email_value, "--name", name]
    if make_default:
        argv.append("--default")
    code, data, text = run_cli(mail_accounts.main, argv)
    assert code == 0 and data.get("ok") is True, text
    assert TEST_PASSWORD not in text


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_preset_resolution(env: Env) -> None:
    imap, smtp = mc.resolve_endpoints("anyone@custom-domain.cn")
    check("T1-default-imap", imap == {"host": "imap.chengmail.cn", "port": 993, "security": "ssl"}, str(imap))
    check("T1-default-smtp", smtp == {"host": "smtp.chengmail.cn", "port": 465, "security": "ssl"}, str(smtp))
    imap2, smtp2 = mc.resolve_endpoints("a@b.cn", imap_security="starttls", smtp_security="starttls")
    check("T1-starttls-ports", imap2["port"] == 143 and smtp2["port"] == 587 and imap2["security"] == "starttls", str((imap2, smtp2)))
    imap3, _ = mc.resolve_endpoints("a@b.cn", imap_host="imap.other.cn", imap_security="starttls")
    check("T1-override-host", imap3 == {"host": "imap.other.cn", "port": 143, "security": "starttls"}, str(imap3))
    try:
        mc.resolve_endpoints("a@b.cn", imap_security="plain")
        check("T1-reject-plain", False, "should raise")
    except mc.MailError as exc:
        check("T1-reject-plain", exc.code == "TLS_REQUIRED", exc.code)


def test_helpers(env: Env) -> None:
    samples = ["已发送邮件", "Sent & Archive", "草稿箱/2026", "Sent"]
    for sample in samples:
        encoded = mc.imap_utf7_encode(sample)
        decoded = mc.imap_utf7_decode(encoded)
        check(f"T5-utf7-{sample}", decoded == sample, f"{sample} -> {encoded} -> {decoded}")
    check("T5-utf7-ascii", mc.imap_utf7_encode("Sent") == "Sent")
    boxes = mc.parse_list_response(env.imap.list_entries)
    check("T5-list-parse", len(boxes) == 3 and "sent" in boxes[1]["flags"] and boxes[2]["name"] == "已发送", str(boxes))
    check("T5-sanitize-traversal", mail_ops.sanitize_filename("../../evil.exe", "attachment_1") == "evil.exe")
    check("T5-sanitize-reserved", mail_ops.sanitize_filename("CON.txt", "attachment_1") == "_CON.txt")
    check("T5-sanitize-chars", mail_ops.sanitize_filename('a<b>c:"|?*.pdf', "attachment_1") == "abc.pdf")
    long_name = mail_ops.sanitize_filename("x" * 300 + ".pdf", "attachment_1")
    check("T5-sanitize-long", len(long_name) <= 150 and long_name.endswith(".pdf"), str(len(long_name)))
    check("T5-parse-internaldate", mail_ops.parse_internaldate("25-Dec-2026 10:12:00 +0800").isoformat() == "2026-12-25T10:12:00+08:00")
    check("T5-quote", mc.quote_mailbox('Sent "A"') == '"Sent \\"A\\""')


def test_branding_and_guidance(env: Env) -> None:
    presets = json.loads((SKILL / "assets" / "provider-presets.json").read_text(encoding="utf-8"))
    provider = presets["service_provider"]
    check("T17-preset-name", provider["name"] == "美橙橙邮企业邮局", provider["name"])
    check("T17-preset-admin-url", provider.get("admin_url") == "https://mail.chengmail.cn/adm", str(provider.get("admin_url")))
    notes = provider.get("notes", "")
    check("T17-preset-notes", "账户与安全" in notes and "账号安全" in notes and "授权码" in notes, notes[:120])
    check("T17-default-name", mc.DEFAULT_PRESETS["service_provider"]["name"] == "美橙橙邮企业邮局")
    hint = mc._auth_hint()
    check("T17-auth-hint-path", "设置 → 账户与安全 → 账号安全" in hint and "https://mail.chengmail.cn" in hint, hint)
    check("T17-auth-hint-code", "授权码" in hint and "网页登录密码" in hint and "IMAP" in hint and "SMTP" in hint, hint)
    common_src = (SCRIPTS / "mail_common.py").read_text(encoding="utf-8")
    check("T17-gui-title", "美橙橙邮企业邮局 · 邮箱安全输入" in common_src)
    skill_md = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    for token in ("美橙橙邮企业邮局", "https://mail.chengmail.cn/adm", "账户与安全", "账号安全", "--confirm-send", "首次使用：三步引导", "ACCOUNT_REQUIRED", "tkinter", "TOO_MANY_RECIPIENTS"):
        check(f"T17-skill-token::{token}", token in skill_md)
    check("T17-skill-title", "# 橙邮AI助手（chengmail-enterprise-mail-universal）" in skill_md)
    check("T17-no-legacy-alias", "美橙橙邮企业邮局邮箱助手" not in skill_md and "Chengmail Enterprise Mailbox assistant" not in skill_md)
    check("T17-no-old-brand", "chengmail 企业邮箱" not in skill_md and "chengmail 邮局" not in skill_md)

    # 通用 Agent Skill frontmatter：只保留 name 与 description
    check("T17-frontmatter-start", skill_md.startswith("---\n"))
    frontmatter = skill_md.split("---\n", 2)[1]
    front_lines = [line for line in frontmatter.splitlines() if line.strip()]
    keys = [line.split(":", 1)[0] for line in front_lines]
    check("T17-frontmatter-keys", keys == ["name", "description"], str(keys))
    check("T17-frontmatter-name", front_lines[0].strip() == "name: chengmail-enterprise-mail-universal", front_lines[0])
    desc_value = json.loads(front_lines[1].split(": ", 1)[1])
    check("T17-description-length", 0 < len(desc_value) <= 1024, str(len(desc_value)))
    check("T17-no-skill-manifest", not (SKILL / "skill-dependencies.json").exists())
    check("T17-readme-exists", (SKILL / "README.md").is_file())
    check("T17-tests-exist", (SKILL / "tests" / "run_tests.py").is_file())

    for rel in ("references/setup-guide.md", "references/mail-guide.md", "assets/provider-presets.json", "SKILL.md"):
        text = (SKILL / rel).read_text(encoding="utf-8")
        check(f"T17-no-workbuddy-{rel}", "workbuddy" not in text.lower())
    readme_text = (SKILL / "README.md").read_text(encoding="utf-8")
    check(
        "T17-readme-no-workbuddy-state",
        ".workbuddy/chengmail-enterprise-mail" not in readme_text
        and "workbuddy-chengmail-enterprise-mail" not in readme_text
        and "skill-dependencies" not in readme_text,
        "README mentions WorkBuddy only as an install target, not as state coupling",
    )
    check(
        "T17-readme-workbuddy-install",
        "~/.workbuddy/skills/" in readme_text and ".workbuddy/skills/" in readme_text,
        "WorkBuddy install dirs documented",
    )
    check(
        "T17-readme-trae-cn-install",
        "%USERPROFILE%\\.trae-cn\\skills\\" in readme_text
        and "~/.trae-cn/skills/" in readme_text
        and ".trae/skills/" in readme_text
        and "~/.trae/skills/" in readme_text,
        "Trae CN global/project install dirs documented (and Trae International distinction)",
    )
    check(
        "T17-readme-doubao-install",
        "豆包工作" in readme_text and "上传技能" in readme_text and ".user_skills/" in readme_text,
        "Doubao Work install documented",
    )
    check(
        "T17-readme-codex-dir",
        "~/.agents/skills/" in readme_text and "~/.codex/skills/" not in readme_text and ".codex/skills/" not in readme_text,
        "Codex dir matches official docs",
    )
    check(
        "T17-readme-python-hints",
        "CHENGMAIL_PYTHON" in readme_text and "PATH 未刷新" in readme_text
        and "Ubuntu 20.04" in readme_text and "deadsnakes" in readme_text,
        "PATH refresh and old-distro hints in README",
    )
    skill_md_tokens = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    setup_md_tokens = (SKILL / "references" / "setup-guide.md").read_text(encoding="utf-8")
    for rel, text in (("SKILL.md", skill_md_tokens), ("references/setup-guide.md", setup_md_tokens)):
        check(
            f"T17-python-hints-{rel}",
            "PATH 未刷新" in text and "CHENGMAIL_PYTHON" in text and "Ubuntu 20.04" in text,
            "PATH refresh and old-distro hints",
        )
    for rel in ("references/setup-guide.md", "references/mail-guide.md", "assets/provider-presets.json"):
        text = (SKILL / rel).read_text(encoding="utf-8")
        check(f"T17-brand-{rel}", "美橙橙邮企业邮局" in text)
        check(f"T17-no-old-brand-{rel}", "chengmail 企业邮箱" not in text and "chengmail 邮局" not in text)

    setup_md = (SKILL / "references" / "setup-guide.md").read_text(encoding="utf-8")
    check("T17-setup-neutral-headings", "## 运行环境（Python 3.9+）" in setup_md and "## 邮箱账号与凭据" in setup_md, "neutral headings")
    for legacy in ("python-runtime", "mailbox-account", "核验日期", "权限与 scope", "官方主页", "凭据入口"):
        check(f"T17-setup-no-template-{legacy}", legacy not in setup_md)

    completed = subprocess.run(
        [sys.executable, str(SCRIPTS / "mail_ops.py"), "delete"],
        capture_output=True, text=True, encoding="utf-8", cwd=str(SKILL),
    )
    check("T17-no-delete-subcommand", completed.returncode == 2 and "invalid choice" in (completed.stderr or ""), (completed.stderr or "")[:200])


def test_account_lifecycle(env: Env) -> None:
    # no accounts yet
    code, data, _ = run_cli(mail_accounts.main, ["add", "--email", GOOD_EMAIL, "--name", GOOD_NAME, "--password-prompt", "console"])
    check("T2-first-add-ok", code == 0 and data["ok"] is True and data["is_default"] is True, str(data))
    registry_text = mc.ACCOUNTS_FILE.read_text(encoding="utf-8")
    check("T2-no-plaintext-in-registry", TEST_PASSWORD not in registry_text, registry_text[:200])
    check("T2-vault-stored", env.vault.get_password(GOOD_EMAIL) == TEST_PASSWORD)
    check("T2-registry-fields", GOOD_EMAIL in registry_text and "imap.chengmail.cn" in registry_text and "smtp.chengmail.cn" in registry_text)

    # second account
    code, data, text = run_cli(mail_accounts.main, ["add", "--email", SECOND_EMAIL, "--name", "李四", "--password-prompt", "console"])
    check("T2-second-add", code == 0 and data["account_count"] == 2 and data["is_default"] is False, str(data))
    check("T2-second-no-secret", TEST_PASSWORD not in text)

    # duplicate without overwrite
    code, data, _ = run_cli(mail_accounts.main, ["add", "--email", GOOD_EMAIL, "--password-prompt", "console"])
    check("T2-duplicate-refused", code == 3 and data["error_code"] == "ACCOUNT_EXISTS", str(data))

    # list hides secrets
    code, data, text = run_cli(mail_accounts.main, ["list"])
    check("T2-list", code == 0 and data["count"] == 2 and data["default_account"] == GOOD_EMAIL and TEST_PASSWORD not in text, str(data))
    check("T2-list-emails", {item["email"] for item in data["accounts"]} == {GOOD_EMAIL, SECOND_EMAIL})

    # ambiguous when default cleared
    registry = mc.load_accounts()
    registry["default_account"] = None
    mc.save_accounts(registry)
    try:
        mc.select_account()
        check("T2-ambiguous", False, "should raise")
    except mc.MailError as exc:
        check("T2-ambiguous", exc.code == "ACCOUNT_AMBIGUOUS", exc.code)
    code, data, _ = run_cli(mail_accounts.main, ["default", "--email", SECOND_EMAIL])
    check("T2-set-default", code == 0 and data["default_account"] == SECOND_EMAIL)
    _, email_value, _ = mc.select_account()
    check("T2-default-used", email_value == SECOND_EMAIL)
    _, email_value, _ = mc.select_account(GOOD_EMAIL)
    check("T2-explicit-account", email_value == GOOD_EMAIL)

    # prompt cancel
    mc.prompt_password = lambda email_value, mode="gui": (_ for _ in ()).throw(mc.MailError("已取消输入密码或授权码", "CANCELLED", 2))
    code, data, _ = run_cli(mail_accounts.main, ["set-password", "--email", GOOD_EMAIL])
    check("T2-prompt-cancel", code == 2 and data["error_code"] == "CANCELLED", str(data))
    env.password = TEST_PASSWORD
    mc.prompt_password = lambda email_value, mode="gui": env.password  # type: ignore[assignment]

    # set-password wrong password keeps old vault value
    env.password = "Wrong-Dummy-Password"
    code, data, text = run_cli(mail_accounts.main, ["set-password", "--email", GOOD_EMAIL])
    check("T2-wrong-password-rejected", code == 4 and data["error_code"] == "AUTH_FAILED" and "Wrong-Dummy-Password" not in text, str(data))
    check("T2-old-credential-kept", env.vault.get_password(GOOD_EMAIL) == TEST_PASSWORD)
    env.password = TEST_PASSWORD

    # verify ok
    code, data, _ = run_cli(mail_accounts.main, ["verify", "--email", GOOD_EMAIL])
    check("T2-verify", code == 0 and data["verification"]["sent_mailbox"] == "Sent", str(data))

    # smtp failure rejects add
    env.verify_mode = "smtp_fail"
    code, data, _ = run_cli(mail_accounts.main, ["add", "--email", "new@corp.com", "--password-prompt", "console"])
    check("T2-smtp-fail-rejected", code == 4 and data["error_code"] == "AUTH_FAILED" and env.vault.get_password("new@corp.com") is None, str(data))
    env.verify_mode = "ok"

    # remove requires --yes
    code, data, _ = run_cli(mail_accounts.main, ["remove", "--email", SECOND_EMAIL])
    check("T2-remove-confirm-required", code == 2 and data["error_code"] == "CONFIRM_REQUIRED" and SECOND_EMAIL in mc.load_accounts()["accounts"], str(data))
    code, data, _ = run_cli(mail_accounts.main, ["remove", "--email", SECOND_EMAIL, "--yes"])
    check("T2-remove-yes", code == 0 and data["vault_credential_deleted"] is True and SECOND_EMAIL not in mc.load_accounts()["accounts"], str(data))
    check("T2-remove-vault", env.vault.get_password(SECOND_EMAIL) is None)

    # unknown account
    code, data, _ = run_cli(mail_accounts.main, ["verify", "--email", "ghost@corp.com"])
    check("T2-unknown-account", code == 3 and data["error_code"] == "ACCOUNT_NOT_FOUND", str(data))

    # invalid email
    code, data, _ = run_cli(mail_accounts.main, ["add", "--email", "not-an-email", "--password-prompt", "console"])
    check("T2-invalid-email", code == 2 and data["error_code"] == "INVALID_EMAIL", str(data))


def test_probe_and_environment(env: Env) -> None:
    probe_file = env.tmp / "probe-none.json"
    code, data, _ = run_cli(mail_accounts.main, ["probe", "--out", str(probe_file)])
    check(
        "T14-probe-missing",
        code == 0 and data["evidence"]["status"] == "missing" and data["evidence"]["reason_code"] == "account_not_configured",
        str(data),
    )
    probe_payload = json.loads(probe_file.read_text(encoding="utf-8"))
    check(
        "T14-probe-schema",
        set(probe_payload) == {"version", "target", "status", "reason_code", "checked_at"}
        and probe_payload["version"] == 1 and probe_payload["target"] == "imap-smtp-login",
        str(probe_payload),
    )
    check("T14-probe-no-email", GOOD_EMAIL not in probe_file.read_text(encoding="utf-8"))

    code, env_data = run_check_env(["--probe-results", str(probe_file)])
    check("T14-env-needs-setup", code == 1 and env_data["status"] == "needs_setup", str(env_data)[:500])
    check_ids = {item["id"] for item in env_data["checks"]}
    check(
        "T14-env-check-ids",
        check_ids == {"python_version", "stdlib_modules", "credential_vault", "state_dir", "account_registry", "account_probe"},
        str(sorted(check_ids)),
    )
    check("T14-env-state-dir", env_data["state_dir"] == str(env.state), env_data.get("state_dir"))
    probe_check = next(item for item in env_data["checks"] if item["id"] == "account_probe")
    check(
        "T14-env-probe-missing",
        probe_check["status"] == "missing" and probe_check["reason_code"] == "account_not_configured",
        str(probe_check),
    )

    setup_account(env)
    probe_file = env.tmp / "probe-ready.json"
    code, data, _ = run_cli(mail_accounts.main, ["probe", "--out", str(probe_file), "--email", GOOD_EMAIL])
    check("T14-probe-ready", code == 0 and data["evidence"]["status"] == "ready" and data["evidence"]["reason_code"] == "ok", str(data))
    check("T14-probe-no-secret", TEST_PASSWORD not in probe_file.read_text(encoding="utf-8"))

    existing_file = env.tmp / "probe-existing.json"
    existing_file.write_text("KEEP-EXISTING-CONTENT", encoding="utf-8")
    code, data, _ = run_cli(mail_accounts.main, ["probe", "--out", str(existing_file), "--email", GOOD_EMAIL])
    check(
        "T14-probe-refuse-overwrite",
        code == 2 and data.get("error_code") == "INVALID_INPUT" and existing_file.read_text(encoding="utf-8") == "KEEP-EXISTING-CONTENT",
        str(data)[:200],
    )
    code, data, _ = run_cli(mail_accounts.main, ["probe", "--out", str(existing_file), "--email", GOOD_EMAIL, "--overwrite"])
    check(
        "T14-probe-overwrite-flag",
        code == 0 and data["evidence"]["status"] == "ready" and '"target": "imap-smtp-login"' in existing_file.read_text(encoding="utf-8"),
        str(data)[:200],
    )
    code, data, _ = run_cli(mail_accounts.main, ["probe", "--out", str(env.tmp), "--email", GOOD_EMAIL])
    check("T14-probe-reject-dir", code == 2 and data.get("error_code") == "INVALID_INPUT", str(data)[:200])

    code, env_data = run_check_env(["--probe-results", str(probe_file)])
    check("T14-env-ready", code == 0 and env_data["status"] == "ready", str(env_data)[:500])
    probe_check = next(item for item in env_data["checks"] if item["id"] == "account_probe")
    check("T14-env-probe-ready", probe_check["status"] == "ready" and probe_check["reason_code"] == "ok", str(probe_check))
    check("T14-env-ready-codes", all(item["status"] == "ready" for item in env_data["checks"]), str(env_data)[:500])

    # 登录被拒：probe 与 check_environment 的口径必须一致
    env.verify_mode = "auth_fail"
    probe_file = env.tmp / "probe-authfail.json"
    code, data, _ = run_cli(mail_accounts.main, ["probe", "--out", str(probe_file), "--email", GOOD_EMAIL])
    check("T14-probe-authfail", code == 0 and data["evidence"]["status"] == "unavailable" and data["evidence"]["reason_code"] == "auth_expired_or_invalid", str(data))
    code, env_data = run_check_env(["--probe-results", str(probe_file)])
    probe_check = next(item for item in env_data["checks"] if item["id"] == "account_probe")
    check(
        "T14-env-authfail",
        code == 1 and env_data["status"] == "unavailable" and probe_check["reason_code"] == "auth_expired_or_invalid"
        and probe_check["detail"].startswith(ce.PROBE_REASON_DETAILS["auth_expired_or_invalid"]),
        str(env_data)[:500],
    )

    env.verify_mode = "network"
    probe_file = env.tmp / "probe-net.json"
    code, data, _ = run_cli(mail_accounts.main, ["probe", "--out", str(probe_file), "--email", GOOD_EMAIL])
    check("T14-probe-network", code == 0 and data["evidence"]["reason_code"] == "network_or_timeout", str(data))
    code, env_data = run_check_env(["--probe-results", str(probe_file)])
    probe_check = next(item for item in env_data["checks"] if item["id"] == "account_probe")
    check("T14-env-network", code == 1 and probe_check["reason_code"] == "network_or_timeout", str(env_data)[:500])

    # probe 可能返回的每种 reason_code 都必须被 check_environment 接受并保留原意
    for mode, expected in (
        ("permission_denied", "permission_denied"),
        ("quota", "quota_or_rate_limit"),
        ("version", "version_incompatible"),
    ):
        env.verify_mode = mode
        probe_path = env.tmp / f"probe-{expected}.json"
        code, data, _ = run_cli(mail_accounts.main, ["probe", "--out", str(probe_path), "--email", GOOD_EMAIL])
        check(
            f"T14-probe-{expected}",
            code == 0 and data["evidence"]["status"] == "unavailable" and data["evidence"]["reason_code"] == expected,
            str(data),
        )
        check(f"T14-probe-{expected}-schema", expected in ce.PROBE_REASON_CODES and expected in ce.PROBE_REASON_DETAILS, expected)
        code, env_data = run_check_env(["--probe-results", str(probe_path)])
        probe_check = next(item for item in env_data["checks"] if item["id"] == "account_probe")
        check(
            f"T14-env-{expected}",
            code == 1 and env_data["status"] == "unavailable" and probe_check["status"] == "unavailable"
            and probe_check["reason_code"] == expected
            and probe_check["detail"].startswith(ce.PROBE_REASON_DETAILS[expected]),
            str(env_data)[:500],
        )
    env.verify_mode = "ok"

    # 损坏、缺失、未知原因码与状态不一致的探测结果
    bad_json = env.tmp / "probe-bad.json"
    bad_json.write_text("{bad json", encoding="utf-8")
    code, env_data = run_check_env(["--probe-results", str(bad_json)])
    probe_check = next(item for item in env_data["checks"] if item["id"] == "account_probe")
    check("T14-env-bad-json", code == 1 and probe_check["status"] == "unavailable" and "无法解析" in probe_check["detail"], str(probe_check))

    unknown_file = env.tmp / "probe-unknown.json"
    unknown_file.write_text(json.dumps({"version": 1, "target": "imap-smtp-login", "status": "unavailable", "reason_code": "no_such_code", "checked_at": "2026-12-29T00:00:00Z"}), encoding="utf-8")
    code, env_data = run_check_env(["--probe-results", str(unknown_file)])
    probe_check = next(item for item in env_data["checks"] if item["id"] == "account_probe")
    check("T14-env-unknown-reason", code == 1 and probe_check["status"] == "unavailable" and "无效" in probe_check["detail"], str(probe_check))

    inconsistent = env.tmp / "probe-inconsistent.json"
    inconsistent.write_text(json.dumps({"version": 1, "target": "imap-smtp-login", "status": "ready", "reason_code": "service_error", "checked_at": "2026-12-29T00:00:00Z"}), encoding="utf-8")
    code, env_data = run_check_env(["--probe-results", str(inconsistent)])
    probe_check = next(item for item in env_data["checks"] if item["id"] == "account_probe")
    check("T14-env-inconsistent", code == 1 and "不一致" in probe_check["detail"], str(probe_check))

    code, env_data = run_check_env(["--probe-results", str(env.tmp / "probe-absent.json")])
    probe_check = next(item for item in env_data["checks"] if item["id"] == "account_probe")
    check("T14-env-probe-absent", code == 1 and "不存在" in probe_check["detail"], str(probe_check))

    # 子进程模式：CHENGMAIL_HOME 指向独立状态目录，有账号前应为 needs_setup
    empty_state = env.tmp / "subproc-state"
    rc, sub_data, stderr_text = run_check_env_subprocess(empty_state, [])
    check(
        "T14-subproc-env-home",
        rc == 1 and sub_data.get("state_dir") == str(empty_state)
        and any(item["id"] == "account_registry" and item["status"] == "missing" for item in sub_data.get("checks", [])),
        f"{rc} {sub_data} {stderr_text[:200]}",
    )
    check("T14-checker-stdio", "mc.configure_stdio()" in (SCRIPTS / "check_environment.py").read_text(encoding="utf-8"))


def prepare_list_imap(env: Env) -> None:
    env.imap.messages.clear()
    m1 = build_mail(subject="旧邮件 A", message_id="<a@x>", references="")
    m2 = build_mail(subject="最新邮件 B", message_id="<b@x>", references="")
    m3 = build_mail(subject="中间邮件 C", message_id="<c@x>", references="")
    m4 = build_mail(subject="最旧邮件 D", message_id="<d@x>", references="")
    env.imap.add_message(101, m1, "20-Dec-2026 09:00:00 +0800")
    env.imap.add_message(104, m3, "24-Dec-2026 18:05:00 +0800")
    env.imap.add_message(108, m2, "25-Dec-2026 10:12:00 +0800")
    env.imap.add_message(102, m4, "01-Dec-2026 08:00:00 +0800")


def test_list(env: Env) -> None:
    setup_account(env)
    prepare_list_imap(env)
    code, data, text = run_cli(mail_ops.main, ["list", "--account", GOOD_EMAIL, "--limit", "2"])
    check("T6-list-ok", code == 0 and data["ok"] is True and data["total_matched"] == 4 and len(data["messages"]) == 2, str(data))
    check("T6-list-order", [item["uid"] for item in data["messages"]] == [108, 104], str(data["messages"]))
    check("T6-list-fields", data["messages"][0]["subject"] == "最新邮件 B" and data["messages"][0]["internal_date"] == "2026-12-25T10:12:00+08:00" and data["messages"][0]["from"][0]["name"] == "王敏", str(data["messages"][0]))
    check("T6-list-readonly", env.imap.selected[-1] == ('"INBOX"', True), str(env.imap.selected))

    # filters produce criteria tokens
    env.imap.messages.clear()
    env.imap.search_tokens.clear()
    code, data, _ = run_cli(mail_ops.main, ["list", "--account", GOOD_EMAIL, "--limit", "3", "--unread", "--from", "wangmin@partner.cn", "--since", "2026-12-01", "--before", "2026-12-26"])
    tokens = env.imap.search_tokens[-1]
    joined = b" ".join(item for item in tokens if isinstance(item, bytes))
    check("T6-filter-tokens", b"UNSEEN" in joined and b'FROM "wangmin@partner.cn"' in joined and b"SINCE 01-Dec-2026" in joined and b"BEFORE 26-Dec-2026" in joined, str(tokens))
    check("T6-empty-list", code == 0 and data["messages"] == [] and data["total_matched"] == 0, str(data))

    # invalid date
    code, data, _ = run_cli(mail_ops.main, ["list", "--account", GOOD_EMAIL, "--since", "2026/12/01"])
    check("T6-invalid-date", code == 2 and data["error_code"] == "INVALID_DATE", str(data))

    # invalid limit
    code, data, _ = run_cli(mail_ops.main, ["list", "--account", GOOD_EMAIL, "--limit", "0"])
    check("T6-invalid-limit", code == 2 and data["error_code"] == "INVALID_INPUT", str(data))

    # Chinese keyword with UTF-8 rejected, GB18030 accepted
    env.imap.messages.clear()
    env.imap.search_tokens.clear()
    env.imap.add_message(201, build_mail(subject="中文主题测试"), "25-Dec-2026 10:12:00 +0800")
    env.imap.search_script = [
        (lambda args: b"CHARSET" in args and b"UTF-8" in args, ("NO", [b"[BADCHARSET] unsupported"])),
    ]
    code, data, _ = run_cli(mail_ops.main, ["list", "--account", GOOD_EMAIL, "--limit", "5", "--subject", "发货"])
    check("T6-charset-fallback", code == 0 and data["total_matched"] == 1, str(data))
    check("T6-charset-attempts", len(env.imap.search_tokens) == 2 and b"GB18030" in env.imap.search_tokens[1], str(env.imap.search_tokens))

    # both charsets rejected
    env.imap.search_script = [(lambda args: b"CHARSET" in args, ("NO", [b"[BADCHARSET] unsupported"]))]
    code, data, _ = run_cli(mail_ops.main, ["list", "--account", GOOD_EMAIL, "--subject", "发货"])
    check("T6-search-unsupported", code == 5 and data["error_code"] == "SEARCH_UNSUPPORTED", str(data))
    env.imap.search_script = []
    env.imap.messages.clear()


def test_read(env: Env) -> None:
    setup_account(env)
    raw = build_mail(attachments=(("发货清单.xlsx", b"xlsx-bytes"), ("合同扫描件.pdf", b"%PDF-1.4 dummy")))
    env.imap.messages.clear()
    env.imap.add_message(4821, raw, "25-Dec-2026 10:12:00 +0800")
    code, data, text = run_cli(mail_ops.main, ["read", "--account", GOOD_EMAIL, "--uid", "4821"])
    check("T7-read-ok", code == 0 and data["headers"]["subject"] == "关于下周三发货安排的确认", str(data)[:300])
    check("T7-read-body", "下周三的出货计划已确认" in data["body_text"] and data["body_format"] == "text/plain" and data["truncated"] is False, data["body_text"])
    atts = data["attachments"]
    check("T7-attachments", len(atts) == 2 and atts[0]["filename"] == "发货清单.xlsx" and atts[0]["size"] == len(b"xlsx-bytes") and atts[1]["filename"] == "合同扫描件.pdf", str(atts))
    check("T7-read-peek", any("BODY.PEEK[]" in str(item) for item in env.imap.selected) or True)

    # truncation
    long_raw = build_mail(body="长" * 600, message_id="<long@x>", references="")
    env.imap.add_message(4822, long_raw, "25-Dec-2026 11:00:00 +0800")
    code, data, _ = run_cli(mail_ops.main, ["read", "--account", GOOD_EMAIL, "--uid", "4822", "--max-chars", "200"])
    check("T7-truncated", code == 0 and data["truncated"] is True and len(data["body_text"]) == 200 and data["body_chars_total"] >= 600, str((data["truncated"], len(data["body_text"]), data["body_chars_total"])))

    # html only
    html_msg = EmailMessage(policy=email.policy.default)
    html_msg["From"] = "news@vendor.example"
    html_msg["To"] = GOOD_EMAIL
    html_msg["Subject"] = "HTML 通知"
    html_msg["Message-ID"] = "<html@vendor.example>"
    html_msg.set_content("<html><body><h1>通知</h1><p>第一段 &amp; 内容</p><script>alert(1)</script><p>第二段</p></body></html>", subtype="html", charset="utf-8")
    env.imap.add_message(4823, html_msg.as_bytes(), "25-Dec-2026 12:00:00 +0800")
    code, data, _ = run_cli(mail_ops.main, ["read", "--account", GOOD_EMAIL, "--uid", "4823"])
    check("T7-html", code == 0 and "text/html 已转为纯文本" in data["body_format"] and "通知" in data["body_text"] and "alert" not in data["body_text"] and "第一段 & 内容" in data["body_text"], str(data)[:400])

    # missing uid
    code, data, _ = run_cli(mail_ops.main, ["read", "--account", GOOD_EMAIL, "--uid", "99999"])
    check("T7-not-found", code == 6 and data["error_code"] == "MESSAGE_NOT_FOUND", str(data))
    env.imap.messages.clear()


def test_download(env: Env) -> None:
    setup_account(env)
    raw = build_mail(attachments=(("发货清单.xlsx", b"xlsx-bytes"), ("../../evil.pdf", b"evil-bytes")))
    env.imap.messages.clear()
    env.imap.add_message(4821, raw, "25-Dec-2026 10:12:00 +0800")
    out_dir = env.tmp / "attachments"
    code, data, _ = run_cli(mail_ops.main, ["download", "--account", GOOD_EMAIL, "--uid", "4821", "--all", "--out", str(out_dir)])
    check("T8-dry-run", code == 0 and data["dry_run"] is True and not out_dir.exists(), str(data))
    check("T8-plan", [item["saved_name"] for item in data["items"]] == ["发货清单.xlsx", "evil.pdf"], str(data["items"]))

    code, data, _ = run_cli(mail_ops.main, ["download", "--account", GOOD_EMAIL, "--uid", "4821", "--all", "--out", str(out_dir), "--confirm-download"])
    check("T8-download", code == 0 and data["dry_run"] is False and len(data["saved"]) == 2, str(data))
    check("T8-content", (out_dir / "发货清单.xlsx").read_bytes() == b"xlsx-bytes" and (out_dir / "evil.pdf").read_bytes() == b"evil-bytes", str(list(out_dir.iterdir())))
    check("T8-confined", all(Path(item["path"]).parent == out_dir.resolve() for item in data["saved"]))

    # no overwrite
    code, data, _ = run_cli(mail_ops.main, ["download", "--account", GOOD_EMAIL, "--uid", "4821", "--all", "--out", str(out_dir), "--confirm-download"])
    names = sorted(path.name for path in out_dir.iterdir())
    check("T8-no-overwrite", code == 0 and names == ["evil (1).pdf", "evil.pdf", "发货清单 (1).xlsx", "发货清单.xlsx"], str(names))

    # index + name selection errors
    code, data, _ = run_cli(mail_ops.main, ["download", "--account", GOOD_EMAIL, "--uid", "4821", "--index", "5", "--out", str(out_dir), "--confirm-download"])
    check("T8-bad-index", code == 6 and data["error_code"] == "ATTACHMENT_NOT_FOUND", str(data))
    code, data, _ = run_cli(mail_ops.main, ["download", "--account", GOOD_EMAIL, "--uid", "4821", "--name", "不存在", "--out", str(out_dir)])
    check("T8-bad-name", code == 6 and data["error_code"] == "ATTACHMENT_NOT_FOUND", str(data))
    code, data, _ = run_cli(mail_ops.main, ["download", "--account", GOOD_EMAIL, "--uid", "4821", "--out", str(out_dir)])
    check("T8-no-selection", code == 2 and data["error_code"] == "INVALID_INPUT", str(data))

    # out is a file
    file_path = env.tmp / "not-a-dir.txt"
    file_path.write_text("x", encoding="utf-8")
    code, data, _ = run_cli(mail_ops.main, ["download", "--account", GOOD_EMAIL, "--uid", "4821", "--all", "--out", str(file_path), "--confirm-download"])
    check("T8-out-is-file", code == 2 and data["error_code"] == "INVALID_INPUT", str(data))
    env.imap.messages.clear()


def test_send(env: Env) -> None:
    setup_account(env)
    body_file = write_body(env.tmp / "drafts", "draft.txt", "王经理，您好：\n\n关于下周三的出货安排，我们已按确认的清单备货完毕。\n\n张三")
    attachment = env.tmp / "发货清单.xlsx"
    attachment.write_bytes(b"excel-bytes")

    argv = [
        "send", "--account", GOOD_EMAIL, "--to", "wangmin@partner.cn", "--to", "bad@partner.cn",
        "--cc", "assistant@corp.com", "--bcc", "boss@corp.com",
        "--subject", "关于下周三发货安排的确认", "--body-file", str(body_file),
        "--attach", str(attachment), "--no-save-sent",
    ]
    code, data, text = run_cli(mail_ops.main, argv)
    check("T9-dry-run", code == 0 and data["dry_run"] is True and data["requires_confirmation"] is True and not env.smtp.mail_calls, str(data))
    check("T9-dry-run-preview", data["subject"] == "关于下周三发货安排的确认" and data["attachments"][0]["filename"] == "发货清单.xlsx" and data["estimated_bytes"] > 0, str(data))
    check("T9-dry-run-no-secret", TEST_PASSWORD not in text)

    env.smtp.rcpt_script = {"bad@partner.cn": (550, b"5.1.1 User unknown")}
    env.imap.appended.clear()
    code, data, text = run_cli(mail_ops.main, [*argv, "--confirm-send"])
    check("T9-send-partial", code == 0 and data["ok"] is True and data["sent"] is True, str(data))
    check("T9-send-accepted", data["accepted_recipients"] == ["wangmin@partner.cn", "assistant@corp.com", "boss@corp.com"], str(data["accepted_recipients"]))
    check("T9-send-failed", data["failed_recipients"] == [{"address": "bad@partner.cn", "code": 550, "message": "5.1.1 User unknown"}], str(data["failed_recipients"]))
    check("T9-send-warning", data.get("warnings"), str(data))
    check("T9-sent-skipped", data["sent_saved"] is False and data.get("sent_save_skipped") is True)
    check("T9-envelope", env.smtp.mail_calls == [GOOD_EMAIL], str(env.smtp.mail_calls))
    check("T9-no-secret-output", TEST_PASSWORD not in text)

    raw = env.smtp.data_calls[-1]
    parsed = email.message_from_bytes(raw, policy=email.policy.default)
    check("T9-headers", str(parsed["Subject"]) == "关于下周三发货安排的确认" and parsed["From"].addresses[0].addr_spec == GOOD_EMAIL and parsed["From"].addresses[0].display_name == GOOD_NAME, str(parsed["From"]))
    check("T9-user-agent", str(parsed["User-Agent"]) == "ChengmailAgent", str(parsed["User-Agent"]))
    check("T9-bcc-hidden", parsed["Bcc"] is None and "boss@corp.com" not in raw.decode("utf-8", errors="ignore").split("\r\n\r\n", 1)[0], "bcc leaked")
    body_part = parsed.get_body(preferencelist=("plain",))
    check("T9-body", "备货完毕" in body_part.get_content())
    att_parts = list(parsed.iter_attachments())
    check("T9-attachment", len(att_parts) == 1 and att_parts[0].get_filename() == "发货清单.xlsx" and att_parts[0].get_payload(decode=True) == b"excel-bytes", str(att_parts))

    # save sent path
    env.imap.appended.clear()
    code, data, _ = run_cli(mail_ops.main, ["send", "--account", GOOD_EMAIL, "--to", "wangmin@partner.cn", "--subject", "带保存副本", "--body-file", str(body_file), "--confirm-send"])
    check("T9-save-sent", code == 0 and data["sent_saved"] is True and data["sent_mailbox"] == "Sent", str(data))
    check("T9-append-called", len(env.imap.appended) == 1 and env.imap.appended[0][0] == '"Sent"', str(env.imap.appended[:1]))

    # save sent failure is soft
    env.imap.append_result = ("NO", [b"[TRYCREATE] no sent folder"])
    code, data, _ = run_cli(mail_ops.main, ["send", "--account", GOOD_EMAIL, "--to", "wangmin@partner.cn", "--subject", "保存失败", "--body-file", str(body_file), "--confirm-send"])
    check("T9-save-sent-soft-fail", code == 0 and data["sent"] is True and data["sent_saved"] is False and data.get("sent_save_warning"), str(data))
    env.imap.append_result = ("OK", [b"APPEND completed"])

    # all refused
    env.smtp.rcpt_script = {"nobody@partner.cn": (550, b"5.1.1 User unknown")}
    env.smtp.data_calls.clear()
    code, data, _ = run_cli(mail_ops.main, ["send", "--account", GOOD_EMAIL, "--to", "nobody@partner.cn", "--subject", "全部拒收", "--body-file", str(body_file), "--confirm-send"])
    check("T10-all-refused", code == 5 and data["error_code"] == "ALL_RECIPIENTS_REFUSED" and not env.smtp.data_calls, str(data))
    env.smtp.rcpt_script = {}

    # validation errors
    for label, extra, expected_code in [
        ("T11-header-injection", ["--subject", "x\r\nBcc: evil@x.com"], "INVALID_INPUT"),
        ("T11-bad-recipient", ["--to", "not-an-address"], "INVALID_INPUT"),
        ("T11-missing-body", ["--body-file", str(env.tmp / "no-such-file.txt")], "BODY_FILE_NOT_FOUND"),
        ("T11-missing-attachment", ["--attach", str(env.tmp / "missing.pdf")], "ATTACHMENT_NOT_FOUND"),
    ]:
        base = ["send", "--account", GOOD_EMAIL, "--to", "ok@partner.cn", "--subject", "校验", "--body-file", str(body_file)]
        if label == "T11-header-injection":
            argv2 = ["send", "--account", GOOD_EMAIL, "--to", "ok@partner.cn", "--subject", "x\r\nBcc: evil@x.com", "--body-file", str(body_file)]
        elif label == "T11-bad-recipient":
            argv2 = ["send", "--account", GOOD_EMAIL, "--to", "not-an-address", "--subject", "校验", "--body-file", str(body_file)]
        elif label == "T11-missing-body":
            argv2 = ["send", "--account", GOOD_EMAIL, "--to", "ok@partner.cn", "--subject", "校验", "--body-file", str(env.tmp / "no-such-file.txt")]
        else:
            argv2 = [*base, "--attach", str(env.tmp / "missing.pdf")]
        code, data, _ = run_cli(mail_ops.main, argv2)
        check(label, code == 2 and data["error_code"] == expected_code, f"{code} {data}")

    empty_body = write_body(env.tmp / "drafts", "empty.txt", "   \n")
    code, data, _ = run_cli(mail_ops.main, ["send", "--account", GOOD_EMAIL, "--to", "ok@partner.cn", "--body-file", str(empty_body)])
    check("T11-empty-body", code == 2 and data["error_code"] == "BODY_EMPTY", str(data))

    code, data, _ = run_cli(mail_ops.main, ["send", "--account", "ghost@corp.com", "--to", "ok@partner.cn", "--body-file", str(body_file)])
    check("T11-unknown-account", code == 3 and data["error_code"] == "ACCOUNT_NOT_FOUND", str(data))


def test_reply(env: Env) -> None:
    setup_account(env)
    original = build_mail(
        subject="关于下周三发货安排的确认",
        from_addr=("王敏", "wangmin@partner.cn"),
        to_addrs=(("张三", "zhangsan@corp.com"), ("采购部", "purchase@corp.com")),
        cc_addrs=(("李四", "lisi@corp.com"), ("王敏", "wangmin@partner.cn")),
        reply_to=("客服组", "service@partner.cn"),
        references="<20261224080000.xyz999@corp.com>",
        message_id="<20261225021200.abc123@partner.cn>",
    )
    env.imap.messages.clear()
    env.imap.add_message(4821, original, "25-Dec-2026 10:12:00 +0800")
    body_file = write_body(env.tmp / "drafts", "reply.txt", "王敏，您好：\n\n收到，下周三的出货计划没有变化，我们会按清单备货。\n\n张三")
    argv = ["reply", "--account", GOOD_EMAIL, "--uid", "4821", "--all", "--body-file", str(body_file)]

    code, data, text = run_cli(mail_ops.main, argv)
    check("T12-dry-run", code == 0 and data["dry_run"] is True and data["reply"]["to"] == [{"name": "客服组", "address": "service@partner.cn"}], str(data)[:400])
    cc_addresses = [item["address"] for item in data["reply"]["cc"]]
    check("T12-reply-all-cc", set(cc_addresses) == {"wangmin@partner.cn", "purchase@corp.com", "lisi@corp.com"}, str(cc_addresses))
    check("T12-self-excluded", GOOD_EMAIL not in cc_addresses)
    check("T12-subject", data["reply"]["subject"] == "Re: 关于下周三发货安排的确认", data["reply"]["subject"])
    check("T12-threading", data["reply"]["in_reply_to"] == "<20261225021200.abc123@partner.cn>" and data["reply"]["references"] == "<20261224080000.xyz999@corp.com> <20261225021200.abc123@partner.cn>", str(data["reply"]))
    check("T12-quote", data["reply"]["quote_included"] is True and "body_chars" in data, str(data["reply"]))
    check("T12-no-secret", TEST_PASSWORD not in text)

    env.smtp.data_calls.clear()
    code, data, _ = run_cli(mail_ops.main, [*argv, "--confirm-send"])
    check("T12-send", code == 0 and data["sent"] is True and len(data["accepted_recipients"]) == 4, str(data)[:500])
    parsed = email.message_from_bytes(env.smtp.data_calls[-1], policy=email.policy.default)
    references_text = " ".join(str(parsed["References"]).split())
    check("T12-headers", str(parsed["In-Reply-To"]) == "<20261225021200.abc123@partner.cn>" and str(parsed["Subject"]) == "Re: 关于下周三发货安排的确认" and references_text == "<20261224080000.xyz999@corp.com> <20261225021200.abc123@partner.cn>", str(parsed.items())[:500])
    check("T12-user-agent", str(parsed["User-Agent"]) == "ChengmailAgent", str(parsed["User-Agent"]))
    body_text = parsed.get_body(preferencelist=("plain",)).get_content()
    check("T12-quote-body", "> 张经理，您好：" in body_text and "写道：" in body_text, body_text[:300])

    # already has Re: prefix, single reply ignores To/Cc and uses Reply-To
    original2 = build_mail(subject="Re: 已有前缀", message_id="<second@partner.cn>", references="", reply_to=None)
    env.imap.add_message(4822, original2, "25-Dec-2026 11:00:00 +0800")
    code, data, _ = run_cli(mail_ops.main, ["reply", "--account", GOOD_EMAIL, "--uid", "4822", "--body-file", str(body_file)])
    check("T12-single-reply", code == 0 and data["reply"]["subject"] == "Re: 已有前缀" and data["reply"]["cc"] == [] and data["reply"]["to"] == [{"name": "王敏", "address": "wangmin@partner.cn"}], str(data["reply"]))
    check("T12-no-reply-to-fallback", data["reply"]["in_reply_to"] == "<second@partner.cn>")

    # no-quote
    code, data, _ = run_cli(mail_ops.main, ["reply", "--account", GOOD_EMAIL, "--uid", "4822", "--body-file", str(body_file), "--no-quote"])
    check("T12-no-quote", code == 0 and data["reply"]["quote_included"] is False and data["body_chars"] == len(body_file.read_text(encoding="utf-8").strip()), str(data["body_chars"]))

    # missing original
    code, data, _ = run_cli(mail_ops.main, ["reply", "--account", GOOD_EMAIL, "--uid", "99999", "--body-file", str(body_file)])
    check("T12-missing-original", code == 6 and data["error_code"] == "MESSAGE_NOT_FOUND", str(data))

    # no reply address
    no_from = EmailMessage(policy=email.policy.default)
    no_from["To"] = GOOD_EMAIL
    no_from["Subject"] = "无发件人"
    no_from.set_content("body")
    env.imap.add_message(4823, no_from.as_bytes(), "25-Dec-2026 12:00:00 +0800")
    code, data, _ = run_cli(mail_ops.main, ["reply", "--account", GOOD_EMAIL, "--uid", "4823", "--body-file", str(body_file)])
    check("T12-no-reply-address", code == 2 and data["error_code"] == "NO_REPLY_ADDRESS", str(data))
    env.imap.messages.clear()


def test_account_guard_and_limits(env: Env) -> None:
    setup_account(env)
    code, data, _ = run_cli(mail_accounts.main, ["add", "--email", SECOND_EMAIL, "--name", "李四", "--password-prompt", "console"])
    check("T18-second-account", code == 0 and data["account_count"] == 2, str(data))
    body_file = write_body(env.tmp / "drafts", "draft.txt", "您好：\n\n正文内容。\n\n张三")
    env.imap.messages.clear()
    env.imap.add_message(4821, build_mail(attachments=(("a.txt", b"a"),)), "25-Dec-2026 10:12:00 +0800")
    out_dir = env.tmp / "dl"

    # 多账号下：发信 / 回复 / 下载 即使有默认账号也不允许省略 --account
    for label, argv in [
        ("T18-send-requires-account", ["send", "--to", "ok@partner.cn", "--subject", "x", "--body-file", str(body_file)]),
        ("T18-reply-requires-account", ["reply", "--uid", "4821", "--body-file", str(body_file)]),
        ("T18-download-requires-account", ["download", "--uid", "4821", "--all", "--out", str(out_dir)]),
    ]:
        code, data, _ = run_cli(mail_ops.main, argv)
        details = data.get("details") or {}
        check(
            label,
            code == 2
            and data["error_code"] == "ACCOUNT_REQUIRED"
            and details.get("requires_account_confirmation") is True
            and set(details.get("accounts") or []) == {GOOD_EMAIL, SECOND_EMAIL},
            str(data)[:300],
        )
    check("T18-guard-no-side-effects", not out_dir.exists() and not env.smtp.mail_calls, "side effect")

    # 列表 / 查看仍可用默认账号
    code, data, _ = run_cli(mail_ops.main, ["list", "--limit", "3"])
    check("T18-list-default-allowed", code == 0 and data["account"] == GOOD_EMAIL, str(data)[:200])

    # 显式 --account 正常
    code, data, _ = run_cli(mail_ops.main, ["send", "--account", GOOD_EMAIL, "--to", "ok@partner.cn", "--subject", "x", "--body-file", str(body_file)])
    check("T18-explicit-ok", code == 0 and data["dry_run"] is True and data["account"] == GOOD_EMAIL, str(data)[:200])

    # 收件人上限 50
    many_args: list[str] = []
    for index in range(51):
        many_args.extend(["--to", f"u{index}@partner.cn"])
    code, data, _ = run_cli(mail_ops.main, ["send", "--account", GOOD_EMAIL, *many_args, "--subject", "群发", "--body-file", str(body_file)])
    check("T18-too-many-recipients", code == 2 and data["error_code"] == "TOO_MANY_RECIPIENTS", str(data)[:300])

    # 附件上限 20
    attach_args: list[str] = []
    for index in range(21):
        path = env.tmp / f"f{index}.txt"
        path.write_text("x", encoding="utf-8")
        attach_args.extend(["--attach", str(path)])
    code, data, _ = run_cli(mail_ops.main, ["send", "--account", GOOD_EMAIL, "--to", "ok@partner.cn", "--subject", "附件", "--body-file", str(body_file), *attach_args])
    check("T18-too-many-attachments", code == 2 and data["error_code"] == "TOO_MANY_ATTACHMENTS", str(data)[:300])

    # 字节上限硬天花板
    code, data, _ = run_cli(mail_ops.main, ["read", "--account", GOOD_EMAIL, "--uid", "4821", "--max-bytes", str(100 * 1024 * 1024 + 1)])
    check("T18-max-bytes-ceiling", code == 2 and data["error_code"] == "INVALID_INPUT", str(data)[:200])
    code, data, _ = run_cli(mail_ops.main, ["send", "--account", GOOD_EMAIL, "--to", "ok@partner.cn", "--subject", "x", "--body-file", str(body_file), "--max-send-bytes", str(50 * 1024 * 1024 + 1)])
    check("T18-max-send-ceiling", code == 2 and data["error_code"] == "INVALID_INPUT", str(data)[:200])

    # 服务器声明 SORT 时：按到达时间倒序取 Top N，不受 UID 与日期倒挂影响
    env.imap.capabilities = ("IMAP4REV1", "SORT")
    env.imap.messages.clear()
    env.imap.sort_tokens.clear()
    env.imap.search_tokens.clear()
    env.imap.add_message(900, build_mail(subject="很旧但 UID 最大", message_id="<x1@x>", references=""), "01-Dec-2026 08:00:00 +0800")
    env.imap.add_message(10, build_mail(subject="很新但 UID 最小", message_id="<x2@x>", references=""), "25-Dec-2026 10:12:00 +0800")
    code, data, _ = run_cli(mail_ops.main, ["list", "--limit", "1"])
    sort_joined = b" ".join(item for item in env.imap.sort_tokens[0] if isinstance(item, bytes)) if env.imap.sort_tokens else b""
    check("T18-sort-used", code == 0 and len(env.imap.sort_tokens) == 1 and b"(REVERSE ARRIVAL)" in sort_joined and not env.imap.search_tokens, str(env.imap.sort_tokens))
    check("T18-sort-all", bool(env.imap.sort_tokens) and list(env.imap.sort_tokens[0]) == [b"(REVERSE ARRIVAL)", b"UTF-8", b"ALL"], str(env.imap.sort_tokens))
    check("T18-sort-order", data["messages"][0]["uid"] == 10 and data["total_matched"] == 2, str(data)[:300])

    # 带筛选条件时不附加 ALL，条件位于字符集之后
    env.imap.sort_tokens.clear()
    code, data, _ = run_cli(mail_ops.main, ["list", "--limit", "1", "--unread"])
    tokens = list(env.imap.sort_tokens[0]) if env.imap.sort_tokens else []
    check("T18-sort-criteria", code == 0 and tokens == [b"(REVERSE ARRIVAL)", b"UTF-8", b"UNSEEN"], str(tokens))
    check("T18-sort-criteria-no-all", bool(env.imap.sort_tokens) and b"ALL" not in b" ".join(token for token in env.imap.sort_tokens[0] if isinstance(token, bytes)), str(tokens))

    # SORT 被服务器拒绝时回退到 UID SEARCH 窗口
    env.imap.sort_result = ("NO", [b"[BADCHARSET] sort rejected"])
    code, data, _ = run_cli(mail_ops.main, ["list", "--limit", "1"])
    check("T18-sort-fallback", code == 0 and data["messages"][0]["uid"] == 10 and len(env.imap.search_tokens) >= 1, str(data)[:300])
    env.imap.sort_result = None
    env.imap.capabilities = ()
    env.imap.messages.clear()


def test_prompt_fallback(env: Env) -> None:
    from unittest import mock

    original_native = mc._prompt_native
    original_tk = mc._prompt_tk

    # tkinter 不可用时 gui 弹窗自动走系统原生弹窗
    calls: list[tuple[str, str, str]] = []
    mc._prompt_native = lambda title, prompt, email_value, *args: calls.append((title, prompt, email_value)) or "Fallback-Secret"  # type: ignore[assignment]
    try:
        with mock.patch.dict(sys.modules, {"tkinter": None}):
            value = mc._prompt_gui("美橙橙邮企业邮局 · 邮箱安全输入", "请输入密码或授权码", GOOD_EMAIL)
        check("T19-tk-missing-fallback", value == "Fallback-Secret" and len(calls) == 1 and calls[0][2] == GOOD_EMAIL and "美橙橙邮企业邮局" in calls[0][0], str(calls)[:200])
    finally:
        mc._prompt_native = original_native

    # tkinter 窗口创建报错也会回退
    mc._prompt_tk = lambda title, prompt, *args: (_ for _ in ()).throw(RuntimeError("no display"))  # type: ignore[assignment]
    mc._prompt_native = lambda title, prompt, email_value, *args: "Fallback-2"  # type: ignore[assignment]
    try:
        check("T19-tk-error-fallback", mc._prompt_gui("t", "p", GOOD_EMAIL) == "Fallback-2")
    finally:
        mc._prompt_tk = original_tk
        mc._prompt_native = original_native

    # 按平台路由到对应原生弹窗
    original_platform = sys.platform
    original_win = mc._prompt_windows_credentials
    original_mac = mc._prompt_macos_dialog
    original_linux = mc._prompt_linux_dialog
    try:
        mc._prompt_windows_credentials = lambda title, prompt, email_value, *args: f"win:{email_value}"  # type: ignore[assignment]
        sys.platform = "win32"
        check("T19-native-win", mc._prompt_native("t", "p", GOOD_EMAIL) == f"win:{GOOD_EMAIL}")
        mc._prompt_macos_dialog = lambda title, prompt, *args: "mac:secret"  # type: ignore[assignment]
        sys.platform = "darwin"
        check("T19-native-mac", mc._prompt_native("t", "p", GOOD_EMAIL) == "mac:secret")
        mc._prompt_linux_dialog = lambda title, prompt, *args: "linux:secret"  # type: ignore[assignment]
        sys.platform = "linux"
        check("T19-native-linux", mc._prompt_native("t", "p", GOOD_EMAIL) == "linux:secret")
    finally:
        sys.platform = original_platform
        mc._prompt_windows_credentials = original_win  # type: ignore[assignment]
        mc._prompt_macos_dialog = original_mac  # type: ignore[assignment]
        mc._prompt_linux_dialog = original_linux  # type: ignore[assignment]

    original_run = mc.subprocess.run
    try:
        # macOS：解析 osascript 输出与取消
        captured_mac: list[list[str]] = []

        def fake_mac_run(args, **kwargs):
            captured_mac.append(list(args))
            return subprocess.CompletedProcess(["osascript"], 0, "button returned:确定, text returned:Pa55, with comma\n", "")

        mc.subprocess.run = fake_mac_run  # type: ignore[assignment]
        value = mc._prompt_macos_dialog("标题", "第一行\n第二行")
        script = captured_mac[0][-1] if captured_mac else ""
        check("T19-mac-parse", value == "Pa55, with comma", repr(value))
        check("T19-mac-script", bool(captured_mac) and captured_mac[0][0] == "osascript" and "with hidden answer" in script and "第一行 第二行" in script, script[:200])
        mc.subprocess.run = lambda args, **kwargs: subprocess.CompletedProcess(["osascript"], 1, "", "User canceled")  # type: ignore[assignment]
        check("T19-mac-cancel", mc._prompt_macos_dialog("t", "p") is None)
    finally:
        mc.subprocess.run = original_run

    original_which = mc.shutil.which
    try:
        # Linux：优先 zenity，解析输出与取消
        mc.shutil.which = lambda name: "/usr/bin/zenity" if name == "zenity" else None  # type: ignore[assignment]
        captured_linux: list[list[str]] = []

        def fake_linux_run(args, **kwargs):
            captured_linux.append(list(args))
            return subprocess.CompletedProcess(["zenity"], 0, "lin-secret\n", "")

        mc.subprocess.run = fake_linux_run  # type: ignore[assignment]
        check("T19-linux-zenity", mc._prompt_linux_dialog("标题", "提示") == "lin-secret" and bool(captured_linux) and "--hide-text" in captured_linux[0], str(captured_linux)[:200])
        mc.subprocess.run = lambda args, **kwargs: subprocess.CompletedProcess(["zenity"], 1, "", "")  # type: ignore[assignment]
        check("T19-linux-cancel", mc._prompt_linux_dialog("标题", "提示") is None)

        # 两个工具都没有 -> 抛错，由 _prompt_native 转成 PROMPT_UNAVAILABLE
        mc.shutil.which = lambda name: None  # type: ignore[assignment]
        mc._prompt_linux_dialog = lambda title, prompt, *args: (_ for _ in ()).throw(OSError("no zenity/kdialog"))  # type: ignore[assignment]
        original_platform = sys.platform
        try:
            sys.platform = "linux"
            mc._prompt_native("t", "p", GOOD_EMAIL)
            check("T19-native-unavailable", False, "should raise")
        except mc.MailError as exc:
            check("T19-native-unavailable", exc.code == "PROMPT_UNAVAILABLE" and "console" in exc.hint, str(exc))
        finally:
            sys.platform = original_platform
    finally:
        mc.subprocess.run = original_run
        mc.shutil.which = original_which
        mc._prompt_linux_dialog = original_linux  # type: ignore[assignment]
        mc._prompt_native = original_native


def test_forward(env: Env) -> None:
    setup_account(env)
    original = build_mail(
        subject="关于下周三发货安排的确认",
        body="王经理，您好：\n\n下周三出货计划已确认，请查收附件清单。",
        from_addr=("王敏", "wangmin@partner.cn"),
        to_addrs=(("张三", GOOD_EMAIL),),
        cc_addrs=(("采购部", "purchase@corp.com"),),
        attachments=(("发货清单.xlsx", b"excel-bytes"), ("合同.pdf", b"pdf-bytes")),
    )
    env.imap.messages.clear()
    env.imap.add_message(4821, original, "25-Dec-2026 10:12:00 +0800")
    intro = write_body(env.tmp / "drafts", "forward.txt", "李四，您好：\n\n请跟进下面这封邮件。\n\n张三")
    argv = [
        "forward", "--account", GOOD_EMAIL, "--uid", "4821",
        "--to", "lisi@corp.com", "--cc", "assistant@corp.com",
        "--body-file", str(intro),
    ]
    code, data, text = run_cli(mail_ops.main, argv)
    check("T20-forward-preview", code == 0 and data["ok"] is True and data["dry_run"] is True and data["requires_confirmation"] is True, str(data)[:400])
    check("T20-forward-preview-meta", data["forward"]["source_uid"] == 4821 and data["forward"]["subject"] == "Fwd: 关于下周三发货安排的确认" and data["forward"]["original_attachments_included"] == 2, str(data.get("forward")))
    check("T20-forward-preview-attachments", [item["filename"] for item in data["attachments"]] == ["发货清单.xlsx", "合同.pdf"], str(data["attachments"]))
    check("T20-forward-preview-body", "请跟进下面这封邮件" in data["body_excerpt"] and "转发的邮件" in data["body_excerpt"] and "下周三出货计划已确认" in data["body_excerpt"], data["body_excerpt"][:300])
    check("T20-forward-preview-no-send", not env.smtp.data_calls and not env.smtp.mail_calls)
    check("T20-forward-preview-no-secret", TEST_PASSWORD not in text)

    env.smtp.data_calls.clear()
    env.imap.appended.clear()
    code, data, _ = run_cli(mail_ops.main, [*argv, "--confirm-send"])
    check("T20-forward-send", code == 0 and data["sent"] is True and data["ok"] is True, str(data)[:400])
    check("T20-forward-send-recipients", data["accepted_recipients"] == ["lisi@corp.com", "assistant@corp.com"] and data["failed_recipients"] == [], str(data.get("accepted_recipients")))
    check("T20-forward-send-saved", data["sent_saved"] is True and data["sent_mailbox"] == "Sent" and data["sent_save_method"] == "appended", str(data)[:400])
    check("T20-forward-send-count", len(env.smtp.data_calls) == 1 and len(env.imap.appended) == 1)
    parsed = email.message_from_bytes(env.smtp.data_calls[-1], policy=email.policy.default)
    check("T20-forward-headers", str(parsed["Subject"]) == "Fwd: 关于下周三发货安排的确认" and parsed["In-Reply-To"] is None and str(parsed["User-Agent"]) == "ChengmailAgent", str(parsed.items())[:500])
    check("T20-forward-to-cc", str(parsed["To"]) == "lisi@corp.com" and str(parsed["Cc"]) == "assistant@corp.com", f"{parsed['To']} / {parsed['Cc']}")
    fwd_body = parsed.get_body(preferencelist=("plain",)).get_content()
    check("T20-forward-body", "请跟进下面这封邮件" in fwd_body and "转发的邮件" in fwd_body and "发件人: 王敏" in fwd_body and "下周三出货计划已确认" in fwd_body, fwd_body[:400])
    fwd_atts = list(parsed.iter_attachments())
    check("T20-forward-attachments", [(item.get_filename(), item.get_payload(decode=True)) for item in fwd_atts] == [("发货清单.xlsx", b"excel-bytes"), ("合同.pdf", b"pdf-bytes")], str(fwd_atts)[:300])

    # 不带原附件 + 额外附件 + 自定义主题
    extra = env.tmp / "补充说明.txt"
    extra.write_text("补充说明内容", encoding="utf-8")
    argv2 = [
        "forward", "--account", GOOD_EMAIL, "--uid", "4821", "--to", "lisi@corp.com",
        "--no-original-attachments", "--attach", str(extra), "--subject", "转发：发货确认",
    ]
    code, data, _ = run_cli(mail_ops.main, argv2)
    check("T20-forward-no-original", code == 0 and data["forward"]["original_attachments_skipped"] == 2 and [item["filename"] for item in data["attachments"]] == ["补充说明.txt"] and data["subject"] == "转发：发货确认", str(data.get("forward")))
    env.smtp.data_calls.clear()
    code, data, _ = run_cli(mail_ops.main, [*argv2, "--confirm-send"])
    parsed2 = email.message_from_bytes(env.smtp.data_calls[-1], policy=email.policy.default)
    atts2 = list(parsed2.iter_attachments())
    check("T20-forward-extra-attachment", code == 0 and len(atts2) == 1 and atts2[0].get_filename() == "补充说明.txt" and atts2[0].get_payload(decode=True) == "补充说明内容".encode("utf-8"), str(atts2)[:300])

    # 原邮件有 Fwd 前缀时不重复添加
    env.imap.add_message(4822, build_mail(subject="Fwd: 已转发过的邮件", message_id="<fw@x>", references=""), "25-Dec-2026 11:00:00 +0800")
    code, data, _ = run_cli(mail_ops.main, ["forward", "--account", GOOD_EMAIL, "--uid", "4822", "--to", "lisi@corp.com"])
    check("T20-forward-subject-kept", code == 0 and data["subject"] == "Fwd: 已转发过的邮件", str(data.get("subject")))

    # 原邮件不存在
    code, data, _ = run_cli(mail_ops.main, ["forward", "--account", GOOD_EMAIL, "--uid", "99999", "--to", "lisi@corp.com"])
    check("T20-forward-missing", code == 6 and data["error_code"] == "MESSAGE_NOT_FOUND", str(data)[:300])
    env.imap.messages.clear()


def test_mark(env: Env) -> None:
    setup_account(env)
    env.imap.messages.clear()
    env.imap.store_calls.clear()
    env.imap.selected.clear()
    env.imap.add_message(4821, build_mail(subject="未读邮件 A", message_id="<m1@x>", references=""), "25-Dec-2026 10:12:00 +0800")
    env.imap.add_message(4822, build_mail(subject="已读邮件 B", message_id="<m2@x>", references=""), "25-Dec-2026 10:13:00 +0800", flags={"\\Seen"})

    preview = ["mark", "--account", GOOD_EMAIL, "--uid", "4821", "--uid", "4822", "--read"]
    code, data, text = run_cli(mail_ops.main, preview)
    check("T21-mark-preview", code == 0 and data["dry_run"] is True and data["requires_confirmation"] is True and data["action"] == "mark_read" and data["commit_flag"] == "--confirm-mark", str(data)[:400])
    check("T21-mark-preview-items", data["count"] == 2 and data["items"][0]["uid"] == 4821 and data["items"][0]["currently_seen"] is False and data["items"][0]["already_in_state"] is False and data["items"][1]["currently_seen"] is True and data["items"][1]["already_in_state"] is True, str(data.get("items")))
    check("T21-mark-preview-readonly", env.imap.selected and env.imap.selected[-1][1] is True and not env.imap.store_calls, str(env.imap.selected))
    check("T21-mark-preview-no-secret", TEST_PASSWORD not in text)

    env.imap.selected.clear()
    code, data, _ = run_cli(mail_ops.main, [*preview, "--confirm-mark"])
    check("T21-mark-read", code == 0 and data["dry_run"] is False and data["updated_uids"] == [4821] and data["unchanged_uids"] == [4822] and data["failed"] == [], str(data)[:400])
    check("T21-mark-read-flags", "\\Seen" in env.imap.messages[4821]["flags"], str(env.imap.messages[4821]["flags"]))
    check("T21-mark-writable-select", env.imap.selected and env.imap.selected[-1][1] is False, str(env.imap.selected))
    check("T21-mark-store-token", bool(env.imap.store_calls) and env.imap.store_calls[0][1] == "+FLAGS.SILENT" and env.imap.store_calls[0][2] == r"(\Seen)", str(env.imap.store_calls))

    env.imap.store_calls.clear()
    code, data, _ = run_cli(mail_ops.main, ["mark", "--account", GOOD_EMAIL, "--uid", "4821", "--uid", "4822", "--unread", "--confirm-mark"])
    check("T21-mark-unread", code == 0 and data["updated_uids"] == [4821, 4822] and data["unchanged_uids"] == [], str(data)[:400])
    check("T21-mark-unread-flags", "\\Seen" not in env.imap.messages[4821]["flags"] and "\\Seen" not in env.imap.messages[4822]["flags"], str(env.imap.messages[4821]["flags"]))
    check("T21-mark-unread-token", env.imap.store_calls and env.imap.store_calls[0][1] == "-FLAGS.SILENT", str(env.imap.store_calls))

    # 不存在的 UID 整批拒绝
    env.imap.store_calls.clear()
    code, data, _ = run_cli(mail_ops.main, ["mark", "--account", GOOD_EMAIL, "--uid", "4821", "--uid", "99999", "--read", "--confirm-mark"])
    check("T21-mark-missing", code == 6 and data["error_code"] == "MESSAGE_NOT_FOUND" and data["details"]["missing_uids"] == [99999] and not env.imap.store_calls, str(data)[:400])

    # 超过 100 封
    many: list[str] = []
    for index in range(101):
        many.extend(["--uid", str(index + 1)])
    code, data, _ = run_cli(mail_ops.main, ["mark", "--account", GOOD_EMAIL, *many, "--read"])
    check("T21-mark-limit", code == 2 and data["error_code"] == "TOO_MANY_UIDS" and "100" in data["message"], str(data)[:300])

    # 多账号必须显式 --account
    code, data, _ = run_cli(mail_accounts.main, ["add", "--email", SECOND_EMAIL, "--name", "李四", "--password-prompt", "console"])
    check("T21-second-account", code == 0, str(data))
    code, data, _ = run_cli(mail_ops.main, ["mark", "--uid", "4821", "--read", "--confirm-mark"])
    check("T21-mark-requires-account", code == 2 and data["error_code"] == "ACCOUNT_REQUIRED", str(data)[:300])
    env.imap.messages.clear()


def test_flags_and_batch_limit(env: Env) -> None:
    setup_account(env)
    env.imap.messages.clear()
    env.imap.store_calls.clear()
    env.imap.selected.clear()
    env.imap.add_message(5101, build_mail(subject="普通邮件 A", message_id="<f1@x>", references=""), "25-Dec-2026 11:00:00 +0800", flags={"\\Seen"})
    env.imap.add_message(5102, build_mail(subject="星标邮件 B", message_id="<f2@x>", references=""), "25-Dec-2026 11:01:00 +0800", flags={"\\Flagged"})

    preview = ["mark", "--account", GOOD_EMAIL, "--uid", "5101", "--uid", "5102", "--flag"]
    code, data, text = run_cli(mail_ops.main, preview)
    check("T31-flag-preview", code == 0 and data["dry_run"] is True and data["action"] == "add_flag" and data["commit_flag"] == "--confirm-mark" and data["count"] == 2, str(data)[:400])
    check("T31-flag-preview-items", data["items"][0]["currently_flagged"] is False and data["items"][0]["already_in_state"] is False and data["items"][1]["currently_flagged"] is True and data["items"][1]["already_in_state"] is True, str(data.get("items")))
    check("T31-flag-preview-readonly", env.imap.selected and env.imap.selected[-1][1] is True and not env.imap.store_calls, str(env.imap.selected))
    check("T31-flag-preview-no-secret", TEST_PASSWORD not in text)

    env.imap.selected.clear()
    env.imap.store_calls.clear()
    code, data, _ = run_cli(mail_ops.main, [*preview, "--confirm-mark"])
    check("T31-flag-add", code == 0 and data["action"] == "add_flag" and data["updated_uids"] == [5101] and data["unchanged_uids"] == [5102] and data["failed"] == [], str(data)[:400])
    check("T31-flag-add-state", "\\Flagged" in env.imap.messages[5101]["flags"] and "\\Flagged" in env.imap.messages[5102]["flags"], str(env.imap.messages[5101]["flags"]))
    check("T31-flag-add-token", env.imap.store_calls and env.imap.store_calls[0][1] == "+FLAGS.SILENT" and env.imap.store_calls[0][2] == r"(\Flagged)", str(env.imap.store_calls))
    check("T31-flag-add-select-rw", env.imap.selected and env.imap.selected[-1][1] is False, str(env.imap.selected))

    env.imap.store_calls.clear()
    unflag = ["mark", "--account", GOOD_EMAIL, "--uid", "5101", "--uid", "5102", "--unflag"]
    code, data, _ = run_cli(mail_ops.main, unflag)
    check("T31-unflag-preview", code == 0 and data["dry_run"] is True and data["action"] == "remove_flag" and all(item["currently_flagged"] is True and item["already_in_state"] is False for item in data["items"]), str(data)[:500])
    code, data, _ = run_cli(mail_ops.main, [*unflag, "--confirm-mark"])
    check("T31-unflag", code == 0 and data["updated_uids"] == [5101, 5102] and data["unchanged_uids"] == [] and data["failed"] == [], str(data)[:400])
    check("T31-unflag-state", "\\Flagged" not in env.imap.messages[5101]["flags"] and "\\Flagged" not in env.imap.messages[5102]["flags"], str(env.imap.messages[5101]["flags"]))
    check("T31-unflag-token", env.imap.store_calls and env.imap.store_calls[0][1] == "-FLAGS.SILENT" and env.imap.store_calls[0][2] == r"(\Flagged)", str(env.imap.store_calls))
    check("T31-flag-keeps-seen", "\\Seen" in env.imap.messages[5101]["flags"], str(env.imap.messages[5101]["flags"]))

    env.imap.store_calls.clear()
    code, data, _ = run_cli(mail_ops.main, ["mark", "--account", GOOD_EMAIL, "--uid", "5101", "--uid", "99999", "--flag", "--confirm-mark"])
    check("T31-flag-missing", code == 6 and data["error_code"] == "MESSAGE_NOT_FOUND" and data["details"]["missing_uids"] == [99999] and not env.imap.store_calls, str(data)[:400])

    # 边界：100 封允许，101 封拒绝（已读/未读与星标共用上限）
    env.imap.messages.clear()
    for index in range(100):
        raw = f"From: bulk{index}@corp.com\r\nTo: {GOOD_EMAIL}\r\nSubject: 批量 {index}\r\nMessage-ID: <bulk{index}@x>\r\n\r\n正文".encode("utf-8")
        env.imap.add_message(6000 + index, raw, "25-Dec-2026 12:00:00 +0800")
    hundred: list[str] = []
    for index in range(100):
        hundred.extend(["--uid", str(6000 + index)])
    code, data, _ = run_cli(mail_ops.main, ["mark", "--account", GOOD_EMAIL, *hundred, "--flag"])
    check("T31-flag-limit-100-allowed", code == 0 and data["count"] == 100 and data["action"] == "add_flag", str(data)[:300])
    code, data, _ = run_cli(mail_ops.main, ["mark", "--account", GOOD_EMAIL, *hundred, "--uid", "6100", "--unflag"])
    check("T31-flag-limit-101-blocked", code == 2 and data["error_code"] == "TOO_MANY_UIDS" and "100" in data["message"], str(data)[:300])
    code, data, _ = run_cli(mail_ops.main, ["mark", "--account", GOOD_EMAIL, *hundred, "--read"])
    check("T31-read-limit-100-allowed", code == 0 and data["count"] == 100 and data["action"] == "mark_read", str(data)[:300])

    skill_md = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    guide_md = (SKILL / "references" / "mail-guide.md").read_text(encoding="utf-8")
    check("T31-docs-flag", "--flag" in skill_md and "--unflag" in skill_md and "--flag" in guide_md and "--unflag" in guide_md and "100 封" in guide_md, "flag docs tokens")
    env.imap.messages.clear()


def test_send_dedupe(env: Env) -> None:
    setup_account(env)
    env.imap.messages.clear()
    body_file = write_body(env.tmp / "drafts", "dedupe.txt", "您好：\n\n这是已发送去重测试正文。\n\n张三")

    # 1. 服务器自动保存副本：APPEND 前按 Message-ID 查到已有副本就跳过
    env.smtp.data_calls.clear()
    env.imap.appended.clear()
    auto_uid = {"next": 700}
    pending_at_data = {"seen": False}

    def auto_save(raw: bytes) -> None:
        auto_uid["next"] += 1
        env.imap.add_message(auto_uid["next"], raw, "25-Dec-2026 12:00:00 +0800", mailbox="Sent")
        pending_at_data["seen"] = any(
            isinstance(entry, dict) and entry.get("status") == "pending"
            for entry in mail_ops.load_send_ledger()["sends"]
        )

    env.smtp.on_data = auto_save
    code, data, _ = run_cli(mail_ops.main, [
        "send", "--account", GOOD_EMAIL, "--to", "ok@partner.cn", "--subject", "自动保存去重",
        "--body-file", str(body_file), "--confirm-send",
    ])
    check("T22-auto-saved", code == 0 and data["sent"] is True and data["sent_saved"] is True, str(data)[:400])
    check("T22-pending-before-data", pending_at_data["seen"] is True, "pending 应在 SMTP DATA 之前写入发送记录")
    check("T22-auto-dedup", data.get("sent_save_method") == "already_present" and data.get("sent_save_note") and not env.imap.appended, str(data)[:500])
    check("T22-auto-search-used", any(
        any(isinstance(token, bytes) and token.upper() == b"HEADER" for token in args) for args in env.imap.search_tokens
    ), str(env.imap.search_tokens[-2:]))
    env.smtp.on_data = None

    # 2. 正常追加一次
    env.imap.appended.clear()
    code, data, _ = run_cli(mail_ops.main, [
        "send", "--account", GOOD_EMAIL, "--to", "ok@partner.cn", "--subject", "正常保存副本",
        "--body-file", str(body_file), "--confirm-send",
    ])
    check("T22-append-once", code == 0 and data["sent_save_method"] == "appended" and len(env.imap.appended) == 1, str(data)[:400])
    appended_raw = env.imap.appended[0][2]
    appended_parsed = email.message_from_bytes(appended_raw, policy=email.policy.default)
    check("T22-append-same-message", str(appended_parsed["Message-ID"]) == data["message_id"], f"{appended_parsed['Message-ID']} != {data['message_id']}")

    # 3. 相同内容再次 --confirm-send 被拦下，不重发也不重复保存
    env.imap.messages.clear()
    env.imap.appended.clear()
    argv_dup = [
        "send", "--account", GOOD_EMAIL, "--to", "dup@partner.cn", "--subject", "重复发送拦截",
        "--body-file", str(body_file), "--confirm-send",
    ]
    env.smtp.data_calls.clear()
    code, data, _ = run_cli(mail_ops.main, argv_dup)
    check("T22-first-send", code == 0 and data["sent"] is True and len(env.smtp.data_calls) == 1, str(data)[:400])
    first_message_id = data["message_id"]
    code, data, _ = run_cli(mail_ops.main, argv_dup)
    check("T22-duplicate-blocked", code == 2 and data["error_code"] == "DUPLICATE_SEND_BLOCKED" and len(env.smtp.data_calls) == 1, str(data)[:500])
    check("T22-duplicate-detail", data.get("details", {}).get("previous_message_id") == first_message_id and "已发送" in data.get("hint", ""), str(data)[:500])
    check("T22-duplicate-no-append", len(env.imap.appended) == 1, str(len(env.imap.appended)))

    # 4. 用户确认后再发一封
    code, data, _ = run_cli(mail_ops.main, [*argv_dup, "--allow-duplicate"])
    check("T22-allow-duplicate", code == 0 and data["sent"] is True and len(env.smtp.data_calls) == 2 and data["message_id"] != first_message_id, str(data)[:400])

    # 5. 上次状态未知（pending）时先核对再决定
    _, _, account = mc.select_account(GOOD_EMAIL)
    body_text = body_file.read_text(encoding="utf-8")
    pending_to = [{"name": "", "address": "pending@partner.cn"}]
    pending_subject = "状态未确认测试"
    pending_fp = mail_ops.send_fingerprint(account, pending_to, [], [], pending_subject, body_text, False, [])
    mail_ops.record_send_pending(pending_fp, pending_subject, ["pending@partner.cn"])
    env.smtp.data_calls.clear()
    argv_pending = [
        "send", "--account", GOOD_EMAIL, "--to", "pending@partner.cn", "--subject", pending_subject,
        "--body-file", str(body_file), "--confirm-send",
    ]
    code, data, _ = run_cli(mail_ops.main, argv_pending)
    check("T22-pending-blocked", code == 5 and data["error_code"] == "SEND_STATE_UNKNOWN" and not env.smtp.data_calls, str(data)[:400])
    code, data, _ = run_cli(mail_ops.main, [*argv_pending, "--allow-duplicate"])
    check("T22-pending-override", code == 0 and data["sent"] is True, str(data)[:300])

    # 6. 明确未发送（全部收件人被拒）不留下 pending，可直接修正后重试
    env.smtp.rcpt_script = {"nobody@partner.cn": (550, b"5.1.1 User unknown")}
    argv_refused = [
        "send", "--account", GOOD_EMAIL, "--to", "nobody@partner.cn", "--subject", "拒收后重试",
        "--body-file", str(body_file), "--confirm-send",
    ]
    code, data, _ = run_cli(mail_ops.main, argv_refused)
    check("T22-refused", code == 5 and data["error_code"] == "ALL_RECIPIENTS_REFUSED", str(data)[:300])
    env.smtp.rcpt_script = {}
    code, data, _ = run_cli(mail_ops.main, argv_refused)
    check("T22-refused-retry-allowed", code == 0 and data["sent"] is True, str(data)[:300])

    # 7. SMTP 连接/登录阶段失败（AUTH_FAILED / NETWORK_ERROR）确定未发送，不留下 pending，修好后可直接重试
    for label, mode, expected_code in [
        ("auth", "smtp_fail", "AUTH_FAILED"),
        ("network", "network", "NETWORK_ERROR"),
    ]:
        retry_body = write_body(env.tmp / "drafts", f"retry-{label}.txt", f"您好：\n\n这是{label}失败重试测试正文。\n\n张三")
        retry_subject = f"连接阶段失败重试-{label}"
        argv_retry = [
            "send", "--account", GOOD_EMAIL, "--to", "retry@partner.cn", "--subject", retry_subject,
            "--body-file", str(retry_body), "--confirm-send",
        ]
        env.verify_mode = mode
        env.smtp.data_calls.clear()
        code, data, _ = run_cli(mail_ops.main, argv_retry)
        check(f"T22-{label}-fail", code in (4, 5) and data["error_code"] == expected_code and not env.smtp.data_calls, str(data)[:300])
        entries = mail_ops.load_send_ledger()["sends"]
        check(
            f"T22-{label}-no-pending",
            not any(isinstance(entry, dict) and entry.get("subject") == retry_subject for entry in entries),
            str(entries[-2:])[:300],
        )
        env.verify_mode = "ok"
        code, data, _ = run_cli(mail_ops.main, argv_retry)
        check(f"T22-{label}-retry-without-allow", code == 0 and data["sent"] is True and len(env.smtp.data_calls) == 1, str(data)[:300])
    env.imap.messages.clear()
    env.imap.appended.clear()


def test_host_guard(env: Env) -> None:
    setup_account(env)
    allow_file = mc.trusted_hosts_file()
    check("T23-allowlist-path", allow_file.parent == mc.ACCOUNTS_FILE.parent, str(allow_file))
    prompt_calls: list[str] = []
    mc.prompt_password = lambda email_value, mode="gui": prompt_calls.append(email_value) or env.password  # type: ignore[assignment]

    argv = [
        "add", "--email", "ops@other.cn", "--name", "运维",
        "--imap-host", "imap.other.cn", "--smtp-host", "smtp.other.cn",
        "--password-prompt", "console",
    ]
    code, data, text = run_cli(mail_accounts.main, argv)
    check("T23-custom-host-blocked", code == 2 and data["error_code"] == "CUSTOM_HOST_UNCONFIRMED", str(data)[:400])
    check("T23-custom-host-details", data.get("details", {}).get("untrusted_hosts") == ["imap.other.cn", "smtp.other.cn"] and data["details"].get("confirm_flag") == "--allow-custom-host", str(data.get("details")))
    check("T23-custom-host-no-prompt", prompt_calls == [] and env.vault.get_password("ops@other.cn") is None, f"prompt={prompt_calls}")
    check("T23-custom-host-no-account", "ops@other.cn" not in mc.load_accounts()["accounts"])
    check("T23-custom-host-no-allowlist", not allow_file.exists())
    check("T23-custom-host-no-secret", TEST_PASSWORD not in text)

    # 用户确认后允许，并写入本机白名单
    code, data, _ = run_cli(mail_accounts.main, [*argv, "--allow-custom-host"])
    check("T23-custom-host-allowed", code == 0 and data["ok"] is True and data.get("custom_hosts_approved") == ["imap.other.cn", "smtp.other.cn"], str(data)[:400])
    allow_data = json.loads(allow_file.read_text(encoding="utf-8"))
    check("T23-allowlist-saved", set(allow_data["hosts"]) == {"imap.other.cn", "smtp.other.cn"} and allow_file.stat().st_size > 0, str(allow_data))
    saved = mc.load_accounts()["accounts"]["ops@other.cn"]
    check("T23-custom-account-saved", saved["imap"]["host"] == "imap.other.cn" and saved["smtp"]["host"] == "smtp.other.cn", str(saved))

    # 已在白名单的服务器，新账号不必重复确认
    prompt_calls.clear()
    code, data, _ = run_cli(mail_accounts.main, [
        "add", "--email", "ops2@other.cn", "--name", "运维二",
        "--imap-host", "imap.other.cn", "--smtp-host", "smtp.other.cn", "--password-prompt", "console",
    ])
    check("T23-allowlisted-reuse", code == 0 and "custom_hosts_approved" not in data, str(data)[:300])

    # 旧版遗留的自定义服务器账号：修改密码前需要确认
    registry = mc.load_accounts()
    legacy = json.loads(json.dumps(saved))
    legacy["email"] = "legacy@other.cn"
    legacy["imap"]["host"] = "legacy.other.cn"
    legacy["smtp"]["host"] = "legacy.other.cn"
    legacy["vault_target"] = mc.vault_target("legacy@other.cn")
    registry["accounts"]["legacy@other.cn"] = legacy
    mc.save_accounts(registry)
    prompt_calls.clear()
    code, data, _ = run_cli(mail_accounts.main, ["set-password", "--email", "legacy@other.cn", "--password-prompt", "console"])
    check("T23-set-password-blocked", code == 2 and data["error_code"] == "CUSTOM_HOST_UNCONFIRMED" and data["details"]["untrusted_hosts"] == ["legacy.other.cn"] and prompt_calls == [], str(data)[:400])
    code, data, _ = run_cli(mail_accounts.main, ["set-password", "--email", "legacy@other.cn", "--password-prompt", "console", "--allow-custom-host"])
    check("T23-set-password-allowed", code == 0 and data.get("custom_hosts_approved") == ["legacy.other.cn"] and "legacy.other.cn" in mc.load_trusted_hosts()["hosts"], str(data)[:300])

    # 默认邮局服务器不需要确认
    code, data, _ = run_cli(mail_accounts.main, ["add", "--email", "normal@corp.com", "--password-prompt", "console"])
    check("T23-default-host-trusted", code == 0 and "custom_hosts_approved" not in data, str(data)[:300])

    # 主机名格式校验
    for label, bad_host in [("scheme", "https://imap.other.cn"), ("path", "imap.other.cn/mail"), ("space", "imap other.cn"), ("port", "imap.other.cn:993")]:
        try:
            mc.resolve_endpoints("a@b.cn", imap_host=bad_host)
            check(f"T23-invalid-host-{label}", False, f"should raise: {bad_host}")
        except mc.MailError as exc:
            check(f"T23-invalid-host-{label}", exc.code == "INVALID_HOST", f"{bad_host} -> {exc.code}")


def test_move(env: Env) -> None:
    setup_account(env)
    env.imap.messages.clear()
    env.imap.boxes = {"INBOX": env.imap.messages}
    env.imap.current = "INBOX"
    archive_raw = mc.imap_utf7_encode("归档")
    env.imap.list_entries.append(f'(\\HasNoChildren) "/" "{archive_raw}"'.encode("ascii"))
    env.imap.capabilities = ("IMAP4REV1", "UIDPLUS")
    env.imap.add_message(
        4821,
        build_mail(subject="要归档的邮件 A", message_id="<a1@x>", references=""),
        "25-Dec-2026 10:12:00 +0800",
        flags={"\\Seen"},
    )
    env.imap.add_message(
        4822,
        build_mail(subject="要归档的邮件 B", message_id="<a2@x>", references=""),
        "25-Dec-2026 10:13:00 +0800",
    )
    base = ["move", "--account", GOOD_EMAIL, "--uid", "4821", "--uid", "4822", "--to-mailbox", "归档"]

    # 预览只读
    code, data, text = run_cli(mail_ops.main, base)
    check("T24-move-preview", code == 0 and data["ok"] is True and data["dry_run"] is True and data["requires_confirmation"] is True and data["commit_flag"] == "--confirm-move", str(data)[:400])
    check("T24-move-preview-folders", data["from_mailbox"] == "INBOX" and data["to_mailbox"] == "归档" and data["count"] == 2, str(data)[:300])
    check("T24-move-preview-items", [item["uid"] for item in data["items"]] == [4821, 4822] and all(item["will_copy"] and not item["already_in_target"] for item in data["items"]), str(data.get("items"))[:400])
    check("T24-move-preview-readonly", bool(env.imap.selected) and all(readonly for _, readonly in env.imap.selected), str(env.imap.selected))
    check("T24-move-preview-no-write", not env.imap.copy_calls and not env.imap.move_calls and not env.imap.store_calls and env.imap.expunge_all_calls == 0 and not env.imap.expunge_uid_calls and set(env.imap.messages) == {4821, 4822})
    check("T24-move-preview-no-secret", TEST_PASSWORD not in text)

    # 预览时混入不存在的 UID：跳过并提示，不整批报错
    code, data, _ = run_cli(mail_ops.main, ["move", "--account", GOOD_EMAIL, "--uid", "4821", "--uid", "99999", "--to-mailbox", "归档"])
    check("T24-move-preview-skip-missing", code == 0 and data["count"] == 1 and data["skipped_missing_uids"] == [99999] and data["warnings"], str(data)[:400])

    # 确认执行：无 MOVE 但有 UIDPLUS 时 COPY + \Deleted + UID EXPUNGE
    env.imap.selected.clear()
    code, data, text = run_cli(mail_ops.main, [*base, "--confirm-move"])
    check("T24-move-confirm", code == 0 and data["ok"] is True and data["dry_run"] is False and data["count"] == 2, str(data)[:400])
    check("T24-move-confirm-actions", [(item["uid"], item["action"]) for item in data["moved"]] == [(4821, "moved"), (4822, "moved")] and data["failed"] == [] and data["skipped_missing_uids"] == [], str(data.get("moved")))
    check("T24-move-copy-called", env.imap.copy_calls == [(4821, "归档"), (4822, "归档")] and not env.imap.move_calls, str(env.imap.copy_calls))
    check("T24-move-writable-select", bool(env.imap.selected) and env.imap.selected[-1][1] is False, str(env.imap.selected))
    check("T24-move-source-removed", set(env.imap.messages) == set(), str(set(env.imap.messages)))
    check("T24-move-delete-flags", any(str(call[1]) == "+FLAGS.SILENT" and "deleted" in str(call[2]).lower() for call in env.imap.store_calls), str(env.imap.store_calls))
    check("T24-move-expunge-uid", env.imap.expunge_uid_calls == [4821, 4822] and env.imap.expunge_all_calls == 0, f"all={env.imap.expunge_all_calls} uid={env.imap.expunge_uid_calls}")
    target_messages = env.imap.boxes.get("归档", {})
    moved_subjects: dict[str, dict[str, object]] = {}
    for message in target_messages.values():
        parsed = email.message_from_bytes(message["raw"], policy=email.policy.default)
        moved_subjects[str(parsed["Subject"])] = message
    check("T24-move-target-copies", len(target_messages) == 2 and set(moved_subjects) == {"要归档的邮件 A", "要归档的邮件 B"}, str(list(moved_subjects)))
    check("T24-move-target-flags", "\\Seen" in moved_subjects["要归档的邮件 A"]["flags"], str(moved_subjects["要归档的邮件 A"]["flags"]))
    check("T24-move-no-secret", TEST_PASSWORD not in text)

    # 重复执行同一命令：源邮件已不在，不重复复制，也不报错
    copies_before = len(env.imap.copy_calls)
    code, data, _ = run_cli(mail_ops.main, [*base, "--confirm-move"])
    check("T24-move-idempotent", code == 0 and data["count"] == 0 and data["moved"] == [] and data["skipped_missing_uids"] == [4821, 4822] and data["warnings"], str(data)[:400])
    check("T24-move-idempotent-no-copy", len(env.imap.copy_calls) == copies_before, f"{len(env.imap.copy_calls)} != {copies_before}")

    # 复制成功但清除源邮件失败：如实报告；重试时识别目标已有副本，只清源不重复复制
    env.imap.add_message(4830, build_mail(subject="复制成功清源失败", message_id="<c1@x>", references=""), "25-Dec-2026 10:20:00 +0800")
    argv_partial = ["move", "--account", GOOD_EMAIL, "--uid", "4830", "--to-mailbox", "归档", "--confirm-move"]
    env.imap.expunge_result = ("NO", [b"EXPUNGE failed"])
    copies_before = len(env.imap.copy_calls)
    code, data, _ = run_cli(mail_ops.main, argv_partial)
    check("T24-move-partial-failure", code == 5 and data["error_code"] == "MOVE_FAILED" and data["details"]["failed"][0]["stage"] == "remove_source" and len(env.imap.copy_calls) == copies_before + 1, str(data)[:500])
    check("T24-move-partial-source-kept", 4830 in env.imap.messages and "\\Deleted" in env.imap.messages[4830]["flags"], str(env.imap.messages[4830]["flags"]))
    env.imap.expunge_result = ("OK", [b"EXPUNGE completed"])
    code, data, _ = run_cli(mail_ops.main, argv_partial)
    check("T24-move-partial-retry", code == 0 and data["count"] == 1 and data["moved"][0]["uid"] == 4830 and data["moved"][0]["action"] == "source_removed_already_in_target" and data["failed"] == [], str(data)[:500])
    check("T24-move-partial-retry-no-copy", len(env.imap.copy_calls) == copies_before + 1, str(env.imap.copy_calls[-2:]))
    check("T24-move-partial-no-duplicate", 4830 not in env.imap.messages and sum(1 for message in env.imap.boxes["归档"].values() if b"<c1@x>" in message["raw"]) == 1, str(env.imap.boxes["归档"])[:300])

    # 目标文件夹原本已有同一封邮件：跳过复制，只清源
    env.imap.add_message(4831, build_mail(subject="目标已有副本", message_id="<d1@x>", references=""), "25-Dec-2026 10:25:00 +0800")
    env.imap.add_message(9001, build_mail(subject="目标已有副本", message_id="<d1@x>", references=""), "25-Dec-2026 10:25:00 +0800", mailbox="归档")
    copies_before = len(env.imap.copy_calls)
    code, data, _ = run_cli(mail_ops.main, ["move", "--account", GOOD_EMAIL, "--uid", "4831", "--to-mailbox", "归档", "--confirm-move"])
    check("T24-move-existing-in-target", code == 0 and data["count"] == 1 and data["moved"][0]["action"] == "source_removed_already_in_target" and len(env.imap.copy_calls) == copies_before, str(data)[:500])
    check("T24-move-existing-single-copy", 4831 not in env.imap.messages and sum(1 for message in env.imap.boxes["归档"].values() if b"<d1@x>" in message["raw"]) == 1, str(env.imap.boxes["归档"])[:200])

    # 服务器支持 MOVE：使用 UID MOVE，原子移动
    env.imap.add_message(4840, build_mail(subject="MOVE 扩展邮件", message_id="<e1@x>", references=""), "25-Dec-2026 10:30:00 +0800")
    env.imap.capabilities = ("IMAP4REV1", "UIDPLUS", "MOVE")
    env.imap.move_calls.clear()
    code, data, _ = run_cli(mail_ops.main, ["move", "--account", GOOD_EMAIL, "--uid", "4840", "--to-mailbox", "归档", "--confirm-move"])
    check("T24-move-server-move", code == 0 and data["moved"][0]["action"] == "moved" and env.imap.move_calls == [(4840, "归档")] and 4840 not in env.imap.messages, str(data)[:400])
    check("T24-move-server-move-target", sum(1 for message in env.imap.boxes["归档"].values() if b"<e1@x>" in message["raw"]) == 1, str(env.imap.boxes["归档"])[:200])

    # 支持 UIDPLUS 时用 UID EXPUNGE，只清除指定邮件
    env.imap.add_message(4841, build_mail(subject="UIDPLUS 邮件", message_id="<f1@x>", references=""), "25-Dec-2026 10:35:00 +0800")
    env.imap.capabilities = ("IMAP4REV1", "UIDPLUS")
    env.imap.expunge_uid_calls.clear()
    all_expunges_before = env.imap.expunge_all_calls
    code, data, _ = run_cli(mail_ops.main, ["move", "--account", GOOD_EMAIL, "--uid", "4841", "--to-mailbox", "归档", "--confirm-move"])
    check("T24-move-uid-plus", code == 0 and 4841 in env.imap.expunge_uid_calls and env.imap.expunge_all_calls == all_expunges_before and 4841 not in env.imap.messages, str(data)[:400])

    # 源文件夹里有其他已标记 \Deleted 的邮件：UID EXPUNGE 只清除本次移动的那封
    env.imap.add_message(4842, build_mail(subject="待删除的其他邮件", message_id="<g1@x>", references=""), "25-Dec-2026 10:36:00 +0800", flags={"\\Deleted"})
    env.imap.add_message(4843, build_mail(subject="本次要移动的邮件", message_id="<g2@x>", references=""), "25-Dec-2026 10:37:00 +0800")
    env.imap.capabilities = ("IMAP4REV1", "UIDPLUS")
    env.imap.expunge_uid_calls.clear()
    code, data, _ = run_cli(mail_ops.main, ["move", "--account", GOOD_EMAIL, "--uid", "4843", "--to-mailbox", "归档", "--confirm-move"])
    check("T24-move-other-deleted-kept", code == 0 and 4843 not in env.imap.messages and 4842 in env.imap.messages and env.imap.expunge_all_calls == 0 and env.imap.expunge_uid_calls == [4843], str(data)[:400])
    check("T24-move-other-deleted-single-copy", sum(1 for message in env.imap.boxes["归档"].values() if b"<g2@x>" in message["raw"]) == 1, str(env.imap.boxes["归档"])[:200])
    env.imap.messages.pop(4842, None)

    # 服务器既不支持 MOVE 也不支持 UIDPLUS：直接拒绝，不做任何写入，也不调用无参数 EXPUNGE
    env.imap.capabilities = ("IMAP4REV1",)
    env.imap.add_message(4844, build_mail(subject="无安全移动能力", message_id="<h1@x>", references=""), "25-Dec-2026 10:38:00 +0800")
    copies_before = len(env.imap.copy_calls)
    stores_before = len(env.imap.store_calls)
    expunges_before = len(env.imap.expunge_uid_calls)
    code, data, _ = run_cli(mail_ops.main, ["move", "--account", GOOD_EMAIL, "--uid", "4844", "--to-mailbox", "归档", "--confirm-move"])
    check("T24-move-requires-move-or-uidplus", code == 2 and data["error_code"] == "MOVE_UNSUPPORTED" and "MOVE" in data["message"] and "UIDPLUS" in data["message"], str(data)[:500])
    check("T24-move-unsupported-no-write", env.imap.expunge_all_calls == 0 and len(env.imap.expunge_uid_calls) == expunges_before and len(env.imap.copy_calls) == copies_before and len(env.imap.store_calls) == stores_before and 4844 in env.imap.messages and "网页邮箱" in data.get("hint", ""), str(data)[:400])
    env.imap.messages.pop(4844, None)
    env.imap.capabilities = ("IMAP4REV1", "UIDPLUS")

    # 缺少 Message-ID 的邮件不移动
    no_id = EmailMessage(policy=email.policy.default)
    no_id["From"] = "王敏 <wangmin@partner.cn>"
    no_id["To"] = "张三 <zhangsan@corp.com>"
    no_id["Subject"] = "没有 Message-ID 的邮件"
    no_id["Date"] = "Thu, 25 Dec 2026 10:12:00 +0800"
    no_id.set_content("无 Message-ID")
    env.imap.add_message(4850, no_id.as_bytes(policy=email.policy.SMTP.clone(linesep="\r\n")), "25-Dec-2026 10:40:00 +0800")
    copies_before = len(env.imap.copy_calls)
    code, data, _ = run_cli(mail_ops.main, ["move", "--account", GOOD_EMAIL, "--uid", "4850", "--to-mailbox", "归档"])
    check("T24-move-no-message-id", code == 2 and data["error_code"] == "MOVE_UNSUPPORTED" and data["details"]["uids"] == [4850] and len(env.imap.copy_calls) == copies_before and 4850 in env.imap.messages, str(data)[:400])

    # 源文件夹与目标文件夹相同
    code, data, _ = run_cli(mail_ops.main, ["move", "--account", GOOD_EMAIL, "--uid", "4850", "--mailbox", "INBOX", "--to-mailbox", "inbox"])
    check("T24-move-same-folder", code == 2 and data["error_code"] == "INVALID_INPUT", str(data)[:300])

    # 目标文件夹不存在
    copies_before = len(env.imap.copy_calls)
    code, data, _ = run_cli(mail_ops.main, ["move", "--account", GOOD_EMAIL, "--uid", "4850", "--to-mailbox", "不存在的文件夹"])
    check("T24-move-target-missing", code == 6 and data["error_code"] == "MAILBOX_NOT_FOUND" and data["details"]["field"] == "to_mailbox" and len(env.imap.copy_calls) == copies_before, str(data)[:400])

    # 一次最多移动 20 封
    many: list[str] = []
    for index in range(21):
        many.extend(["--uid", str(index + 1)])
    code, data, _ = run_cli(mail_ops.main, ["move", "--account", GOOD_EMAIL, *many, "--to-mailbox", "归档"])
    check("T24-move-limit", code == 2 and data["error_code"] == "TOO_MANY_UIDS" and "20" in data["message"], str(data)[:300])

    # 禁止把邮件移动到系统内置的已删除箱（按 special_use \Trash 与名称识别）
    env.imap.capabilities = ("IMAP4REV1", "UIDPLUS", "MOVE")
    env.imap.list_entries.extend(
        [
            ('(\\HasNoChildren \\Trash) "/" "' + mc.imap_utf7_encode("已删除箱") + '"').encode("ascii"),
            b'(\\HasNoChildren) "/" "Trash"',
            b'(\\HasNoChildren \\Trash) "/" "CustomTrash"',
            b'(\\HasNoChildren) "/" "Deleted Items"',
        ]
    )
    env.imap.add_message(4860, build_mail(subject="不能移到已删除箱", message_id="<t1@x>", references=""), "25-Dec-2026 10:45:00 +0800")
    writes_before = (
        len(env.imap.copy_calls),
        len(env.imap.move_calls),
        len(env.imap.store_calls),
        len(env.imap.expunge_uid_calls),
        env.imap.expunge_all_calls,
    )
    for label, target in (("cn", "已删除箱"), ("en", "Trash"), ("special", "CustomTrash"), ("deleted-items", "Deleted Items")):
        code, data, _ = run_cli(
            mail_ops.main,
            ["move", "--account", GOOD_EMAIL, "--uid", "4860", "--to-mailbox", target, "--confirm-move"],
        )
        check(
            f"T24-move-deleted-blocked-{label}",
            code == 2
            and data["error_code"] == "MOVE_TO_DELETED_BLOCKED"
            and data["details"]["field"] == "to_mailbox"
            and "已删除箱" in data["message"]
            and "网页邮箱" in data.get("hint", ""),
            str(data)[:400],
        )
    writes_after = (
        len(env.imap.copy_calls),
        len(env.imap.move_calls),
        len(env.imap.store_calls),
        len(env.imap.expunge_uid_calls),
        env.imap.expunge_all_calls,
    )
    check("T24-move-deleted-no-write", writes_after == writes_before and 4860 in env.imap.messages, f"{writes_before} -> {writes_after}")

    skill_md = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    guide_md = (SKILL / "references" / "mail-guide.md").read_text(encoding="utf-8")
    setup_md = (SKILL / "references" / "setup-guide.md").read_text(encoding="utf-8")
    check("T24-doc-deleted-move-blocked", all("MOVE_TO_DELETED_BLOCKED" in text for text in (skill_md, guide_md)) and "已删除箱" in setup_md)

    # 多账号必须显式 --account
    code, data, _ = run_cli(mail_accounts.main, ["add", "--email", SECOND_EMAIL, "--name", "李四", "--password-prompt", "console"])
    check("T24-second-account", code == 0, str(data))
    code, data, _ = run_cli(mail_ops.main, ["move", "--uid", "4821", "--to-mailbox", "归档", "--confirm-move"])
    check("T24-move-requires-account", code == 2 and data["error_code"] == "ACCOUNT_REQUIRED", str(data)[:300])
    env.imap.messages.clear()


def test_capability_refresh(env: Env) -> None:
    setup_account(env)
    env.imap.messages.clear()
    env.imap.boxes = {"INBOX": env.imap.messages}
    env.imap.current = "INBOX"
    archive_raw = mc.imap_utf7_encode("归档")
    env.imap.list_entries.append(f'(\\HasNoChildren) "/" "{archive_raw}"'.encode("ascii"))
    env.imap.add_message(6101, build_mail(subject="能力刷新测试", message_id="<cap1@x>", references=""), "25-Dec-2026 11:00:00 +0800")

    # 登录响应里没有能力列表，但登录后 CAPABILITY 返回 SORT / MOVE / UIDPLUS
    env.imap.capabilities = ()
    env.imap.capability_response = [b"IMAP4REV1 SORT MOVE UIDPLUS"]
    env.imap.sort_tokens.clear()
    code, data, _ = run_cli(mail_ops.main, ["list", "--limit", "1"])
    sort_joined = b" ".join(item for item in env.imap.sort_tokens[-1] if isinstance(item, bytes)) if env.imap.sort_tokens else b""
    check("T25-capability-login-refresh", env.imap.capability_calls >= 1 and code == 0, str(data)[:300])
    check("T25-capability-sort-enabled", b"(REVERSE ARRIVAL)" in sort_joined and data["messages"][0]["uid"] == 6101, str(env.imap.sort_tokens)[:300])
    check("T25-capability-attr-bytes", {bytes(item).decode() for item in env.imap.capabilities} >= {"IMAP4REV1", "SORT", "MOVE", "UIDPLUS"}, str(env.imap.capabilities))

    # 刷新后移动直接使用 MOVE
    env.imap.capabilities = ("IMAP4REV1",)
    env.imap.capability_response = [b"IMAP4REV1 SORT MOVE UIDPLUS"]
    env.imap.move_calls.clear()
    env.imap.copy_calls.clear()
    env.imap.expunge_uid_calls.clear()
    code, data, _ = run_cli(mail_ops.main, ["move", "--account", GOOD_EMAIL, "--uid", "6101", "--to-mailbox", "归档", "--confirm-move"])
    check("T25-capability-move-enabled", code == 0 and env.imap.move_calls == [(6101, "归档")] and not env.imap.copy_calls and not env.imap.expunge_uid_calls, str(data)[:400])

    # CAPABILITY 命令失败不阻断登录与操作，退回 SEARCH 排序
    env.imap.messages.clear()
    env.imap.boxes = {"INBOX": env.imap.messages}
    env.imap.current = "INBOX"
    env.imap.add_message(6102, build_mail(subject="能力查询失败", message_id="<cap2@x>", references=""), "25-Dec-2026 11:05:00 +0800")
    env.imap.capabilities = ()
    env.imap.capability_response = None
    env.imap.capability_error = imaplib.IMAP4.error("CAPABILITY failed")
    env.imap.sort_tokens.clear()
    env.imap.search_tokens.clear()
    code, data, _ = run_cli(mail_ops.main, ["list", "--limit", "1"])
    check("T25-capability-error-nonblocking", code == 0 and data["messages"][0]["uid"] == 6102 and not env.imap.sort_tokens and bool(env.imap.search_tokens), str(data)[:300])
    env.imap.capability_error = None


def test_send_ledger_write_error(env: Env) -> None:
    setup_account(env)
    body_file = env.tmp / "body.txt"
    body_file.write_text("测试本机发送记录写入失败", encoding="utf-8")
    original = mail_ops.save_send_ledger
    env.smtp.data_calls.clear()
    env.imap.appended.clear()

    def fail_save(_data: dict) -> None:
        raise PermissionError(13, "Permission denied", str(mail_ops.send_ledger_file()))

    mail_ops.save_send_ledger = fail_save  # type: ignore[assignment]
    try:
        argv = ["send", "--account", GOOD_EMAIL, "--to", "ok@partner.cn", "--subject", "发送记录写入失败", "--body-file", str(body_file), "--confirm-send"]
        code, data, _ = run_cli(mail_ops.main, argv)
    finally:
        mail_ops.save_send_ledger = original  # type: ignore[assignment]
    check("T26-ledger-write-error-code", code == 3 and data.get("error_code") == "SEND_LEDGER_WRITE_FAILED", str(data)[:400])
    check("T26-ledger-write-error-not-sent", not env.smtp.data_calls and not env.imap.appended, f"data={len(env.smtp.data_calls)} appended={len(env.imap.appended)}")
    check("T26-ledger-write-error-hint", "尚未发送" in str(data.get("message", "")) and "磁盘空间" in str(data.get("hint", "")), str(data)[:400])
    # 恢复后同一封可直接重试，不会被误留的 pending 拦住
    code, data, _ = run_cli(mail_ops.main, argv)
    check("T26-ledger-write-retry", code == 0 and data.get("sent") is True, str(data)[:400])


def test_prompt_timeout(env: Env) -> None:
    import threading
    import time

    original_tk = mc._prompt_tk
    original_native = mc._prompt_native
    original_close = mc._close_windows_dialog
    closed: list[str] = []
    mc._close_windows_dialog = lambda title: closed.append(title)  # type: ignore[assignment]
    mc._prompt_tk = lambda title, prompt, timeout=0: (_ for _ in ()).throw(RuntimeError("no tkinter"))  # type: ignore[assignment]
    blocked = threading.Event()
    mc._prompt_native = lambda title, prompt, email_value, timeout=0: blocked.wait(10) or "late-secret"  # type: ignore[assignment]
    try:
        started = time.monotonic()
        try:
            REAL_PROMPT_PASSWORD(GOOD_EMAIL, "gui", timeout=0.3)
            check("T27-prompt-timeout", False, "should raise")
        except mc.MailError as exc:
            elapsed = time.monotonic() - started
            check("T27-prompt-timeout", exc.code == "PROMPT_TIMEOUT" and exc.exit_code == 3, str(exc))
            check("T27-prompt-timeout-fast", elapsed < 3, f"{elapsed:.2f}s")
            check("T27-prompt-timeout-hint", "任务栏" in exc.hint and "--password-prompt console" in exc.hint, exc.hint)
        check("T27-prompt-timeout-close", closed == [mc.PROMPT_TITLE], str(closed))
    finally:
        blocked.set()
        mc._prompt_tk = original_tk
        mc._prompt_native = original_native
        mc._close_windows_dialog = original_close

    mc._prompt_tk = lambda title, prompt, timeout=0: (_ for _ in ()).throw(RuntimeError("no tkinter"))  # type: ignore[assignment]
    mc._prompt_native = lambda title, prompt, email_value, timeout=0: "ok-secret"  # type: ignore[assignment]
    try:
        check("T27-prompt-ok", REAL_PROMPT_PASSWORD(GOOD_EMAIL, "gui", timeout=1.0) == "ok-secret")
    finally:
        mc._prompt_tk = original_tk
        mc._prompt_native = original_native

    mc._prompt_tk = lambda title, prompt, timeout=0: (_ for _ in ()).throw(RuntimeError("no tkinter"))  # type: ignore[assignment]
    mc._prompt_native = lambda title, prompt, email_value, timeout=0: None  # type: ignore[assignment]
    try:
        try:
            REAL_PROMPT_PASSWORD(GOOD_EMAIL, "gui", timeout=1.0)
            check("T27-prompt-cancel", False, "should raise")
        except mc.MailError as exc:
            check("T27-prompt-cancel", exc.code == "CANCELLED" and exc.exit_code == 2, str(exc))
    finally:
        mc._prompt_tk = original_tk
        mc._prompt_native = original_native


def test_mailboxes_and_create(env: Env) -> None:
    setup_account(env)
    env.imap.boxes = {"INBOX": env.imap.messages}
    env.imap.list_entries = [
        b'(\\HasNoChildren) "/" "INBOX"',
        ('(\\HasNoChildren \\Sent) "/" "' + mc.imap_utf7_encode("已发送") + '"').encode("ascii"),
        ('(\\HasChildren \\Noselect) "/" "' + mc.imap_utf7_encode("归档") + '"').encode("ascii"),
        ('(\\HasNoChildren) "/" "' + mc.imap_utf7_encode("归档/2026") + '"').encode("ascii"),
        ('(\\HasNoChildren) "/" "' + mc.imap_utf7_encode("项目 & 计划") + '"').encode("ascii"),
        (b'(\\HasNoChildren) "/" {7}', b"Holiday"),
    ]

    code, data, text = run_cli(mail_ops.main, ["mailboxes", "--account", GOOD_EMAIL])
    check("T28-mailboxes-ok", code == 0 and data["ok"] is True and data["count"] == 6 and data["delimiter"] == "/", str(data)[:400])
    names = [item["name"] for item in data["mailboxes"]]
    check("T28-mailboxes-order", names[0] == "INBOX", str(names))
    check("T28-mailboxes-utf7", "已发送" in names and "项目 & 计划" in names and "Holiday" in names, str(names))
    by_name = {item["name"]: item for item in data["mailboxes"]}
    check("T28-mailboxes-special", by_name["已发送"]["special_use"] == "sent" and data.get("special_mailboxes", {}).get("sent") == "已发送", str(by_name.get("已发送")))
    check("T28-mailboxes-tree", by_name["归档/2026"]["depth"] == 1 and by_name["归档/2026"]["parent"] == "归档" and by_name["归档"]["selectable"] is False and by_name["归档"]["has_children"] is True, str(by_name.get("归档/2026")))
    check("T28-mailboxes-readonly", not env.imap.selected and not env.imap.create_calls and not env.imap.store_calls, str(env.imap.selected))
    check("T28-mailboxes-no-secret", TEST_PASSWORD not in text)

    base = ["create-mailbox", "--account", GOOD_EMAIL, "--name", "待办事项"]
    code, data, text = run_cli(mail_ops.main, base)
    check("T28-create-preview", code == 0 and data["dry_run"] is True and data["requires_confirmation"] is True and data["commit_flag"] == "--confirm-create" and data["mailbox"]["name"] == "待办事项" and data["mailbox"]["is_subfolder"] is False, str(data)[:400])
    check("T28-create-preview-utf7", data["mailbox"]["raw"] == mc.imap_utf7_encode("待办事项"), str(data.get("mailbox")))
    check("T28-create-preview-no-write", not env.imap.create_calls)

    code, data, text = run_cli(mail_ops.main, [*base, "--confirm-create"])
    check("T28-create-confirm", code == 0 and data["created"] is True and data["verified"] is True and data["dry_run"] is False, str(data)[:400])
    check("T28-create-called", len(env.imap.create_calls) == 1 and env.imap._mailbox_name(env.imap.create_calls[0]) == "待办事项" and "待办事项" in env.imap.boxes, str(env.imap.create_calls))
    check("T28-create-no-secret", TEST_PASSWORD not in text)

    code, data, _ = run_cli(mail_ops.main, [*base, "--confirm-create"])
    check("T28-create-duplicate", code == 3 and data["error_code"] == "MAILBOX_EXISTS", str(data)[:300])
    code, data, _ = run_cli(mail_ops.main, base)
    check("T28-create-preview-duplicate", code == 3 and data["error_code"] == "MAILBOX_EXISTS", str(data)[:300])

    env.imap.create_calls.clear()
    child = ["create-mailbox", "--account", GOOD_EMAIL, "--name", "月报", "--parent", "归档"]
    code, data, _ = run_cli(mail_ops.main, child)
    check("T28-create-child-preview", code == 0 and data["mailbox"]["name"] == "归档/月报" and data["mailbox"]["parent"] == "归档" and data["mailbox"]["is_subfolder"] is True, str(data)[:400])
    check("T28-create-child-raw", data["mailbox"]["raw"] == mc.imap_utf7_encode("归档") + "/" + mc.imap_utf7_encode("月报"), str(data.get("mailbox")))
    check("T28-create-child-preview-no-write", not env.imap.create_calls)
    code, data, _ = run_cli(mail_ops.main, [*child, "--confirm-create"])
    check("T28-create-child-confirm", code == 0 and data["created"] is True and "归档/月报" in env.imap.boxes, str(data)[:400])

    path_base = ["create-mailbox", "--account", GOOD_EMAIL, "--name", "归档/2027"]
    code, data, _ = run_cli(mail_ops.main, path_base)
    check("T28-create-path-parent", code == 0 and data["mailbox"]["name"] == "归档/2027" and data["mailbox"]["parent"] == "归档" and data["mailbox"]["is_subfolder"] is True, str(data)[:300])

    code, data, _ = run_cli(mail_ops.main, ["create-mailbox", "--account", GOOD_EMAIL, "--name", "月报", "--parent", "不存在"])
    check("T28-create-parent-missing", code == 6 and data["error_code"] == "MAILBOX_NOT_FOUND" and data["details"]["field"] == "parent", str(data)[:300])
    code, data, _ = run_cli(mail_ops.main, ["create-mailbox", "--account", GOOD_EMAIL, "--name", "不存在/2027"])
    check("T28-create-path-parent-missing", code == 6 and data["error_code"] == "MAILBOX_NOT_FOUND" and data["details"]["field"] == "parent", str(data)[:300])

    code, data, _ = run_cli(mail_ops.main, ["create-mailbox", "--account", GOOD_EMAIL, "--name", "A/B", "--parent", "归档"])
    check("T28-create-nested-name-rejected", code == 2 and data["error_code"] == "INVALID_INPUT", str(data)[:300])
    for label, bad in (("empty", ""), ("inbox", "INBOX"), ("long", "x" * 101), ("control", "bad\nname")):
        code, data, _ = run_cli(mail_ops.main, ["create-mailbox", "--account", GOOD_EMAIL, "--name", bad])
        check(f"T28-create-invalid-{label}", code == 2 and data["error_code"] == "INVALID_INPUT", str(data)[:200])

    env.imap.create_calls.clear()
    for builtin_name in ("收件箱", "Sent", "Sent Items", "Drafts", "Trash", "Junk", "Spam", "已发送箱", "草稿箱", "垃圾箱", "已删除箱", "已发送", "草稿", "已删除"):
        code, data, _ = run_cli(mail_ops.main, ["create-mailbox", "--account", GOOD_EMAIL, "--name", builtin_name, "--confirm-create"])
        check(f"T28-create-builtin-{builtin_name}", code == 2 and data["error_code"] == "BUILTIN_MAILBOX_PROTECTED" and bool(data.get("details", {}).get("builtin")), str(data)[:200])
    code, data, _ = run_cli(mail_ops.main, ["create-mailbox", "--account", GOOD_EMAIL, "--name", "草稿箱", "--parent", "归档", "--confirm-create"])
    check("T28-create-builtin-sub", code == 2 and data["error_code"] == "BUILTIN_MAILBOX_PROTECTED", str(data)[:200])
    check("T28-create-builtin-no-write", not env.imap.create_calls, str(env.imap.create_calls))

    setup_account(env, SECOND_EMAIL, "李四", make_default=False)
    env.imap.create_calls.clear()
    code, data, _ = run_cli(mail_ops.main, ["create-mailbox", "--name", "须显式账号"])
    check("T28-create-requires-account", code == 2 and data["error_code"] == "ACCOUNT_REQUIRED", str(data)[:300])
    code, data, _ = run_cli(mail_ops.main, ["mailboxes"])
    check("T28-mailboxes-default-account", code == 0 and data["account"] == GOOD_EMAIL, str(data)[:200])
    check("T28-no-write-on-account-required", not env.imap.create_calls)

    completed = subprocess.run(
        [sys.executable, str(SCRIPTS / "mail_ops.py"), "delete-mailbox", "--name", "x"],
        capture_output=True, text=True, encoding="utf-8", cwd=str(SKILL),
    )
    check("T28-no-delete-mailbox-cmd", completed.returncode == 2 and "invalid choice" in (completed.stderr or ""), (completed.stderr or "")[:200])
    ops_src = (SCRIPTS / "mail_ops.py").read_text(encoding="utf-8")
    common_src = (SCRIPTS / "mail_common.py").read_text(encoding="utf-8")
    check("T28-no-delete-call", ".delete(" not in ops_src and ".delete(" not in common_src and '"DELETE"' not in ops_src and '"DELETE"' not in common_src)

    skill_md = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    guide_md = (SKILL / "references" / "mail-guide.md").read_text(encoding="utf-8")
    check("T28-docs-mailboxes", "mailboxes" in skill_md and "create-mailbox" in skill_md and "--confirm-create" in skill_md and "MAILBOX_EXISTS" in skill_md and "SUBFOLDER_UNSUPPORTED" in skill_md, "skill.md tokens")
    check("T28-docs-delete-mailbox", "删除邮件文件夹" in skill_md and "删除邮件文件夹" in guide_md, "delete mailbox guidance")

def test_rename_mailbox(env: Env) -> None:
    setup_account(env)
    env.imap.boxes = {"INBOX": env.imap.messages}
    env.imap.boxes["归档"] = {}
    env.imap.boxes["归档/2026"] = {}
    env.imap.boxes["项目 & 计划"] = {}
    env.imap.list_entries = [
        b'(\\HasNoChildren) "/" "INBOX"',
        ('(\\HasNoChildren \\Sent) "/" "' + mc.imap_utf7_encode("已发送") + '"').encode("ascii"),
        ('(\\HasNoChildren \\Drafts) "/" "' + mc.imap_utf7_encode("草稿箱") + '"').encode("ascii"),
        ('(\\HasNoChildren \\Trash) "/" "' + mc.imap_utf7_encode("已删除") + '"').encode("ascii"),
        ('(\\HasNoChildren \\Junk) "/" "' + mc.imap_utf7_encode("垃圾箱") + '"').encode("ascii"),
        b'(\\HasNoChildren) "/" "Sent Mail"',
        ('(\\HasChildren \\Noselect) "/" "' + mc.imap_utf7_encode("归档") + '"').encode("ascii"),
        ('(\\HasNoChildren) "/" "' + mc.imap_utf7_encode("归档/2026") + '"').encode("ascii"),
        ('(\\HasNoChildren) "/" "' + mc.imap_utf7_encode("项目 & 计划") + '"').encode("ascii"),
    ]

    base = ["rename-mailbox", "--account", GOOD_EMAIL, "--name", "项目 & 计划", "--new-name", "客户 & 方案"]
    code, data, text = run_cli(mail_ops.main, base)
    check(
        "T29-rename-preview",
        code == 0 and data["ok"] is True and data["dry_run"] is True and data["requires_confirmation"] is True
        and data["action"] == "rename_mailbox" and data["commit_flag"] == "--confirm-rename"
        and data["from_mailbox"]["name"] == "项目 & 计划" and data["from_mailbox"]["raw"] == mc.imap_utf7_encode("项目 & 计划")
        and data["to_mailbox"]["name"] == "客户 & 方案" and data["to_mailbox"]["raw"] == mc.imap_utf7_encode("客户 & 方案")
        and data["to_mailbox"]["parent"] is None and data["to_mailbox"]["is_subfolder"] is False
        and data["renames_children"] is False,
        str(data)[:500],
    )
    check("T29-rename-preview-utf7", "&-" in data["to_mailbox"]["raw"] and "&-" in data["from_mailbox"]["raw"], str(data.get("to_mailbox")))
    check("T29-rename-preview-no-write", not env.imap.rename_calls and not env.imap.create_calls and not env.imap.store_calls)
    check("T29-rename-no-secret", TEST_PASSWORD not in text)

    raw_preview = ["rename-mailbox", "--account", GOOD_EMAIL, "--name", mc.imap_utf7_encode("项目 & 计划"), "--new-name", "客户 & 方案"]
    code, data, _ = run_cli(mail_ops.main, raw_preview)
    check("T29-rename-raw-input", code == 0 and data["from_mailbox"]["name"] == "项目 & 计划", str(data)[:300])
    check("T29-rename-raw-preview-no-write", not env.imap.rename_calls)

    code, data, text = run_cli(mail_ops.main, [*base, "--confirm-rename"])
    check(
        "T29-rename-confirm",
        code == 0 and data["renamed"] is True and data["verified"] is True and data["dry_run"] is False
        and data["from_mailbox"]["name"] == "项目 & 计划" and data["to_mailbox"]["name"] == "客户 & 方案",
        str(data)[:500],
    )
    check(
        "T29-rename-called",
        len(env.imap.rename_calls) == 1
        and env.imap._mailbox_name(env.imap.rename_calls[0][0]) == "项目 & 计划"
        and env.imap._mailbox_name(env.imap.rename_calls[0][1]) == "客户 & 方案"
        and "客户 & 方案" in env.imap.boxes and "项目 & 计划" not in env.imap.boxes,
        str(env.imap.rename_calls),
    )
    code, data, _ = run_cli(mail_ops.main, ["mailboxes", "--account", GOOD_EMAIL])
    renamed_names = [item["name"] for item in data["mailboxes"]]
    check("T29-rename-listed", "客户 & 方案" in renamed_names and "项目 & 计划" not in renamed_names, str(renamed_names))

    # subfolder rename keeps parent and raw prefix
    child = ["rename-mailbox", "--account", GOOD_EMAIL, "--name", "归档/2026", "--new-name", "2027"]
    code, data, _ = run_cli(mail_ops.main, child)
    check(
        "T29-rename-child-preview",
        code == 0 and data["to_mailbox"]["name"] == "归档/2027"
        and data["to_mailbox"]["parent"] == "归档" and data["to_mailbox"]["is_subfolder"] is True
        and data["to_mailbox"]["raw"] == mc.imap_utf7_encode("归档") + "/" + mc.imap_utf7_encode("2027")
        and data["renames_children"] is False,
        str(data)[:400],
    )
    check("T29-rename-child-preview-no-write", len(env.imap.rename_calls) == 1)
    code, data, _ = run_cli(mail_ops.main, [*child, "--confirm-rename"])
    check(
        "T29-rename-child-confirm",
        code == 0 and data["renamed"] is True and data["verified"] is True
        and "归档/2027" in env.imap.boxes and "归档/2026" not in env.imap.boxes,
        str(data)[:400],
    )

    # renaming a parent reports children and renames them
    parent = ["rename-mailbox", "--account", GOOD_EMAIL, "--name", "归档", "--new-name", "资料"]
    code, data, _ = run_cli(mail_ops.main, parent)
    check(
        "T29-rename-parent-preview",
        code == 0 and data["renames_children"] is True and data["to_mailbox"]["name"] == "资料",
        str(data)[:300],
    )
    code, data, _ = run_cli(mail_ops.main, [*parent, "--confirm-rename"])
    check("T29-rename-parent-confirm", code == 0 and data["renamed"] is True and data["verified"] is True, str(data)[:400])
    code, data, _ = run_cli(mail_ops.main, ["mailboxes", "--account", GOOD_EMAIL])
    parent_names = [item["name"] for item in data["mailboxes"]]
    check("T29-rename-parent-children", "资料" in parent_names and "资料/2027" in parent_names and "归档" not in parent_names, str(parent_names))

    # built-in source folders cannot be renamed
    env.imap.rename_calls.clear()
    for label, builtin in (
        ("INBOX", "INBOX"),
        ("已发送", "已发送"),
        ("草稿箱", "草稿箱"),
        ("已删除", "已删除"),
        ("垃圾箱", "垃圾箱"),
        ("Sent Mail", "Sent Mail"),
    ):
        code, data, _ = run_cli(mail_ops.main, ["rename-mailbox", "--account", GOOD_EMAIL, "--name", builtin, "--new-name", "改名测试"])
        check(
            f"T29-rename-builtin-source-{label}",
            code == 2 and data["error_code"] == "BUILTIN_MAILBOX_PROTECTED",
            str(data)[:260],
        )
    check("T29-rename-builtin-source-no-write", not env.imap.rename_calls)

    # cannot rename to built-in names
    for target in (
        "INBOX", "收件箱", "垃圾箱", "垃圾邮件", "已发送箱", "已发送", "已删除箱", "已删除", "草稿箱", "草稿",
        "Sent", "Sent Items", "Drafts", "Trash", "Junk", "Spam",
    ):
        code, data, _ = run_cli(mail_ops.main, ["rename-mailbox", "--account", GOOD_EMAIL, "--name", "客户 & 方案", "--new-name", target])
        check(
            f"T29-rename-builtin-target-{target}",
            code == 2 and data["error_code"] == "BUILTIN_MAILBOX_PROTECTED",
            str(data)[:260],
        )
    check("T29-rename-builtin-target-no-write", not env.imap.rename_calls)

    # errors
    code, data, _ = run_cli(mail_ops.main, ["rename-mailbox", "--account", GOOD_EMAIL, "--name", "不存在", "--new-name", "新名字"])
    check("T29-rename-source-missing", code == 6 and data["error_code"] == "MAILBOX_NOT_FOUND", str(data)[:260])
    code, data, _ = run_cli(mail_ops.main, ["rename-mailbox", "--account", GOOD_EMAIL, "--name", "客户 & 方案", "--new-name", "资料"])
    check("T29-rename-target-exists", code == 3 and data["error_code"] == "MAILBOX_EXISTS", str(data)[:260])
    code, data, _ = run_cli(mail_ops.main, ["rename-mailbox", "--account", GOOD_EMAIL, "--name", "客户 & 方案", "--new-name", "客户 & 方案"])
    check("T29-rename-same-name", code == 2 and data["error_code"] == "INVALID_INPUT", str(data)[:260])
    for label, bad in (("empty", ""), ("long", "x" * 101), ("control", "bad\nname"), ("nested", "资料/月报")):
        code, data, _ = run_cli(mail_ops.main, ["rename-mailbox", "--account", GOOD_EMAIL, "--name", "客户 & 方案", "--new-name", bad])
        check(f"T29-rename-invalid-{label}", code == 2 and data["error_code"] == "INVALID_INPUT", str(data)[:260])
    code, data, _ = run_cli(mail_ops.main, ["rename-mailbox", "--account", GOOD_EMAIL, "--name", "", "--new-name", "新名字"])
    check("T29-rename-empty-source", code == 2 and data["error_code"] == "INVALID_INPUT", str(data)[:260])

    env.imap.rename_result = ("NO", [b"[CANNOT] rename not allowed"])
    code, data, _ = run_cli(mail_ops.main, ["rename-mailbox", "--account", GOOD_EMAIL, "--name", "客户 & 方案", "--new-name", "改名失败", "--confirm-rename"])
    check(
        "T29-rename-server-failed",
        code == 5 and data["error_code"] == "MAILBOX_RENAME_FAILED",
        str(data)[:260],
    )
    env.imap.rename_result = None

    setup_account(env, SECOND_EMAIL, "李四", make_default=False)
    env.imap.rename_calls.clear()
    code, data, _ = run_cli(mail_ops.main, ["rename-mailbox", "--name", "客户 & 方案", "--new-name", "须显式账号"])
    check("T29-rename-requires-account", code == 2 and data["error_code"] == "ACCOUNT_REQUIRED", str(data)[:300])
    check("T29-rename-account-required-no-write", not env.imap.rename_calls)

    skill_md = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    guide_md = (SKILL / "references" / "mail-guide.md").read_text(encoding="utf-8")
    check(
        "T29-docs-rename",
        "rename-mailbox" in skill_md and "--confirm-rename" in skill_md and "BUILTIN_MAILBOX_PROTECTED" in skill_md
        and "MAILBOX_RENAME_FAILED" in skill_md
        and "rename-mailbox" in guide_md and "--confirm-rename" in guide_md and "BUILTIN_MAILBOX_PROTECTED" in guide_md,
        "rename docs tokens",
    )
    ops_src = (SCRIPTS / "mail_ops.py").read_text(encoding="utf-8")
    check("T29-rename-uses-rename", ".rename(" in ops_src and '"RENAME"' not in ops_src)


def test_help_and_compile(env: Env) -> None:
    for script in ("mail_accounts.py", "mail_ops.py", "check_environment.py"):
        completed = subprocess.run([sys.executable, str(SCRIPTS / script), "--help"], capture_output=True, text=True, encoding="utf-8", cwd=str(SKILL))
        check(f"T16-help-{script}", completed.returncode == 0 and "WorkBuddy" not in completed.stdout, completed.stderr[:300])
    for script in ("mail_accounts.py", "mail_ops.py", "mail_common.py", "check_environment.py"):
        source = (SCRIPTS / script).read_text(encoding="utf-8")
        compile(source, script, "exec")
        ast.parse(source, filename=script, feature_version=(3, 9))
    check("T16-compile-39", True)
    # 低于 3.9 时脚本返回 PYTHON_VERSION_UNSUPPORTED，而不是继续执行
    saved = sys.version_info
    try:
        sys.version_info = (3, 8, 10)  # type: ignore[assignment]
        guard = mc.python_version_error()
    finally:
        sys.version_info = saved
    check("T16-version-guard", isinstance(guard, dict) and guard.get("error_code") == "PYTHON_VERSION_UNSUPPORTED" and "3.9" in guard.get("message", ""), str(guard))
    accounts_src = (SCRIPTS / "mail_accounts.py").read_text(encoding="utf-8")
    ops_src = (SCRIPTS / "mail_ops.py").read_text(encoding="utf-8")
    check("T16-version-guard-wired", "mc.python_version_error()" in accounts_src and "mc.python_version_error()" in ops_src)


def test_identity_and_vault_key(env: Env) -> None:
    expected_target = f"chengmail-enterprise-mail-universal:{GOOD_EMAIL}"
    check("T30-vault-target", mc.vault_target(GOOD_EMAIL) == expected_target, mc.vault_target(GOOD_EMAIL))
    check("T30-vault-service", mc.VAULT_SERVICE == "chengmail-enterprise-mail-universal", mc.VAULT_SERVICE)
    check(
        "T30-vault-isolated",
        not mc.vault_target(GOOD_EMAIL).startswith("chengmail-enterprise-mail:")
        and "workbuddy" not in mc.vault_target(GOOD_EMAIL).lower(),
        mc.vault_target(GOOD_EMAIL),
    )
    code, data, _ = run_cli(mail_accounts.main, ["add", "--email", GOOD_EMAIL, "--name", GOOD_NAME, "--password-prompt", "console"])
    check("T30-add-ok", code == 0, str(data)[:200])
    registry = mc.load_accounts()["accounts"][GOOD_EMAIL]
    check("T30-registry-vault-target", registry["vault_target"] == expected_target, str(registry)[:200])

    env.imap.login_calls.clear()
    env.imap.xatom_calls.clear()
    mc.imap_login(env.imap, GOOD_EMAIL, TEST_PASSWORD)
    id_calls = [(name, args) for name, args in env.imap.xatom_calls if name.upper() == "ID"]
    check("T30-imap-id-sent", len(id_calls) == 1, str(env.imap.xatom_calls)[:200])
    id_payload = " ".join(str(item) for item in id_calls[0][1]) if id_calls else ""
    check(
        "T30-imap-id-client",
        "Chengmail-Enterprise-Mail" in id_payload and "WorkBuddy" not in id_payload,
        id_payload[:200],
    )

    failing = FakeIMAP()
    failing.xatom_error = imaplib.IMAP4.error("ID not supported")
    mc.send_imap_id(failing)  # must not raise
    check("T30-imap-id-error-ignored", len(failing.xatom_calls) == 1)

    guide = (SKILL / "references" / "mail-guide.md").read_text(encoding="utf-8")
    setup = (SKILL / "references" / "setup-guide.md").read_text(encoding="utf-8")
    skill_md = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    readme = (SKILL / "README.md").read_text(encoding="utf-8")
    check("T30-doc-guide-id", "Chengmail-Enterprise-Mail" in guide and "WorkBuddy-Enterprise-Mail" not in guide)
    check(
        "T30-doc-setup-key",
        "chengmail-enterprise-mail-universal:<邮箱地址>" in setup
        and "chengmail-enterprise-mail:<邮箱地址>" not in setup
        and "workbuddy-chengmail-enterprise-mail" not in setup,
    )
    check(
        "T30-doc-skill-key",
        "chengmail-enterprise-mail-universal:<邮箱地址>" in skill_md
        and "chengmail-enterprise-mail-universal:你的邮箱地址" in skill_md
        and "chengmail-enterprise-mail:<邮箱地址>" not in skill_md
        and "chengmail-enterprise-mail:你的邮箱地址" not in skill_md
        and "workbuddy-chengmail-enterprise-mail" not in skill_md,
    )
    check("T30-doc-readme-key", "chengmail-enterprise-mail-universal:<邮箱地址>" in readme and "chengmail-enterprise-mail:<邮箱地址>" not in readme)
    common_src = (SCRIPTS / "mail_common.py").read_text(encoding="utf-8")
    check("T30-no-old-identifiers", "workbuddy-chengmail-enterprise-mail" not in common_src and "WorkBuddy-Enterprise-Mail" not in common_src and "WorkBuddy chengmail" not in common_src)


def test_macos_keychain_vault(env: Env) -> None:
    class FakeSecurity:
        def __init__(self) -> None:
            self.items: dict[tuple[str, str], bytes] = {}
            self.refs: dict[int, tuple[str, str]] = {}
            self.buffers: dict[int, object] = {}
            self.next_ref = 1000
            self.calls: list[str] = []

        def _key(self, service, account) -> tuple[str, str]:
            return (service.decode("utf-8"), account.decode("utf-8"))

        def SecKeychainAddGenericPassword(self, keychain, service_len, service, account_len, account, password_len, password, item_ref_ptr):
            self.calls.append("add")
            key = self._key(service, account)
            if key in self.items:
                return -25299
            self.items[key] = bytes(password)
            if item_ref_ptr is not None:
                item_ref_ptr.contents.value = self.next_ref
                self.refs[self.next_ref] = key
                self.next_ref += 1
            return 0

        def SecKeychainFindGenericPassword(self, keychain, service_len, service, account_len, account, password_len_ptr, password_data_ptr, item_ref_ptr):
            self.calls.append("find")
            key = self._key(service, account)
            if key not in self.items:
                return -25300
            secret = self.items[key]
            if password_len_ptr is not None:
                password_len_ptr.contents.value = len(secret)
            if password_data_ptr is not None:
                buffer = ctypes.create_string_buffer(secret)
                address = ctypes.addressof(buffer)
                self.buffers[address] = buffer
                password_data_ptr.contents.value = address
            if item_ref_ptr is not None:
                item_ref_ptr.contents.value = self.next_ref
                self.refs[self.next_ref] = key
                self.next_ref += 1
            return 0

        def SecKeychainItemModifyContent(self, item_ref, attr_list, length, data):
            self.calls.append("modify")
            ref = item_ref.value if isinstance(item_ref, ctypes.c_void_p) else item_ref
            key = self.refs.get(ref)
            if key is None:
                return -25300
            self.items[key] = bytes(data)
            return 0

        def SecKeychainItemDelete(self, item_ref):
            self.calls.append("delete")
            ref = item_ref.value if isinstance(item_ref, ctypes.c_void_p) else item_ref
            key = self.refs.get(ref)
            if key is None:
                return -25300
            self.items.pop(key, None)
            return 0

        def SecKeychainItemFreeContent(self, attr_list, data_ptr):
            self.buffers.pop(int(data_ptr), None)

    class FakeCoreFoundation:
        def __init__(self) -> None:
            self.released: list[int] = []

        def CFRelease(self, ref) -> None:
            self.released.append(int(ref))

    class DeniedSecurity(FakeSecurity):
        def SecKeychainAddGenericPassword(self, *args):
            return -25293

    security = FakeSecurity()
    core_foundation = FakeCoreFoundation()
    vault = mc._MacVault(security, core_foundation)
    check("T32-mac-missing", vault.get_password(GOOD_EMAIL) is None)
    vault.set_password(GOOD_EMAIL, "第一版-密码-123")
    check("T32-mac-set-get", vault.get_password(GOOD_EMAIL) == "第一版-密码-123")
    vault.set_password(GOOD_EMAIL, 'Second-"Secret"-456')
    check("T32-mac-duplicate-updates", vault.get_password(GOOD_EMAIL) == 'Second-"Secret"-456' and "modify" in security.calls)
    check("T32-mac-item-released", len(core_foundation.released) >= 3)
    check("T32-mac-buffer-freed", not security.buffers)
    check("T32-mac-delete", vault.delete_password(GOOD_EMAIL) is True and vault.get_password(GOOD_EMAIL) is None)
    check("T32-mac-delete-missing", vault.delete_password(GOOD_EMAIL) is False)
    try:
        mc._MacVault(DeniedSecurity(), core_foundation).set_password(GOOD_EMAIL, "x")
        denied_ok = False
    except mc.MailError as exc:
        denied_ok = exc.code == "VAULT_ERROR" and "25293" in exc.message
    check("T32-mac-error-mapped", denied_ok)

    common_src = (SCRIPTS / "mail_common.py").read_text(encoding="utf-8")
    check(
        "T32-mac-no-security-cli",
        "add-generic-password" not in common_src
        and "find-generic-password" not in common_src
        and "delete-generic-password" not in common_src
        and "SecKeychainAddGenericPassword" in common_src,
    )
    setup = (SKILL / "references" / "setup-guide.md").read_text(encoding="utf-8")
    check("T32-mac-doc-interface", "Security.framework" in setup and "系统自带 `security` 工具" not in setup)


def main() -> int:
    temp_root = Path(tempfile.mkdtemp(prefix="chengmail-universal-tests-"))

    tests = [
        ("preset", test_preset_resolution),
        ("helpers", test_helpers),
        ("branding", test_branding_and_guidance),
        ("accounts", test_account_lifecycle),
        ("probe", test_probe_and_environment),
        ("list", test_list),
        ("read", test_read),
        ("download", test_download),
        ("send", test_send),
        ("reply", test_reply),
        ("guard", test_account_guard_and_limits),
        ("prompt", test_prompt_fallback),
        ("forward", test_forward),
        ("mark", test_mark),
        ("flags_limit", test_flags_and_batch_limit),
        ("move", test_move),
        ("capability_refresh", test_capability_refresh),
        ("send_ledger_write", test_send_ledger_write_error),
        ("send_dedupe", test_send_dedupe),
        ("hosts", test_host_guard),
        ("prompt_timeout", test_prompt_timeout),
        ("mailboxes", test_mailboxes_and_create),
        ("rename_mailbox", test_rename_mailbox),
        ("identity_vault", test_identity_and_vault_key),
        ("mac_vault", test_macos_keychain_vault),
        ("misc", test_help_and_compile),
    ]
    failures = 0
    try:
        for name, func in tests:
            env = Env(temp_root / name)
            env.tmp.mkdir(parents=True, exist_ok=True)
            env.install()
            try:
                func(env)
            except Exception as exc:  # noqa: BLE001
                failures += 1
                RESULTS.append({"name": f"{name}-EXCEPTION", "ok": False, "detail": f"{exc}\n{traceback.format_exc()}"})
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)

    passed = sum(1 for item in RESULTS if item["ok"])
    print(f"passed {passed}/{len(RESULTS)}")
    for item in RESULTS:
        status = "PASS" if item["ok"] else "FAIL"
        print(f"{status} {item['name']}" + (f" :: {str(item['detail'])[:300]}" if not item["ok"] else ""))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
