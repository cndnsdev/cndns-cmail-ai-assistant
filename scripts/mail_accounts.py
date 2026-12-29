#!/usr/bin/env python3
"""Manage Chengmail enterprise mail accounts: secure setup, verification, default, removal, probes."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mail_common as mc  # noqa: E402

PROBE_TARGET = "imap-smtp-login"


def emit(payload: dict[str, Any], exit_code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return exit_code


def account_public_view(email_value: str, account: dict[str, Any]) -> dict[str, Any]:
    return {
        "email": email_value,
        "display_name": account.get("display_name") or "",
        "imap": account.get("imap"),
        "smtp": account.get("smtp"),
        "sent_mailbox": account.get("sent_mailbox"),
        "created_at": account.get("created_at"),
        "updated_at": account.get("updated_at"),
    }


def failure_from_verification(verification: dict[str, Any], email_value: str) -> mc.MailError:
    for stage in ("imap", "smtp"):
        info = verification.get(stage) or {}
        if info.get("ok"):
            continue
        code = info.get("error_code") or ("AUTH_FAILED" if stage == "smtp" else "SERVER_ERROR")
        message = info.get("message") or f"{stage.upper()} 验证失败"
        hint = info.get("hint") or ""
        exit_code = 4 if code in {"AUTH_FAILED", "CREDENTIAL_MISSING", "SMTP_AUTH_UNSUPPORTED"} else 5
        return mc.MailError(
            f"{email_value} 登录验证未通过：{message}",
            code,
            exit_code,
            hint,
            {"verification": verification},
        )
    return mc.MailError(f"{email_value} 登录验证未通过", "AUTH_FAILED", 4, mc._auth_hint(), {"verification": verification})


def guard_custom_hosts(endpoints: list[dict[str, Any]], allow_custom_host: bool) -> list[str]:
    untrusted = mc.untrusted_hosts(*endpoints)
    if untrusted and not allow_custom_host:
        raise mc.MailError(
            "本次要连接非默认邮局服务器：" + "、".join(untrusted),
            "CUSTOM_HOST_UNCONFIRMED",
            2,
            "默认只信任美橙橙邮企业邮局服务器（imap.chengmail.cn / smtp.chengmail.cn）。先向用户确认这些服务器地址是否可信；用户明确同意后，在命令末尾追加 --allow-custom-host 重新执行",
            {"untrusted_hosts": untrusted, "imap": endpoints[0], "smtp": endpoints[1], "confirm_flag": "--allow-custom-host"},
        )
    return untrusted


def handle_add(args: argparse.Namespace) -> int:
    email_value = mc.normalize_email(args.email)
    display_name = (args.name or "").strip()
    if any(character in display_name for character in "\r\n") or len(display_name) > 80:
        raise mc.MailError("显示名不能包含换行且不超过 80 个字符", "INVALID_INPUT", 2)
    imap_ep, smtp_ep = mc.resolve_endpoints(
        email_value,
        imap_host=args.imap_host,
        imap_port=args.imap_port,
        imap_security=args.imap_security,
        smtp_host=args.smtp_host,
        smtp_port=args.smtp_port,
        smtp_security=args.smtp_security,
    )
    untrusted = guard_custom_hosts([imap_ep, smtp_ep], args.allow_custom_host)
    data = mc.load_accounts()
    existing = data["accounts"].get(email_value)
    if existing and not args.overwrite:
        raise mc.MailError(
            f"邮箱账号 {email_value} 已存在",
            "ACCOUNT_EXISTS",
            3,
            "只更新密码请用 set-password；要修改服务器配置或显示名，重新运行 add 并加上 --overwrite（密码需重新输入）",
        )
    now = mc.utc_now_iso()
    account = {
        "email": email_value,
        "display_name": display_name or (existing or {}).get("display_name") or "",
        "imap": imap_ep,
        "smtp": smtp_ep,
        "sent_mailbox": args.sent_mailbox or (existing or {}).get("sent_mailbox"),
        "vault_target": mc.vault_target(email_value),
        "created_at": (existing or {}).get("created_at") or now,
        "updated_at": now,
    }
    password = mc.prompt_password(email_value, args.password_prompt)
    verification = mc.verify_account(account, password, timeout=args.timeout)
    if not verification["ok"]:
        raise failure_from_verification(verification, email_value)
    vault = mc.get_vault()
    vault.set_password(email_value, password)
    data["accounts"][email_value] = account
    if args.default or not data.get("default_account") or data["default_account"] not in data["accounts"]:
        data["default_account"] = email_value
    mc.save_accounts(data)
    if untrusted:
        mc.approve_hosts(untrusted)
    payload: dict[str, Any] = {
        "ok": True,
        "account": account_public_view(email_value, account),
        "verified": True,
        "verification": verification,
        "credential_stored": "os-vault",
        "is_default": data["default_account"] == email_value,
        "account_count": len(data["accounts"]),
    }
    if untrusted:
        payload["custom_hosts_approved"] = untrusted
    return emit(payload)


def handle_set_password(args: argparse.Namespace) -> int:
    email_value = mc.normalize_email(args.email)
    data, _, account = mc.select_account(email_value)
    untrusted = guard_custom_hosts([account["imap"], account["smtp"]], args.allow_custom_host)
    password = mc.prompt_password(email_value, args.password_prompt)
    verification = mc.verify_account(account, password, timeout=args.timeout)
    if not verification["ok"]:
        raise failure_from_verification(verification, email_value)
    vault = mc.get_vault()
    vault.set_password(email_value, password)
    account["updated_at"] = mc.utc_now_iso()
    data["accounts"][email_value] = account
    mc.save_accounts(data)
    if untrusted:
        mc.approve_hosts(untrusted)
    payload: dict[str, Any] = {
        "ok": True,
        "account": email_value,
        "verified": True,
        "verification": verification,
        "credential_stored": "os-vault",
        "previous_credential_replaced": True,
    }
    if untrusted:
        payload["custom_hosts_approved"] = untrusted
    return emit(payload)


def handle_list(_args: argparse.Namespace) -> int:
    data = mc.load_accounts()
    accounts = data["accounts"]
    vault_ok = True
    vault_error = ""
    try:
        mc.get_vault()
    except mc.MailError as exc:
        vault_ok = False
        vault_error = exc.message
    payload: dict[str, Any] = {
        "ok": True,
        "default_account": data.get("default_account"),
        "count": len(accounts),
        "accounts": [account_public_view(key, value) for key, value in sorted(accounts.items())],
        "vault_available": vault_ok,
        "state_file": str(mc.ACCOUNTS_FILE),
    }
    if not vault_ok:
        payload["vault_note"] = vault_error
    return emit(payload)


def handle_default(args: argparse.Namespace) -> int:
    email_value = mc.normalize_email(args.email)
    data, _, _ = mc.select_account(email_value)
    data["default_account"] = email_value
    mc.save_accounts(data)
    return emit({"ok": True, "default_account": email_value})


def handle_verify(args: argparse.Namespace) -> int:
    email_value = mc.normalize_email(args.email)
    _, _, account = mc.select_account(email_value)
    password = mc.get_password(email_value)
    verification = mc.verify_account(account, password, timeout=args.timeout)
    sent_mailbox: str | None = None
    if verification["imap"]["ok"]:
        try:
            with mc.imap_session(account, password, timeout=args.timeout) as connection:
                raw_sent = mc.find_sent_mailbox(connection, account.get("sent_mailbox"))
                sent_mailbox = mc.imap_utf7_decode(raw_sent) if raw_sent else None
        except mc.MailError:
            sent_mailbox = None
    verification["sent_mailbox"] = sent_mailbox
    if not verification["ok"]:
        raise failure_from_verification(verification, email_value)
    return emit({"ok": True, "account": email_value, "verification": verification})


def handle_remove(args: argparse.Namespace) -> int:
    email_value = mc.normalize_email(args.email)
    if not args.yes:
        raise mc.MailError(
            f"删除账号 {email_value} 需要明确确认",
            "CONFIRM_REQUIRED",
            2,
            "本操作会删除本机保存的账号配置及其系统凭据库中的密码或授权码（不会删除邮箱服务器上的邮件）；确认后加 --yes",
        )
    data, _, _ = mc.select_account(email_value)
    vault_deleted = False
    vault_error = ""
    try:
        vault_deleted = bool(mc.get_vault().delete_password(email_value))
    except mc.MailError as exc:
        vault_error = exc.message
    del data["accounts"][email_value]
    if data.get("default_account") == email_value:
        data["default_account"] = None
    mc.save_accounts(data)
    payload: dict[str, Any] = {
        "ok": True,
        "removed": email_value,
        "vault_credential_deleted": vault_deleted,
        "remaining_accounts": sorted(data["accounts"]),
        "default_account": data.get("default_account"),
    }
    if vault_error:
        payload["vault_warning"] = vault_error
    return emit(payload)


def build_probe_evidence(status: str, reason_code: str) -> dict[str, Any]:
    return {
        "status": status,
        "reason_code": reason_code,
        "checked_at": mc.utc_now_iso(),
    }


def _probe_account(reason_hint: str = "") -> tuple[dict[str, Any], dict[str, Any]]:
    data = mc.load_accounts()
    accounts = data["accounts"]
    default = data.get("default_account")
    if not accounts:
        return build_probe_evidence("missing", "account_not_configured"), {"message": "尚未保存任何邮箱账号"}
    if default not in accounts:
        if len(accounts) == 1:
            default = next(iter(accounts))
        else:
            return build_probe_evidence("missing", "configuration_invalid"), {"message": "保存了多个账号且未设置默认账号，无法自动探测"}
    account = accounts[default]
    try:
        password = mc.get_password(default)
    except mc.MailError as exc:
        if exc.code == "CREDENTIAL_MISSING":
            return build_probe_evidence("missing", "credential_missing"), {"message": exc.message}
        return build_probe_evidence("unavailable", "probe_failed"), {"message": exc.message}
    try:
        verification = mc.verify_account(account, password, timeout=30)
    except mc.MailError as exc:
        return build_probe_evidence("unavailable", _reason_from_error(exc.code)), {"message": exc.message}
    if verification["ok"]:
        return build_probe_evidence("ready", "ok"), {"account": default, "verification": verification}
    failed = verification["imap"] if not verification["imap"].get("ok") else verification["smtp"]
    error_code = failed.get("error_code") or "SERVER_ERROR"
    return build_probe_evidence("unavailable", _reason_from_error(error_code)), {
        "account": default,
        "message": failed.get("message") or reason_hint,
        "verification": verification,
    }


def _reason_from_error(error_code: str) -> str:
    if error_code in {"AUTH_FAILED", "CREDENTIAL_MISSING", "SMTP_AUTH_UNSUPPORTED"}:
        return "auth_expired_or_invalid"
    if error_code in {"NETWORK_ERROR"}:
        return "network_or_timeout"
    if error_code in {"MAIL_SERVER_UNKNOWN", "CONFIG_INVALID", "PRESET_INVALID", "INVALID_INPUT", "VAULT_UNAVAILABLE", "VAULT_ERROR"}:
        return "configuration_invalid"
    if error_code in {"PERMISSION_DENIED"}:
        return "permission_denied"
    if error_code in {"QUOTA_EXCEEDED"}:
        return "quota_or_rate_limit"
    if error_code in {"VERSION_INCOMPATIBLE"}:
        return "version_incompatible"
    return "service_error"


def handle_probe(args: argparse.Namespace) -> int:
    if args.email:
        email_value = mc.normalize_email(args.email)
        data, _, account = mc.select_account(email_value)
        try:
            password = mc.get_password(email_value)
        except mc.MailError as exc:
            code = "credential_missing" if exc.code == "CREDENTIAL_MISSING" else "configuration_invalid"
            evidence = build_probe_evidence("missing", code)
            detail: dict[str, Any] = {"message": exc.message}
        else:
            verification = mc.verify_account(account, password, timeout=args.timeout)
            if verification["ok"]:
                evidence = build_probe_evidence("ready", "ok")
            else:
                failed = verification["imap"] if not verification["imap"].get("ok") else verification["smtp"]
                evidence = build_probe_evidence("unavailable", _reason_from_error(failed.get("error_code") or "SERVER_ERROR"))
            detail = {"account": email_value, "verification": verification}
    else:
        evidence, detail = _probe_account()
    out_path = Path(args.out).expanduser()
    if out_path.exists() and out_path.is_dir():
        raise mc.MailError("probe 输出路径不能是目录", "INVALID_INPUT", 2)
    if out_path.exists() and not args.overwrite:
        raise mc.MailError(
            "probe 输出文件已存在，拒绝覆盖",
            "INVALID_INPUT",
            2,
            "换一个不存在的输出路径；确认可以覆盖该文件时再加 --overwrite",
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "target": PROBE_TARGET, **evidence}
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if args.overwrite:
        out_path.write_text(text, encoding="utf-8")
    else:
        try:
            with out_path.open("x", encoding="utf-8") as handle:
                handle.write(text)
        except FileExistsError:
            raise mc.MailError(
                "probe 输出文件已存在，拒绝覆盖",
                "INVALID_INPUT",
                2,
                "换一个不存在的输出路径；确认可以覆盖该文件时再加 --overwrite",
            )
    return emit({"ok": evidence["status"] == "ready", "probe_file": str(out_path), "evidence": evidence, "detail": detail})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="美橙橙邮企业邮局账号管理（密码或授权码只经本地弹窗录入并存系统凭据库）")
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="添加或更新邮箱账号（本地弹窗输入密码或授权码并在线验证）")
    add.add_argument("--email", required=True, help="完整邮箱地址")
    add.add_argument("--name", default="", help="发件人显示名")
    add.add_argument("--imap-host", help="覆盖 IMAP 服务器地址（非默认服务器需加 --allow-custom-host）")
    add.add_argument("--imap-port", type=int)
    add.add_argument("--imap-security", choices=["ssl", "starttls"])
    add.add_argument("--smtp-host", help="覆盖 SMTP 服务器地址（非默认服务器需加 --allow-custom-host）")
    add.add_argument("--smtp-port", type=int)
    add.add_argument("--smtp-security", choices=["ssl", "starttls"])
    add.add_argument("--allow-custom-host", action="store_true", help="已向用户确认非默认服务器可信，允许连接并加入本机服务器白名单")
    add.add_argument("--sent-mailbox", help="已发送文件夹名称（不填则自动识别）")
    add.add_argument("--password-prompt", choices=["gui", "console"], default="gui")
    add.add_argument("--overwrite", action="store_true", help="已存在同名账号时更新配置并重新录入密码")
    add.add_argument("--default", action="store_true", help="设为默认账号")
    add.add_argument("--timeout", type=float, default=30)
    add.set_defaults(handler=handle_add)

    set_pwd = sub.add_parser("set-password", help="更新密码或客户端授权码（验证通过后才替换旧凭据）")
    set_pwd.add_argument("--email", required=True)
    set_pwd.add_argument("--password-prompt", choices=["gui", "console"], default="gui")
    set_pwd.add_argument("--allow-custom-host", action="store_true", help="已向用户确认该账号保存的非默认服务器可信")
    set_pwd.add_argument("--timeout", type=float, default=30)
    set_pwd.set_defaults(handler=handle_set_password)

    listing = sub.add_parser("list", help="列出已保存账号（不显示任何密码）")
    listing.set_defaults(handler=handle_list)

    default_cmd = sub.add_parser("default", help="设置默认邮箱账号")
    default_cmd.add_argument("--email", required=True)
    default_cmd.set_defaults(handler=handle_default)

    verify = sub.add_parser("verify", help="验证已保存账号的 IMAP/SMTP 登录状态")
    verify.add_argument("--email", required=True)
    verify.add_argument("--timeout", type=float, default=30)
    verify.set_defaults(handler=handle_verify)

    remove = sub.add_parser("remove", help="删除本机保存的账号配置和凭据（需 --yes）")
    remove.add_argument("--email", required=True)
    remove.add_argument("--yes", action="store_true")
    remove.set_defaults(handler=handle_remove)

    probe = sub.add_parser("probe", help="生成环境检查用的脱敏探测结果文件")
    probe.add_argument("--email", help="指定要探测的账号；不填则使用默认或唯一账号")
    probe.add_argument("--out", required=True, help="探测结果 JSON 输出路径")
    probe.add_argument("--overwrite", action="store_true", help="覆盖已存在的探测结果文件（默认拒绝覆盖）")
    probe.add_argument("--timeout", type=float, default=30)
    probe.set_defaults(handler=handle_probe)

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
        return int(args.handler(args))
    except mc.MailError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2))
        return exc.exit_code
    except KeyboardInterrupt:
        print(json.dumps({"ok": False, "error_code": "CANCELLED", "message": "操作已取消"}, ensure_ascii=False, indent=2))
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
