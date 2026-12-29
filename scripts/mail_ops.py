#!/usr/bin/env python3
"""Enterprise mailbox operations: list, read, download attachments, send, reply, forward, mark (read/unread, flag/unflag), move, mailboxes, create-mailbox, rename-mailbox."""

from __future__ import annotations

import argparse
import datetime as dt
import email
import email.policy
import email.utils
import hashlib
import imaplib
import json
import mimetypes
import os
import re
import smtplib
import sys
import time
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mail_common as mc  # noqa: E402

MAX_LIST_LIMIT = 100
MAX_RECIPIENTS = 50
MAX_ATTACHMENTS = 20
MAX_MARK_UIDS = 100
MAX_MOVE_UIDS = 20
MAX_MAILBOX_NAME_CHARS = 100
MAX_QUOTE_CHARS = 12000
SENT_DEDUPE_RETRIES = 5
SENT_DEDUPE_DELAY = 0.5
SEND_LEDGER_LIMIT = 200
KNOWN_UNSENT_CODES = {"SENDER_REFUSED", "ALL_RECIPIENTS_REFUSED", "SMTP_SEND_FAILED"}
DEFAULT_READ_MAX_CHARS = 20000
DEFAULT_MAX_MESSAGE_BYTES = 50 * 1024 * 1024
MAX_MESSAGE_BYTES_CEILING = 100 * 1024 * 1024
DEFAULT_MAX_SEND_BYTES = 25 * 1024 * 1024
MAX_SEND_BYTES_CEILING = 50 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_BODY_FILE_CHARS = 200000
USER_AGENT = "ChengmailAgent"
MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}


def emit(payload: dict[str, Any], exit_code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return exit_code


# ---------------------------------------------------------------------------
# Dates and IMAP search / fetch helpers
# ---------------------------------------------------------------------------


def parse_date_arg(value: str, flag: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value.strip())
    except ValueError:
        raise mc.MailError(f"{flag} 日期格式应为 YYYY-MM-DD，当前：{value!r}", "INVALID_DATE", 2)


def imap_search_date_format(value: dt.date) -> str:
    return f"{value.day:02d}-{MONTH_NAMES[value.month - 1]}-{value.year}"


def parse_internaldate(raw: str) -> dt.datetime | None:
    try:
        date_part, time_part, tz_part = raw.strip().split()
        day_text, month_text, year_text = date_part.split("-")
        hour, minute, second = (int(part) for part in time_part.split(":"))
        month_index = [name.lower() for name in MONTH_NAMES].index(month_text.lower()[:3]) + 1
        sign = 1 if tz_part[0] == "+" else -1
        offset = dt.timedelta(hours=int(tz_part[1:3]), minutes=int(tz_part[3:5])) * sign
        return dt.datetime(int(year_text), month_index, int(day_text), hour, minute, second, tzinfo=dt.timezone(offset))
    except (ValueError, IndexError):
        return None


def search_criteria(args: argparse.Namespace) -> tuple[list[str], list[tuple[str, str]]]:
    simple: list[str] = []
    text_items: list[tuple[str, str]] = []
    if getattr(args, "unread", False):
        simple.append("UNSEEN")
    if getattr(args, "since", None):
        since = parse_date_arg(args.since, "--since")
        simple.append("SINCE " + imap_search_date_format(since))
    if getattr(args, "before", None):
        before = parse_date_arg(args.before, "--before")
        simple.append("BEFORE " + imap_search_date_format(before))
    if getattr(args, "from_", None):
        text_items.append(("FROM", args.from_.strip()))
    if getattr(args, "subject", None):
        text_items.append(("SUBJECT", args.subject.strip()))
    if getattr(args, "text", None):
        text_items.append(("TEXT", args.text.strip()))
    return simple, text_items


def quote_imap_bytes(value: bytes) -> bytes:
    return b'"' + value.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'


def parse_search_uids(data: Any) -> list[int]:
    chunks = [item for item in (data or []) if isinstance(item, bytes)]
    joined = b" ".join(chunks)
    return sorted(int(token) for token in joined.split() if token.isdigit())


def run_uid_search(connection: imaplib.IMAP4, simple: list[str], text_items: list[tuple[str, str]]) -> list[int]:
    if not text_items:
        tokens = [item.encode("ascii") for item in simple] or [b"ALL"]
        typ, data = connection.uid("SEARCH", None, *tokens)
        if typ != "OK":
            raise mc.MailError(f"邮件搜索失败：{str(data)[:200]}", "SEARCH_UNSUPPORTED", 5)
        return parse_search_uids(data)
    needs_charset = any(not value.isascii() for _, value in text_items) or any(not item.isascii() for item in simple)
    charsets: list[str | None] = ["UTF-8", "GB18030"] if needs_charset else [None]
    last_error = ""
    for charset in charsets:
        try:
            tokens: list[bytes] = []
            if charset:
                tokens.extend([b"CHARSET", charset.encode("ascii")])
            tokens.extend(item.encode("ascii") for item in simple)
            encoding = charset or "ascii"
            for key, value in text_items:
                tokens.append(key.encode("ascii") + b" " + quote_imap_bytes(value.encode(encoding)))
            typ, data = connection.uid("SEARCH", None, *tokens)
            if typ == "OK":
                return parse_search_uids(data)
            last_error = str(data)
        except (imaplib.IMAP4.error, UnicodeEncodeError) as exc:
            last_error = str(exc)
    raise mc.MailError(
        f"邮件关键词搜索失败：{last_error[:200]}",
        "SEARCH_UNSUPPORTED",
        5,
        "去掉关键词或改用 --from / --since / --before / --unread 等筛选条件后重试",
    )


def parse_sort_uids(data: Any) -> list[int]:
    chunks = [item for item in (data or []) if isinstance(item, bytes)]
    joined = b" ".join(chunks)
    ordered: list[int] = []
    seen: set[int] = set()
    for token in joined.split():
        if token.isdigit():
            value = int(token)
            if value not in seen:
                seen.add(value)
                ordered.append(value)
    return ordered


def run_uid_sort(connection: imaplib.IMAP4, simple: list[str], text_items: list[tuple[str, str]]) -> list[int] | None:
    capabilities = mc.connection_capabilities(connection)
    if "SORT" not in capabilities:
        return None
    needs_charset = any(not value.isascii() for _, value in text_items) or any(not item.isascii() for item in simple)
    charsets = ["UTF-8", "GB18030"] if needs_charset else ["UTF-8"]
    for charset in charsets:
        try:
            tokens: list[bytes] = [b"(REVERSE ARRIVAL)", charset.encode("ascii")]
            if not simple and not text_items:
                tokens.append(b"ALL")
            tokens.extend(item.encode("ascii") for item in simple)
            for key, value in text_items:
                tokens.append(key.encode("ascii") + b" " + quote_imap_bytes(value.encode(charset)))
            typ, data = connection.uid("SORT", *tokens)
        except (imaplib.IMAP4.error, UnicodeEncodeError):
            continue
        if typ == "OK":
            return parse_sort_uids(data)
    return None


def fetch_summary(connection: imaplib.IMAP4, uid: int) -> dict[str, Any] | None:
    typ, data = connection.uid(
        "FETCH",
        str(uid),
        "(UID INTERNALDATE RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)])",
    )
    if typ != "OK":
        return None
    meta = ""
    header_bytes: bytes | None = None
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            meta = item[0].decode("utf-8", errors="replace") if isinstance(item[0], bytes) else str(item[0])
            header_bytes = bytes(item[1])
            break
        if isinstance(item, bytes):
            meta += item.decode("utf-8", errors="replace")
    if header_bytes is None:
        return None
    size_match = re.search(r"RFC822\.SIZE\s+(\d+)", meta, re.IGNORECASE)
    uid_match = re.search(r"\bUID\s+(\d+)", meta, re.IGNORECASE)
    date_match = re.search(r'INTERNALDATE\s+"([^"]+)"', meta, re.IGNORECASE)
    internal_date = parse_internaldate(date_match.group(1)) if date_match else None
    headers = email.message_from_bytes(header_bytes, policy=email.policy.default)
    header_date = None
    try:
        raw_date = headers.get("Date")
        if raw_date:
            parsed = email.utils.parsedate_to_datetime(str(raw_date))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            header_date = parsed
    except (TypeError, ValueError, IndexError):
        header_date = None
    effective_date = internal_date or header_date
    return {
        "uid": int(uid_match.group(1)) if uid_match else uid,
        "internal_date": internal_date,
        "sort_time": effective_date.timestamp() if effective_date else 0.0,
        "size": int(size_match.group(1)) if size_match else 0,
        "from": header_addresses(headers, "From"),
        "to": header_addresses(headers, "To"),
        "subject": header_text(headers, "Subject"),
        "message_id": header_text(headers, "Message-ID"),
    }


def format_iso(value: dt.datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value else None


def header_text(msg: Any, name: str) -> str:
    value = msg.get(name)
    if value is None:
        return ""
    return " ".join(str(value).split())


def header_addresses(msg: Any, name: str) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    for header in msg.get_all(name, []) or []:
        parsed = getattr(header, "addresses", None)
        try:
            if parsed:
                for address in parsed:
                    if address.addr_spec:
                        results.append({"name": address.display_name or "", "address": address.addr_spec})
                continue
        except (AttributeError, TypeError, ValueError):
            pass
        try:
            for display, address in email.utils.getaddresses([str(header)]):
                if address:
                    results.append({"name": display or "", "address": address})
        except (TypeError, ValueError):
            continue
    return results


# ---------------------------------------------------------------------------
# Message parsing helpers
# ---------------------------------------------------------------------------


def bucket_name(uid: int, mailbox: str) -> dict[str, Any]:
    return {"uid": uid, "mailbox": mailbox}


def extract_literal(data: Any) -> tuple[str, bytes | None]:
    meta = ""
    literal: bytes | None = None
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            meta = item[0].decode("utf-8", errors="replace") if isinstance(item[0], bytes) else str(item[0])
            literal = bytes(item[1])
            break
        if isinstance(item, bytes):
            meta += item.decode("utf-8", errors="replace")
    return meta, literal


def fetch_full_message(connection: imaplib.IMAP4, uid: int, max_bytes: int) -> bytes:
    typ, size_data = connection.uid("FETCH", str(uid), "(RFC822.SIZE)")
    if typ == "OK":
        size_meta = " ".join(
            item.decode("utf-8", errors="replace") if isinstance(item, bytes) else str(item)
            for item in (size_data or [])
        )
        match = re.search(r"RFC822\.SIZE\s+(\d+)", size_meta, re.IGNORECASE)
        if match and int(match.group(1)) > max_bytes:
            raise mc.MailError(
                f"邮件大小 {int(match.group(1))} 字节，超过本次上限 {max_bytes} 字节",
                "MESSAGE_TOO_LARGE",
                2,
                "如确认需要读取，可调高 --max-bytes（例如 104857600）后重试",
            )
    typ, data = connection.uid("FETCH", str(uid), "(BODY.PEEK[])")
    if typ != "OK":
        raise mc.MailError(f"读取邮件 UID {uid} 失败", "FETCH_FAILED", 5)
    _meta, literal = extract_literal(data)
    if literal is None:
        raise mc.MailError(
            f"未找到 UID {uid} 对应的邮件",
            "MESSAGE_NOT_FOUND",
            6,
            "先运行 list 查看当前文件夹中的 UID；不同文件夹的 UID 不通用",
        )
    if len(literal) > max_bytes:
        raise mc.MailError(f"邮件大小超过本次上限 {max_bytes} 字节", "MESSAGE_TOO_LARGE", 2, "调高 --max-bytes 后重试")
    return literal


def decode_part_text(part: Any) -> str:
    try:
        content = part.get_content()
        if isinstance(content, str):
            return content
    except (LookupError, UnicodeError, ValueError):
        pass
    payload = part.get_payload(decode=True) or b""
    candidates = [part.get_content_charset(), "utf-8", "gb18030"]
    for charset in candidates:
        if not charset:
            continue
        try:
            return payload.decode(charset)
        except (LookupError, UnicodeDecodeError):
            continue
    return payload.decode("utf-8", errors="replace")


class _HTMLTextExtractor(HTMLParser):
    BLOCKS = {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "blockquote", "pre", "hr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "head"}:
            self._skip += 1
            return
        if tag == "br":
            self.chunks.append("\n")
        elif tag in self.BLOCKS:
            self.chunks.append("\n")
        if tag == "li" and not self._skip:
            self.chunks.append("- ")
        elif tag in {"td", "th"} and not self._skip:
            self.chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "head"}:
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCKS:
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.chunks.append(data)


def html_to_text(raw_html: str) -> str:
    parser = _HTMLTextExtractor()
    try:
        parser.feed(raw_html)
        parser.close()
    except Exception:
        return raw_html
    text = "".join(parser.chunks).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def list_attachment_parts(msg: Any) -> list[dict[str, Any]]:
    attachments: list[dict[str, Any]] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        disposition = part.get_content_disposition()
        try:
            filename = part.get_filename()
        except Exception:
            filename = None
        if isinstance(filename, bytes):
            filename = filename.decode("utf-8", errors="replace")
        if disposition == "attachment" or (filename and disposition is None):
            payload = part.get_payload(decode=True) or b""
            attachments.append(
                {
                    "index": len(attachments) + 1,
                    "filename": filename or f"attachment_{len(attachments) + 1}",
                    "content_type": part.get_content_type(),
                    "size": len(payload),
                    "payload": payload,
                }
            )
    return attachments


def extract_text_body(msg: Any) -> tuple[str, str]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        disposition = part.get_content_disposition()
        try:
            filename = part.get_filename()
        except Exception:
            filename = None
        if disposition == "attachment" or (filename and disposition is None):
            continue
        content_type = part.get_content_type()
        if content_type == "text/plain":
            plain_parts.append(decode_part_text(part))
        elif content_type == "text/html":
            html_parts.append(decode_part_text(part))
    if any(part.strip() for part in plain_parts):
        return "\n".join(part for part in plain_parts if part.strip()), "text/plain"
    if html_parts:
        return html_to_text("\n".join(html_parts)), "text/html 已转为纯文本"
    return "", "无正文"


def describe_message(msg: Any, raw_size: int, max_chars: int) -> dict[str, Any]:
    body, body_format = extract_text_body(msg)
    total_chars = len(body)
    truncated = total_chars > max_chars
    attachments = [
        {
            "index": item["index"],
            "filename": item["filename"],
            "content_type": item["content_type"],
            "size": item["size"],
        }
        for item in list_attachment_parts(msg)
    ]
    return {
        "size": raw_size,
        "headers": {
            "from": header_addresses(msg, "From"),
            "to": header_addresses(msg, "To"),
            "cc": header_addresses(msg, "Cc"),
            "reply_to": header_addresses(msg, "Reply-To"),
            "subject": header_text(msg, "Subject"),
            "date": header_text(msg, "Date"),
            "message_id": header_text(msg, "Message-ID"),
            "in_reply_to": header_text(msg, "In-Reply-To"),
            "references": header_text(msg, "References"),
        },
        "body_text": body[:max_chars],
        "body_format": body_format,
        "body_chars_total": total_chars,
        "truncated": truncated,
        "attachments": attachments,
    }


# ---------------------------------------------------------------------------
# list / read / download
# ---------------------------------------------------------------------------


def handle_list(args: argparse.Namespace) -> int:
    if not 1 <= args.limit <= MAX_LIST_LIMIT:
        raise mc.MailError(f"--limit 必须在 1 到 {MAX_LIST_LIMIT} 之间", "INVALID_INPUT", 2)
    _, email_value, account = mc.select_account(args.account)
    password = mc.get_password(email_value)
    simple, text_items = search_criteria(args)
    with mc.imap_session(account, password, args.timeout) as connection:
        mc.select_mailbox(connection, args.mailbox)
        ordered_uids = run_uid_sort(connection, simple, text_items)
        if ordered_uids is None:
            matched_uids = run_uid_search(connection, simple, text_items)
            total_matched = len(matched_uids)
            window = max(args.limit * 3, 30)
            candidates = matched_uids[-min(total_matched, window):]
            ordered_uids = list(reversed(candidates))
        else:
            total_matched = len(ordered_uids)
            ordered_uids = ordered_uids[: args.limit]
        records: list[dict[str, Any]] = []
        for uid in ordered_uids:
            summary = fetch_summary(connection, uid)
            if summary:
                records.append(summary)
    records.sort(key=lambda item: (item["sort_time"], item["uid"]), reverse=True)
    selected = records[: args.limit]
    messages = [
        {
            "uid": item["uid"],
            "internal_date": format_iso(item["internal_date"]),
            "size": item["size"],
            "from": item["from"],
            "to": item["to"],
            "subject": item["subject"],
            "message_id": item["message_id"],
        }
        for item in selected
    ]
    return emit(
        {
            "ok": True,
            "account": email_value,
            "mailbox": args.mailbox,
            "total_matched": total_matched,
            "limit": args.limit,
            "order": "internal_date_desc",
            "messages": messages,
        }
    )


def validate_message_byte_limit(value: int) -> None:
    if value <= 0 or value > MAX_MESSAGE_BYTES_CEILING:
        raise mc.MailError(
            f"--max-bytes 必须在 1 到 {MAX_MESSAGE_BYTES_CEILING} 之间",
            "INVALID_INPUT",
            2,
            "单封邮件读取上限最高 100MB；更大的邮件建议到网页邮箱 https://mail.chengmail.cn 查看",
        )


def validate_send_byte_limit(value: int) -> None:
    if value <= 0 or value > MAX_SEND_BYTES_CEILING:
        raise mc.MailError(
            f"--max-send-bytes 必须在 1 到 {MAX_SEND_BYTES_CEILING} 之间",
            "INVALID_INPUT",
            2,
            "单封邮件发送上限最高 50MB；更大的邮件请压缩或拆分附件",
        )


def handle_read(args: argparse.Namespace) -> int:
    if args.uid <= 0:
        raise mc.MailError("--uid 必须是正整数", "INVALID_INPUT", 2)
    if args.max_chars < 200 or args.max_chars > 500000:
        raise mc.MailError("--max-chars 必须在 200 到 500000 之间", "INVALID_INPUT", 2)
    validate_message_byte_limit(args.max_bytes)
    _, email_value, account = mc.select_account(args.account)
    password = mc.get_password(email_value)
    with mc.imap_session(account, password, args.timeout) as connection:
        mc.select_mailbox(connection, args.mailbox)
        raw = fetch_full_message(connection, args.uid, args.max_bytes)
    message = email.message_from_bytes(raw, policy=email.policy.default)
    described = describe_message(message, len(raw), args.max_chars)
    payload: dict[str, Any] = {"ok": True, "account": email_value, "uid": args.uid, "mailbox": args.mailbox}
    payload.update(described)
    return emit(payload)


def sanitize_filename(name: str, fallback: str) -> str:
    value = (name or "").replace("\\", "/").split("/")[-1]
    value = "".join(character for character in value if ord(character) >= 32 and character not in '<>:"|?*')
    value = value.strip().strip(".").strip()
    if not value:
        value = fallback
    stem, dot, suffix = value.rpartition(".")
    if not dot:
        stem, suffix = value, ""
    if stem.upper() in WINDOWS_RESERVED:
        stem = "_" + stem
    if len(suffix) > 20:
        suffix = ""
    max_stem = max(1, 150 - (len(suffix) + (1 if suffix else 0)))
    stem = stem[:max_stem].rstrip(" .") or fallback
    return f"{stem}.{suffix}" if suffix else stem


def split_stem_ext(filename: str) -> tuple[str, str]:
    stem, dot, suffix = filename.rpartition(".")
    if not dot:
        return filename, ""
    return stem, "." + suffix


def open_unique_file(directory: Path, filename: str) -> tuple[Path, Any]:
    stem, suffix = split_stem_ext(filename)
    counter = 0
    while counter <= 999:
        candidate_name = filename if counter == 0 else f"{stem} ({counter}){suffix}"
        candidate = directory / candidate_name
        try:
            handle = open(candidate, "xb")
            return candidate, handle
        except FileExistsError:
            counter += 1
        except OSError as exc:
            raise mc.MailError(f"无法在目标目录创建文件：{exc}", "FILE_WRITE_FAILED", 5)
    raise mc.MailError("同名文件过多，无法生成不冲突的文件名", "FILE_WRITE_FAILED", 5)


def select_attachments(attachments: list[dict[str, Any]], args: argparse.Namespace) -> list[dict[str, Any]]:
    if args.all:
        return attachments
    if args.index:
        selected: list[dict[str, Any]] = []
        available = {item["index"] for item in attachments}
        for index in args.index:
            match = next((item for item in attachments if item["index"] == index), None)
            if match is None:
                raise mc.MailError(
                    f"附件序号 {index} 不存在，可用序号：{sorted(available) or '无'}",
                    "ATTACHMENT_NOT_FOUND",
                    6,
                    "先运行 read 查看附件列表中的 index",
                )
            selected.append(match)
        return selected
    if args.name:
        keyword = args.name.strip().lower()
        matched = [item for item in attachments if keyword in item["filename"].lower()]
        if not matched:
            raise mc.MailError(
                f"没有文件名包含 {args.name!r} 的附件",
                "ATTACHMENT_NOT_FOUND",
                6,
                "文件名：" + ("；".join(item["filename"] for item in attachments) or "无"),
            )
        return matched
    raise mc.MailError(
        "需要指定要下载的附件",
        "INVALID_INPUT",
        2,
        "使用 --all 下载全部，或 --index 1 --index 2 指定序号，或 --name 关键词筛选",
    )


def handle_download(args: argparse.Namespace) -> int:
    if args.uid <= 0:
        raise mc.MailError("--uid 必须是正整数", "INVALID_INPUT", 2)
    for index in args.index:
        if index <= 0:
            raise mc.MailError("--index 必须是正整数", "INVALID_INPUT", 2)
    validate_message_byte_limit(args.max_bytes)
    _, email_value, account = mc.select_account(args.account, require_explicit=True)
    password = mc.get_password(email_value)
    with mc.imap_session(account, password, args.timeout) as connection:
        mc.select_mailbox(connection, args.mailbox)
        raw = fetch_full_message(connection, args.uid, args.max_bytes)
    message = email.message_from_bytes(raw, policy=email.policy.default)
    attachments = list_attachment_parts(message)
    if not attachments:
        raise mc.MailError("这封邮件没有可下载的附件", "ATTACHMENT_NOT_FOUND", 6, "内嵌签名图片或正文图片不列为附件")
    selected = select_attachments(attachments, args)
    out_dir = Path(args.out).expanduser()
    if out_dir.exists() and not out_dir.is_dir():
        raise mc.MailError(f"下载目标不是目录：{out_dir}", "INVALID_INPUT", 2, "换一个目录作为 --out")
    resolved_out = out_dir.resolve(strict=False)
    plan: list[dict[str, Any]] = []
    used_names: set[str] = set()
    for item in selected:
        safe_name = sanitize_filename(item["filename"], f"attachment_{item['index']}")
        candidate = safe_name
        counter = 0
        existing = {path.name.lower() for path in (out_dir.iterdir() if out_dir.is_dir() else []) if not path.is_dir()}
        combined = existing | {name.lower() for name in used_names}
        stem, suffix = split_stem_ext(safe_name)
        while candidate.lower() in combined and counter <= 999:
            counter += 1
            candidate = f"{stem} ({counter}){suffix}"
        used_names.add(candidate)
        plan.append(
            {
                "index": item["index"],
                "filename": item["filename"],
                "saved_name": candidate,
                "bytes": item["size"],
                "content_type": item["content_type"],
                "payload": item["payload"],
            }
        )
    if not args.confirm_download:
        return emit(
            {
                "ok": True,
                "dry_run": True,
                "requires_confirmation": True,
                "account": email_value,
                "uid": args.uid,
                "mailbox": args.mailbox,
                "out_dir": str(resolved_out),
                "out_dir_exists": out_dir.is_dir(),
                "items": [{key: value for key, value in item.items() if key != "payload"} for item in plan],
                "next_step": "向用户展示目标目录、文件名和大小并取得明确同意后，重新运行相同命令并追加 --confirm-download",
            }
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: list[dict[str, Any]] = []
    for item in plan:
        safe_name = sanitize_filename(item["saved_name"], f"attachment_{item['index']}")
        path, handle = open_unique_file(out_dir, safe_name)
        try:
            with handle:
                handle.write(item["payload"])
        except OSError as exc:
            try:
                path.unlink()
            except OSError:
                pass
            raise mc.MailError(f"写入附件 {path.name} 失败：{exc}", "FILE_WRITE_FAILED", 5)
        saved.append(
            {
                "index": item["index"],
                "filename": item["filename"],
                "path": str(path.resolve()),
                "bytes": item["bytes"],
                "content_type": item["content_type"],
            }
        )
    return emit(
        {
            "ok": True,
            "dry_run": False,
            "account": email_value,
            "uid": args.uid,
            "mailbox": args.mailbox,
            "out_dir": str(resolved_out),
            "saved": saved,
        }
    )


# ---------------------------------------------------------------------------
# Message composition and sending
# ---------------------------------------------------------------------------


def decode_smtp_response(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def parse_recipients(values: list[str] | None, label: str) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in values or []:
        chunk = str(raw).strip()
        if not chunk:
            continue
        if any(character in chunk for character in "\r\n"):
            raise mc.MailError(f"{label} 地址包含换行符", "INVALID_INPUT", 2)
        pairs = email.utils.getaddresses([chunk])
        if not pairs:
            raise mc.MailError(f"{label} 地址格式不正确：{chunk!r}", "INVALID_INPUT", 2)
        for display, address in pairs:
            address = address.strip()
            if not address:
                continue
            if any(character in address for character in "\r\n\t ") or "@" not in address:
                raise mc.MailError(f"{label} 地址格式不正确：{chunk!r}", "INVALID_INPUT", 2)
            key = address.lower()
            if key in seen:
                continue
            seen.add(key)
            results.append({"name": display or "", "address": address})
    return results


def format_address_list(addresses: list[dict[str, str]]) -> str:
    return ", ".join(email.utils.formataddr((item["name"], item["address"])) if item["name"] else item["address"] for item in addresses)


def read_body_file(path_text: str) -> str:
    path = Path(path_text).expanduser()
    if not path.is_file():
        raise mc.MailError(f"正文文件不存在：{path_text}", "BODY_FILE_NOT_FOUND", 2, "把正文写入 UTF-8 文本文件后传入 --body-file")
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        raise mc.MailError("正文文件不是有效的 UTF-8 文本", "BODY_FILE_INVALID", 2, "另存为 UTF-8 编码后重试")
    except OSError as exc:
        raise mc.MailError(f"无法读取正文文件：{exc}", "BODY_FILE_INVALID", 2)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        raise mc.MailError("正文内容为空", "BODY_EMPTY", 2, "写入邮件正文后再发送")
    if len(text) > MAX_BODY_FILE_CHARS:
        raise mc.MailError(f"正文超过 {MAX_BODY_FILE_CHARS} 字符上限", "BODY_TOO_LONG", 2, "精简正文或改为附件发送")
    return text


def load_attachment_files(paths: list[str] | None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for raw in paths or []:
        if len(items) >= MAX_ATTACHMENTS:
            raise mc.MailError(
                f"附件数量超过 {MAX_ATTACHMENTS} 个上限",
                "TOO_MANY_ATTACHMENTS",
                2,
                "把多个文件打包成一个压缩包，或删掉不需要的附件后重试",
            )
        path = Path(raw).expanduser()
        if not path.is_file():
            raise mc.MailError(f"附件不存在或不是文件：{raw}", "ATTACHMENT_NOT_FOUND", 2)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise mc.MailError(f"无法读取附件 {raw}：{exc}", "ATTACHMENT_READ_FAILED", 2)
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise mc.MailError(f"单个附件超过 20MB 上限：{path.name}", "ATTACHMENT_TOO_LARGE", 2, "压缩或拆分为多个附件")
        items.append({"filename": path.name, "data": data, "bytes": len(data)})
    return items


def build_message(
    account: dict[str, Any],
    to: list[dict[str, str]],
    cc: list[dict[str, str]],
    bcc: list[dict[str, str]],
    subject: str,
    body_text: str,
    is_html: bool,
    attachments: list[dict[str, Any]],
    extra_headers: dict[str, str] | None = None,
    max_send_bytes: int = DEFAULT_MAX_SEND_BYTES,
) -> tuple[Any, bytes]:
    if any(character in subject for character in "\r\n"):
        raise mc.MailError("主题不能包含换行符", "INVALID_INPUT", 2)
    message = EmailMessage(policy=email.policy.SMTP)
    sender_email = account["email"]
    sender_name = (account.get("display_name") or "").strip()
    message["From"] = email.utils.formataddr((sender_name, sender_email)) if sender_name else sender_email
    message["To"] = format_address_list(to)
    if cc:
        message["Cc"] = format_address_list(cc)
    message["Subject"] = subject
    message["Date"] = email.utils.formatdate(localtime=True)
    domain = sender_email.rsplit("@", 1)[-1]
    message["Message-ID"] = email.utils.make_msgid(domain=domain)
    for key, value in (extra_headers or {}).items():
        if key.strip().lower() == "user-agent":
            continue
        if any(character in value for character in "\r\n"):
            raise mc.MailError(f"邮件头 {key} 包含非法换行符", "INVALID_INPUT", 2)
        if value:
            message[key] = value
    message["User-Agent"] = USER_AGENT
    message.set_content(body_text, subtype="html" if is_html else "plain", charset="utf-8", cte="base64")
    for item in attachments:
        guessed, encoding = mimetypes.guess_type(item["filename"])
        if guessed and "/" in guessed and not encoding:
            maintype, subtype = guessed.split("/", 1)
        else:
            maintype, subtype = "application", "octet-stream"
        message.add_attachment(item["data"], maintype=maintype, subtype=subtype, filename=item["filename"])
    raw = message.as_bytes(policy=email.policy.SMTP.clone(linesep="\r\n"))
    if len(raw) > max_send_bytes:
        raise mc.MailError(
            f"邮件总大小约 {len(raw)} 字节，超过发送上限 {max_send_bytes} 字节",
            "MESSAGE_TOO_LARGE",
            2,
            "压缩或拆分附件，或移除大附件后重新发送",
        )
    return message, raw


def preview_payload(
    account: dict[str, Any],
    to: list[dict[str, str]],
    cc: list[dict[str, str]],
    bcc: list[dict[str, str]],
    subject: str,
    body_text: str,
    is_html: bool,
    attachments: list[dict[str, Any]],
    raw_size: int,
) -> dict[str, Any]:
    excerpt = body_text[:800] + ("…" if len(body_text) > 800 else "")
    sender_name = (account.get("display_name") or "").strip()
    return {
        "from": {"name": sender_name, "address": account["email"]},
        "to": to,
        "cc": cc,
        "bcc": bcc,
        "subject": subject,
        "html": is_html,
        "body_chars": len(body_text),
        "body_excerpt": excerpt,
        "attachments": [{"filename": item["filename"], "bytes": item["bytes"]} for item in attachments],
        "estimated_bytes": raw_size,
    }


def smtp_send(
    account: dict[str, Any],
    password: str,
    raw: bytes,
    recipients: list[str],
    timeout: float,
    before_data: Callable[[], None] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    accepted: list[str] = []
    failed: list[dict[str, Any]] = []
    with mc.smtp_session(account, password, timeout) as smtp:
        try:
            code, response = smtp.mail(account["email"])
        except smtplib.SMTPResponseException as exc:
            code, response = exc.smtp_code, exc.smtp_error
        if code != 250:
            raise mc.MailError(
                f"SMTP 拒绝发件人地址 {account['email']}：{decode_smtp_response(response)[:200]}",
                "SENDER_REFUSED",
                5,
                "确认该账号允许通过 SMTP 发信；邮件未发送",
            )
        for address in recipients:
            try:
                code, response = smtp.rcpt(address)
            except smtplib.SMTPResponseException as exc:
                code, response = exc.smtp_code, exc.smtp_error
            if int(code) in (250, 251):
                accepted.append(address)
            else:
                failed.append({"address": address, "code": int(code), "message": decode_smtp_response(response)[:300]})
        if not accepted:
            raise mc.MailError(
                "所有收件人均被 SMTP 服务器拒收，邮件未发送",
                "ALL_RECIPIENTS_REFUSED",
                5,
                "核对收件人地址是否正确；稍后重试或联系邮局管理员",
                {"failed_recipients": failed},
            )
        if before_data is not None:
            try:
                before_data()
            except OSError as exc:
                raise mc.MailError(
                    f"写入本机发送记录失败，邮件尚未发送：{str(exc)[:200]}",
                    "SEND_LEDGER_WRITE_FAILED",
                    3,
                    "检查本机状态目录权限与磁盘空间后重试；本次没有执行发送",
                )
        try:
            code, response = smtp.data(raw)
        except smtplib.SMTPResponseException as exc:
            code, response = exc.smtp_code, exc.smtp_error
        if int(code) != 250:
            raise mc.MailError(
                f"邮件内容被 SMTP 服务器拒收：{decode_smtp_response(response)[:200]}",
                "SMTP_SEND_FAILED",
                5,
                "邮件未送达，请检查内容大小或稍后重试",
                {"failed_recipients": failed},
            )
    return accepted, failed


def sent_has_message_id(connection: imaplib.IMAP4, message_id: str) -> bool:
    if not message_id:
        return False
    try:
        typ, data = connection.uid("SEARCH", None, b"HEADER", b"Message-ID", quote_imap_bytes(message_id.encode("utf-8")))
    except (imaplib.IMAP4.error, UnicodeEncodeError):
        return False
    if typ != "OK":
        return False
    return bool(parse_search_uids(data))


def save_to_sent(
    account: dict[str, Any],
    password: str,
    raw: bytes,
    preferred: str | None,
    timeout: float,
    message_id: str = "",
) -> dict[str, Any]:
    try:
        with mc.imap_session(account, password, timeout) as connection:
            raw_box = mc.find_sent_mailbox(connection, preferred or account.get("sent_mailbox"))
            if not raw_box:
                return {"saved": False, "error": "未能自动识别已发送文件夹，可用 --sent-mailbox 指定文件夹名称"}
            box_name = mc.imap_utf7_decode(raw_box)
            selected = False
            try:
                typ, _data = connection.select(mc.quote_mailbox(raw_box), readonly=True)
                selected = typ == "OK"
            except imaplib.IMAP4.error:
                selected = False
            if selected and message_id:
                for attempt in range(SENT_DEDUPE_RETRIES):
                    if sent_has_message_id(connection, message_id):
                        return {"saved": True, "mailbox": box_name, "already_present": True}
                    if attempt < SENT_DEDUPE_RETRIES - 1 and SENT_DEDUPE_DELAY > 0:
                        time.sleep(SENT_DEDUPE_DELAY)
            typ, data = connection.append(
                mc.quote_mailbox(raw_box),
                "(\\Seen)",
                imaplib.Time2Internaldate(time.time()),
                raw,
            )
            if typ != "OK":
                return {"saved": False, "mailbox": box_name, "error": f"IMAP APPEND 返回 {str(data)[:200]}"}
            return {"saved": True, "mailbox": box_name, "already_present": False}
    except mc.MailError as exc:
        return {"saved": False, "error": exc.message}
    except Exception as exc:
        return {"saved": False, "error": f"保存到已发送文件夹失败：{str(exc)[:200]}"}


# ---------------------------------------------------------------------------
# Local send ledger (prevents accidental duplicate sends; non-secret metadata)
# ---------------------------------------------------------------------------


def send_ledger_file() -> Path:
    return mc.ACCOUNTS_FILE.parent / "sent-ledger.json"


def load_send_ledger() -> dict[str, Any]:
    path = send_ledger_file()
    if not path.exists():
        return {"version": 1, "sends": []}
    if path.is_symlink() or not path.is_file():
        raise mc.MailError("发送记录文件不是普通文件", "SEND_LEDGER_INVALID", 3, f"检查或移除 {path} 后重试")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise mc.MailError("发送记录文件无法解析", "SEND_LEDGER_INVALID", 3, f"修复或移除 {path} 后重试：{exc}")
    if not isinstance(data, dict) or not isinstance(data.get("sends"), list):
        raise mc.MailError("发送记录文件结构无效", "SEND_LEDGER_INVALID", 3, f"修复或移除 {path} 后重试")
    return data


def save_send_ledger(data: dict[str, Any]) -> None:
    mc.ensure_state_dir()
    path = send_ledger_file()
    tmp_path = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def send_fingerprint(
    account: dict[str, Any],
    to: list[dict[str, str]],
    cc: list[dict[str, str]],
    bcc: list[dict[str, str]],
    subject: str,
    body_text: str,
    is_html: bool,
    attachments: list[dict[str, Any]],
) -> str:
    def addresses(items: list[dict[str, str]]) -> list[str]:
        return [item["address"].strip().lower() for item in items]

    payload = {
        "account": str(account["email"]).lower(),
        "to": addresses(to),
        "cc": addresses(cc),
        "bcc": addresses(bcc),
        "subject": subject,
        "html": bool(is_html),
        "body_sha256": hashlib.sha256(body_text.encode("utf-8")).hexdigest(),
        "attachments": [
            {"filename": item["filename"], "sha256": hashlib.sha256(item["data"]).hexdigest()}
            for item in attachments
        ],
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def latest_ledger_entry(ledger: dict[str, Any], fingerprint: str) -> dict[str, Any] | None:
    for entry in reversed(ledger["sends"]):
        if isinstance(entry, dict) and entry.get("fingerprint") == fingerprint:
            return entry
    return None


def check_duplicate_send(fingerprint: str, allow_duplicate: bool) -> None:
    if allow_duplicate:
        return
    entry = latest_ledger_entry(load_send_ledger(), fingerprint)
    if not entry:
        return
    status = entry.get("status")
    if status == "sent":
        raise mc.MailError(
            "相同内容的邮件之前已经发送成功，本次没有重发",
            "DUPLICATE_SEND_BLOCKED",
            2,
            f"上次发送时间 {entry.get('at')}，Message-ID {entry.get('message_id')}；不要直接重发，先运行 list --mailbox 已发送 或到网页邮箱 https://mail.chengmail.cn 核对；确认需要再发一封时再加 --allow-duplicate",
            {
                "previous_message_id": entry.get("message_id"),
                "previous_sent_at": entry.get("at"),
                "confirm_flag": "--allow-duplicate",
            },
        )
    if status == "pending":
        raise mc.MailError(
            "上一封相同内容的邮件发送状态未确认，可能已经发出",
            "SEND_STATE_UNKNOWN",
            5,
            "先检查已发送文件夹和网页邮箱确认是否已发出；确认没有发出、需要重试时再加 --allow-duplicate",
            {"pending_since": entry.get("at"), "confirm_flag": "--allow-duplicate"},
        )


def record_send_pending(fingerprint: str, subject: str, recipients: list[str]) -> None:
    ledger = load_send_ledger()
    ledger["sends"].append(
        {
            "fingerprint": fingerprint,
            "status": "pending",
            "subject": subject[:200],
            "recipients": recipients[:MAX_RECIPIENTS],
            "at": mc.utc_now_iso(),
        }
    )
    ledger["sends"] = ledger["sends"][-SEND_LEDGER_LIMIT:]
    save_send_ledger(ledger)


def update_send_ledger(fingerprint: str, status: str, message_id: str = "") -> None:
    ledger = load_send_ledger()
    for entry in reversed(ledger["sends"]):
        if isinstance(entry, dict) and entry.get("fingerprint") == fingerprint and entry.get("status") == "pending":
            entry["status"] = status
            entry["at"] = mc.utc_now_iso()
            if message_id:
                entry["message_id"] = message_id
            break
    save_send_ledger(ledger)


def drop_pending_send(fingerprint: str) -> None:
    ledger = load_send_ledger()
    updated = [
        entry
        for entry in ledger["sends"]
        if not (isinstance(entry, dict) and entry.get("fingerprint") == fingerprint and entry.get("status") == "pending")
    ]
    if len(updated) != len(ledger["sends"]):
        ledger["sends"] = updated
        save_send_ledger(ledger)


def perform_confirm_send(
    account: dict[str, Any],
    password: str,
    raw: bytes,
    message: Any,
    targets: list[str],
    args: argparse.Namespace,
    fingerprint: str,
    subject: str,
) -> dict[str, Any]:
    check_duplicate_send(fingerprint, bool(getattr(args, "allow_duplicate", False)))
    message_id = header_text(message, "Message-ID")
    try:
        accepted, failed = smtp_send(
            account,
            password,
            raw,
            targets,
            args.timeout,
            before_data=lambda: record_send_pending(fingerprint, subject, targets),
        )
    except mc.MailError as exc:
        if exc.code in KNOWN_UNSENT_CODES:
            drop_pending_send(fingerprint)
        raise
    report = delivery_report(account, password, message, raw, accepted, failed, args)
    update_send_ledger(fingerprint, "sent", message_id)
    return report


def envelope_recipients(groups: list[list[dict[str, str]]]) -> list[str]:
    addresses: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            key = item["address"].lower()
            if key in seen:
                continue
            seen.add(key)
            addresses.append(item["address"])
    return addresses


def delivery_report(
    account: dict[str, Any],
    password: str,
    message: Any,
    raw: bytes,
    accepected: list[str],
    failed: list[dict[str, Any]],
    args: argparse.Namespace,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "ok": True,
        "dry_run": False,
        "sent": True,
        "account": account["email"],
        "message_id": header_text(message, "Message-ID"),
        "accepted_recipients": accepected,
        "failed_recipients": failed,
        "sent_saved": False,
    }
    if failed:
        report["warnings"] = ["部分收件人被拒收；其余收件人已正常发送，无需整封重发"]
    if args.no_save_sent:
        report["sent_saved"] = False
        report["sent_save_skipped"] = True
        return report
    saved = save_to_sent(
        account,
        password,
        raw,
        getattr(args, "sent_mailbox", None),
        args.timeout,
        message_id=report["message_id"],
    )
    report["sent_saved"] = bool(saved.get("saved"))
    if saved.get("saved"):
        report["sent_mailbox"] = saved.get("mailbox")
        report["sent_save_method"] = "already_present" if saved.get("already_present") else "appended"
        if saved.get("already_present"):
            report["sent_save_note"] = "已发送文件夹里已存在同一封邮件（Message-ID 相同），未重复写入"
    else:
        report["sent_save_warning"] = saved.get("error") or "未能保存到已发送文件夹"
    return report


def handle_send(args: argparse.Namespace) -> int:
    validate_send_byte_limit(args.max_send_bytes)
    _, email_value, account = mc.select_account(args.account, require_explicit=True)
    password = mc.get_password(email_value)
    to = parse_recipients(args.to, "--to")
    if not to:
        raise mc.MailError("至少需要一个收件人（--to）", "INVALID_INPUT", 2)
    cc = parse_recipients(args.cc, "--cc")
    bcc = parse_recipients(args.bcc, "--bcc")
    recipient_count = len(to) + len(cc) + len(bcc)
    if recipient_count > MAX_RECIPIENTS:
        raise mc.MailError(
            f"收件人总数（收件人 + 抄送 + 密送）超过 {MAX_RECIPIENTS} 个上限，本次共 {recipient_count} 个",
            "TOO_MANY_RECIPIENTS",
            2,
            "精简收件人名单；这个技能不用于群发营销邮件",
        )
    subject = args.subject or ""
    body_text = read_body_file(args.body_file)
    attachments = load_attachment_files(args.attach)
    message, raw = build_message(
        account,
        to,
        cc,
        bcc,
        subject,
        body_text,
        args.html,
        attachments,
        max_send_bytes=args.max_send_bytes,
    )
    if not args.confirm_send:
        payload: dict[str, Any] = {
            "ok": True,
            "dry_run": True,
            "requires_confirmation": True,
            "account": email_value,
            "commit_flag": "--confirm-send",
        }
        payload.update(preview_payload(account, to, cc, bcc, subject, body_text, args.html, attachments, len(raw)))
        return emit(payload)
    targets = envelope_recipients([to, cc, bcc])
    fingerprint = send_fingerprint(account, to, cc, bcc, subject, body_text, args.html, attachments)
    report = perform_confirm_send(account, password, raw, message, targets, args, fingerprint, subject)
    report["to"] = to
    report["cc"] = cc
    report["bcc"] = bcc
    report["subject"] = subject
    report["attachments"] = [{"filename": item["filename"], "bytes": item["bytes"]} for item in attachments]
    return emit(report)


# ---------------------------------------------------------------------------
# reply
# ---------------------------------------------------------------------------


def build_quote_attribution(message: Any) -> str:
    date_text = header_text(message, "Date")
    senders = header_addresses(message, "From")
    who = ", ".join(f"{item['name']} <{item['address']}>" if item["name"] else item["address"] for item in senders) or "原发件人"
    if date_text:
        return f"在 {date_text}，{who} 写道："
    return f"{who} 写道："


def handle_reply(args: argparse.Namespace) -> int:
    if args.uid <= 0:
        raise mc.MailError("--uid 必须是正整数", "INVALID_INPUT", 2)
    validate_message_byte_limit(args.max_bytes)
    validate_send_byte_limit(args.max_send_bytes)
    _, email_value, account = mc.select_account(args.account, require_explicit=True)
    password = mc.get_password(email_value)
    with mc.imap_session(account, password, args.timeout) as connection:
        mc.select_mailbox(connection, args.mailbox)
        raw_original = fetch_full_message(connection, args.uid, args.max_bytes)
    original = email.message_from_bytes(raw_original, policy=email.policy.default)
    original_from = header_addresses(original, "From")
    reply_to = header_addresses(original, "Reply-To")
    primary = reply_to or original_from
    if not primary:
        raise mc.MailError("原邮件没有可用的发件人或 Reply-To 地址，无法回复", "NO_REPLY_ADDRESS", 2)
    cc_addresses: list[dict[str, str]] = []
    if args.all:
        own = email_value.lower()
        seen = {item["address"].lower() for item in primary} | {own}
        for header_name in ("From", "To", "Cc"):
            for item in header_addresses(original, header_name):
                key = item["address"].lower()
                if key in seen:
                    continue
                seen.add(key)
                cc_addresses.append(item)
    if len(primary) + len(cc_addresses) > MAX_RECIPIENTS:
        raise mc.MailError(
            f"回复全部涉及 {len(primary) + len(cc_addresses)} 个地址，超过 {MAX_RECIPIENTS} 个上限",
            "TOO_MANY_RECIPIENTS",
            2,
            "先列出候选收件人让用户确认，或改用单发回复并手动指定必要收件人",
        )
    original_subject = header_text(original, "Subject")
    if not original_subject:
        reply_subject = "Re: (无主题)"
    elif re.match(r"^\s*re\s*:", original_subject, re.IGNORECASE):
        reply_subject = original_subject
    else:
        reply_subject = "Re: " + original_subject
    original_message_id = header_text(original, "Message-ID")
    original_references = header_text(original, "References")
    references = " ".join(part for part in [original_references, original_message_id] if part)
    extra_headers: dict[str, str] = {}
    if original_references:
        extra_headers["References"] = references
    elif original_message_id:
        extra_headers["References"] = original_message_id
    if original_message_id:
        extra_headers["In-Reply-To"] = original_message_id
    new_body = read_body_file(args.body_file)
    combined_body = new_body
    if not args.no_quote:
        original_text, _format = extract_text_body(original)
        quote_text = original_text[:12000]
        truncated_quote = len(original_text) > len(quote_text)
        quote_lines = [build_quote_attribution(original)]
        quote_lines.extend(f"> {line}" if line.strip() else ">" for line in quote_text.splitlines())
        if truncated_quote:
            quote_lines.append("> …（原文过长，引用已截断）")
        combined_body = new_body.rstrip("\n") + "\n\n" + "\n".join(quote_lines)
    attachments = load_attachment_files(args.attach)
    message, raw = build_message(
        account,
        primary,
        cc_addresses,
        [],
        reply_subject,
        combined_body,
        args.html,
        attachments,
        extra_headers,
        max_send_bytes=args.max_send_bytes,
    )
    if not args.confirm_send:
        payload: dict[str, Any] = {
            "ok": True,
            "dry_run": True,
            "requires_confirmation": True,
            "account": email_value,
            "commit_flag": "--confirm-send",
            "reply": {
                "in_reply_to_uid": args.uid,
                "mailbox": args.mailbox,
                "to": primary,
                "cc": cc_addresses,
                "subject": reply_subject,
                "in_reply_to": original_message_id,
                "references": references,
                "quote_included": not args.no_quote,
                "reply_all": bool(args.all),
            },
        }
        payload.update(
            preview_payload(account, primary, cc_addresses, [], reply_subject, combined_body, args.html, attachments, len(raw))
        )
        return emit(payload)
    targets = envelope_recipients([primary, cc_addresses])
    fingerprint = send_fingerprint(account, primary, cc_addresses, [], reply_subject, combined_body, args.html, attachments)
    report = perform_confirm_send(account, password, raw, message, targets, args, fingerprint, reply_subject)
    report["reply"] = {
        "in_reply_to_uid": args.uid,
        "to": primary,
        "cc": cc_addresses,
        "subject": reply_subject,
        "in_reply_to": original_message_id,
        "references": references,
        "reply_all": bool(args.all),
        "quote_included": not args.no_quote,
    }
    report["attachments"] = [{"filename": item["filename"], "bytes": item["bytes"]} for item in attachments]
    return emit(report)


# ---------------------------------------------------------------------------
# forward
# ---------------------------------------------------------------------------


def format_people(addresses: list[dict[str, str]]) -> str:
    return ", ".join(f"{item['name']} <{item['address']}>" if item.get("name") else item["address"] for item in addresses)


def build_forward_block(message: Any, original_text: str) -> str:
    lines = ["---------- 转发的邮件 ----------"]
    from_text = format_people(header_addresses(message, "From"))
    if from_text:
        lines.append(f"发件人: {from_text}")
    date_text = header_text(message, "Date")
    if date_text:
        lines.append(f"日期: {date_text}")
    subject_text = header_text(message, "Subject")
    if subject_text:
        lines.append(f"主题: {subject_text}")
    to_text = format_people(header_addresses(message, "To"))
    if to_text:
        lines.append(f"收件人: {to_text}")
    cc_text = format_people(header_addresses(message, "Cc"))
    if cc_text:
        lines.append(f"抄送: {cc_text}")
    lines.append("")
    quote_text = original_text[:MAX_QUOTE_CHARS]
    lines.append(quote_text if quote_text.strip() else "（原邮件没有可转发的文本正文）")
    if len(original_text) > len(quote_text):
        lines.append("")
        lines.append("（原文过长，转发内容已截断）")
    return "\n".join(lines)


def forward_subject(original_subject: str, override: str | None) -> str:
    if override is not None and override.strip():
        return override.strip()
    if not original_subject:
        return "Fwd: (无主题)"
    if re.match(r"^\s*(fwd?|转发)\s*[:：]", original_subject, re.IGNORECASE):
        return original_subject
    return "Fwd: " + original_subject


def forward_original_attachments(message: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for part in list_attachment_parts(message):
        filename = sanitize_filename(part["filename"], f"attachment_{part['index']}")
        if part["size"] > MAX_ATTACHMENT_BYTES:
            raise mc.MailError(
                f"原邮件附件 {filename} 大小 {part['size']} 字节，超过单个附件 20MB 上限",
                "ATTACHMENT_TOO_LARGE",
                2,
                "加 --no-original-attachments 只转发正文，或先下载附件压缩后再通过 --attach 添加",
            )
        items.append({"filename": filename, "data": part["payload"], "bytes": part["size"]})
    return items


def handle_forward(args: argparse.Namespace) -> int:
    if args.uid <= 0:
        raise mc.MailError("--uid 必须是正整数", "INVALID_INPUT", 2)
    validate_message_byte_limit(args.max_bytes)
    validate_send_byte_limit(args.max_send_bytes)
    _, email_value, account = mc.select_account(args.account, require_explicit=True)
    password = mc.get_password(email_value)
    to = parse_recipients(args.to, "--to")
    if not to:
        raise mc.MailError("至少需要一个收件人（--to）", "INVALID_INPUT", 2)
    cc = parse_recipients(args.cc, "--cc")
    bcc = parse_recipients(args.bcc, "--bcc")
    recipient_count = len(to) + len(cc) + len(bcc)
    if recipient_count > MAX_RECIPIENTS:
        raise mc.MailError(
            f"收件人总数（收件人 + 抄送 + 密送）超过 {MAX_RECIPIENTS} 个上限，本次共 {recipient_count} 个",
            "TOO_MANY_RECIPIENTS",
            2,
            "精简收件人名单；这个技能不用于群发营销邮件",
        )
    with mc.imap_session(account, password, args.timeout) as connection:
        mc.select_mailbox(connection, args.mailbox)
        raw_original = fetch_full_message(connection, args.uid, args.max_bytes)
    original = email.message_from_bytes(raw_original, policy=email.policy.default)
    original_subject = header_text(original, "Subject")
    fwd_subject = forward_subject(original_subject, args.subject)
    intro = read_body_file(args.body_file) if args.body_file else ""
    original_text, _body_format = extract_text_body(original)
    block = build_forward_block(original, original_text)
    combined_body = intro.rstrip("\n") + "\n\n" + block if intro else block
    attachments: list[dict[str, Any]] = []
    skipped_original = 0
    if args.no_original_attachments:
        skipped_original = len(list_attachment_parts(original))
    else:
        attachments.extend(forward_original_attachments(original))
    extra = load_attachment_files(args.attach)
    if len(attachments) + len(extra) > MAX_ATTACHMENTS:
        raise mc.MailError(
            f"转发附件合计 {len(attachments) + len(extra)} 个，超过 {MAX_ATTACHMENTS} 个上限",
            "TOO_MANY_ATTACHMENTS",
            2,
            "加 --no-original-attachments 去掉原附件，或减少 --attach 后重试",
        )
    attachments.extend(extra)
    message, raw = build_message(
        account,
        to,
        cc,
        bcc,
        fwd_subject,
        combined_body,
        False,
        attachments,
        max_send_bytes=args.max_send_bytes,
    )
    forward_info: dict[str, Any] = {
        "source_uid": args.uid,
        "mailbox": args.mailbox,
        "original_subject": original_subject,
        "subject": fwd_subject,
        "original_attachments_included": len(attachments) - len(extra),
        "original_attachments_skipped": skipped_original,
        "attached_files": [{"filename": item["filename"], "bytes": item["bytes"]} for item in extra],
        "quote_included": True,
    }
    if not args.confirm_send:
        payload: dict[str, Any] = {
            "ok": True,
            "dry_run": True,
            "requires_confirmation": True,
            "account": email_value,
            "commit_flag": "--confirm-send",
            "forward": forward_info,
        }
        payload.update(preview_payload(account, to, cc, bcc, fwd_subject, combined_body, False, attachments, len(raw)))
        return emit(payload)
    targets = envelope_recipients([to, cc, bcc])
    fingerprint = send_fingerprint(account, to, cc, bcc, fwd_subject, combined_body, False, attachments)
    report = perform_confirm_send(account, password, raw, message, targets, args, fingerprint, fwd_subject)
    report["to"] = to
    report["cc"] = cc
    report["bcc"] = bcc
    report["subject"] = fwd_subject
    report["attachments"] = [{"filename": item["filename"], "bytes": item["bytes"]} for item in attachments]
    report["forward"] = forward_info
    return emit(report)


# ---------------------------------------------------------------------------
# mark read / unread
# ---------------------------------------------------------------------------


def parse_flags_meta(meta: str) -> list[str]:
    match = re.search(r"FLAGS\s*\(([^)]*)\)", meta, re.IGNORECASE)
    if not match:
        return []
    return [token.lower() for token in match.group(1).split() if token]


def fetch_flags(connection: imaplib.IMAP4, uid: int) -> list[str]:
    typ, data = connection.uid("FETCH", str(uid), "(UID FLAGS)")
    if typ != "OK":
        return []
    meta = ""
    for item in data or []:
        if isinstance(item, tuple) and item:
            first = item[0]
            if isinstance(first, bytes):
                meta += first.decode("utf-8", errors="replace")
            elif isinstance(first, str):
                meta += first
            break
        if isinstance(item, bytes):
            meta += item.decode("utf-8", errors="replace")
        elif isinstance(item, str):
            meta += item
    return parse_flags_meta(meta)


def handle_mark(args: argparse.Namespace) -> int:
    if args.read:
        action, target_flag, wanted = "mark_read", r"\Seen", True
    elif args.unread:
        action, target_flag, wanted = "mark_unread", r"\Seen", False
    elif args.flag:
        action, target_flag, wanted = "add_flag", r"\Flagged", True
    else:
        action, target_flag, wanted = "remove_flag", r"\Flagged", False
    is_flag_action = target_flag == r"\Flagged"
    action_label = "标记已读/未读" if not is_flag_action else "添加/去除星标"
    state_label = "当前已读/未读状态" if not is_flag_action else "当前星标状态"
    uids: list[int] = []
    seen: set[int] = set()
    for uid in args.uid:
        if uid <= 0:
            raise mc.MailError("--uid 必须是正整数", "INVALID_INPUT", 2)
        if uid not in seen:
            seen.add(uid)
            uids.append(uid)
    if not uids:
        raise mc.MailError("至少需要指定一个 --uid", "INVALID_INPUT", 2)
    if len(uids) > MAX_MARK_UIDS:
        raise mc.MailError(
            f"一次最多标记 {MAX_MARK_UIDS} 封邮件，本次共 {len(uids)} 封",
            "TOO_MANY_UIDS",
            2,
            f"分几次处理，每次不超过 {MAX_MARK_UIDS} 封；批量清理建议登录网页邮箱 https://mail.chengmail.cn 操作",
        )
    _, email_value, account = mc.select_account(args.account, require_explicit=True)
    password = mc.get_password(email_value)
    with mc.imap_session(account, password, args.timeout) as connection:
        mc.select_mailbox(connection, args.mailbox, readonly=not args.confirm_mark)
        items: list[dict[str, Any]] = []
        missing: list[int] = []
        for uid in uids:
            summary = fetch_summary(connection, uid)
            if summary is None:
                missing.append(uid)
                continue
            flags = fetch_flags(connection, uid)
            currently_seen = "\\seen" in flags
            currently_flagged = "\\flagged" in flags
            currently = currently_flagged if is_flag_action else currently_seen
            item: dict[str, Any] = {
                "uid": uid,
                "subject": summary.get("subject") or "",
                "from": summary.get("from") or [],
                "currently_seen": currently_seen,
                "already_in_state": currently == wanted,
            }
            if is_flag_action:
                item["currently_flagged"] = currently_flagged
            items.append(item)
        if missing:
            raise mc.MailError(
                "这些邮件 UID 不存在：" + "、".join(str(uid) for uid in missing),
                "MESSAGE_NOT_FOUND",
                6,
                "先运行 list 查看当前文件夹中的 UID；不同文件夹的 UID 不通用",
                {"missing_uids": missing, "mailbox": args.mailbox},
            )
        if not args.confirm_mark:
            return emit(
                {
                    "ok": True,
                    "dry_run": True,
                    "requires_confirmation": True,
                    "account": email_value,
                    "mailbox": args.mailbox,
                    "action": action,
                    "commit_flag": "--confirm-mark",
                    "count": len(items),
                    "items": items,
                    "next_step": f"向用户展示要标记的邮件（主题、发件人、{state_label}）并取得明确同意后，重新运行相同命令并追加 --confirm-mark",
                }
            )
        updated: list[int] = []
        unchanged: list[int] = []
        failed: list[dict[str, Any]] = []
        store_flag = "+FLAGS.SILENT" if wanted else "-FLAGS.SILENT"
        flag_token = f"({target_flag})"
        for item in items:
            uid = item["uid"]
            if item["already_in_state"]:
                unchanged.append(uid)
                continue
            try:
                typ, data = connection.uid("STORE", str(uid), store_flag, flag_token)
            except imaplib.IMAP4.error as exc:
                failed.append({"uid": uid, "error": str(exc)[:200]})
                continue
            if typ == "OK":
                updated.append(uid)
            else:
                failed.append({"uid": uid, "error": str(data)[:200]})
    if failed and not updated and not unchanged:
        raise mc.MailError(
            f"{action_label}失败，服务器没有接受修改",
            "MARK_FAILED",
            5,
            "稍后重试；若持续失败，请登录 https://mail.chengmail.cn 在网页邮箱里操作",
            {"failed": failed},
        )
    payload: dict[str, Any] = {
        "ok": True,
        "dry_run": False,
        "account": email_value,
        "mailbox": args.mailbox,
        "action": action,
        "updated_uids": updated,
        "unchanged_uids": unchanged,
        "failed": failed,
    }
    if failed:
        payload["warnings"] = [f"{len(failed)} 封邮件未能修改状态，其余已处理完成；失败列表见 failed"]
    return emit(payload)


# ---------------------------------------------------------------------------
# move messages between mailboxes
# ---------------------------------------------------------------------------


def search_message_id_uids(connection: imaplib.IMAP4, message_id: str) -> list[int]:
    try:
        typ, data = connection.uid(
            "SEARCH",
            None,
            b"HEADER",
            b"Message-ID",
            quote_imap_bytes(message_id.encode("utf-8")),
        )
    except (imaplib.IMAP4.error, UnicodeEncodeError) as exc:
        raise mc.MailError(
            f"核对目标文件夹是否已有同一封邮件失败：{str(exc)[:200]}",
            "MOVE_DEDUPE_FAILED",
            5,
            "为避免重复复制，本次没有移动任何邮件；稍后重试，或登录 https://mail.chengmail.cn 网页邮箱手动移动",
        )
    if typ != "OK":
        raise mc.MailError(
            "核对目标文件夹是否已有同一封邮件失败",
            "MOVE_DEDUPE_FAILED",
            5,
            "为避免重复复制，本次没有移动任何邮件；稍后重试，或登录 https://mail.chengmail.cn 网页邮箱手动移动",
        )
    return parse_search_uids(data)


def remove_source_uid(connection: imaplib.IMAP4, uid: int, capabilities: set[str]) -> tuple[bool, str]:
    if "UIDPLUS" not in capabilities:
        return False, "服务器不支持 UIDPLUS，不能只清除这一封源邮件，已跳过"
    try:
        typ, data = connection.uid("STORE", str(uid), "+FLAGS.SILENT", r"(\Deleted)")
    except imaplib.IMAP4.error as exc:
        return False, f"标记源邮件删除失败：{str(exc)[:200]}"
    if typ != "OK":
        return False, f"标记源邮件删除返回 {str(data)[:200]}"
    try:
        typ, data = connection.uid("EXPUNGE", str(uid))
    except imaplib.IMAP4.error as exc:
        return False, f"清除源邮件失败：{str(exc)[:200]}"
    if typ != "OK":
        return False, f"清除源邮件返回 {str(data)[:200]}"
    return True, ""


def handle_move(args: argparse.Namespace) -> int:
    uids: list[int] = []
    seen: set[int] = set()
    for uid in args.uid:
        if uid <= 0:
            raise mc.MailError("--uid 必须是正整数", "INVALID_INPUT", 2)
        if uid not in seen:
            seen.add(uid)
            uids.append(uid)
    if not uids:
        raise mc.MailError("至少需要指定一个 --uid", "INVALID_INPUT", 2)
    if len(uids) > MAX_MOVE_UIDS:
        raise mc.MailError(
            f"一次最多移动 {MAX_MOVE_UIDS} 封邮件，本次共 {len(uids)} 封",
            "TOO_MANY_UIDS",
            2,
            "分几次处理，每次不超过 20 封；要整理大量邮件，请登录 https://mail.chengmail.cn 网页邮箱操作",
        )
    target_name_input = (args.to_mailbox or "").strip()
    if not target_name_input:
        raise mc.MailError("--to-mailbox 不能为空", "INVALID_INPUT", 2, "填写已存在的目标文件夹名称，例如 归档")
    _, email_value, account = mc.select_account(args.account, require_explicit=True)
    password = mc.get_password(email_value)
    with mc.imap_session(account, password, args.timeout) as connection:
        capabilities = mc.connection_capabilities(connection)
        if "MOVE" not in capabilities and "UIDPLUS" not in capabilities:
            raise mc.MailError(
                "当前邮件服务器不支持安全移动邮件所需的 MOVE 或 UIDPLUS 能力，本次没有移动任何邮件",
                "MOVE_UNSUPPORTED",
                2,
                "为避免误清源文件夹里其他已标记待删除的邮件，这个服务器上不能自动移动；请登录 https://mail.chengmail.cn 网页邮箱手动移动",
                {
                    "from_mailbox": args.mailbox,
                    "to_mailbox": target_name_input,
                    "capabilities": sorted(capabilities),
                },
            )
        source_box = mc.resolve_mailbox(connection, args.mailbox)
        if source_box is None:
            raise mc.MailError(
                f"源文件夹不存在：{args.mailbox}",
                "MAILBOX_NOT_FOUND",
                6,
                f"核对源文件夹名称；收件箱用 INBOX；可登录 https://mail.chengmail.cn 查看文件夹列表",
                {"field": "mailbox", "mailbox": args.mailbox},
            )
        target_box = mc.resolve_mailbox(connection, target_name_input)
        if target_box is None:
            raise mc.MailError(
                f"目标文件夹不存在：{target_name_input}",
                "MAILBOX_NOT_FOUND",
                6,
                "目标文件夹需要已经存在：可先用 create-mailbox 新建（或登录网页邮箱 https://mail.chengmail.cn 创建），再按已有文件夹名称填写",
                {"field": "to_mailbox", "mailbox": target_name_input},
            )
        target_builtin_label = mc.builtin_mailbox_label(target_box)
        if target_builtin_label == "已删除箱":
            raise mc.MailError(
                "不能把邮件移动到系统内置的已删除箱，本次没有移动任何邮件",
                "MOVE_TO_DELETED_BLOCKED",
                2,
                "移动到已删除箱等同于删除邮件，脚本不提供删除或移到已删除箱的能力；请改用其他自定义文件夹，或登录 https://mail.chengmail.cn 在网页邮箱里操作",
                {
                    "field": "to_mailbox",
                    "to_mailbox": target_name_input,
                    "resolved_mailbox": str(target_box.get("name") or ""),
                    "special_use": target_box.get("special_use"),
                    "reason": "deleted_mailbox_protected",
                },
            )
        if str(source_box["raw"]).lower() == str(target_box["raw"]).lower():
            raise mc.MailError(
                "源文件夹和目标文件夹不能相同",
                "INVALID_INPUT",
                2,
                "换一个已存在的目标文件夹，例如 归档",
            )
        source_name = str(source_box["name"])
        target_name = str(target_box["name"])
        target_raw = str(target_box["raw"])
        mc.select_mailbox(connection, source_name, readonly=True)
        items: list[dict[str, Any]] = []
        missing: list[int] = []
        for uid in uids:
            summary = fetch_summary(connection, uid)
            if summary is None:
                missing.append(uid)
                continue
            items.append(
                {
                    "uid": uid,
                    "message_id": (summary.get("message_id") or "").strip(),
                    "subject": summary.get("subject") or "",
                    "from": summary.get("from") or [],
                }
            )
        no_message_id = [item["uid"] for item in items if not item["message_id"]]
        if no_message_id:
            raise mc.MailError(
                "有邮件缺少 Message-ID，无法在移动前核对目标文件夹是否已有副本，本次没有移动",
                "MOVE_UNSUPPORTED",
                2,
                "改选其他邮件；这些邮件请登录 https://mail.chengmail.cn 网页邮箱手动移动",
                {"uids": no_message_id, "from_mailbox": source_name, "to_mailbox": target_name},
            )
        target_counts: dict[str, int] = {}
        if items:
            mc.select_mailbox(connection, target_name, readonly=True)
            for item in items:
                message_id = item["message_id"]
                if message_id not in target_counts:
                    target_counts[message_id] = len(search_message_id_uids(connection, message_id))
        remaining_target_copies = dict(target_counts)
        planned: list[dict[str, Any]] = []
        for item in items:
            message_id = item["message_id"]
            credit = remaining_target_copies.get(message_id, 0)
            already = credit > 0
            if already:
                remaining_target_copies[message_id] = credit - 1
            planned.append({**item, "already_in_target": already, "will_copy": not already})
        if not args.confirm_move:
            payload: dict[str, Any] = {
                "ok": True,
                "dry_run": True,
                "requires_confirmation": True,
                "account": email_value,
                "from_mailbox": source_name,
                "to_mailbox": target_name,
                "commit_flag": "--confirm-move",
                "count": len(planned),
                "items": [
                    {
                        "uid": item["uid"],
                        "message_id": item["message_id"],
                        "subject": item["subject"],
                        "from": item["from"],
                        "already_in_target": item["already_in_target"],
                        "will_copy": item["will_copy"],
                    }
                    for item in planned
                ],
                "skipped_missing_uids": missing,
                "next_step": "向用户展示要移动的邮件（主题、发件人）、源文件夹和目标文件夹并取得明确同意后，重新运行相同命令并追加 --confirm-move",
            }
            if missing:
                payload["warnings"] = [f"这些 UID 在源文件夹中不存在，将被跳过：{'、'.join(str(uid) for uid in missing)}"]
            if not items:
                payload["next_step"] = "源文件夹中没有这些 UID 对应的邮件，无需移动；先运行 list 核对 UID"
            return emit(payload)
        if items:
            mc.select_mailbox(connection, source_name, readonly=False)
        moved: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for item in planned:
            uid = item["uid"]
            message_id = item["message_id"]
            if item["already_in_target"]:
                ok, error = remove_source_uid(connection, uid, capabilities)
                if ok:
                    moved.append({"uid": uid, "message_id": message_id, "action": "source_removed_already_in_target"})
                else:
                    failed.append({"uid": uid, "message_id": message_id, "stage": "remove_source", "error": error})
                continue
            if "MOVE" in capabilities:
                try:
                    typ, data = connection.uid("MOVE", str(uid), mc.quote_mailbox(target_raw))
                except imaplib.IMAP4.error as exc:
                    typ, data = "NO", str(exc)
                if typ == "OK":
                    moved.append({"uid": uid, "message_id": message_id, "action": "moved"})
                else:
                    failed.append({"uid": uid, "message_id": message_id, "stage": "move", "error": str(data)[:200]})
                continue
            try:
                typ, data = connection.uid("COPY", str(uid), mc.quote_mailbox(target_raw))
            except imaplib.IMAP4.error as exc:
                typ, data = "NO", str(exc)
            if typ != "OK":
                failed.append({"uid": uid, "message_id": message_id, "stage": "copy", "error": str(data)[:200]})
                continue
            ok, error = remove_source_uid(connection, uid, capabilities)
            if ok:
                moved.append({"uid": uid, "message_id": message_id, "action": "moved"})
            else:
                failed.append(
                    {
                        "uid": uid,
                        "message_id": message_id,
                        "stage": "remove_source",
                        "error": f"已复制到目标文件夹，但源邮件未能移除：{error}",
                    }
                )
    if failed and not moved and not missing:
        raise mc.MailError(
            "邮件移动失败，没有邮件被移动",
            "MOVE_FAILED",
            5,
            "稍后重试；若持续失败，请登录 https://mail.chengmail.cn 网页邮箱手动移动",
            {"failed": failed, "from_mailbox": source_name, "to_mailbox": target_name},
        )
    payload = {
        "ok": True,
        "dry_run": False,
        "account": email_value,
        "from_mailbox": source_name,
        "to_mailbox": target_name,
        "count": len(moved),
        "moved": moved,
        "skipped_missing_uids": missing,
        "failed": failed,
    }
    warnings: list[str] = []
    if missing:
        warnings.append(f"这些 UID 在源文件夹中已不存在（可能已移动或删除），已跳过：{'、'.join(str(uid) for uid in missing)}")
    if failed:
        warnings.append(f"{len(failed)} 封邮件未能完成移动，其余已处理；可重新运行同一命令重试，已复制到目标文件夹的邮件不会再次复制")
    if warnings:
        payload["warnings"] = warnings
    return emit(payload)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Mailbox listing and creation
# ---------------------------------------------------------------------------


def mailbox_delimiter(boxes: list[dict[str, Any]]) -> str | None:
    for box in boxes:
        delimiter = box.get("delimiter")
        if isinstance(delimiter, str) and delimiter:
            return delimiter
    return None


def describe_mailboxes(boxes: list[dict[str, Any]], delimiter: str | None) -> list[dict[str, Any]]:
    described: list[dict[str, Any]] = []
    for box in boxes:
        name = str(box.get("name") or "")
        flags = [str(flag) for flag in (box.get("flags") or [])]
        depth = 0
        parent: str | None = None
        if delimiter and delimiter in name:
            parts = [part for part in name.split(delimiter) if part]
            depth = max(0, len(parts) - 1)
            parent = delimiter.join(parts[:-1]) if len(parts) > 1 else None
        described.append(
            {
                "name": name,
                "raw": str(box.get("raw") or ""),
                "depth": depth,
                "parent": parent,
                "selectable": bool(box.get("selectable", True)),
                "special_use": box.get("special_use"),
                "has_children": "haschildren" in flags,
                "flags": flags,
            }
        )
    described.sort(key=lambda item: (0 if str(item["name"]).upper() == "INBOX" else 1, str(item["name"]).casefold()))
    return described


def handle_mailboxes(args: argparse.Namespace) -> int:
    _, email_value, account = mc.select_account(args.account)
    password = mc.get_password(email_value)
    with mc.imap_session(account, password, args.timeout) as connection:
        try:
            typ, data = connection.list()
        except imaplib.IMAP4.error as exc:
            raise mc.MailError(
                f"无法获取邮件文件夹列表：{str(exc)[:200]}",
                "MAILBOX_LIST_FAILED",
                5,
                "稍后重试；或登录 https://mail.chengmail.cn 网页邮箱查看文件夹",
            )
        if typ != "OK":
            raise mc.MailError(
                "无法获取邮件文件夹列表",
                "MAILBOX_LIST_FAILED",
                5,
                "稍后重试；或登录 https://mail.chengmail.cn 网页邮箱查看文件夹",
            )
        boxes = mc.parse_list_response(data)
    delimiter = mailbox_delimiter(boxes)
    items = describe_mailboxes(boxes, delimiter)
    payload: dict[str, Any] = {
        "ok": True,
        "account": email_value,
        "delimiter": delimiter,
        "count": len(items),
        "mailboxes": items,
    }
    special: dict[str, str] = {}
    for item in items:
        key = item.get("special_use")
        if isinstance(key, str) and key and key not in special:
            special[key] = str(item["name"])
    if special:
        payload["special_mailboxes"] = special
    return emit(payload)


def validate_mailbox_leaf(value: str, delimiter: str | None, label: str) -> str:
    name = (value or "").strip()
    if not name:
        raise mc.MailError(f"{label}不能为空", "INVALID_INPUT", 2, "填写要创建的邮件文件夹名称，例如 项目资料")
    if len(name) > MAX_MAILBOX_NAME_CHARS:
        raise mc.MailError(
            f"{label}过长（最多 {MAX_MAILBOX_NAME_CHARS} 个字符）",
            "INVALID_INPUT",
            2,
            "换一个更短的文件夹名称",
        )
    if any(ord(character) < 32 or ord(character) == 127 for character in name):
        raise mc.MailError(f"{label}不能包含换行或控制字符", "INVALID_INPUT", 2, "去掉特殊字符后重试")
    if name.upper() == "INBOX":
        raise mc.MailError("INBOX 是系统收件箱，不能作为新文件夹名称", "INVALID_INPUT", 2, "换一个名称，例如 项目资料")
    builtin_label = mc.builtin_name_label(name)
    if builtin_label:
        raise mc.MailError(
            f"不能新建名为系统内置{builtin_label}的邮件文件夹",
            "BUILTIN_MAILBOX_PROTECTED",
            2,
            "换一个普通名称；收件箱、垃圾箱、已发送箱、已删除箱、草稿箱这些内置文件夹名称不能占用",
            {"field": "name", "name": name, "builtin": builtin_label},
        )
    if delimiter and delimiter in name:
        raise mc.MailError(
            f"{label}不能包含层级分隔符 {delimiter}",
            "INVALID_INPUT",
            2,
            "创建子文件夹请用 --parent 指定父文件夹，--name 只写单层名称",
        )
    return name


def handle_create_mailbox(args: argparse.Namespace) -> int:
    raw_name_input = (args.name or "").strip()
    if not raw_name_input:
        raise mc.MailError("--name 不能为空", "INVALID_INPUT", 2, "填写要创建的邮件文件夹名称，例如 项目资料")
    parent_input = (args.parent or "").strip()
    _, email_value, account = mc.select_account(args.account, require_explicit=True)
    password = mc.get_password(email_value)
    with mc.imap_session(account, password, args.timeout) as connection:
        boxes = mc.list_mailboxes(connection)
        delimiter = mailbox_delimiter(boxes)
        parent_box: dict[str, Any] | None = None
        leaf_input = raw_name_input
        if parent_input:
            parent_box = mc.resolve_mailbox(connection, parent_input)
            if parent_box is None:
                raise mc.MailError(
                    f"父文件夹不存在：{parent_input}",
                    "MAILBOX_NOT_FOUND",
                    6,
                    "父文件夹需要先存在：可先运行 mailboxes 查看已有文件夹，或先创建父文件夹再创建子文件夹",
                    {"field": "parent", "parent": parent_input},
                )
            if not delimiter:
                raise mc.MailError(
                    "当前邮箱服务器不支持文件夹层级，不能创建子文件夹",
                    "SUBFOLDER_UNSUPPORTED",
                    2,
                    "改用单层名称创建；或登录 https://mail.chengmail.cn 网页邮箱操作",
                )
        elif delimiter and delimiter in raw_name_input:
            parts = [part.strip() for part in raw_name_input.split(delimiter)]
            if any(not part for part in parts):
                raise mc.MailError(
                    "文件夹路径中有空层级",
                    "INVALID_INPUT",
                    2,
                    f"用 {delimiter} 分隔每一级，例如 归档{delimiter}2026；或用 --parent 指定父文件夹",
                )
            leaf_input = parts[-1]
            parent_path = delimiter.join(parts[:-1])
            parent_box = mc.resolve_mailbox(connection, parent_path)
            if parent_box is None:
                raise mc.MailError(
                    f"父文件夹不存在：{parent_path}",
                    "MAILBOX_NOT_FOUND",
                    6,
                    f"创建子文件夹前父文件夹需要已存在：先创建 {parent_path}，或用 --parent 指定已有父文件夹",
                    {"field": "parent", "parent": parent_path},
                )
        leaf = validate_mailbox_leaf(leaf_input, delimiter, "文件夹名称")
        if parent_box is not None and delimiter:
            parent_name = str(parent_box["name"])
            full_name = f"{parent_name}{delimiter}{leaf}"
            raw_full = f"{parent_box['raw']}{delimiter}{mc.imap_utf7_encode(leaf)}"
        else:
            parent_box = None
            parent_name = ""
            full_name = leaf
            raw_full = mc.imap_utf7_encode(leaf)

        for box in boxes:
            if str(box["raw"]) == raw_full or str(box["name"]) == full_name:
                raise mc.MailError(
                    f"邮件文件夹已存在：{full_name}",
                    "MAILBOX_EXISTS",
                    3,
                    "无需重复创建；可以直接把邮件移动到这个文件夹，或换一个新名称",
                    {"mailbox": {"name": str(box["name"]), "raw": str(box["raw"])}},
                )

        mailbox_info = {
            "name": full_name,
            "raw": raw_full,
            "parent": parent_name or None,
            "delimiter": delimiter,
            "is_subfolder": bool(parent_box is not None),
        }
        if not args.confirm_create:
            where = f"（位于『{parent_name}』下）" if parent_box is not None else ""
            payload: dict[str, Any] = {
                "ok": True,
                "dry_run": True,
                "requires_confirmation": True,
                "account": email_value,
                "action": "create_mailbox",
                "mailbox": mailbox_info,
                "commit_flag": "--confirm-create",
                "next_step": f"向用户说明将新建邮件文件夹『{full_name}』{where}；取得明确同意后，重新运行相同命令并追加 --confirm-create",
            }
            return emit(payload)

        for box in mc.list_mailboxes(connection):
            if str(box["raw"]) == raw_full or str(box["name"]) == full_name:
                raise mc.MailError(
                    f"邮件文件夹已存在：{full_name}",
                    "MAILBOX_EXISTS",
                    3,
                    "无需重复创建；可以直接把邮件移动到这个文件夹，或换一个新名称",
                    {"mailbox": {"name": str(box["name"]), "raw": str(box["raw"])}},
                )
        try:
            typ, data = connection.create(mc.quote_mailbox(raw_full))
        except imaplib.IMAP4.error as exc:
            message = str(exc)
            if "exist" in message.lower():
                raise mc.MailError(
                    f"邮件文件夹已存在：{full_name}",
                    "MAILBOX_EXISTS",
                    3,
                    "无需重复创建；可以直接把邮件移动到这个文件夹，或换一个新名称",
                    {"mailbox": mailbox_info},
                )
            raise mc.MailError(
                f"创建邮件文件夹失败：{message[:200]}",
                "MAILBOX_CREATE_FAILED",
                5,
                "稍后重试；或登录 https://mail.chengmail.cn 网页邮箱手动创建",
                {"mailbox": mailbox_info},
            )
        if typ != "OK":
            detail = " ".join(str(item) for item in (data or []))
            if "exist" in detail.lower():
                raise mc.MailError(
                    f"邮件文件夹已存在：{full_name}",
                    "MAILBOX_EXISTS",
                    3,
                    "无需重复创建；可以直接把邮件移动到这个文件夹，或换一个新名称",
                    {"mailbox": mailbox_info},
                )
            raise mc.MailError(
                f"创建邮件文件夹失败：{detail[:200]}",
                "MAILBOX_CREATE_FAILED",
                5,
                "稍后重试；或登录 https://mail.chengmail.cn 网页邮箱手动创建",
                {"mailbox": mailbox_info},
            )
        verified = any(
            str(box["raw"]) == raw_full or str(box["name"]) == full_name
            for box in mc.list_mailboxes(connection)
        )
        return emit(
            {
                "ok": True,
                "dry_run": False,
                "account": email_value,
                "action": "create_mailbox",
                "created": True,
                "verified": verified,
                "mailbox": mailbox_info,
            }
        )


def validate_rename_leaf(value: str, delimiter: str | None) -> str:
    name = (value or "").strip()
    if not name:
        raise mc.MailError("新文件夹名称不能为空", "INVALID_INPUT", 2, "填写新的文件夹名称，例如 客户项目")
    if len(name) > MAX_MAILBOX_NAME_CHARS:
        raise mc.MailError(
            f"新文件夹名称过长（最多 {MAX_MAILBOX_NAME_CHARS} 个字符）",
            "INVALID_INPUT",
            2,
            "换一个更短的新文件夹名称",
        )
    if any(ord(character) < 32 or ord(character) == 127 for character in name):
        raise mc.MailError("新文件夹名称不能包含换行或控制字符", "INVALID_INPUT", 2, "去掉特殊字符后重试")
    builtin_label = mc.builtin_name_label(name)
    if builtin_label:
        raise mc.MailError(
            f"不能把邮件文件夹改名为系统内置的{builtin_label}",
            "BUILTIN_MAILBOX_PROTECTED",
            2,
            "换一个普通名称；收件箱、垃圾箱、已发送箱、已删除箱、草稿箱这些内置文件夹名称不能占用",
            {"field": "new_name", "new_name": name, "builtin": builtin_label},
        )
    if delimiter and delimiter in name:
        raise mc.MailError(
            f"新文件夹名称不能包含层级分隔符 {delimiter}",
            "INVALID_INPUT",
            2,
            "重命名只改当前这一层的名称，不改变所在层级；新名称只写单层，例如 客户项目",
        )
    return name


def handle_rename_mailbox(args: argparse.Namespace) -> int:
    source_input = (args.name or "").strip()
    new_name_input = (args.new_name or "").strip()
    if not source_input:
        raise mc.MailError("--name 不能为空", "INVALID_INPUT", 2, "填写要重命名的邮件文件夹名称")
    if not new_name_input:
        raise mc.MailError("--new-name 不能为空", "INVALID_INPUT", 2, "填写新的邮件文件夹名称")
    _, email_value, account = mc.select_account(args.account, require_explicit=True)
    password = mc.get_password(email_value)
    with mc.imap_session(account, password, args.timeout) as connection:
        boxes = mc.list_mailboxes(connection)
        delimiter = mailbox_delimiter(boxes)
        source = mc.resolve_mailbox(connection, source_input)
        if source is None:
            raise mc.MailError(
                f"邮件文件夹不存在：{source_input}",
                "MAILBOX_NOT_FOUND",
                6,
                "先用 mailboxes 查看现有邮件文件夹名称，再重试",
                {"field": "mailbox", "mailbox": source_input},
            )
        source_raw = str(source["raw"])
        source_name = str(source["name"])
        source_builtin = mc.builtin_mailbox_label(source)
        if source_builtin:
            raise mc.MailError(
                f"{source_builtin}是系统内置文件夹，不能重命名",
                "BUILTIN_MAILBOX_PROTECTED",
                2,
                "系统内置的收件箱、垃圾箱、已发送箱、已删除箱、草稿箱不能重命名；可以新建一个普通文件夹再移动需要的邮件",
                {"field": "mailbox", "mailbox": source_name, "builtin": source_builtin},
            )
        new_leaf = validate_rename_leaf(new_name_input, delimiter)
        parent_name: str | None = None
        parent_raw: str | None = None
        if delimiter and delimiter in source_name:
            source_parent, source_leaf = source_name.rsplit(delimiter, 1)
            parent_name = source_parent
            if delimiter in source_raw:
                parent_raw = source_raw.rsplit(delimiter, 1)[0]
            else:
                parent_raw = mc.imap_utf7_encode(source_parent)
        else:
            source_leaf = source_name
        if new_leaf == source_leaf:
            raise mc.MailError(
                f"新名称与原名称相同：{source_name}",
                "INVALID_INPUT",
                2,
                "换一个新的文件夹名称再试",
                {"field": "new_name", "new_name": new_leaf},
            )
        if parent_name is not None and delimiter and parent_raw is not None:
            full_name = f"{parent_name}{delimiter}{new_leaf}"
            new_raw = f"{parent_raw}{delimiter}{mc.imap_utf7_encode(new_leaf)}"
        else:
            full_name = new_leaf
            new_raw = mc.imap_utf7_encode(new_leaf)
        for box in boxes:
            if str(box["raw"]) == source_raw and str(box["name"]) == source_name:
                continue
            if (
                str(box["raw"]) == new_raw
                or str(box["name"]) == full_name
                or str(box["raw"]).casefold() == new_raw.casefold()
                or str(box["name"]).casefold() == full_name.casefold()
            ):
                raise mc.MailError(
                    f"目标邮件文件夹已存在：{full_name}",
                    "MAILBOX_EXISTS",
                    3,
                    "换一个新名称；或直接把邮件移动到已有的那个文件夹",
                    {"mailbox": {"name": str(box["name"]), "raw": str(box["raw"])}},
                )
        renames_children = any(
            str(box["name"]) != source_name
            and str(box["name"]).startswith(source_name + (delimiter or "/"))
            for box in boxes
        )
        from_info = {"name": source_name, "raw": source_raw}
        to_info = {
            "name": full_name,
            "raw": new_raw,
            "parent": parent_name,
            "delimiter": delimiter,
            "is_subfolder": parent_name is not None,
        }
        if not args.confirm_rename:
            child_note = "（该文件夹下的子文件夹也会一起改名）" if renames_children else ""
            payload: dict[str, Any] = {
                "ok": True,
                "dry_run": True,
                "requires_confirmation": True,
                "account": email_value,
                "action": "rename_mailbox",
                "from_mailbox": from_info,
                "to_mailbox": to_info,
                "renames_children": renames_children,
                "commit_flag": "--confirm-rename",
                "next_step": f"向用户说明将把邮件文件夹『{source_name}』重命名为『{full_name}』{child_note}；取得明确同意后，重新运行相同命令并追加 --confirm-rename",
            }
            return emit(payload)

        current_boxes = mc.list_mailboxes(connection)
        current_source = next(
            (
                box
                for box in current_boxes
                if str(box["raw"]) == source_raw and str(box["name"]) == source_name
            ),
            None,
        )
        if current_source is None:
            raise mc.MailError(
                f"邮件文件夹已不存在或已改名：{source_name}",
                "MAILBOX_NOT_FOUND",
                6,
                "重新运行 mailboxes 查看最新文件夹列表后再试",
                {"field": "mailbox", "mailbox": source_input},
            )
        for box in current_boxes:
            if str(box["raw"]) == source_raw and str(box["name"]) == source_name:
                continue
            if (
                str(box["raw"]) == new_raw
                or str(box["name"]) == full_name
                or str(box["raw"]).casefold() == new_raw.casefold()
                or str(box["name"]).casefold() == full_name.casefold()
            ):
                raise mc.MailError(
                    f"目标邮件文件夹已存在：{full_name}",
                    "MAILBOX_EXISTS",
                    3,
                    "换一个新名称；或直接把邮件移动到已有的那个文件夹",
                    {"mailbox": {"name": str(box["name"]), "raw": str(box["raw"])}},
                )
        try:
            typ, data = connection.rename(mc.quote_mailbox(source_raw), mc.quote_mailbox(new_raw))
        except imaplib.IMAP4.error as exc:
            message = str(exc)
            if "exist" in message.lower():
                raise mc.MailError(
                    f"目标邮件文件夹已存在：{full_name}",
                    "MAILBOX_EXISTS",
                    3,
                    "换一个新名称；或直接把邮件移动到已有的那个文件夹",
                    {"mailbox": to_info},
                )
            raise mc.MailError(
                f"重命名邮件文件夹失败：{message[:200]}",
                "MAILBOX_RENAME_FAILED",
                5,
                "稍后重试；或登录 https://mail.chengmail.cn 网页邮箱的文件夹管理里改名",
                {"from_mailbox": from_info, "to_mailbox": to_info},
            )
        if typ != "OK":
            detail = " ".join(str(item) for item in (data or []))
            if "exist" in detail.lower():
                raise mc.MailError(
                    f"目标邮件文件夹已存在：{full_name}",
                    "MAILBOX_EXISTS",
                    3,
                    "换一个新名称；或直接把邮件移动到已有的那个文件夹",
                    {"mailbox": to_info},
                )
            raise mc.MailError(
                f"重命名邮件文件夹失败：{detail[:200]}",
                "MAILBOX_RENAME_FAILED",
                5,
                "稍后重试；或登录 https://mail.chengmail.cn 网页邮箱的文件夹管理里改名",
                {"from_mailbox": from_info, "to_mailbox": to_info},
            )
        after_boxes = mc.list_mailboxes(connection)
        verified = any(
            str(box["raw"]) == new_raw and str(box["name"]) == full_name
            for box in after_boxes
        ) and not any(str(box["raw"]) == source_raw for box in after_boxes)
        return emit(
            {
                "ok": True,
                "dry_run": False,
                "account": email_value,
                "action": "rename_mailbox",
                "renamed": True,
                "verified": verified,
                "from_mailbox": from_info,
                "to_mailbox": to_info,
                "renames_children": renames_children,
            }
        )


def add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--account", help="邮箱地址（多账号时必须指定；发信/回复/下载即使有默认账号也必须显式指定；单账号可省略）")
    parser.add_argument("--timeout", type=float, default=30, help="网络超时秒数")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="美橙橙邮企业邮局邮箱操作：查询、查看、下载附件、发送、回复、转发、标记已读/未读、添加/去除星标旗标、移动邮件、查看文件夹列表、新建文件夹与重命名文件夹")
    sub = parser.add_subparsers(dest="command", required=True)

    list_cmd = sub.add_parser("list", help="按到达时间倒序查询邮件列表（Top N）")
    add_common_options(list_cmd)
    list_cmd.add_argument("--mailbox", default="INBOX", help="邮件文件夹，默认 INBOX")
    list_cmd.add_argument("--limit", type=int, default=10, help="返回条数，默认 10，最大 100")
    list_cmd.add_argument("--unread", action="store_true", help="只看未读邮件")
    list_cmd.add_argument("--from", dest="from_", help="按发件人筛选（支持姓名或地址片段）")
    list_cmd.add_argument("--subject", help="按主题关键词筛选")
    list_cmd.add_argument("--text", help="按正文或主题关键词筛选")
    list_cmd.add_argument("--since", help="起始日期 YYYY-MM-DD（含当天）")
    list_cmd.add_argument("--before", help="截止日期 YYYY-MM-DD（不含当天）")
    list_cmd.set_defaults(handler=handle_list)

    read_cmd = sub.add_parser("read", help="查看指定 UID 邮件的内容和附件列表")
    add_common_options(read_cmd)
    read_cmd.add_argument("--uid", type=int, required=True)
    read_cmd.add_argument("--mailbox", default="INBOX")
    read_cmd.add_argument("--max-chars", type=int, default=DEFAULT_READ_MAX_CHARS)
    read_cmd.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_MESSAGE_BYTES)
    read_cmd.set_defaults(handler=handle_read)

    download_cmd = sub.add_parser("download", help="下载指定邮件的附件（默认仅生成计划，确认后写入）")
    add_common_options(download_cmd)
    download_cmd.add_argument("--uid", type=int, required=True)
    download_cmd.add_argument("--mailbox", default="INBOX")
    download_cmd.add_argument("--out", required=True, help="保存附件的目录")
    download_cmd.add_argument("--index", type=int, action="append", default=[], help="附件序号，可重复")
    download_cmd.add_argument("--name", help="按文件名关键词筛选")
    download_cmd.add_argument("--all", action="store_true", help="选择全部附件")
    download_cmd.add_argument("--confirm-download", action="store_true", help="用户确认目标目录后写入文件")
    download_cmd.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_MESSAGE_BYTES)
    download_cmd.set_defaults(handler=handle_download)

    send_cmd = sub.add_parser("send", help="发送新邮件（不带 --confirm-send 只校验并返回预览）")
    add_common_options(send_cmd)
    send_cmd.add_argument("--to", action="append", required=True, help="收件人，可重复或用逗号分隔")
    send_cmd.add_argument("--cc", action="append", default=[])
    send_cmd.add_argument("--bcc", action="append", default=[])
    send_cmd.add_argument("--subject", default="")
    send_cmd.add_argument("--body-file", required=True, help="UTF-8 正文文件路径")
    send_cmd.add_argument("--html", action="store_true", help="正文按 HTML 发送")
    send_cmd.add_argument("--attach", action="append", default=[], help="附件文件路径，可重复")
    send_cmd.add_argument("--confirm-send", action="store_true", help="用户明确同意后才加此参数真正发送")
    send_cmd.add_argument("--allow-duplicate", action="store_true", help="已核对已发送并确认要再发一封相同内容的邮件")
    send_cmd.add_argument("--no-save-sent", action="store_true")
    send_cmd.add_argument("--sent-mailbox", help="覆盖已发送文件夹名称")
    send_cmd.add_argument("--max-send-bytes", type=int, default=DEFAULT_MAX_SEND_BYTES)
    send_cmd.set_defaults(handler=handle_send)

    reply_cmd = sub.add_parser("reply", help="回复邮件（不带 --confirm-send 只校验并返回预览）")
    add_common_options(reply_cmd)
    reply_cmd.add_argument("--uid", type=int, required=True, help="被回复邮件的 UID")
    reply_cmd.add_argument("--mailbox", default="INBOX")
    reply_cmd.add_argument("--all", action="store_true", help="回复全部（To+Cc，排除自己并去重）")
    reply_cmd.add_argument("--body-file", required=True)
    reply_cmd.add_argument("--html", action="store_true")
    reply_cmd.add_argument("--attach", action="append", default=[])
    reply_cmd.add_argument("--no-quote", action="store_true", help="不引用原邮件正文")
    reply_cmd.add_argument("--confirm-send", action="store_true")
    reply_cmd.add_argument("--allow-duplicate", action="store_true", help="已核对已发送并确认要再发一封相同内容的邮件")
    reply_cmd.add_argument("--no-save-sent", action="store_true")
    reply_cmd.add_argument("--sent-mailbox")
    reply_cmd.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_MESSAGE_BYTES, help="原邮件大小上限")
    reply_cmd.add_argument("--max-send-bytes", type=int, default=DEFAULT_MAX_SEND_BYTES)
    reply_cmd.set_defaults(handler=handle_reply)

    forward_cmd = sub.add_parser("forward", help="转发邮件（默认带上原附件；不带 --confirm-send 只预览）")
    add_common_options(forward_cmd)
    forward_cmd.add_argument("--uid", type=int, required=True, help="要转发的原邮件 UID")
    forward_cmd.add_argument("--mailbox", default="INBOX")
    forward_cmd.add_argument("--to", action="append", required=True, help="收件人，可重复或用逗号分隔")
    forward_cmd.add_argument("--cc", action="append", default=[])
    forward_cmd.add_argument("--bcc", action="append", default=[])
    forward_cmd.add_argument("--subject", help="自定义主题（不填则自动加 Fwd: 前缀）")
    forward_cmd.add_argument("--body-file", help="转发时附在原文前的说明文字（UTF-8 文本文件，可选）")
    forward_cmd.add_argument("--attach", action="append", default=[], help="额外添加的附件路径，可重复")
    forward_cmd.add_argument("--no-original-attachments", action="store_true", help="不带原邮件的附件")
    forward_cmd.add_argument("--confirm-send", action="store_true")
    forward_cmd.add_argument("--allow-duplicate", action="store_true", help="已核对已发送并确认要再发一封相同内容的邮件")
    forward_cmd.add_argument("--no-save-sent", action="store_true")
    forward_cmd.add_argument("--sent-mailbox")
    forward_cmd.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_MESSAGE_BYTES, help="原邮件大小上限")
    forward_cmd.add_argument("--max-send-bytes", type=int, default=DEFAULT_MAX_SEND_BYTES)
    forward_cmd.set_defaults(handler=handle_forward)

    mark_cmd = sub.add_parser("mark", help="标记邮件为已读/未读或添加/去除星标旗标（不带 --confirm-mark 只预览）")
    add_common_options(mark_cmd)
    mark_cmd.add_argument("--uid", type=int, action="append", required=True, help="要标记的邮件 UID，可重复（一次最多 100 封）")
    mark_cmd.add_argument("--mailbox", default="INBOX")
    mark_group = mark_cmd.add_mutually_exclusive_group(required=True)
    mark_group.add_argument("--read", action="store_true", help="标记为已读")
    mark_group.add_argument("--unread", action="store_true", help="标记为未读")
    mark_group.add_argument("--flag", action="store_true", help="添加星标旗标（\\Flagged）")
    mark_group.add_argument("--unflag", action="store_true", help="去除星标旗标（\\Flagged）")
    mark_cmd.add_argument("--confirm-mark", action="store_true", help="用户明确同意后才加此参数真正修改")
    mark_cmd.set_defaults(handler=handle_mark)

    move_cmd = sub.add_parser("move", help="把邮件移动到另一个文件夹（不带 --confirm-move 只预览）")
    add_common_options(move_cmd)
    move_cmd.add_argument("--uid", type=int, action="append", required=True, help="要移动的邮件 UID，可重复（一次最多 20 封）")
    move_cmd.add_argument("--mailbox", default="INBOX", help="源文件夹，默认 INBOX")
    move_cmd.add_argument("--to-mailbox", required=True, help="目标文件夹名称（需已存在，不能是系统内置的已删除箱）")
    move_cmd.add_argument("--confirm-move", action="store_true", help="用户明确同意后才加此参数真正移动")
    move_cmd.set_defaults(handler=handle_move)

    mailboxes_cmd = sub.add_parser("mailboxes", help="列出邮箱里全部邮件文件夹（中文名称已解码，标明父子层级）")
    add_common_options(mailboxes_cmd)
    mailboxes_cmd.set_defaults(handler=handle_mailboxes)

    create_cmd = sub.add_parser("create-mailbox", help="新建邮件文件夹，可建在已有文件夹下作为子文件夹（不带 --confirm-create 只预览）")
    add_common_options(create_cmd)
    create_cmd.add_argument("--name", required=True, help="要新建的文件夹名称；创建子文件夹时只写单层名称")
    create_cmd.add_argument("--parent", help="父文件夹名称（需已存在），指定后新建为它的子文件夹")
    create_cmd.add_argument("--confirm-create", action="store_true", help="用户明确同意后才加此参数真正创建")
    create_cmd.set_defaults(handler=handle_create_mailbox)

    rename_cmd = sub.add_parser("rename-mailbox", help="重命名邮件文件夹，保留原层级（不带 --confirm-rename 只预览；系统内置文件夹不能重命名）")
    add_common_options(rename_cmd)
    rename_cmd.add_argument("--name", required=True, help="要重命名的文件夹名称（中文展示名或服务器 raw 名称）")
    rename_cmd.add_argument("--new-name", required=True, help="新的单层文件夹名称；不能是系统内置文件夹名称")
    rename_cmd.add_argument("--confirm-rename", action="store_true", help="用户明确同意后才加此参数真正重命名")
    rename_cmd.set_defaults(handler=handle_rename_mailbox)

    return parser


def main(argv: list[str] | None = None) -> int:
    mc.configure_stdio()
    version_error = mc.python_version_error()
    if version_error:
        print(json.dumps(version_error, ensure_ascii=False, indent=2))
        return 3
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if getattr(args, "timeout", 30) <= 0:
            raise mc.MailError("--timeout 必须大于 0", "INVALID_INPUT", 2)
        return int(args.handler(args))
    except mc.MailError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2))
        return exc.exit_code
    except KeyboardInterrupt:
        print(json.dumps({"ok": False, "error_code": "CANCELLED", "message": "操作已取消"}, ensure_ascii=False, indent=2))
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
