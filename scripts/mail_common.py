#!/usr/bin/env python3
"""Shared helpers for the Chengmail enterprise mail skill: config, OS vault, IMAP/SMTP, prompts."""

from __future__ import annotations

import contextlib
import ctypes
import datetime as dt
import email
import email.headerregistry
import email.policy
import email.utils
import getpass
import imaplib
import json
import os
import re
import shutil
import smtplib
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

def _resolve_app_dir() -> Path:
    """State directory shared by all supported agents.

    Defaults to ``~/.chengmail-enterprise-mail`` on every platform.
    Set ``CHENGMAIL_HOME`` to override it with an absolute or ``~`` path.
    """
    override = os.path.expandvars(os.environ.get("CHENGMAIL_HOME", "").strip())
    if override:
        return Path(override).expanduser()
    return Path.home() / ".chengmail-enterprise-mail"


APP_DIR = _resolve_app_dir()
ACCOUNTS_FILE = APP_DIR / "accounts.json"
PRESETS_FILE = Path(__file__).resolve().parent.parent / "assets" / "provider-presets.json"
VAULT_SERVICE = "chengmail-enterprise-mail-universal"
VAULT_PREFIX = VAULT_SERVICE + ":"
EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
HOST_RE = re.compile(r"^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
TLS_SECURITIES = {"ssl", "starttls"}
DEFAULT_PORTS = {
    "imap": {"ssl": 993, "starttls": 143},
    "smtp": {"ssl": 465, "starttls": 587},
}
DEFAULT_PRESETS: dict[str, Any] = {
    "version": 1,
    "service_provider": {
        "name": "美橙橙邮企业邮局",
        "login_url": "https://mail.chengmail.cn",
        "admin_url": "https://mail.chengmail.cn/adm",
        "imap": {"host": "imap.chengmail.cn", "port": 993, "security": "ssl"},
        "smtp": {"host": "smtp.chengmail.cn", "port": 465, "security": "ssl"},
    },
    "auto_discovery": {
        "imap_patterns": ["imap.{domain}", "mail.{domain}"],
        "smtp_patterns": ["smtp.{domain}", "mail.{domain}"],
        "timeout_seconds": 5,
    },
}


class MailError(Exception):
    """Structured error that scripts turn into JSON output."""

    def __init__(self, message: str, code: str = "ERROR", exit_code: int = 5, hint: str = "", details: Any = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.exit_code = exit_code
        self.hint = hint
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"ok": False, "error_code": self.code, "message": self.message}
        if self.hint:
            payload["hint"] = self.hint
        if self.details is not None:
            payload["details"] = self.details
        return payload


MIN_PYTHON = (3, 9)


def configure_stdio() -> None:
    """Write UTF-8 JSON consistently regardless of the host console encoding."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def python_version_error() -> dict[str, Any] | None:
    if sys.version_info >= MIN_PYTHON:
        return None
    current = ".".join(str(part) for part in sys.version_info[:3])
    return {
        "ok": False,
        "error_code": "PYTHON_VERSION_UNSUPPORTED",
        "message": f"需要 Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} 或更高版本，当前为 {current}",
        "hint": f"安装 Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ 后重试，或改用网页邮箱 https://mail.chengmail.cn 手动处理",
    }


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_email(value: str) -> str:
    email_value = (value or "").strip().lower()
    if not email_value or not EMAIL_RE.fullmatch(email_value):
        raise MailError(
            f"邮箱地址格式不正确：{value!r}",
            "INVALID_EMAIL",
            2,
            "示例：name@example.com；不要包含空格、引号或中文符号",
        )
    return email_value


# ---------------------------------------------------------------------------
# Provider presets and endpoint resolution
# ---------------------------------------------------------------------------


def load_presets() -> dict[str, Any]:
    presets: dict[str, Any] = json.loads(json.dumps(DEFAULT_PRESETS))
    if not PRESETS_FILE.is_file():
        return presets
    try:
        data = json.loads(PRESETS_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise MailError(f"邮局预设文件无法解析：{PRESETS_FILE.name}", "PRESET_INVALID", 3, f"请修复或重新复制邮局预设文件：{exc}")
    if not isinstance(data, dict):
        raise MailError("邮局预设文件根节点必须是对象", "PRESET_INVALID", 3)
    provider = data.get("service_provider")
    if isinstance(provider, dict):
        merged_provider = dict(presets["service_provider"])
        merged_provider.update({key: value for key, value in provider.items() if value not in (None, "")})
        presets["service_provider"] = merged_provider
    discovery = data.get("auto_discovery")
    if isinstance(discovery, dict):
        merged_discovery = dict(presets["auto_discovery"])
        merged_discovery.update(discovery)
        presets["auto_discovery"] = merged_discovery
    return presets


def _endpoint(host: str, port: int | None, security: str, kind: str) -> dict[str, Any]:
    host_value = (host or "").strip()
    if not HOST_RE.fullmatch(host_value):
        raise MailError(
            f"{kind.upper()} 服务器地址格式不正确：{host!r}",
            "INVALID_HOST",
            2,
            f"只填写主机名，例如 imap.chengmail.cn，不要带 https://、路径或端口",
        )
    security_value = (security or "").strip().lower()
    if security_value not in TLS_SECURITIES:
        raise MailError(
            f"{kind.upper()} 连接安全方式仅支持 ssl 或 starttls，当前值：{security!r}",
            "TLS_REQUIRED",
            3,
            "本 Skill 只通过 TLS 传输邮箱密码或授权码，不接受明文连接",
        )
    if port is None:
        port = DEFAULT_PORTS[kind][security_value]
    try:
        port_int = int(port)
    except (TypeError, ValueError):
        raise MailError(f"{kind.upper()} 端口不是整数：{port!r}", "INVALID_PORT", 2)
    if not 1 <= port_int <= 65535:
        raise MailError(f"{kind.upper()} 端口超出范围：{port_int}", "INVALID_PORT", 2)
    return {"host": host, "port": port_int, "security": security_value}


def _preset_endpoint(preset: Any, kind: str) -> dict[str, Any] | None:
    if not isinstance(preset, dict) or not preset.get("host"):
        return None
    return _endpoint(
        str(preset["host"]).strip(),
        preset.get("port"),
        str(preset.get("security") or "ssl"),
        kind,
    )


def _auto_discover(email_domain: str, kind: str, presets: dict[str, Any]) -> dict[str, Any] | None:
    discovery = presets.get("auto_discovery") or {}
    patterns = discovery.get(f"{kind}_patterns") or []
    timeout = float(discovery.get("timeout_seconds") or 5)
    for pattern in patterns:
        host = str(pattern).format(domain=email_domain)
        for security in ("ssl", "starttls"):
            port = DEFAULT_PORTS[kind][security]
            try:
                if kind == "imap":
                    if security == "ssl":
                        probe = imaplib.IMAP4_SSL(host=host, port=port, timeout=timeout, ssl_context=ssl.create_default_context())
                    else:
                        probe = imaplib.IMAP4(host=host, port=port, timeout=timeout)
                        probe.starttls(ssl_context=ssl.create_default_context())
                    try:
                        probe.logout()
                    except Exception:
                        pass
                else:
                    probe_smtp = smtplib.SMTP_SSL(host=host, port=port, timeout=timeout, context=ssl.create_default_context()) if security == "ssl" else smtplib.SMTP(host=host, port=port, timeout=timeout)
                    if security == "starttls":
                        probe_smtp.ehlo()
                        probe_smtp.starttls(context=ssl.create_default_context())
                        probe_smtp.ehlo()
                    try:
                        probe_smtp.quit()
                    except Exception:
                        pass
                return {"host": host, "port": port, "security": security}
            except Exception:
                continue
    return None


def resolve_endpoints(
    email_value: str,
    imap_host: str | None = None,
    imap_port: int | None = None,
    imap_security: str | None = None,
    smtp_host: str | None = None,
    smtp_port: int | None = None,
    smtp_security: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    presets = load_presets()
    provider = presets.get("service_provider") or {}
    domain = email_value.rsplit("@", 1)[-1].lower()
    resolved: dict[str, dict[str, Any]] = {}
    for kind, host, port, security in (
        ("imap", imap_host, imap_port, imap_security),
        ("smtp", smtp_host, smtp_port, smtp_security),
    ):
        preset_ep = _preset_endpoint(provider.get(kind), kind)
        if host:
            clean_host = host.strip()
            same_as_preset = bool(preset_ep and preset_ep["host"] == clean_host)
            if port is not None:
                chosen_port = port
                chosen_security = security or (preset_ep["security"] if same_as_preset else "ssl")
            elif security:
                chosen_port = None
                chosen_security = security
            elif same_as_preset:
                chosen_port = preset_ep["port"]
                chosen_security = preset_ep["security"]
            else:
                chosen_port = None
                chosen_security = "ssl"
            resolved[kind] = _endpoint(clean_host, chosen_port, chosen_security, kind)
            continue
        if security and not preset_ep:
            raise MailError(f"指定了 {kind.upper()} 安全方式但缺少服务器地址", "INVALID_INPUT", 2, f"补充 --{kind}-host")
        if preset_ep:
            if port is not None:
                final = _endpoint(preset_ep["host"], port, security or preset_ep["security"], kind)
            elif security and security != preset_ep["security"]:
                final = _endpoint(preset_ep["host"], None, security, kind)
            else:
                final = dict(preset_ep)
            resolved[kind] = final
            continue
        discovered = _auto_discover(domain, kind, presets)
        if not discovered:
            raise MailError(
                f"无法确定 {domain} 的 {kind.upper()} 服务器",
                "MAIL_SERVER_UNKNOWN",
                3,
                f"请用 --{kind}-host 和 --{kind}-port 明确指定服务器地址，并确认域名正确",
            )
        if port is not None or security:
            discovered = _endpoint(discovered["host"], port if port is not None else discovered["port"], security or discovered["security"], kind)
        resolved[kind] = discovered
    return resolved["imap"], resolved["smtp"]


# ---------------------------------------------------------------------------
# Account registry (non-secret metadata only)
# ---------------------------------------------------------------------------


def ensure_state_dir() -> None:
    if APP_DIR.exists():
        if APP_DIR.is_symlink() or not APP_DIR.is_dir():
            raise MailError(f"状态目录不可用：{APP_DIR}", "STATE_DIR_INVALID", 3, "请检查该路径是否为普通目录")
    else:
        APP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(APP_DIR, 0o700)
        except OSError:
            pass


def empty_registry() -> dict[str, Any]:
    return {"version": 1, "default_account": None, "accounts": {}}


def load_accounts() -> dict[str, Any]:
    if not ACCOUNTS_FILE.exists():
        return empty_registry()
    if ACCOUNTS_FILE.is_symlink() or not ACCOUNTS_FILE.is_file():
        raise MailError("账号配置文件不是普通文件", "CONFIG_INVALID", 3, "请检查账号配置路径")
    try:
        data = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise MailError("账号配置文件无法解析", "CONFIG_INVALID", 3, f"请修复或备份后移除 {ACCOUNTS_FILE}：{exc}")
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
        raise MailError("账号配置文件结构无效", "CONFIG_INVALID", 3, "accounts 字段必须是对象")
    data.setdefault("version", 1)
    data.setdefault("default_account", None)
    return data


def save_accounts(data: dict[str, Any]) -> None:
    ensure_state_dir()
    tmp_path = ACCOUNTS_FILE.with_name(ACCOUNTS_FILE.name + f".tmp-{os.getpid()}")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, ACCOUNTS_FILE)
    try:
        os.chmod(ACCOUNTS_FILE, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Trusted IMAP/SMTP host allowlist (non-secret)
# ---------------------------------------------------------------------------


def trusted_hosts_file() -> Path:
    return ACCOUNTS_FILE.parent / "trusted-hosts.json"


def preset_hosts() -> set[str]:
    provider = load_presets().get("service_provider") or {}
    hosts: set[str] = set()
    for kind in ("imap", "smtp"):
        entry = _preset_endpoint(provider.get(kind), kind)
        if entry:
            hosts.add(entry["host"].lower())
    return hosts


def load_trusted_hosts() -> dict[str, Any]:
    path = trusted_hosts_file()
    if not path.exists():
        return {"version": 1, "hosts": {}}
    if path.is_symlink() or not path.is_file():
        raise MailError("服务器白名单文件不是普通文件", "HOST_ALLOWLIST_INVALID", 3, f"请检查或移除 {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise MailError("服务器白名单文件无法解析", "HOST_ALLOWLIST_INVALID", 3, f"修复或移除 {path} 后重试：{exc}")
    if not isinstance(data, dict) or not isinstance(data.get("hosts"), dict):
        raise MailError("服务器白名单文件结构无效", "HOST_ALLOWLIST_INVALID", 3, f"请修复或移除 {path}")
    return data


def save_trusted_hosts(data: dict[str, Any]) -> None:
    ensure_state_dir()
    path = trusted_hosts_file()
    tmp_path = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def untrusted_hosts(*endpoints: dict[str, Any]) -> list[str]:
    allowed = preset_hosts() | {str(key).lower() for key in load_trusted_hosts()["hosts"]}
    result: list[str] = []
    for endpoint in endpoints:
        host = str(endpoint.get("host") or "").lower()
        if host and host not in allowed and host not in result:
            result.append(host)
    return result


def approve_hosts(hosts: Iterable[str]) -> list[str]:
    data = load_trusted_hosts()
    approved: list[str] = []
    now = utc_now_iso()
    for raw in hosts:
        host = str(raw or "").strip().lower()
        if not host:
            continue
        if host not in data["hosts"]:
            data["hosts"][host] = {"approved_at": now}
        approved.append(host)
    if approved:
        save_trusted_hosts(data)
    return approved


def select_account(email_value: str | None = None, require_explicit: bool = False) -> tuple[dict[str, Any], str, dict[str, Any]]:
    data = load_accounts()
    accounts: dict[str, Any] = data["accounts"]
    if email_value:
        key = normalize_email(email_value)
        if key not in accounts:
            saved = ", ".join(sorted(accounts)) or "无"
            raise MailError(
                f"未找到已保存的邮箱账号：{key}",
                "ACCOUNT_NOT_FOUND",
                3,
                f"已保存账号：{saved}。新账号请先运行 mail_accounts.py add --email {key}",
            )
        return data, key, accounts[key]
    if not accounts:
        raise MailError("尚未保存任何邮箱账号", "ACCOUNT_NOT_FOUND", 3, "先运行 mail_accounts.py add --email <邮箱地址> 添加账号")
    if require_explicit and len(accounts) > 1:
        saved = ", ".join(sorted(accounts))
        raise MailError(
            "保存了多个邮箱账号，发信、回复、下载这类操作需要明确指定使用哪个账号",
            "ACCOUNT_REQUIRED",
            2,
            f"先向用户确认用哪个邮箱，再带上 --account <邮箱地址> 重新执行；已保存账号：{saved}",
            details={
                "requires_account_confirmation": True,
                "accounts": sorted(accounts),
            },
        )
    default = data.get("default_account")
    if default in accounts:
        return data, default, accounts[default]
    if len(accounts) == 1:
        only = next(iter(accounts))
        return data, only, accounts[only]
    saved = ", ".join(sorted(accounts))
    raise MailError(
        "保存了多个邮箱账号，需要指定本次使用哪一个",
        "ACCOUNT_AMBIGUOUS",
        2,
        f"已保存账号：{saved}。请带上 --account <邮箱地址>；或用 mail_accounts.py default --email <邮箱地址> 设置默认账号",
    )


# ---------------------------------------------------------------------------
# OS credential vault
# ---------------------------------------------------------------------------


def vault_target(email_value: str) -> str:
    return VAULT_PREFIX + email_value.lower()


class _MemoryVault:
    """Fallback used only when a test injects it; not selected automatically."""

    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def set_password(self, email_value: str, password: str) -> None:
        self._store[vault_target(email_value)] = password

    def get_password(self, email_value: str) -> str | None:
        return self._store.get(vault_target(email_value))

    def delete_password(self, email_value: str) -> bool:
        return self._store.pop(vault_target(email_value), None) is not None


if sys.platform == "win32":
    from ctypes import wintypes

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", _FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    class _WindowsVault:
        def __init__(self) -> None:
            self._advapi = ctypes.WinDLL("advapi32", use_last_error=True)
            self._advapi.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
            self._advapi.CredWriteW.restype = wintypes.BOOL
            self._advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
            self._advapi.CredReadW.restype = wintypes.BOOL
            self._advapi.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
            self._advapi.CredDeleteW.restype = wintypes.BOOL
            self._advapi.CredFree.argtypes = [ctypes.c_void_p]
            self._advapi.CredFree.restype = None

        def set_password(self, email_value: str, password: str) -> None:
            blob = password.encode("utf-16-le")
            buffer = ctypes.create_string_buffer(blob)
            credential = _CREDENTIALW()
            credential.Flags = 0
            credential.Type = 1
            credential.TargetName = vault_target(email_value)
            credential.Comment = "Chengmail Enterprise Mail credential"
            credential.CredentialBlobSize = len(blob)
            credential.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
            credential.Persist = 2
            credential.AttributeCount = 0
            credential.Attributes = None
            credential.TargetAlias = None
            credential.UserName = email_value
            if not self._advapi.CredWriteW(ctypes.byref(credential), 0):
                error_code = ctypes.get_last_error()
                raise MailError(
                    f"写入 Windows 凭据管理器失败（错误码 {error_code}）",
                    "VAULT_ERROR",
                    3,
                    "确认当前用户可访问凭据管理器后重试",
                )

        def get_password(self, email_value: str) -> str | None:
            pointer = ctypes.c_void_p()
            if not self._advapi.CredReadW(vault_target(email_value), 1, 0, ctypes.byref(pointer)):
                error_code = ctypes.get_last_error()
                if error_code == 1168:
                    return None
                raise MailError(f"读取 Windows 凭据管理器失败（错误码 {error_code}）", "VAULT_ERROR", 3)
            try:
                credential = ctypes.cast(pointer, ctypes.POINTER(_CREDENTIALW)).contents
                address = ctypes.cast(credential.CredentialBlob, ctypes.c_void_p).value or 0
                raw = ctypes.string_at(address, credential.CredentialBlobSize)
                return raw.decode("utf-16-le")
            finally:
                self._advapi.CredFree(pointer)

        def delete_password(self, email_value: str) -> bool:
            if self._advapi.CredDeleteW(vault_target(email_value), 1, 0):
                return True
            error_code = ctypes.get_last_error()
            if error_code == 1168:
                return False
            raise MailError(f"删除 Windows 凭据失败（错误码 {error_code}）", "VAULT_ERROR", 3)


class _MacVault:
    SECURITY_PATH = "/System/Library/Frameworks/Security.framework/Security"
    CORE_FOUNDATION_PATH = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    ERR_NOT_FOUND = -25300
    ERR_DUPLICATE = -25299

    def __init__(self, security_lib: Any = None, core_foundation: Any = None) -> None:
        if security_lib is None or core_foundation is None:
            try:
                security_lib = ctypes.CDLL(self.SECURITY_PATH)
                core_foundation = ctypes.CDLL(self.CORE_FOUNDATION_PATH)
            except (OSError, AttributeError) as exc:
                raise MailError(
                    f"加载 macOS 钥匙串接口失败：{exc}",
                    "VAULT_UNAVAILABLE",
                    3,
                    "确认系统钥匙串服务可用后重试；当前无法安全保存密码或授权码",
                )
            self._configure(security_lib, core_foundation)
        self._security = security_lib
        self._cf = core_foundation

    @staticmethod
    def _configure(security_lib: Any, core_foundation: Any) -> None:
        security_lib.SecKeychainAddGenericPassword.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p,
            ctypes.c_uint32, ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p),
        ]
        security_lib.SecKeychainAddGenericPassword.restype = ctypes.c_int32
        security_lib.SecKeychainFindGenericPassword.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ]
        security_lib.SecKeychainFindGenericPassword.restype = ctypes.c_int32
        security_lib.SecKeychainItemModifyContent.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p]
        security_lib.SecKeychainItemModifyContent.restype = ctypes.c_int32
        security_lib.SecKeychainItemDelete.argtypes = [ctypes.c_void_p]
        security_lib.SecKeychainItemDelete.restype = ctypes.c_int32
        security_lib.SecKeychainItemFreeContent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        security_lib.SecKeychainItemFreeContent.restype = None
        core_foundation.CFRelease.argtypes = [ctypes.c_void_p]
        core_foundation.CFRelease.restype = None

    @staticmethod
    def _error(action: str, status: int) -> MailError:
        hints = {
            -25293: "钥匙串访问被拒绝，请确认钥匙串已解锁并允许本次访问",
            -128: "用户取消了钥匙串访问授权",
        }
        return MailError(f"{action}失败（错误码 {status}）", "VAULT_ERROR", 3, hints.get(status, "确认系统钥匙串可用后重试"))

    def _update_existing(self, service: bytes, account: bytes, secret: bytes) -> None:
        password_length = ctypes.c_uint32()
        password_data = ctypes.c_void_p()
        item_ref = ctypes.c_void_p()
        status = self._security.SecKeychainFindGenericPassword(
            None,
            len(service), service,
            len(account), account,
            ctypes.pointer(password_length), ctypes.pointer(password_data), ctypes.pointer(item_ref),
        )
        if status != 0:
            raise self._error("读取 macOS 钥匙串", status)
        try:
            if password_data.value:
                self._security.SecKeychainItemFreeContent(None, password_data.value)
            status = self._security.SecKeychainItemModifyContent(item_ref, None, len(secret), secret)
            if status != 0:
                raise self._error("更新 macOS 钥匙串", status)
        finally:
            if item_ref.value:
                self._cf.CFRelease(item_ref.value)

    def set_password(self, email_value: str, password: str) -> None:
        service = VAULT_SERVICE.encode("utf-8")
        account = email_value.encode("utf-8")
        secret = password.encode("utf-8")
        item_ref = ctypes.c_void_p()
        status = self._security.SecKeychainAddGenericPassword(
            None,
            len(service), service,
            len(account), account,
            len(secret), secret,
            ctypes.pointer(item_ref),
        )
        if status == self.ERR_DUPLICATE:
            self._update_existing(service, account, secret)
            return
        if status != 0:
            raise self._error("写入 macOS 钥匙串", status)
        if item_ref.value:
            self._cf.CFRelease(item_ref.value)

    def get_password(self, email_value: str) -> str | None:
        service = VAULT_SERVICE.encode("utf-8")
        account = email_value.encode("utf-8")
        password_length = ctypes.c_uint32()
        password_data = ctypes.c_void_p()
        item_ref = ctypes.c_void_p()
        status = self._security.SecKeychainFindGenericPassword(
            None,
            len(service), service,
            len(account), account,
            ctypes.pointer(password_length), ctypes.pointer(password_data), ctypes.pointer(item_ref),
        )
        if status == self.ERR_NOT_FOUND:
            return None
        if status != 0:
            raise self._error("读取 macOS 钥匙串", status)
        try:
            if not password_data.value:
                return ""
            return ctypes.string_at(password_data.value, password_length.value).decode("utf-8")
        finally:
            if password_data.value:
                self._security.SecKeychainItemFreeContent(None, password_data.value)
            if item_ref.value:
                self._cf.CFRelease(item_ref.value)

    def delete_password(self, email_value: str) -> bool:
        service = VAULT_SERVICE.encode("utf-8")
        account = email_value.encode("utf-8")
        item_ref = ctypes.c_void_p()
        status = self._security.SecKeychainFindGenericPassword(
            None,
            len(service), service,
            len(account), account,
            None, None, ctypes.pointer(item_ref),
        )
        if status == self.ERR_NOT_FOUND:
            return False
        if status != 0:
            raise self._error("读取 macOS 钥匙串", status)
        try:
            status = self._security.SecKeychainItemDelete(item_ref)
            if status != 0:
                raise self._error("删除 macOS 钥匙串凭据", status)
            return True
        finally:
            if item_ref.value:
                self._cf.CFRelease(item_ref.value)


class _LinuxVault:
    def _run(self, args: list[str], input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(args, input=input_text, capture_output=True, text=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise MailError(f"调用 secret-tool 失败：{exc}", "VAULT_ERROR", 3)

    def set_password(self, email_value: str, password: str) -> None:
        completed = self._run(
            ["secret-tool", "store", "--label", f"Chengmail Enterprise Mail {email_value}", "service", VAULT_SERVICE, "account", email_value],
            input_text=password,
        )
        if completed.returncode != 0:
            raise MailError(
                "写入 Linux 密钥环失败",
                "VAULT_ERROR",
                3,
                (completed.stderr or "").strip()[:300] or "确认已安装 libsecret-tools 且桌面密钥环服务正在运行",
            )

    def get_password(self, email_value: str) -> str | None:
        completed = self._run(["secret-tool", "lookup", "service", VAULT_SERVICE, "account", email_value])
        if completed.returncode != 0:
            return None
        output = completed.stdout
        return output[:-1] if output.endswith("\n") else output

    def delete_password(self, email_value: str) -> bool:
        completed = self._run(["secret-tool", "clear", "service", VAULT_SERVICE, "account", email_value])
        return completed.returncode == 0


def get_vault() -> Any:
    if sys.platform == "win32":
        return _WindowsVault()
    if sys.platform == "darwin":
        return _MacVault()
    if shutil.which("secret-tool"):
        return _LinuxVault()
    raise MailError(
        "未找到可用的系统安全凭据库",
        "VAULT_UNAVAILABLE",
        3,
        "Linux 请安装 libsecret-tools 并启用桌面密钥环（如 gnome-keyring）后重新登录会话；当前环境无法安全保存密码或授权码",
    )


def get_password(email_value: str) -> str:
    vault = get_vault()
    password = vault.get_password(email_value)
    if not password:
        raise MailError(
            f"未找到 {email_value} 的已保存密码或授权码",
            "CREDENTIAL_MISSING",
            3,
            f"运行 mail_accounts.py set-password --email {email_value} 重新录入",
        )
    return password


# ---------------------------------------------------------------------------
# Password prompt (never read password from chat or command line arguments)
# ---------------------------------------------------------------------------

PASSWORD_PROMPT_TIMEOUT = 180.0
PROMPT_TITLE = "美橙橙邮企业邮局 · 邮箱安全输入"


class _PromptTimeout(Exception):
    """Internal signal: the password prompt window was not answered in time."""


def _prompt_timeout_error() -> MailError:
    return MailError(
        "等待输入邮箱密码或授权码超时，本次操作已取消",
        "PROMPT_TIMEOUT",
        3,
        "密码输入窗口可能被其他窗口挡住：请在任务栏找到标题为『美橙橙邮企业邮局 · 邮箱安全输入』的窗口后重新执行；也可以在本机终端运行同一命令并加 --password-prompt console 直接输入",
    )


def _prompt_tk(title: str, prompt: str, timeout: float = PASSWORD_PROMPT_TIMEOUT) -> str | None:
    import tkinter as tk

    root = tk.Tk()
    root.withdraw()
    dialog = tk.Toplevel(root)
    dialog.title(title)
    dialog.resizable(False, False)
    dialog.attributes("-topmost", True)
    tk.Label(dialog, text=prompt, justify="left", padx=16, pady=12).pack()
    entry = tk.Entry(dialog, show="*", width=36)
    entry.pack(padx=16, pady=(0, 8))
    result: dict[str, Any] = {"value": None, "timed_out": False}

    def submit(_event: Any = None) -> None:
        result["value"] = entry.get()
        dialog.destroy()

    def cancel(_event: Any = None) -> None:
        result["value"] = None
        dialog.destroy()

    def expire() -> None:
        result["timed_out"] = True
        dialog.destroy()

    buttons = tk.Frame(dialog)
    buttons.pack(padx=16, pady=(0, 12), anchor="e")
    tk.Button(buttons, text="取消", command=cancel, width=8).pack(side="right", padx=(8, 0))
    tk.Button(buttons, text="确定", command=submit, width=8).pack(side="right")
    entry.bind("<Return>", submit)
    dialog.bind("<Escape>", cancel)
    dialog.protocol("WM_DELETE_WINDOW", cancel)
    dialog.update_idletasks()
    width = dialog.winfo_width()
    height = dialog.winfo_height()
    x = max(0, (dialog.winfo_screenwidth() - width) // 2)
    y = max(0, (dialog.winfo_screenheight() - height) // 3)
    dialog.geometry(f"+{x}+{y}")
    entry.focus_set()
    dialog.grab_set()
    dialog.after(max(1, int(timeout * 1000)), expire)
    root.wait_window(dialog)
    try:
        root.destroy()
    except tk.TclError:
        pass
    if result["timed_out"]:
        raise _PromptTimeout()
    return result["value"] or None


def _bring_windows_dialog_to_front(title: str, stop: threading.Event, scan_seconds: float = 15.0) -> None:
    """Force the native credential dialog to the top so it cannot hide behind the host window."""
    if sys.platform != "win32":
        return
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.FindWindowW.restype = wintypes.HWND
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.FlashWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
        deadline = time.monotonic() + scan_seconds
        while not stop.is_set() and time.monotonic() < deadline:
            hwnd = user32.FindWindowW("#32770", title)
            if hwnd:
                hwnd_topmost = wintypes.HWND(-1)
                user32.ShowWindow(hwnd, 5)  # SW_SHOW
                # HWND_TOPMOST | SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
                user32.SetWindowPos(hwnd, hwnd_topmost, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
                user32.FlashWindow(hwnd, True)
                return
            stop.wait(0.1)
    except Exception:
        return


def _close_windows_dialog(title: str) -> None:
    if sys.platform != "win32":
        return
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.FindWindowW.restype = wintypes.HWND
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        hwnd = user32.FindWindowW("#32770", title)
        if hwnd:
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
    except Exception:
        return


def _prompt_windows_credentials(
    title: str, prompt: str, email_value: str, timeout: float = PASSWORD_PROMPT_TIMEOUT
) -> str | None:
    from ctypes import wintypes

    class CREDUI_INFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hwndParent", wintypes.HWND),
            ("pszMessageText", wintypes.LPCWSTR),
            ("pszCaptionText", wintypes.LPCWSTR),
            ("hbmBanner", wintypes.HBITMAP),
        ]

    credui = ctypes.WinDLL("credui", use_last_error=True)
    prompt_for_credentials = credui.CredUIPromptForCredentialsW
    prompt_for_credentials.argtypes = [
        ctypes.POINTER(CREDUI_INFO),
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.LPWSTR,
        wintypes.ULONG,
        wintypes.LPWSTR,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.BOOL),
        wintypes.DWORD,
    ]
    prompt_for_credentials.restype = wintypes.DWORD
    info = CREDUI_INFO()
    info.cbSize = ctypes.sizeof(CREDUI_INFO)
    info.hwndParent = None
    info.pszMessageText = prompt
    info.pszCaptionText = title
    info.hbmBanner = None
    username = ctypes.create_unicode_buffer(email_value[:255], 256)
    password = ctypes.create_unicode_buffer(512)
    save = wintypes.BOOL(False)
    flags = 0x00000002 | 0x00040000 | 0x00100000  # 不持久化 | 通用凭据 | 锁定用户名
    stop = threading.Event()
    watcher = threading.Thread(
        target=_bring_windows_dialog_to_front,
        args=(title, stop),
        name="mail-prompt-foreground",
        daemon=True,
    )
    watcher.start()
    try:
        result = prompt_for_credentials(
            ctypes.byref(info),
            VAULT_SERVICE,
            None,
            0,
            username,
            len(username),
            password,
            len(password),
            ctypes.byref(save),
            flags,
        )
    finally:
        stop.set()
    if result == 1223:  # ERROR_CANCELLED
        return None
    if result != 0:
        raise OSError(f"系统凭据输入窗口返回错误码 {result}")
    return password.value or None


def _prompt_macos_dialog(title: str, prompt: str, timeout: float = PASSWORD_PROMPT_TIMEOUT) -> str | None:
    def applescript_string(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    flat_prompt = " ".join(prompt.splitlines())
    script = (
        f"display dialog {applescript_string(flat_prompt)} with title {applescript_string(title)} "
        'default answer "" with hidden answer '
        'buttons {"取消", "确定"} default button "确定" cancel button "取消"'
    )
    try:
        completed = subprocess.run(
            ["osascript", "-e", script], capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        raise _PromptTimeout() from None
    if completed.returncode != 0:
        return None
    matched = re.search(r"text returned:(.*)$", completed.stdout.strip(), re.DOTALL)
    if not matched:
        return None
    return matched.group(1).rstrip("\r\n") or None


def _prompt_linux_dialog(title: str, prompt: str, timeout: float = PASSWORD_PROMPT_TIMEOUT) -> str | None:
    flat_prompt = " ".join(prompt.splitlines())
    candidates: list[list[str]] = []
    zenity = shutil.which("zenity")
    if zenity:
        candidates.append([zenity, "--entry", "--hide-text", "--title", title, "--text", flat_prompt])
    kdialog = shutil.which("kdialog")
    if kdialog:
        candidates.append([kdialog, "--password", flat_prompt, "--title", title])
    if not candidates:
        raise OSError("未找到 zenity 或 kdialog")
    last_error = ""
    for command in candidates:
        try:
            completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            raise _PromptTimeout() from None
        except (OSError, subprocess.SubprocessError) as exc:
            last_error = str(exc)
            continue
        if completed.returncode != 0:
            return None
        return completed.stdout.rstrip("\r\n") or None
    raise OSError(last_error or "图形输入组件不可用")


def _prompt_native(
    title: str, prompt: str, email_value: str, timeout: float = PASSWORD_PROMPT_TIMEOUT
) -> str | None:
    try:
        if sys.platform == "win32":
            return _prompt_windows_credentials(title, prompt, email_value, timeout)
        if sys.platform == "darwin":
            return _prompt_macos_dialog(title, prompt, timeout)
        return _prompt_linux_dialog(title, prompt, timeout)
    except (MailError, _PromptTimeout):
        raise
    except Exception as exc:
        raise MailError(
            "无法打开本地密码输入窗口",
            "PROMPT_UNAVAILABLE",
            3,
            f"请在本机终端手动运行脚本并加 --password-prompt console 参数：{exc}",
        )


def _prompt_native_with_timeout(title: str, prompt: str, email_value: str, timeout: float) -> str | None:
    state: dict[str, Any] = {"value": None, "error": None, "timed_out": False}
    finished = threading.Event()

    def worker() -> None:
        try:
            state["value"] = _prompt_native(title, prompt, email_value, timeout)
        except _PromptTimeout:
            state["timed_out"] = True
        except BaseException as exc:  # 交给主线程统一处理
            state["error"] = exc
        finally:
            finished.set()

    thread = threading.Thread(target=worker, name="mail-password-prompt", daemon=True)
    thread.start()
    if not finished.wait(timeout):
        _close_windows_dialog(title)
        finished.wait(1.0)
        raise _prompt_timeout_error()
    if state["timed_out"]:
        raise _prompt_timeout_error()
    error = state["error"]
    if error is not None:
        if isinstance(error, MailError):
            raise error
        raise MailError(
            "无法打开本地密码输入窗口",
            "PROMPT_UNAVAILABLE",
            3,
            f"请在本机终端手动运行脚本并加 --password-prompt console 参数：{error}",
        )
    return state["value"]


def _prompt_gui(
    title: str, prompt: str, email_value: str, timeout: float = PASSWORD_PROMPT_TIMEOUT
) -> str | None:
    try:
        return _prompt_tk(title, prompt, timeout)
    except _PromptTimeout:
        raise
    except Exception:
        pass
    return _prompt_native_with_timeout(title, prompt, email_value, timeout)


def prompt_password(email_value: str, mode: str = "gui", timeout: float = PASSWORD_PROMPT_TIMEOUT) -> str:
    title = PROMPT_TITLE
    prompt = (
        f"请输入 {email_value} 的邮箱登录密码或客户端授权码：\n"
        "（网页邮箱开启了授权码就填授权码，没开启就填网页登录密码；\n"
        "输入内容不会显示，也不会进入对话记录）"
    )
    if mode == "console":
        try:
            value = getpass.getpass(prompt + "\n")
        except (EOFError, KeyboardInterrupt):
            value = ""
    elif mode == "gui":
        try:
            value = _prompt_gui(title, prompt, email_value, timeout)
        except _PromptTimeout:
            raise _prompt_timeout_error() from None
    else:
        raise MailError("password-prompt 仅支持 gui 或 console", "INVALID_INPUT", 2)
    if not value:
        raise MailError("已取消输入密码或授权码", "CANCELLED", 2)
    if "\n" in value or "\r" in value:
        raise MailError("密码或授权码中包含换行，无法使用", "INVALID_INPUT", 2)
    return value


# ---------------------------------------------------------------------------
# Network helpers: IMAP / SMTP (TLS only)
# ---------------------------------------------------------------------------


def _ssl_context() -> ssl.SSLContext:
    return ssl.create_default_context()


def connect_imap(endpoint: dict[str, Any], timeout: float = 30) -> imaplib.IMAP4:
    host = endpoint["host"]
    port = int(endpoint["port"])
    security = endpoint["security"]
    try:
        if security == "ssl":
            return imaplib.IMAP4_SSL(host=host, port=port, timeout=timeout, ssl_context=_ssl_context())
        connection = imaplib.IMAP4(host=host, port=port, timeout=timeout)
        connection.starttls(ssl_context=_ssl_context())
        return connection
    except (imaplib.IMAP4.error, ssl.SSLError, OSError) as exc:
        raise _network_error("IMAP", host, port, exc)


def connect_smtp(endpoint: dict[str, Any], timeout: float = 30) -> smtplib.SMTP:
    host = endpoint["host"]
    port = int(endpoint["port"])
    security = endpoint["security"]
    try:
        if security == "ssl":
            return smtplib.SMTP_SSL(host=host, port=port, timeout=timeout, context=_ssl_context())
        connection = smtplib.SMTP(host=host, port=port, timeout=timeout)
        connection.ehlo()
        connection.starttls(context=_ssl_context())
        connection.ehlo()
        return connection
    except (smtplib.SMTPException, ssl.SSLError, OSError) as exc:
        raise _network_error("SMTP", host, port, exc)


def _network_error(kind: str, host: str, port: int, exc: BaseException) -> MailError:
    detail = str(exc)[:300] or exc.__class__.__name__
    return MailError(
        f"无法连接 {kind} 服务器 {host}:{port}",
        "NETWORK_ERROR",
        5,
        f"检查网络、服务器地址和端口；确认本机可访问 {host}。底层错误：{detail}",
    )


def _auth_hint() -> str:
    return (
        "登录被拒绝：请登录 https://mail.chengmail.cn ，进入 设置 → 账户与安全 → 账号安全，"
        "确认 IMAP 和 SMTP 已勾选开启；这里开着授权码的填写授权码，没有开启授权码的填写网页登录密码。"
        "确认后运行 set-password 重新录入"
    )


def map_imap_error(exc: BaseException) -> MailError:
    text = str(exc)
    lowered = text.lower()
    if any(token in lowered for token in ("auth", "login", "password", "credential", "failed")):
        return MailError(f"IMAP 登录失败：{text[:300]}", "AUTH_FAILED", 4, _auth_hint())
    return MailError(f"IMAP 服务器返回错误：{text[:300]}", "IMAP_ERROR", 5, "稍后重试；若持续失败，核对 IMAP 服务器设置")


def send_imap_id(connection: imaplib.IMAP4) -> None:
    """RFC 2971 ID after login; some servers require it, failures must not block login."""
    try:
        connection.xatom(
            "ID",
            '("name" "Chengmail-Enterprise-Mail" "version" "1.0" "vendor" "Chengmail")',
        )
    except Exception:
        pass


def imap_login(connection: imaplib.IMAP4, email_value: str, password: str) -> None:
    try:
        typ, _data = connection.login(email_value, password)
    except imaplib.IMAP4.error as exc:
        raise map_imap_error(exc)
    if typ != "OK":
        raise MailError("IMAP 登录失败", "AUTH_FAILED", 4, _auth_hint())
    send_imap_id(connection)
    refresh_capabilities(connection)


def refresh_capabilities(connection: imaplib.IMAP4) -> None:
    method = getattr(connection, "capability", None)
    if not callable(method):
        return
    try:
        typ, data = method()
    except (imaplib.IMAP4.error, OSError, ssl.SSLError):
        return
    if typ != "OK":
        return
    tokens: list[bytes] = []
    for item in data or ():
        if isinstance(item, (bytes, bytearray)):
            tokens.extend(bytes(item).split())
        elif isinstance(item, str):
            tokens.extend(item.encode("ascii", errors="ignore").split())
    if tokens:
        connection.capabilities = tuple(tokens)


def login_smtp(connection: smtplib.SMTP, email_value: str, password: str) -> None:
    try:
        connection.ehlo_or_helo_if_needed()
        connection.login(email_value, password)
    except smtplib.SMTPAuthenticationError as exc:
        detail = exc.smtp_error.decode("utf-8", errors="replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
        raise MailError(f"SMTP 登录失败：{detail[:300]}", "AUTH_FAILED", 4, _auth_hint())
    except smtplib.SMTPNotSupportedError as exc:
        raise MailError(
            f"SMTP 服务器不支持 AUTH 登录：{exc}",
            "SMTP_AUTH_UNSUPPORTED",
            4,
            "确认 SMTP 地址与端口正确；联系邮局管理员确认已开启 SMTP 认证",
        )
    except smtplib.SMTPException as exc:
        raise MailError(f"SMTP 登录异常：{str(exc)[:300]}", "SMTP_ERROR", 5, "稍后重试或联系邮局管理员")


@contextlib.contextmanager
def imap_session(account: dict[str, Any], password: str, timeout: float = 30) -> Iterator[imaplib.IMAP4]:
    connection: imaplib.IMAP4 | None = None
    try:
        connection = connect_imap(account["imap"], timeout)
        imap_login(connection, account["email"], password)
        yield connection
    except MailError:
        raise
    except imaplib.IMAP4.error as exc:
        raise map_imap_error(exc)
    except (ssl.SSLError, OSError) as exc:
        endpoint = account["imap"]
        raise _network_error("IMAP", endpoint["host"], int(endpoint["port"]), exc)
    finally:
        if connection is not None:
            try:
                connection.logout()
            except Exception:
                pass


@contextlib.contextmanager
def smtp_session(account: dict[str, Any], password: str, timeout: float = 30) -> Iterator[smtplib.SMTP]:
    connection: smtplib.SMTP | None = None
    try:
        connection = connect_smtp(account["smtp"], timeout)
        login_smtp(connection, account["email"], password)
        yield connection
    except MailError:
        raise
    except smtplib.SMTPAuthenticationError as exc:
        raise MailError(f"SMTP 登录失败：{str(exc)[:300]}", "AUTH_FAILED", 4, _auth_hint())
    except smtplib.SMTPException as exc:
        raise MailError(f"SMTP 通信失败：{str(exc)[:300]}", "SMTP_ERROR", 5, "稍后重试；若持续失败，核对 SMTP 服务器设置")
    except (ssl.SSLError, OSError) as exc:
        endpoint = account["smtp"]
        raise _network_error("SMTP", endpoint["host"], int(endpoint["port"]), exc)
    finally:
        if connection is not None:
            try:
                connection.quit()
            except Exception:
                pass


def verify_account(account: dict[str, Any], password: str, timeout: float = 30) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": False, "imap": {"ok": False}, "smtp": {"ok": False}}
    imap_ep = account["imap"]
    smtp_ep = account["smtp"]
    try:
        started = time.monotonic()
        with imap_session(account, password, timeout) as connection:
            typ, _ = connection.noop()
            if typ != "OK":
                raise MailError("IMAP NOOP 未返回 OK", "IMAP_ERROR", 5)
        result["imap"] = {
            "ok": True,
            "host": imap_ep["host"],
            "port": imap_ep["port"],
            "security": imap_ep["security"],
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
    except MailError as exc:
        result["imap"] = {"ok": False, "error_code": exc.code, "message": exc.message, "hint": exc.hint}
        result["smtp"] = {"ok": False, "skipped": True, "message": "IMAP 未通过，未继续验证 SMTP"}
        return result
    try:
        started = time.monotonic()
        with smtp_session(account, password, timeout):
            pass
        result["smtp"] = {
            "ok": True,
            "host": smtp_ep["host"],
            "port": smtp_ep["port"],
            "security": smtp_ep["security"],
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
    except MailError as exc:
        result["smtp"] = {"ok": False, "error_code": exc.code, "message": exc.message, "hint": exc.hint}
        return result
    result["ok"] = True
    return result


# ---------------------------------------------------------------------------
# IMAP mailbox helpers
# ---------------------------------------------------------------------------


def imap_utf7_encode(text: str) -> str:
    import binascii

    output: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        if not buffer:
            return
        raw = "".join(buffer).encode("utf-16-be")
        encoded = binascii.b2a_base64(raw, newline=False).decode("ascii").rstrip("=").replace("/", ",")
        output.append("&" + encoded + "-")
        buffer.clear()

    for character in text:
        code = ord(character)
        if 0x20 <= code <= 0x7E:
            flush()
            output.append("&-" if character == "&" else character)
        else:
            buffer.append(character)
    flush()
    return "".join(output)


def imap_utf7_decode(text: str) -> str:
    import binascii

    def replace(match: re.Match[str]) -> str:
        body = match.group(1)
        if not body:
            return "&"
        padded = body.replace(",", "/")
        padded += "=" * ((4 - len(padded) % 4) % 4)
        try:
            raw = binascii.a2b_base64(padded)
            return raw.decode("utf-16-be", errors="replace")
        except Exception:
            return match.group(0)

    return re.sub(r"&([A-Za-z0-9+,]*)-", replace, text)


def quote_mailbox(raw_name: str) -> str:
    return '"' + raw_name.replace("\\", "\\\\").replace('"', '\\"') + '"'


_LIST_LINE_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$')
_LIST_LITERAL_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+\{\d+\}$')
SPECIAL_USE_FLAGS = ("all", "archive", "drafts", "flagged", "junk", "sent", "trash", "important")


def _unquote_imap_text(value: str) -> str:
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        return value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return value


def _parse_delimiter(raw: str) -> str | None:
    if raw.upper() == "NIL":
        return None
    return _unquote_imap_text(raw)


def parse_list_response(data: Any) -> list[dict[str, Any]]:
    boxes: list[dict[str, Any]] = []
    for entry in data or []:
        literal_name: str | None = None
        if isinstance(entry, tuple):
            if len(entry) > 1 and isinstance(entry[1], (bytes, bytearray)):
                literal_name = bytes(entry[1]).decode("utf-8", errors="replace")
            entry = entry[0] if entry else b""
        if not isinstance(entry, bytes):
            continue
        line = entry.decode("utf-8", errors="replace").strip()
        if literal_name is not None:
            match = _LIST_LITERAL_RE.match(line)
            if not match:
                continue
            name = literal_name
        else:
            match = _LIST_LINE_RE.match(line)
            if not match:
                continue
            name = match.group("name").strip()
            if len(name) >= 2 and name.startswith('"') and name.endswith('"'):
                name = _unquote_imap_text(name)
        flags = [flag.lstrip("\\").lower() for flag in match.group("flags").split() if flag.startswith("\\")]
        special_use = next((flag for flag in flags if flag in SPECIAL_USE_FLAGS), None)
        boxes.append(
            {
                "raw": name,
                "name": imap_utf7_decode(name),
                "delimiter": _parse_delimiter(match.group("delim")),
                "flags": flags,
                "selectable": "noselect" not in flags,
                "special_use": special_use,
            }
        )
    return boxes

def list_mailboxes(connection: imaplib.IMAP4) -> list[dict[str, Any]]:
    typ, data = connection.list()
    if typ != "OK":
        return []
    return parse_list_response(data)


SENT_NAMES = {
    "sent",
    "sent messages",
    "sent items",
    "sent mail",
    "sent-mail",
    "已发送",
    "已发送邮件",
    "已发送的邮件",
    "发件箱",
}

# 系统内置文件夹的常见英文/中文名称（比较时统一 casefold）。
BUILTIN_MAILBOX_NAMES: dict[str, str] = {
    "inbox": "收件箱",
    "收件箱": "收件箱",
    "sent": "已发送箱",
    "sent messages": "已发送箱",
    "sent items": "已发送箱",
    "sent mail": "已发送箱",
    "sent-mail": "已发送箱",
    "已发送": "已发送箱",
    "已发送箱": "已发送箱",
    "已发送邮件": "已发送箱",
    "已发送的邮件": "已发送箱",
    "发件箱": "已发送箱",
    "drafts": "草稿箱",
    "draft": "草稿箱",
    "草稿": "草稿箱",
    "草稿箱": "草稿箱",
    "trash": "已删除箱",
    "deleted": "已删除箱",
    "deleted items": "已删除箱",
    "deleted messages": "已删除箱",
    "已删除": "已删除箱",
    "已删除箱": "已删除箱",
    "已删除邮件": "已删除箱",
    "已删除的邮件": "已删除箱",
    "junk": "垃圾箱",
    "spam": "垃圾箱",
    "junk e-mail": "垃圾箱",
    "junk email": "垃圾箱",
    "垃圾箱": "垃圾箱",
    "垃圾邮件": "垃圾箱",
}

BUILTIN_SPECIAL_USE_LABELS: dict[str, str] = {
    "sent": "已发送箱",
    "drafts": "草稿箱",
    "trash": "已删除箱",
    "junk": "垃圾箱",
}


def builtin_name_label(name: str) -> str | None:
    key = (name or "").strip().casefold()
    if not key:
        return None
    return BUILTIN_MAILBOX_NAMES.get(key)


def builtin_mailbox_label(box: dict[str, Any]) -> str | None:
    special = str(box.get("special_use") or "").lower()
    if special in BUILTIN_SPECIAL_USE_LABELS:
        return BUILTIN_SPECIAL_USE_LABELS[special]
    raw = str(box.get("raw") or "").strip()
    name = str(box.get("name") or "").strip()
    if raw.upper() == "INBOX" or name.upper() == "INBOX":
        return "收件箱"
    return builtin_name_label(name)


def find_sent_mailbox(connection: imaplib.IMAP4, preferred: str | None = None) -> str | None:
    boxes = list_mailboxes(connection)
    if preferred:
        for box in boxes:
            if preferred in (box["raw"], box["name"]):
                return box["raw"]
    for box in boxes:
        if "sent" in box["flags"]:
            return box["raw"]
    for box in boxes:
        if box["name"].strip().lower() in SENT_NAMES:
            return box["raw"]
    return None


def raw_mailbox_name(display_or_raw: str) -> str:
    if display_or_raw.upper() == "INBOX":
        return "INBOX"
    return imap_utf7_encode(display_or_raw)


def connection_capabilities(connection: imaplib.IMAP4) -> set[str]:
    result: set[str] = set()
    for item in getattr(connection, "capabilities", ()) or ():
        if isinstance(item, (bytes, bytearray)):
            result.add(bytes(item).decode("ascii", errors="ignore").upper())
        else:
            result.add(str(item).upper())
    return result


def resolve_mailbox(connection: imaplib.IMAP4, name: str) -> dict[str, Any] | None:
    wanted = (name or "").strip()
    if not wanted:
        return None
    boxes = list_mailboxes(connection)
    for box in boxes:
        if wanted == box["raw"] or wanted == box["name"]:
            return box
    lowered = wanted.lower()
    for box in boxes:
        if lowered == str(box["raw"]).lower() or lowered == str(box["name"]).lower():
            return box
    return None


def select_mailbox(connection: imaplib.IMAP4, name: str, readonly: bool = True) -> str:
    box = resolve_mailbox(connection, name)
    raw = str(box["raw"]) if box is not None else raw_mailbox_name(name)
    try:
        typ, data = connection.select(quote_mailbox(raw), readonly=readonly)
    except imaplib.IMAP4.error as exc:
        raise MailError(f"无法打开邮件文件夹 {name}：{str(exc)[:200]}", "MAILBOX_NOT_FOUND", 6, "检查文件夹名称是否存在；收件箱用 INBOX")
    if typ != "OK":
        raise MailError(
            f"无法打开邮件文件夹 {name}",
            "MAILBOX_NOT_FOUND" if readonly else "MAILBOX_READ_WRITE_FAILED",
            6,
            "检查文件夹名称是否存在；收件箱用 INBOX" if readonly else "该文件夹当前只读或不允许修改标记，请登录 https://mail.chengmail.cn 手动操作",
        )
    return raw
