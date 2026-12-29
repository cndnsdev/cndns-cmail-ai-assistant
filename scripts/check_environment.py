#!/usr/bin/env python3
"""Read-only environment checker for the Chengmail enterprise mail skill."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mail_common as mc  # noqa: E402

MIN_PYTHON = (3, 9)
REQUIRED_MODULES = (
    "argparse",
    "ctypes",
    "datetime",
    "email",
    "getpass",
    "hashlib",
    "imaplib",
    "json",
    "mimetypes",
    "pathlib",
    "smtplib",
    "ssl",
    "subprocess",
)
PROBE_TARGET = "imap-smtp-login"
PROBE_STATUSES = {"ready", "missing", "unavailable"}
PROBE_REASON_CODES = {
    "ok",
    "account_not_configured",
    "auth_expired_or_invalid",
    "credential_missing",
    "permission_denied",
    "quota_or_rate_limit",
    "network_or_timeout",
    "version_incompatible",
    "configuration_invalid",
    "service_error",
    "probe_failed",
}
PROBE_REASON_DETAILS = {
    "ok": "IMAP 与 SMTP 登录探测通过",
    "account_not_configured": "尚未保存任何邮箱账号，请先运行 mail_accounts.py add 添加账号",
    "auth_expired_or_invalid": "邮箱登录被拒绝：密码或授权码可能已失效，请重新运行 set-password 录入",
    "credential_missing": "尚未保存该账号的密码或授权码，请先添加账号或运行 set-password",
    "permission_denied": "邮箱账号权限不足或被限制登录，请确认账号状态或联系邮局管理员",
    "quota_or_rate_limit": "操作过于频繁或超出配额，请稍后重试",
    "network_or_timeout": "连接邮箱服务器失败或超时，请检查网络和服务器设置",
    "version_incompatible": "当前环境版本不兼容，请升级 Python 或相关环境后重试",
    "configuration_invalid": "账号配置或本地保存的记录无效，请检查 accounts.json 或重新添加账号",
    "service_error": "邮箱服务器返回错误，请稍后重试或改用网页邮箱 https://mail.chengmail.cn",
    "probe_failed": "无法完成登录探测，请稍后重试",
}
NEXT_ACTIONS = {
    "ready": "环境与账号均已就绪，可以直接处理邮件",
    "needs_setup": "按 checks 里的提示补齐缺失项（通常是添加邮箱账号），完成后重新检查",
    "unavailable": "按 checks 里的 detail 修复环境或配置问题后再试",
}


def check(status: str, reason_code: str, detail: str) -> dict[str, str]:
    return {"status": status, "reason_code": reason_code, "detail": detail}


def check_python_version() -> dict[str, str]:
    current = sys.version_info[:3]
    version_text = f"{current[0]}.{current[1]}.{current[2]}"
    executable = sys.executable or "python"
    if current >= MIN_PYTHON:
        return check("ready", "ok", f"Python {version_text}（{executable}）")
    return check(
        "unavailable",
        "version_incompatible",
        f"当前 Python {version_text}（{executable}）低于最低要求 {MIN_PYTHON[0]}.{MIN_PYTHON[1]}",
    )


def check_stdlib_modules() -> dict[str, str]:
    missing: list[str] = []
    for module_name in REQUIRED_MODULES:
        try:
            importlib.import_module(module_name)
        except Exception:
            missing.append(module_name)
    if missing:
        return check(
            "unavailable",
            "stdlib_missing",
            f"当前 Python 缺少标准库模块：{', '.join(missing)}；请更换完整安装的 Python 3.9+",
        )
    return check("ready", "ok", "运行所需的标准库模块齐全")


def vault_label() -> str:
    if sys.platform == "win32":
        return "Windows 凭据管理器"
    if sys.platform == "darwin":
        return "macOS 钥匙串"
    return "Linux 系统密钥环（secret-tool）"


def check_credential_vault() -> dict[str, str]:
    try:
        mc.get_vault()
    except mc.MailError as exc:
        detail = exc.message
        if exc.hint:
            detail = f"{detail}；{exc.hint}"
        return check("unavailable", exc.code.lower(), detail)
    return check("ready", "ok", f"{vault_label()}可用")


def check_state_dir() -> dict[str, str]:
    app_dir = mc.APP_DIR
    if app_dir.exists():
        if app_dir.is_symlink() or not app_dir.is_dir():
            return check("unavailable", "configuration_invalid", f"状态目录不可用（不是普通目录）：{app_dir}")
        return check("ready", "ok", f"状态目录：{app_dir}")
    ancestor = app_dir.parent
    while ancestor != ancestor.parent and not ancestor.exists():
        ancestor = ancestor.parent
    if ancestor.exists() and not os.access(ancestor, os.W_OK):
        return check("unavailable", "configuration_invalid", f"无法在 {app_dir} 创建状态目录：上级目录不可写")
    return check("ready", "ok", f"状态目录尚未创建（首次保存时自动创建）：{app_dir}")


def check_account_registry() -> dict[str, str]:
    try:
        data = mc.load_accounts()
    except mc.MailError as exc:
        return check("unavailable", exc.code.lower(), f"{exc.message}：{mc.ACCOUNTS_FILE}")
    count = len(data["accounts"])
    if count == 0:
        return check("missing", "account_not_configured", "尚未保存任何邮箱账号；先运行 mail_accounts.py add 添加账号")
    return check("ready", "ok", f"已保存 {count} 个邮箱账号")


def check_probe_results(path_text: str) -> dict[str, str]:
    path = Path(path_text).expanduser()
    if not path.is_file():
        return check("unavailable", "configuration_invalid", f"探测结果文件不存在：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return check("unavailable", "configuration_invalid", f"探测结果文件无法解析：{exc}")
    if not isinstance(data, dict) or data.get("target") != PROBE_TARGET:
        return check("unavailable", "configuration_invalid", "探测结果格式无效：target 不是 imap-smtp-login")
    status = data.get("status")
    reason_code = data.get("reason_code")
    checked_at = data.get("checked_at")
    if (
        status not in PROBE_STATUSES
        or reason_code not in PROBE_REASON_CODES
        or not isinstance(checked_at, str)
        or not checked_at.endswith("Z")
    ):
        return check("unavailable", "configuration_invalid", "探测结果字段无效或已损坏")
    if status == "ready" and reason_code != "ok":
        return check("unavailable", "configuration_invalid", "探测结果状态不一致")
    if status != "ready" and reason_code == "ok":
        return check("unavailable", "configuration_invalid", "探测结果状态不一致")
    detail = PROBE_REASON_DETAILS.get(str(reason_code), "登录探测未通过")
    return check(str(status), str(reason_code), f"{detail}（探测时间 {checked_at}）")


def main(argv: list[str] | None = None) -> int:
    mc.configure_stdio()
    parser = argparse.ArgumentParser(description="检查橙邮AI助手（美橙橙邮企业邮局）的本地运行环境（只读，不联网）")
    parser.add_argument("--probe-results", type=Path, help="mail_accounts.py probe 生成的探测结果 JSON")
    args = parser.parse_args(argv)

    checks: list[dict[str, Any]] = [
        {"id": "python_version", **check_python_version()},
        {"id": "stdlib_modules", **check_stdlib_modules()},
        {"id": "credential_vault", **check_credential_vault()},
        {"id": "state_dir", **check_state_dir()},
        {"id": "account_registry", **check_account_registry()},
    ]
    if args.probe_results:
        checks.append({"id": "account_probe", **check_probe_results(str(args.probe_results))})

    if any(item["status"] == "unavailable" for item in checks):
        status = "unavailable"
    elif any(item["status"] == "missing" for item in checks):
        status = "needs_setup"
    else:
        status = "ready"

    payload = {
        "status": status,
        "checks": checks,
        "state_dir": str(mc.APP_DIR),
        "next_action": NEXT_ACTIONS[status],
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if status == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
