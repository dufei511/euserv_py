#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EUserv 自动续期脚本 - 多账号多线程版本
支持多账号配置、多线程并发处理、自动登录、验证码识别、检查到期状态、自动续期并发送 Telegram / Bark 通知
"""

import os
import atexit
import hashlib
import html
import ipaddress
import sys
import io
import re
import json
import socket
import ssl
import tempfile
import time
import threading
import logging
from typing import Dict, List, Tuple, Optional, Set
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlparse

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None  # type: ignore

import certifi
from PIL import Image
import ddddocr
import requests
import requests.cookies
from bs4 import BeautifulSoup
from imap_tools import MailBox, AND

def _parse_env_file(env_path: str) -> Dict[str, str]:
    """逐行安全解析 `.env` / `config.env` 文件（纯标准库实现，与 `install.sh` 严格对称）。

    相比 `python-dotenv` 的正则解析器，本函数逐字符处理双引号转义（`\\\\` 与 `\\"`），
    可彻底规避末尾反斜杠 `\\\\"` 遇到后续引号行时的跨行解析异常，且不做 `$VAR` 插值。

    兼容格式：
        - 双引号值 `KEY="...\\\\...\\"... "`：去除首尾双引号并反转义 `\\\\`、`\\"`，保留字面 `\\n`、`$`、`#` 及首尾空格；
        - 单引号值 `KEY='...'`：去除首尾单引号，内容原样保留；
        - 裸值 `KEY=value`（兼容旧版配置）：仅去除首尾空白，不截断密码中的 `#`；
        - 可选 `export ` 前缀、空行、以 `#` 开头的注释行及 Windows UTF-8 BOM。

    Args:
        env_path: 环境变量配置文件路径。

    Returns:
        解析出的 `{变量名: 变量值}` 字典。
    """
    parsed: Dict[str, str] = {}
    with open(env_path, "r", encoding="utf-8-sig") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            stripped = line.strip()
            # 跳过空行与整行注释
            if not stripped or stripped.startswith("#"):
                continue

            # 兼容 shell 风格的 export KEY=VALUE
            if stripped.startswith("export ") and "=" in stripped[7:]:
                line = stripped[7:]

            if "=" not in line:
                continue

            key, raw_val = line.split("=", 1)
            key = key.strip()
            if not key:
                continue

            trimmed = raw_val.strip()
            if len(trimmed) >= 2 and trimmed[0] == '"' and trimmed[-1] == '"':
                # 双引号值：逐字符扫描反转义 \\ 与 \"，防止 \\" 顺序错乱
                inner = trimmed[1:-1]
                out_chars: List[str] = []
                i = 0
                n = len(inner)
                while i < n:
                    ch = inner[i]
                    if ch == "\\" and i + 1 < n and inner[i + 1] in ("\\", '"'):
                        out_chars.append(inner[i + 1])
                        i += 2
                        continue
                    out_chars.append(ch)
                    i += 1
                value = "".join(out_chars)
            elif len(trimmed) >= 2 and trimmed[0] == "'" and trimmed[-1] == "'":
                # 单引号值：原样取引号内文本
                value = trimmed[1:-1]
            else:
                # 裸值：保留原样（避免误截断密码中的 #）
                value = trimmed

            parsed[key] = value
    return parsed


def _load_local_env() -> None:
    """按优先级加载本地环境变量配置文件（不覆盖已有进程环境变量，且禁用 $VAR 插值）。

    加载优先级：
        1. 若环境变量 `EUSERV_ENV_FILE` 非空且指向的文件存在，则加载该文件；
        2. 否则若当前工作目录存在 `dev.env`，则加载 `dev.env`（用于本地调试）；
        3. 否则若当前工作目录存在 `config.env`，则加载 `config.env`（用于 VPS 部署）。

    使用 `os.environ.setdefault` 可确保 GitHub Actions Secrets 或外部显式注入的环境变量
    始终优先；配合 `_parse_env_file` 可防止密码中的 `\\`、`"`、`'`、`$`、`#` 与空格被误解析。
    """
    explicit_env_file = os.getenv("EUSERV_ENV_FILE", "").strip()
    if explicit_env_file and os.path.isfile(explicit_env_file):
        for k, v in _parse_env_file(explicit_env_file).items():
            os.environ.setdefault(k, v)
        return

    for candidate in ("dev.env", "config.env"):
        if os.path.isfile(candidate):
            for k, v in _parse_env_file(candidate).items():
                os.environ.setdefault(k, v)
            return


_load_local_env()

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(threadName)s] %(levelname)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)

# 网络请求默认超时：(连接超时秒数, 读取超时秒数)
REQUEST_TIMEOUT: Tuple[int, int] = (15, 30)
IMAP_TIMEOUT: int = 30
TELEGRAM_MAX_LENGTH: int = 4000

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)

# 全局 OCR 实例（懒加载 + 线程安全，避免信任 Cookie 免密登录时额外占用内存与启动时间）
_ocr_instance: Optional[ddddocr.DdddOcr] = None
_ocr_lock = threading.Lock()

# 收件箱级别并发可重入锁与已消费邮件 UID 集合（防止多账号共用收件箱或同账号多机连续续期时抢读/重放旧 PIN）
_mailbox_locks: Dict[Tuple[str, str], threading.RLock] = {}
_consumed_pin_uids: Dict[Tuple[str, str], Set[str]] = {}
_mailbox_guard = threading.Lock()

# AIA（Authority Information Access）中间证书补全后的临时 CA bundle 缓存（按 (host, port) 缓存）
# 用于解决服务端漏发中间证书导致 OpenSSL / requests 无法构建完整信任链的问题，同时保持严格 TLS 校验
_aia_ca_bundles: Dict[Tuple[str, int], str] = {}
_aia_lock = threading.Lock()
# 单张 AIA 中间证书下载大小上限（64 KiB），防止异常响应耗尽内存
AIA_MAX_CERT_BYTES: int = 65536
# AIA 中间证书链最大追溯深度，防止循环引用或恶意长链
AIA_MAX_CHAIN_DEPTH: int = 5


def _cleanup_aia_ca_bundles() -> None:
    """进程退出时清理通过 AIA 动态生成的临时 CA bundle 文件，并清空内存缓存。"""
    with _aia_lock:
        paths = list(_aia_ca_bundles.values())
        _aia_ca_bundles.clear()
    for path in paths:
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except OSError:
            # 退出阶段忽略文件已被删除或权限异常等非致命错误
            pass


atexit.register(_cleanup_aia_ca_bundles)


# ============== 工具函数 ==============
def _get_ocr() -> ddddocr.DdddOcr:
    """线程安全地懒加载并返回全局 DdddOcr 实例"""
    global _ocr_instance
    if _ocr_instance is None:
        with _ocr_lock:
            if _ocr_instance is None:
                logger.debug("正在初始化 ddddocr 识别引擎...")
                _ocr_instance = ddddocr.DdddOcr(beta=True, show_ad=False)
    return _ocr_instance


def _get_mailbox_lock(imap_server: str, email_addr: str) -> threading.RLock:
    """获取指定收件箱的可重入互斥锁，确保同一邮箱同一时刻只有一个流程触发并读取 PIN"""
    key = (imap_server.strip().lower(), email_addr.strip().lower())
    with _mailbox_guard:
        if key not in _mailbox_locks:
            _mailbox_locks[key] = threading.RLock()
        return _mailbox_locks[key]


def _is_uid_consumed(imap_server: str, email_addr: str, uid: Optional[str]) -> bool:
    """检查某封 PIN 邮件 UID 是否已被本次运行消费过"""
    if not uid:
        return False
    key = (imap_server.strip().lower(), email_addr.strip().lower())
    with _mailbox_guard:
        return uid in _consumed_pin_uids.get(key, set())


def _mark_uid_consumed(imap_server: str, email_addr: str, uid: Optional[str]) -> None:
    """标记某封 PIN 邮件 UID 已消费，防止后续机器误取上一台机器的旧 PIN"""
    if not uid:
        return
    key = (imap_server.strip().lower(), email_addr.strip().lower())
    with _mailbox_guard:
        _consumed_pin_uids.setdefault(key, set()).add(uid)


def _env_int(name: str, default: int) -> int:
    """安全读取整型环境变量，兼容空字符串与非法值"""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
        return val if val > 0 else default
    except ValueError:
        logger.warning(f"⚠️ 环境变量 {name}='{raw}' 不是有效整数，使用默认值 {default}")
        return default


def get_berlin_now() -> datetime:
    """
    获取德国柏林（EUserv 服务端所在时区 Europe/Berlin）的当前时间。
    优先使用标准库 zoneinfo；若精简系统缺少 tzdata，则按欧盟夏令时规则精确计算（CET=UTC+1 / CEST=UTC+2）。
    """
    utc_now = datetime.now(timezone.utc)
    if ZoneInfo is not None:
        try:
            return utc_now.astimezone(ZoneInfo("Europe/Berlin"))
        except Exception:
            pass

    # 兜底计算欧盟夏令时：3月最后一个周日 01:00 UTC 至 10月最后一个周日 01:00 UTC 为 UTC+2，其余为 UTC+1
    def _last_sunday_utc(year: int, month: int) -> datetime:
        # 下个月第1天往前退，找到该月最后一天
        if month == 12:
            last_day = datetime(year + 1, 1, 1, 1, 0, tzinfo=timezone.utc) - timedelta(days=1)
        else:
            last_day = datetime(year, month + 1, 1, 1, 0, tzinfo=timezone.utc) - timedelta(days=1)
        # weekday(): 周一=0 ... 周日=6
        days_back = (last_day.weekday() + 1) % 7
        return last_day - timedelta(days=days_back)

    dst_start = _last_sunday_utc(utc_now.year, 3)
    dst_end = _last_sunday_utc(utc_now.year, 10)
    offset_hours = 2 if dst_start <= utc_now < dst_end else 1
    return utc_now.astimezone(timezone(timedelta(hours=offset_hours)))


def get_beijing_now() -> datetime:
    """获取北京时间（UTC+8），用于通知消息展示直观的本地时间。

    Returns:
        带 UTC+8 时区信息的当前 datetime 对象。
    """
    return datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8)))


def _mask_email(email: str) -> str:
    """对日志输出的邮箱地址进行脱敏处理，避免在公开 CI 日志中暴露完整账号。

    规则：
    - 本地部分长度 > 2 时保留前 2 位，其余替换为 `***`（如 `yubinbinhao@gmail.com` -> `yu***@gmail.com`）。
    - 本地部分长度 <= 2 时保留第 1 位（如 `ab@x.com` -> `a***@x.com`）。
    - 非标准邮箱字符串则按安全前缀截断返回。

    Args:
        email: 原始邮箱地址。

    Returns:
        脱敏后的邮箱字符串。
    """
    raw = (email or "").strip()
    if not raw:
        return "***"
    if "@" not in raw:
        return f"{raw[:2]}***" if len(raw) > 2 else "***"
    local, domain = raw.split("@", 1)
    if len(local) <= 2:
        masked_local = f"{local[:1]}***" if local else "***"
    else:
        masked_local = f"{local[:2]}***"
    return f"{masked_local}@{domain}"


def resolve_imap_server(email: str) -> str:
    """
    根据邮箱域名自动推断 IMAP 服务器地址。
    支持常见邮箱，未识别时返回通用推断地址 imap.<domain>。
    """
    imap_map = {
        'gmail.com':       'imap.gmail.com',
        'googlemail.com':  'imap.gmail.com',
        'outlook.com':     'imap-mail.outlook.com',
        'hotmail.com':     'imap-mail.outlook.com',
        'live.com':        'imap-mail.outlook.com',
        'msn.com':         'imap-mail.outlook.com',
        'yahoo.com':       'imap.mail.yahoo.com',
        'yahoo.co.uk':     'imap.mail.yahoo.co.uk',
        'yahoo.co.jp':     'imap.mail.yahoo.co.jp',
        'icloud.com':      'imap.mail.me.com',
        'me.com':          'imap.mail.me.com',
        'mac.com':         'imap.mail.me.com',
        'qq.com':          'imap.qq.com',
        '163.com':         'imap.163.com',
        '126.com':         'imap.126.com',
        'sina.com':        'imap.sina.com',
        'foxmail.com':     'imap.qq.com',
        'protonmail.com':  'imap.protonmail.com',  # 需开启 Bridge
        'proton.me':       'imap.protonmail.com',
        'zoho.com':        'imap.zoho.com',
        'aol.com':         'imap.aol.com',
        'gmx.com':         'imap.gmx.com',
        'gmx.de':          'imap.gmx.net',
        'web.de':          'imap.web.de',
        't-online.de':     'secureimap.t-online.de',
    }
    if not email or '@' not in email:
        return 'imap.gmail.com'
    domain = email.strip().lower().split('@')[-1]
    server = imap_map.get(domain)
    if server:
        return server
    logger.warning(f"⚠️ 未知邮箱域名 '{domain}'，使用推断地址 imap.{domain}，如不可用可通过 IMAP_SERVER 配置覆盖")
    return f'imap.{domain}'


def _is_safe_aia_url(url: str) -> bool:
    """校验 AIA（caIssuers）证书下载地址是否安全，防止 SSRF 或非预期协议请求。

    仅允许指向公网主机的 HTTP/HTTPS 地址，拒绝 file/ftp 等其他协议、
    localhost/*.local 域名以及私有、回环、链路本地、保留、组播或未指定 IP。

    Args:
        url: 待校验的 AIA caIssuers URL 字符串。

    Returns:
        URL 通过安全校验返回 True，否则返回 False。
    """
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False

    if parsed.scheme.lower() not in ("http", "https"):
        return False

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return False

    # 拒绝常见本地主机名，避免访问本机或局域网服务
    if hostname == "localhost" or hostname.endswith(".local") or hostname.endswith(".localhost"):
        return False

    # 若主机名为 IP 字面量，则仅允许全局公网路由地址
    try:
        ip_obj = ipaddress.ip_address(hostname)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            return False
    except ValueError:
        # 非 IP 字面量（普通域名），放行
        pass

    return True


def _decode_pem_cert(pem_text: str) -> Optional[Dict]:
    """解析单张 PEM 格式 X.509 证书并返回其元数据字典（含 subject、issuer、caIssuers 等）。

    Args:
        pem_text: PEM 格式证书文本。

    Returns:
        解析成功返回 ssl._ssl._test_decode_cert 的字典结果；
        若当前 Python 运行环境不支持或解析失败则返回 None。
    """
    if not hasattr(ssl._ssl, "_test_decode_cert"):
        logger.debug("当前 Python ssl._ssl 不支持 _test_decode_cert，无法解析 AIA 证书元数据")
        return None

    tmp_path: Optional[str] = None
    try:
        # 注意：Windows 下文件被其他 C 接口打开前必须先 close，因此使用 delete=False 并在 finally 手动清理
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".pem", delete=False, encoding="utf-8"
        ) as tmp_file:
            tmp_file.write(pem_text)
            tmp_path = tmp_file.name
        return ssl._ssl._test_decode_cert(tmp_path)
    except Exception as e:
        logger.debug(f"解析 PEM 证书失败: {e}")
        return None
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _fetch_aia_intermediates(
    host: str, port: int = 443, max_depth: int = AIA_MAX_CHAIN_DEPTH
) -> List[str]:
    """通过目标站点叶子证书的 AIA（caIssuers）扩展自动下载缺失的中间证书（PEM 列表）。

    安全原则：
    1. 仅使用 CERT_NONE 连接读取叶子证书的公开元数据（用于提取 caIssuers URL），
       绝不会将叶子证书本身加入返回列表，也不会跳过后续的严格证书链校验。
    2. 对每个待下载的 caIssuers URL 执行安全校验与大小限制（<= 64 KiB）。
    3. 严禁将自签名证书（subject == issuer）作为中间证书加入信任链，
       根信任锚点始终严格来自本地基础 CA bundle（如 certifi）。

    Args:
        host: 目标服务器域名或主机名。
        port: 目标服务器 TLS 端口，默认 443。
        max_depth: 允许补全的中间证书最大数量，默认 AIA_MAX_CHAIN_DEPTH。

    Returns:
        下载并校验通过的中间证书 PEM 字符串列表；失败或无可用中间证书时返回空列表。
    """
    try:
        # 仅用于获取服务端发送的叶子证书以读取 AIA caIssuers 地址
        probe_ctx = ssl.create_default_context()
        probe_ctx.check_hostname = False
        probe_ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection((host, port), timeout=REQUEST_TIMEOUT[0]) as sock:
            with probe_ctx.wrap_socket(sock, server_hostname=host) as ssock:
                leaf_der = ssock.getpeercert(binary_form=True)
    except Exception as e:
        logger.warning(f"⚠️ 无法连接 {host}:{port} 获取叶子证书以执行 AIA 补全: {e}")
        return []

    if not leaf_der:
        logger.warning(f"⚠️ {host}:{port} 未返回叶子证书")
        return []

    leaf_pem = ssl.DER_cert_to_PEM_cert(leaf_der)
    leaf_info = _decode_pem_cert(leaf_pem)
    if not leaf_info:
        logger.warning(f"⚠️ 无法解析 {host}:{port} 的叶子证书元数据")
        return []

    queue: List[str] = list(leaf_info.get("caIssuers") or ())
    if not queue:
        logger.debug(f"{host}:{port} 叶子证书未包含 caIssuers AIA 扩展")
        return []

    visited_urls: Set[str] = set()
    intermediates: List[str] = []

    while queue and len(intermediates) < max_depth:
        ca_url = queue.pop(0).strip()
        if not ca_url or ca_url in visited_urls:
            continue
        visited_urls.add(ca_url)

        if not _is_safe_aia_url(ca_url):
            logger.warning(f"⚠️ 跳过不安全的 AIA 证书地址: {ca_url}")
            continue

        try:
            # 关闭自动重定向并手工逐跳校验 Location，防止服务端通过 30x 跳转到内网/非 HTTP 协议绕过 SSRF 防护
            current_url = ca_url
            raw_bytes = b""
            max_redirects = 3
            fetch_ok = False
            for redirect_step in range(max_redirects + 1):
                if not _is_safe_aia_url(current_url):
                    logger.warning(f"⚠️ 跳过不安全的 AIA 证书地址: {current_url}")
                    break
                with requests.get(
                    current_url,
                    timeout=REQUEST_TIMEOUT,
                    stream=True,
                    allow_redirects=False,
                ) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("Location")
                        if not location:
                            logger.warning(f"⚠️ AIA 响应返回重定向但缺少 Location: {current_url}")
                            break
                        if redirect_step >= max_redirects:
                            logger.warning(f"⚠️ AIA 重定向次数超过上限 ({max_redirects})，已跳过: {ca_url}")
                            break
                        next_url = urljoin(current_url, location.strip())
                        if not _is_safe_aia_url(next_url):
                            logger.warning(f"⚠️ 拦截不安全的 AIA 重定向目标: {current_url} -> {next_url}")
                            break
                        current_url = next_url
                        visited_urls.add(current_url)
                        continue
                    if resp.status_code != 200:
                        logger.warning(f"⚠️ 下载 AIA 中间证书失败: {current_url} (HTTP {resp.status_code})")
                        break
                    # 最多读取 AIA_MAX_CERT_BYTES + 1 字节，用于检测并拒绝超大响应
                    chunks: List[bytes] = []
                    total_bytes = 0
                    oversized = False
                    for chunk in resp.iter_content(chunk_size=8192):
                        if not chunk:
                            continue
                        total_bytes += len(chunk)
                        if total_bytes > AIA_MAX_CERT_BYTES:
                            oversized = True
                            break
                        chunks.append(chunk)
                    if oversized:
                        logger.warning(
                            f"⚠️ AIA 证书响应超过大小上限 ({AIA_MAX_CERT_BYTES} bytes)，已跳过: {current_url}"
                        )
                        break
                    raw_bytes = b"".join(chunks)
                    fetch_ok = True
                    break
            if not fetch_ok:
                continue
        except Exception as e:
            logger.warning(f"⚠️ 下载 AIA 中间证书异常 ({ca_url}): {e}")
            continue

        if not raw_bytes:
            continue

        # 兼容 PEM 与 DER（常见 .cer/.crt/.der）两种编码格式
        try:
            if b"-----BEGIN CERTIFICATE-----" in raw_bytes:
                cert_pem = raw_bytes.decode("utf-8", errors="strict")
            else:
                cert_pem = ssl.DER_cert_to_PEM_cert(raw_bytes)
        except Exception as e:
            logger.warning(f"⚠️ 转换 AIA 证书为 PEM 失败 ({ca_url}): {e}")
            continue

        cert_info = _decode_pem_cert(cert_pem)
        if not cert_info or not cert_info.get("subject"):
            logger.warning(f"⚠️ 无法解析下载的 AIA 证书，已跳过: {ca_url}")
            continue

        # 关键安全校验：严禁将自签名根证书加入信任库
        if cert_info.get("subject") == cert_info.get("issuer"):
            logger.debug(f"跳过 AIA 返回的自签名根证书: {ca_url}")
            continue

        if cert_pem not in intermediates:
            intermediates.append(cert_pem)
            logger.debug(f"已获取 AIA 中间证书: {ca_url} (issuer={cert_info.get('issuer')})")
            # 继续向上追溯上一级中间证书或交叉签名证书
            for next_url in cert_info.get("caIssuers") or ():
                if next_url not in visited_urls:
                    queue.append(next_url)

    return intermediates


def _get_cached_aia_ca_bundle(host: str, port: int = 443) -> Optional[str]:
    """线程安全地读取已缓存且仍存在于磁盘的 AIA 补全 CA bundle 路径。

    Args:
        host: 目标服务器域名。
        port: 目标服务器 TLS 端口，默认 443。

    Returns:
        命中有效缓存返回临时 PEM 文件路径，否则返回 None。
    """
    key = (host.strip().lower(), port)
    with _aia_lock:
        cached = _aia_ca_bundles.get(key)
        if cached and os.path.exists(cached):
            return cached
        if cached:
            _aia_ca_bundles.pop(key, None)
    return None


def _get_aia_ca_bundle(host: str, port: int = 443) -> Optional[str]:
    """获取或构建补全了 AIA 中间证书的临时 CA bundle，并执行严格 TLS 校验自检。

    只有当使用“基础 CA bundle + 下载到的中间证书”对目标主机完成完整证书链
    与主机名严格校验后，才会缓存并返回该临时文件路径；校验失败会立即删除临时文件。

    Args:
        host: 目标服务器域名。
        port: 目标服务器 TLS 端口，默认 443。

    Returns:
        通过严格自检的临时 CA bundle 文件路径；补全或校验失败则返回 None。
    """
    normalized_host = host.strip().lower()
    key = (normalized_host, port)

    with _aia_lock:
        cached = _aia_ca_bundles.get(key)
        if cached and os.path.exists(cached):
            return cached
        if cached:
            _aia_ca_bundles.pop(key, None)

        intermediates = _fetch_aia_intermediates(normalized_host, port)
        if not intermediates:
            return None

        # 优先尊重用户自定义的 CA bundle 环境变量，否则回退到 certifi 默认根证书库
        base_ca_path = (
            os.environ.get("REQUESTS_CA_BUNDLE")
            or os.environ.get("CURL_CA_BUNDLE")
            or certifi.where()
        )
        try:
            with open(base_ca_path, "r", encoding="utf-8") as cf:
                base_ca_pem = cf.read()
        except Exception as e:
            logger.warning(f"⚠️ 读取基础 CA 证书库失败 ({base_ca_path}): {e}")
            return None

        bundle_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".pem",
                prefix="euserv_aia_",
                delete=False,
                encoding="utf-8",
            ) as bundle_file:
                bundle_file.write(base_ca_pem.rstrip() + "\n\n" + "\n".join(intermediates) + "\n")
                bundle_path = bundle_file.name

            # 严格校验自检：启用主机名校验与完整信任链校验，确认补全后的 bundle 确实可信
            verify_ctx = ssl.create_default_context(cafile=bundle_path)
            with socket.create_connection((normalized_host, port), timeout=REQUEST_TIMEOUT[0]) as sock:
                with verify_ctx.wrap_socket(sock, server_hostname=normalized_host):
                    pass
        except Exception as e:
            logger.warning(f"⚠️ AIA 中间证书补全后严格 TLS 校验仍失败 ({normalized_host}:{port}): {e}")
            if bundle_path:
                try:
                    os.remove(bundle_path)
                except OSError:
                    pass
            return None

        _aia_ca_bundles[key] = bundle_path
        logger.info(
            f"🔐 已为 {normalized_host}:{port} 通过 AIA 补全 {len(intermediates)} 张中间证书，并通过严格 TLS 校验"
        )
        return bundle_path


# ============== 配置数据类 ==============
class AccountConfig:
    """
    单个账号配置。
    email_pin: 用于接收 PIN 码的邮箱（可选），未配置时自动使用 email 字段。
    imap_server: IMAP 服务器地址（可选），未配置时根据 email_pin 的域名自动推断。
    email_password: email_pin 邮箱密码 / 应用专用密码（可选），未配置时回退到登录密码。
    """
    def __init__(self, email: str, password: str, email_pin: str = '',
                 email_password: str = '', imap_server: str = ''):
        self.email = (email or '').strip()
        self.password = (password or '').strip()
        self.email_pin = (email_pin or '').strip() or self.email
        self.email_password = (email_password or '').strip() or self.password
        self.imap_server = (imap_server or '').strip() or resolve_imap_server(self.email_pin)


class GlobalConfig:
    """全局配置"""
    def __init__(self, telegram_bot_token: str = "", telegram_chat_id: str = "",
                 bark_url: str = "", max_workers: int = 3, max_login_retries: int = 5):
        self.telegram_bot_token = (telegram_bot_token or "").strip()
        self.telegram_chat_id = (telegram_chat_id or "").strip()
        self.bark_url = (bark_url or "").strip()
        self.max_workers = max_workers
        self.max_login_retries = max_login_retries


class LoginFatalError(Exception):
    """不可重试的登录致命错误（如账号密码错误、IP/账号被锁定）"""


# ============== 配置加载 ==============
def load_global_config() -> GlobalConfig:
    """从环境变量加载全局配置"""
    return GlobalConfig(
        telegram_bot_token=os.getenv("TG_BOT_TOKEN", ""),
        telegram_chat_id=os.getenv("TG_CHAT_ID", ""),
        bark_url=os.getenv("BARK_URL", ""),
        max_workers=_env_int("MAX_WORKERS", 3),
        max_login_retries=_env_int("MAX_LOGIN_RETRIES", 5),
    )


def load_accounts_from_env() -> List[AccountConfig]:
    """
    动态扫描环境变量加载所有有效账号，支持任意数量且兼容非连续编号。
    第 1 个账号：EUSERV_EMAIL / EUSERV_PASSWORD / EMAIL_PIN / EMAIL_PASS / IMAP_SERVER
    第 N 个账号：EUSERV_EMAILN / EUSERV_PASSWORDN / EMAIL_PINN / EMAIL_PASSN / IMAP_SERVERN（N >= 2）

    改进点：扫描所有匹配 `^EUSERV_EMAIL(\\d*)$` 的环境变量并按数字编号升序读取，
    避免用户删除中间某个账号后导致后续编号账号被静默截断。

    Returns:
        已加载且密码非空的 AccountConfig 列表。
    """
    matched_entries: List[Tuple[int, str]] = []
    for env_key in os.environ.keys():
        m = re.fullmatch(r"EUSERV_EMAIL(\d*)", env_key)
        if not m:
            continue
        suffix = m.group(1)
        # 空后缀对应 1 号账号；其他数字后缀按整数值排序，避免 '10' 排在 '2' 前面
        index = 1 if suffix == "" else int(suffix)
        matched_entries.append((index, suffix))

    matched_entries.sort(key=lambda item: item[0])

    accounts: List[AccountConfig] = []
    seen_indices: Set[int] = set()
    for index, suffix in matched_entries:
        if index in seen_indices:
            continue
        seen_indices.add(index)
        email = (os.getenv(f"EUSERV_EMAIL{suffix}") or "").strip()
        if not email:
            continue
        password = (os.getenv(f"EUSERV_PASSWORD{suffix}") or "").strip()
        if not password:
            logger.warning(
                f"⚠️ 账号 #{index} ({_mask_email(email)}) 未配置 EUSERV_PASSWORD{suffix}，已跳过该账号"
            )
            continue
        accounts.append(AccountConfig(
            email=email,
            password=password,
            email_pin=os.getenv(f"EMAIL_PIN{suffix}", ""),
            email_password=os.getenv(f"EMAIL_PASS{suffix}", ""),
            imap_server=os.getenv(f"IMAP_SERVER{suffix}", ""),
        ))
    return accounts


# 数字字符纠正映射表（用于操作数）—— 模块级常量，避免每次调用重建
_DIGIT_CORRECTIONS: Dict[str, str] = {
    'O': '0', 'o': '0',  # 字母O → 数字0
    'D': '0', 'Q': '0',  # D/Q可能是0
    'I': '1', 'i': '1', 'l': '1', '|': '1',  # I/l/竖线 → 数字1
    'Z': '2', 'z': '2',  # 字母Z → 数字2
    'S': '5', 's': '5',  # 字母S → 数字5
    'G': '6', 'b': '6',  # 字母G → 数字6
    'B': '8', 'g': '8',  # 字母B → 数字8
}

# 运算符映射表（用于中间位置）—— 模块级常量
_OPERATOR_CORRECTIONS: Dict[str, str] = {
    'T': '+', 't': '+', 'F': '+', 'f': '+', 'r': '+',  # T → 加号
    'I': '-', 'i': '-', '|': '-', '1': '-', 'l': '-',  # 竖线类 → 减号
    'x': '×', 'X': '×',  # x/X → 乘号
    '*': '×', '×': '×',  # 统一乘号
    '÷': '/', ':': '/',  # 统一除号
    '+': '+', '-': '-', '/': '/',  # 保留原有运算符
}


def _correct_digits(text: str) -> str:
    """仅对运算操作数文本执行易混淆字符到数字的映射纠偏。

    Args:
        text: 仅包含数字或易混淆字母的操作数字符串。

    Returns:
        替换后的字符串（若仍含无法映射的字符，调用方需用 `.isdigit()` 二次校验）。
    """
    return "".join(_DIGIT_CORRECTIONS.get(ch, ch) for ch in text)


def _preprocess_captcha_variants(raw_bytes: bytes) -> List[Tuple[str, bytes]]:
    """基于 EUserv Securimage 实测 RGB 色域生成多视图验证码图像（保留原始画布尺寸）。

    实测色彩特征：
    - 字符主体：亮橙色 `RGB~(224..240, 128..160, 40..80)`
    - 干扰线与噪点：深橙色 `RGB~(210..240, 95..120, 0..28)`

    生成的互补视图（按优先级排列）：
    1. `aa_rgb`：精确色域分离 + 连通域去小噪点，保留抗锯齿字符边缘并过滤深橙干扰线；
    2. `bin_close`：对去噪后的二值掩码做轻量 2x2 闭运算，修补干扰线穿过字符造成的 1px 断笔；
    3. `raw`：原始图片兜底，防止 EUserv 后续调整验证码配色时整体失效。

    Args:
        raw_bytes: 从服务端下载的原始验证码图片字节流。

    Returns:
        `(视图名称, PNG或原始图片字节)` 的列表。
    """
    variants: List[Tuple[str, bytes]] = []
    try:
        import numpy as np

        img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
        arr = np.array(img, dtype=np.int16)
        r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]

        # 排除接近纯白的背景，同时严格剔除深橙色干扰线/噪点（B < 30 且 G < 120）
        is_not_white = ~((r > 240) & (g > 235) & (b > 225))
        text_mask = (r > 195) & (g >= 120) & (g <= 220) & (b >= 30) & (b <= 140) & is_not_white
        fg = np.where(text_mask, 255, 0).astype(np.uint8)

        try:
            import cv2

            # 连通域滤波：移除面积 < 12px 的孤立噪点，保留原始画布避免拉伸失真
            num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(fg, connectivity=8)
            despeckled = np.zeros_like(fg)
            for lbl in range(1, num_labels):
                if stats[lbl, cv2.CC_STAT_AREA] >= 12:
                    despeckled[labels == lbl] = 255

            # 视图 1：保留抗锯齿边缘的彩图（白底），同时严格剔除深橙色干扰线像素
            noise_line = (r > 190) & (g < 122) & (b < 32)
            keep_aa = (cv2.dilate(despeckled, np.ones((3, 3), np.uint8)) > 0) & (~noise_line)
            aa_rgb = np.full(arr.shape, 255, dtype=np.uint8)
            aa_rgb[keep_aa] = arr[keep_aa].astype(np.uint8)
            buf_aa = io.BytesIO()
            Image.fromarray(aa_rgb, mode="RGB").save(buf_aa, format="PNG")
            variants.append(("aa_rgb", buf_aa.getvalue()))

            # 视图 2：2x2 轻微闭运算二值图（黑字白底），弥合干扰线切割造成的 1px 断笔
            closed = cv2.morphologyEx(despeckled, cv2.MORPH_CLOSE, np.ones((2, 2), np.uint8))
            buf_bin = io.BytesIO()
            Image.fromarray(255 - closed, mode="L").save(buf_bin, format="PNG")
            variants.append(("bin_close", buf_bin.getvalue()))
        except ImportError:
            # 无 cv2 时回退到纯 numpy/PIL 色域分离视图
            aa_rgb = np.full(arr.shape, 255, dtype=np.uint8)
            aa_rgb[text_mask] = arr[text_mask].astype(np.uint8)
            buf_aa = io.BytesIO()
            Image.fromarray(aa_rgb, mode="RGB").save(buf_aa, format="PNG")
            variants.append(("aa_rgb", buf_aa.getvalue()))

            buf_bin = io.BytesIO()
            Image.fromarray(255 - fg, mode="L").save(buf_bin, format="PNG")
            variants.append(("bin_close", buf_bin.getvalue()))
    except Exception as e:
        logger.debug(f"验证码图像多视图预处理失败，回退仅使用原图: {e}")

    # 视图 3：原图兜底，确保配色改版时仍可识别
    variants.append(("raw", raw_bytes))
    return variants


def _parse_captcha_text(raw_text: str) -> Optional[Tuple[str, int]]:
    """解析单次 OCR 识别文本并返回 `(标准化答案, 置信度优先级)`；无效结果返回 None。

    采用“先拆分运算符与操作数，再各自纠偏”的两级解析策略，避免对整串做数字替换时
    把中间运算符（如 `I/l/|` 对应的减号）误改成数字 `1`。

    置信度优先级说明：
    - 3：包含明确运算符（`+ - × * / ÷ : x X`）且左右操作数纠偏后合法的多位/单位四则运算；
    - 2：标准 3 位运算纠偏、多位易混淆运算符（`T/t/F/f/r/I/i/l/|`）运算，或 5~8 位纯字母数字验证码；
    - 1：移除噪点字符后恢复出的明确四则运算。

    Args:
        raw_text: OCR 返回的原始字符串。

    Returns:
        合法时返回 `(答案字符串, 置信度优先级)`；明显无效/破损时返回 None。
    """
    cleaned = (raw_text or "").strip().replace(" ", "")
    text_len = len(cleaned)
    if text_len < 3:
        return None

    # 优先级 3：先按明确运算符拆分，再分别对左右操作数做数字纠偏（如 1I+3 -> 11 + 3 = 14）
    explicit_match = re.fullmatch(r"([0-9A-Za-z|]+)([+\-×*/÷:xX])([0-9A-Za-z|]+)", cleaned)
    if explicit_match:
        left_raw, op_raw, right_raw = explicit_match.groups()
        left_str = _correct_digits(left_raw)
        right_str = _correct_digits(right_raw)
        op_char = _OPERATOR_CORRECTIONS.get(op_raw, op_raw)
        if left_str.isdigit() and right_str.isdigit():
            result = calculate_operation(int(left_str), op_char, int(right_str), cleaned, silent=True)
            if result is not None:
                return result, 3

    # 优先级 2A：标准 3 位格式（左数字、中运算符、右数字），兼容 0x1 / 7t5 / 9l4 等
    if text_len == 3:
        left_str = _correct_digits(cleaned[0])
        right_str = _correct_digits(cleaned[2])
        op_char = _OPERATOR_CORRECTIONS.get(cleaned[1], cleaned[1])
        if left_str.isdigit() and right_str.isdigit():
            result = calculate_operation(int(left_str), op_char, int(right_str), cleaned, silent=True)
            if result is not None:
                return result, 2

    # 优先级 2B：多位数的易混淆运算符（如 12I3 -> 12 - 3 = 9，12T3 -> 12 + 3 = 15）
    # 限制左右操作数长度 <= 2，避免把含 t/l/i 的 5~6 位字母数字验证码误判为运算式
    fuzzy_match = re.fullmatch(r"([0-9A-Za-z|]{1,2})([TtFfrIil|])([0-9A-Za-z|]{1,2})", cleaned)
    if fuzzy_match:
        left_raw, op_raw, right_raw = fuzzy_match.groups()
        left_str = _correct_digits(left_raw)
        right_str = _correct_digits(right_raw)
        op_char = _OPERATOR_CORRECTIONS.get(op_raw, op_raw)
        if left_str.isdigit() and right_str.isdigit():
            result = calculate_operation(int(left_str), op_char, int(right_str), cleaned, silent=True)
            if result is not None:
                return result, 2

    # 优先级 2C：纯字母数字验证码（实测 EUserv 常见 5~6 位，放宽至 5~8 位兼容）
    if re.fullmatch(r"[A-Za-z0-9]{5,8}", cleaned):
        return cleaned.upper(), 2

    # 优先级 1：移除噪点字符后重新匹配明确运算符（补全 x/X/: 避免误删乘号/除号，如 a3x4 -> 12）
    stripped_math = re.sub(r"[^0-9+\-×*/÷:xX]", "", cleaned)
    if stripped_math and stripped_math != cleaned:
        fallback_match = re.fullmatch(r"(\d+)([+\-×*/÷:xX])(\d+)", stripped_math)
        if fallback_match:
            left_str, op_raw, right_str = fallback_match.groups()
            op_char = _OPERATOR_CORRECTIONS.get(op_raw, op_raw)
            result = calculate_operation(int(left_str), op_char, int(right_str), cleaned, silent=True)
            if result is not None:
                return result, 1

    # 无法识别为合法运算式或 5~8 位字母数字时返回 None，避免向服务器提交无效答案消耗重试次数
    return None


def recognize_and_calculate(captcha_image_url: str, session: requests.Session) -> Optional[str]:
    """下载验证码并使用多视图预处理 + 投票共识机制识别并计算结果（线程安全）。

    Args:
        captcha_image_url: 验证码图片 URL。
        session: 已配置 Cookie/TLS 的 requests.Session 实例。

    Returns:
        成功识别并返回有效答案时返回字符串；所有视图均无法解析出合法答案时返回 None。
    """
    logger.info("正在处理验证码...")
    try:
        response = session.get(captcha_image_url, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        variants = _preprocess_captcha_variants(response.content)
        ocr_engine = _get_ocr()

        # 收集每个视图的合法候选：(view_priority, view_name, raw_text, answer, confidence)
        candidates: List[Tuple[int, str, str, str, int]] = []
        total_views = len(variants)
        for idx, (view_name, img_bytes) in enumerate(variants):
            # 视图顺序优先级：aa_rgb > bin_close > raw
            view_priority = total_views - idx
            with _ocr_lock:
                raw_text = ocr_engine.classification(img_bytes, png_fix=True).strip()
            parsed = _parse_captcha_text(raw_text)
            if parsed is not None:
                answer, confidence = parsed
                candidates.append((view_priority, view_name, raw_text, answer, confidence))
                logger.info(
                    f"OCR 视图[{view_name}]: 原始='{raw_text}' -> 解析='{answer}' (置信度={confidence})"
                )
            else:
                logger.debug(f"OCR 视图[{view_name}]: 原始='{raw_text}' -> 无效结果，已跳过")

        if not candidates:
            logger.warning("⚠️ 所有 OCR 视图均未解析出合法验证码，跳过本次提交并重新拉取")
            return None

        # 共识投票：统计每个答案的票数、最高置信度与最早命中的视图优先级
        stats: Dict[str, List[int]] = {}
        for view_priority, _, _, answer, confidence in candidates:
            if answer not in stats:
                stats[answer] = [1, confidence, view_priority]
            else:
                stats[answer][0] += 1
                stats[answer][1] = max(stats[answer][1], confidence)
                stats[answer][2] = max(stats[answer][2], view_priority)

        # 优先选择得票 >= 2 的共识结果；无共识时取 (置信度, 视图优先级) 最高项
        has_consensus = any(v[0] >= 2 for v in stats.values())
        if has_consensus:
            best_answer = max(stats.keys(), key=lambda ans: (stats[ans][0], stats[ans][1], stats[ans][2]))
            votes, conf, _ = stats[best_answer]
            logger.info(f"✅ OCR 多视图共识结果: '{best_answer}' (票数={votes}/{total_views}, 置信度={conf})")
        else:
            best_answer = max(stats.keys(), key=lambda ans: (stats[ans][1], stats[ans][2]))
            _, conf, _ = stats[best_answer]
            logger.info(f"✅ OCR 最佳候选结果: '{best_answer}' (无多数共识, 置信度={conf})")

        return best_answer

    except Exception as e:
        logger.error(f"验证码识别发生错误: {e}", exc_info=True)
        return None


def calculate_operation(left: int, op: str, right: int, raw_text: str, silent: bool = False) -> Optional[str]:
    """
    执行运算并返回结果
    silent: 是否静默模式（不输出日志，用于批量尝试）
    """
    try:
        if op == '+':
            result = left + right
            op_name = '加'
        elif op == '-':
            result = left - right
            op_name = '减'
        elif op in {'×', '*', 'x', 'X'}:
            result = left * right
            op_name = '乘'
        elif op in {'/', '÷', ':'}:
            if right == 0:
                if not silent:
                    logger.warning("除数为0，无法计算")
                return None
            if left % right != 0:
                if not silent:
                    logger.warning(f"除法非整除: {left} ÷ {right} = {left / right}")
                return None
            result = left // right
            op_name = '除'
        else:
            if not silent:
                logger.warning(f"未知运算符: {op}")
            return None

        if not silent:
            logger.info(f"验证码计算: {left} {op_name} {right} = {result}")
        return str(result)
    except Exception as e:
        if not silent:
            logger.error(f"计算错误: {e}")
        return None


def get_euserv_pin(email: str, email_password: str, imap_server: str,
                   max_retries: int = 8, retry_interval: int = 5,
                   max_age_seconds: int = 90,
                   since_utc: Optional[datetime] = None) -> Optional[str]:
    """从邮箱获取 EUserv PIN 码（带轮询重试 + 时效性校验 + 已消费邮件去重）

    Args:
        email: 接收 PIN 的邮箱地址
        email_password: 邮箱密码 / 应用专用密码
        imap_server: IMAP 服务器地址
        max_retries: 最大重试次数（默认 8 次）
        retry_interval: 每轮间隔秒数（默认 5 秒）
        max_age_seconds: 未传 since_utc 时的回溯秒数（默认 90 秒）
        since_utc: 触发 PIN 请求前记录的 UTC 时间起点（优先使用）
    """
    cutoff_utc = since_utc or (datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds))

    for attempt in range(1, max_retries + 1):
        if attempt > 1:
            logger.info(f"PIN 邮件尚未到达，{retry_interval} 秒后第 {attempt}/{max_retries} 次重试...")
            time.sleep(retry_interval)

        try:
            logger.info(f"正在从邮箱 {_mask_email(email)} 获取 PIN 码（第 {attempt}/{max_retries} 次）...")
            with MailBox(imap_server, timeout=IMAP_TIMEOUT).login(email, email_password) as mailbox:
                # 拉取最新 3 封来自 EUserv 的 PIN 邮件，结合 UID 去重与时间过滤
                for msg in mailbox.fetch(AND(from_='no-reply@euserv.com', body='PIN'), limit=3, reverse=True):
                    logger.debug(f"找到邮件 UID={msg.uid}, 主题={msg.subject}, 收件时间={msg.date_str}")

                    if _is_uid_consumed(imap_server, email, msg.uid):
                        logger.debug(f"跳过已消费的 PIN 邮件 UID={msg.uid}")
                        continue

                    # 时效性校验：统一转换为 UTC 时区进行比较，跳过旧邮件
                    msg_date = msg.date
                    if msg_date:
                        msg_date_utc = (
                            msg_date.astimezone(timezone.utc)
                            if msg_date.tzinfo is not None
                            else msg_date.replace(tzinfo=timezone.utc)
                        )
                        if msg_date_utc < cutoff_utc:
                            logger.debug(f"PIN 邮件时间 {msg_date_utc} 早于阈值 {cutoff_utc}，跳过旧邮件...")
                            continue

                    # 提取邮件正文（兼容纯 HTML 邮件）
                    body_text = msg.text or ""
                    if not body_text.strip() and msg.html:
                        body_text = BeautifulSoup(msg.html, "lxml").get_text("\n")

                    match = re.search(r'PIN:\s*\r?\n?(\d{6})', body_text)
                    if match:
                        pin = match.group(1)
                        _mark_uid_consumed(imap_server, email, msg.uid)
                        logger.info(f"✅ 提取到 PIN 码: {pin[:2]}****")
                        return pin

                    match_fallback = re.search(r'\b(\d{6})\b', body_text)
                    if match_fallback:
                        pin = match_fallback.group(1)
                        _mark_uid_consumed(imap_server, email, msg.uid)
                        logger.warning(f"⚠️ 备选匹配提取到 PIN 码: {pin[:2]}****")
                        return pin

        except Exception as e:
            logger.warning(f"第 {attempt}/{max_retries} 次获取 PIN 时出错: {e}")
            if attempt >= max_retries:
                logger.error(f"获取 PIN 码失败（已重试 {max_retries} 次）")
                return None

    logger.warning("❌ 未找到符合条件的 EUserv 新 PIN 邮件")
    return None


def get_euserv_extension_confirmation(
    email: str,
    email_password: str,
    imap_server: str,
    order_id: str,
    since_utc: datetime,
    max_retries: int = 5,
    retry_interval: int = 5,
) -> Tuple[bool, str]:
    """从邮箱轮询 EUserv 续期成功确认邮件（只读查询，不修改邮件已读状态）。

    EUserv 在续期请求提交后通常会立即向客户邮箱发送主题包含订单号的确认邮件
    （例如英文 `Extension of your contract 467184`，正文含 `extended until 2027-02-10.`；
    同时兼容德语确认邮件）。该函数优先在给定时间起点 `since_utc` 之后匹配该订单的
    确认邮件，并尝试提取续期后的合同到期日期。

    说明：
        - 查询使用 `mark_seen=False`，不会将用户收件箱中的未读邮件标记为已读。
        - 本函数不占用 `_get_mailbox_lock`，避免在等待确认邮件期间阻塞其他并发账号收取 PIN。

    Args:
        email: 接收 EUserv 通知的邮箱地址。
        email_password: 邮箱密码或应用专用密码。
        imap_server: IMAP 服务器地址。
        order_id: 待确认续期结果的服务器订单号（如 `'467184'`）。
        since_utc: 续期提交前记录的 UTC 时间起点，用于过滤历史确认邮件。
        max_retries: 最大轮询次数（默认 5 次）。
        retry_interval: 两次轮询之间的等待秒数（默认 5 秒）。

    Returns:
        `(是否确认收到续期成功邮件, 提取到的新到期日期字符串)`；
        若未在规定时间内匹配到邮件或参数缺失/查询失败，则返回 `(False, "")`。
    """
    order_id_str = str(order_id or "").strip()
    # 边界检查：任一关键参数缺失时直接跳过邮件核验，交由上层回退至面板核验
    if not email or not email_password or not imap_server or not order_id_str:
        logger.debug("邮箱配置或订单号缺失，跳过续期确认邮件核验")
        return False, ""

    # 统一将时间起点归一化为带 UTC 时区的 datetime，避免 naive/aware 比较报错
    cutoff_utc = (
        since_utc.astimezone(timezone.utc)
        if since_utc.tzinfo is not None
        else since_utc.replace(tzinfo=timezone.utc)
    )
    masked_email = _mask_email(email)

    for attempt in range(1, max_retries + 1):
        if attempt > 1:
            logger.info(
                f"续期确认邮件尚未到达，{retry_interval} 秒后第 {attempt}/{max_retries} 次重试..."
            )
            time.sleep(retry_interval)

        try:
            logger.info(
                f"正在从邮箱 {masked_email} 查询订单 {order_id_str} 的续期确认邮件"
                f"（第 {attempt}/{max_retries} 次）..."
            )
            with MailBox(imap_server, timeout=IMAP_TIMEOUT).login(email, email_password) as mailbox:
                # 仅检索发自 EUserv 且主题包含订单号的最新 5 封邮件，并显式保持未读状态
                criteria = AND(from_='no-reply@euserv.com', subject=order_id_str)
                for msg in mailbox.fetch(criteria, limit=5, reverse=True, mark_seen=False):
                    logger.debug(
                        f"检查候选确认邮件 UID={msg.uid}, 主题={msg.subject}, 收件时间={msg.date_str}"
                    )

                    # 时效性校验：缺失收件时间或早于本次续期提交起点的邮件一律保守跳过
                    msg_date = msg.date
                    if not msg_date:
                        logger.debug(f"候选邮件 UID={msg.uid} 缺少收件时间，跳过")
                        continue

                    msg_date_utc = (
                        msg_date.astimezone(timezone.utc)
                        if msg_date.tzinfo is not None
                        else msg_date.replace(tzinfo=timezone.utc)
                    )
                    if msg_date_utc < cutoff_utc:
                        logger.debug(
                            f"候选邮件 UID={msg.uid} 时间 {msg_date_utc} 早于阈值 {cutoff_utc}，跳过旧邮件"
                        )
                        continue

                    # 提取主题与正文纯文本（若为纯 HTML 邮件则回退使用 BeautifulSoup 解析）
                    subject_text = msg.subject or ""
                    body_text = msg.text or ""
                    if not body_text.strip() and msg.html:
                        body_text = BeautifulSoup(msg.html, "lxml").get_text("\n")

                    # 双重语义校验：必须同时包含目标订单号和续期确认关键词，排除 PIN 或其他通知邮件
                    has_order_id = (order_id_str in subject_text) or (order_id_str in body_text)
                    combined_lower = f"{subject_text}\n{body_text}".lower()
                    is_extension_notice = (
                        "extension of your contract" in combined_lower
                        or "has been extended until" in combined_lower
                        or "verlängerung" in combined_lower
                        or "verlängert bis" in combined_lower
                    )
                    if not (has_order_id and is_extension_notice):
                        logger.debug(
                            f"候选邮件 UID={msg.uid} 未同时匹配订单号与续期语义，跳过"
                        )
                        continue

                    # 提取新合同到期日期（优先英文格式，未命中时使用德语格式兜底）
                    extended_until = ""
                    date_match = re.search(
                        r'extended\s+until\s+(\d{4}-\d{2}-\d{2})',
                        body_text,
                        re.IGNORECASE,
                    )
                    if not date_match:
                        date_match = re.search(
                            r'verlängert\s+bis\s+(?:zum\s+)?(\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4})',
                            body_text,
                            re.IGNORECASE,
                        )
                    if date_match:
                        extended_until = date_match.group(1)

                    if extended_until:
                        logger.info(
                            f"✅ 找到订单 {order_id_str} 的续期确认邮件（合同延期至: {extended_until}）"
                        )
                    else:
                        logger.info(f"✅ 找到订单 {order_id_str} 的续期确认邮件")
                    return True, extended_until

        except Exception as e:
            # 单轮 IMAP 网络波动或认证临时失败不中断重试，最终仍可回退至面板核验
            logger.warning(f"第 {attempt}/{max_retries} 次查询续期确认邮件时出错: {e}")

    logger.warning(
        f"⚠️ 在 {max_retries} 次轮询内未收到订单 {order_id_str} 的 EUserv 续期确认邮件"
    )
    return False, ""


class EUserv:
    """EUserv 操作类"""

    COOKIE_DIR = "cookies"

    def __init__(self, config: AccountConfig):
        self.config = config
        self.session = requests.Session()
        # 若此前已为 support.euserv.com 构建并验证过 AIA 中间证书 bundle，则直接复用
        cached_bundle = _get_cached_aia_ca_bundle("support.euserv.com", 443)
        if cached_bundle:
            self.session.verify = cached_bundle
        self.sess_id: Optional[str] = None
        self.c_id: Optional[str] = None
        os.makedirs(self.COOKIE_DIR, exist_ok=True)
        safe_name = hashlib.md5(config.email.lower().encode('utf-8')).hexdigest()
        # 兼容旧版大小写未归一化的邮箱文件名
        legacy_name = hashlib.md5(config.email.encode('utf-8')).hexdigest()
        legacy_path = os.path.join(self.COOKIE_DIR, f"{legacy_name}.json")
        default_path = os.path.join(self.COOKIE_DIR, f"{safe_name}.json")
        self.cookie_file = legacy_path if (legacy_path != default_path and os.path.exists(legacy_path)) else default_path
        self._has_saved_cookie = False
        self._load_cookies()

    def close(self) -> None:
        """关闭底层 HTTP 连接池"""
        try:
            self.session.close()
        except Exception:
            pass

    def __enter__(self) -> "EUserv":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        """统一封装会话请求，并在服务端漏发中间证书时自动触发 AIA 严格校验补全。

        Args:
            method: HTTP 请求方法（如 `'GET'` / `'POST'`）。
            url: 目标请求 URL。
            **kwargs: 透传给 `requests.Session.request` 的参数；未指定时默认使用 `REQUEST_TIMEOUT`。

        Returns:
            服务器返回的 `requests.Response` 对象。
        """
        kwargs.setdefault("timeout", REQUEST_TIMEOUT)
        try:
            return self.session.request(method, url, **kwargs)
        except requests.exceptions.SSLError as ssl_err:
            parsed = urlparse(url)
            host = parsed.hostname
            port = parsed.port or 443
            if host and self.session.verify is True:
                logger.warning(
                    f"⚠️ 检测到 {host}:{port} SSL 证书校验失败，尝试通过 AIA 自动补全缺失的中间证书..."
                )
                bundle_path = _get_aia_ca_bundle(host, port)
                if bundle_path:
                    # 绑定到整个会话，后续请求均沿用严格校验的补全 CA bundle
                    self.session.verify = bundle_path
                    return self.session.request(method, url, **kwargs)
            raise ssl_err

    def _save_cookies(self) -> None:
        """仅持久化带未来过期时间的长期信任设备 Cookie，使用原子替换写入并限制文件权限。"""
        try:
            now_ts = time.time()
            # 排除 expires 为 None 的会话 Cookie（如 PHPSESSID），避免下次误判为已存在信任设备 Cookie
            cookies = [
                {
                    'name':    c.name,
                    'value':   c.value,
                    'domain':  c.domain or 'support.euserv.com',
                    'path':    c.path or '/',
                    'expires': c.expires,
                    'secure':  bool(c.secure),
                }
                for c in self.session.cookies
                if c.expires is not None and c.expires > now_ts
            ]
            if not cookies:
                logger.debug("当前会话无持久化信任设备 Cookie（仅含临时会话 Cookie），跳过保存")
                return

            tmp_path: Optional[str] = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode='w',
                    dir=self.COOKIE_DIR,
                    prefix='.cookie_',
                    suffix='.tmp',
                    delete=False,
                    encoding='utf-8',
                ) as tmp_file:
                    json.dump(cookies, tmp_file)
                    tmp_path = tmp_file.name
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
                os.replace(tmp_path, self.cookie_file)
                tmp_path = None
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass

            self._has_saved_cookie = True
            logger.info(f"✅ 已保存 {len(cookies)} 个持久化信任设备 Cookie: {self.cookie_file}")
        except Exception as e:
            logger.warning(f"⚠️ 保存 Cookie 失败: {e}")

    def _load_cookies(self) -> None:
        """从文件加载未过期的持久化 Cookie 到 session，兼容旧版 name→value 格式。"""
        if not os.path.exists(self.cookie_file):
            return
        try:
            with open(self.cookie_file, 'r', encoding='utf-8') as f:
                cookies = json.load(f)
            now_ts = time.time()
            loaded_count = 0
            if isinstance(cookies, dict):
                for name, value in cookies.items():
                    self.session.cookies.set(name, value, domain='support.euserv.com')
                    loaded_count += 1
            elif isinstance(cookies, list):
                for c in cookies:
                    expires = c.get('expires')
                    # 严格跳过无过期时间（临时会话）或已过期的 Cookie，防止 _has_saved_cookie 误判导致并发串码
                    if expires is None or expires <= now_ts:
                        continue
                    cookie_obj = requests.cookies.create_cookie(
                        name=c['name'],
                        value=c['value'],
                        domain=c.get('domain') or 'support.euserv.com',
                        path=c.get('path') or '/',
                        expires=expires,
                        secure=bool(c.get('secure', False)),
                    )
                    self.session.cookies.set_cookie(cookie_obj)
                    loaded_count += 1
            if loaded_count > 0:
                self._has_saved_cookie = True
                logger.info(f"🍪 已加载 {loaded_count} 个信任设备 Cookie，有效期内登录将跳过 PIN 验证")
            else:
                logger.debug("本地 Cookie 文件中无有效的持久化信任设备 Cookie")
        except Exception as e:
            logger.warning(f"⚠️ 加载 Cookie 失败: {e}")

    def _perform_login_flow(self, headers: Dict[str, str], url: str, captcha_url: str,
                            pin_trigger_utc: datetime) -> Tuple[requests.Response, BeautifulSoup, str, bool]:
        """执行登录表单、可选验证码及邮件 PIN 验证流程。

        Returns:
            `(最终响应对象, BeautifulSoup 解析树, sess_id, 是否完成过 PIN 验证)`。
            注意：本函数不直接保存 Cookie，由上层 `login()` 在确认登录成功后统一持久化。
        """
        sess = self._request("GET", url, headers=headers)
        sess.raise_for_status()

        sess_id_match = re.search(r'sess_id["\']?\s*[:=]\s*["\']?([a-zA-Z0-9]{30,100})["\']?', sess.text)
        if not sess_id_match:
            sess_id_match = re.search(r'sess_id=([a-zA-Z0-9]{30,100})', sess.text)
        if not sess_id_match:
            raise RuntimeError("无法从登录页提取 sess_id")

        sess_id = sess_id_match.group(1)
        logger.debug(f"获取到 sess_id: {sess_id[:20]}...")

        # 模拟浏览器加载静态资源
        logo_png_url = "https://support.euserv.com/pic/logo_small.png"
        self._request("GET", logo_png_url, headers=headers)

        login_data = {
            'email': self.config.email,
            'password': self.config.password,
            'form_selected_language': 'en',
            'Submit': 'Login',
            'subaction': 'login',
            'sess_id': sess_id
        }

        logger.debug("提交登录表单...")
        response = self._request("POST", url, headers=headers, data=login_data)
        response.raise_for_status()

        if 'Please check email address/customer ID and password' in response.text:
            raise LoginFatalError("用户名或密码错误")
        if 'kc2_login_iplock_cdown' in response.text:
            raise LoginFatalError("密码错误次数过多，账号或 IP 已被锁定，请稍后重试")

        soup = BeautifulSoup(response.text, "lxml")

        # 处理图形验证码
        if 'captcha' in response.text.lower():
            logger.info("⚠️ 需要验证码，正在识别...")
            max_captcha_retries = 10
            for captcha_attempt in range(max_captcha_retries):
                captcha_code = recognize_and_calculate(captcha_url, self.session)
                if not captcha_code:
                    # 无效 OCR 结果直接重新拉取新图片，避免向服务端提交垃圾答案消耗错误计数
                    if captcha_attempt == max_captcha_retries - 1:
                        raise RuntimeError("验证码连续识别失败次数过多")
                    logger.warning(
                        f"验证码识别结果无效（第 {captcha_attempt + 1}/{max_captcha_retries} 次），1.5 秒后重新拉取..."
                    )
                    time.sleep(1.5)
                    continue

                # 验证码通过后会立即触发服务端发送 PIN 邮件，更新触发时间戳
                pin_trigger_utc = datetime.now(timezone.utc) - timedelta(seconds=5)
                captcha_data = {
                    'subaction': 'login',
                    'sess_id': sess_id,
                    'captcha_code': captcha_code
                }
                response = self._request("POST", url, headers=headers, data=captcha_data)
                response.raise_for_status()

                if 'Please check email address/customer ID and password' in response.text:
                    raise LoginFatalError("用户名或密码错误")
                if 'kc2_login_iplock_cdown' in response.text:
                    raise LoginFatalError("密码错误次数过多，账号或 IP 已被锁定，请稍后重试")

                if 'captcha' in response.text.lower():
                    logger.warning(f"❌ 验证码错误（第 {captcha_attempt + 1}/{max_captcha_retries} 次）")
                    if captcha_attempt == max_captcha_retries - 1:
                        raise RuntimeError("验证码连续错误次数过多")
                    time.sleep(3)
                else:
                    soup = BeautifulSoup(response.text, "lxml")
                    logger.info("✅ 验证码验证成功")
                    break

        # 处理邮件 PIN 验证
        pin_verified = False
        if 'PIN that you receive via email' in response.text:
            c_id_input = soup.find("input", {"name": "c_id"})
            if not c_id_input or not c_id_input.get("value"):
                raise RuntimeError("无法从 PIN 验证页面提取 c_id")
            self.c_id = c_id_input["value"]
            logger.info("⚠️ 需要邮件 PIN 验证（首次登录或信任设备 Cookie 已失效），等待 5 秒后开始轮询...")

            mailbox_lock = _get_mailbox_lock(self.config.imap_server, self.config.email_pin)
            with mailbox_lock:
                time.sleep(5)
                pin = get_euserv_pin(
                    self.config.email_pin,
                    self.config.email_password,
                    self.config.imap_server,
                    since_utc=pin_trigger_utc,
                )
            if not pin:
                raise RuntimeError("获取登录 PIN 码失败")

            login_confirm_data = {
                'pin': pin,
                'save_for_auto_login': 'on',
                'sess_id': sess_id,
                'Submit': 'Confirm',
                'subaction': 'login',
                'c_id': self.c_id,
            }
            response = self._request("POST", url, headers=headers, data=login_confirm_data)
            response.raise_for_status()

            # 校验 PIN 提交结果：若仍停留在 PIN 验证提示页或提示 PIN 错误，立即报错且不保存 Cookie
            if (
                'PIN that you receive via email' in response.text
                or ('pin' in response.text.lower() and 'wrong' in response.text.lower())
            ):
                raise RuntimeError("登录 PIN 验证失败")
            pin_verified = True

        return response, soup, sess_id, pin_verified

    def login(self) -> bool:
        """登录 EUserv（支持验证码、邮件 PIN 及登录成功后的信任设备 Cookie 持久化）"""
        masked_email = _mask_email(self.config.email)
        logger.info(f"正在登录账号: {masked_email}")

        headers = {
            'user-agent': USER_AGENT,
            'origin': 'https://www.euserv.com'
        }
        url = "https://support.euserv.com/index.iphp"
        captcha_url = "https://support.euserv.com/securimage_show.php"

        try:
            pin_trigger_utc = datetime.now(timezone.utc) - timedelta(seconds=5)
            # 若尚无有效持久化 Cookie，很可能需要收取登录 PIN，提前按收件箱加锁避免多账号共用同一邮箱时互相串码
            if not self._has_saved_cookie:
                mailbox_lock = _get_mailbox_lock(self.config.imap_server, self.config.email_pin)
                with mailbox_lock:
                    pin_trigger_utc = datetime.now(timezone.utc) - timedelta(seconds=5)
                    response, _, sess_id, pin_verified = self._perform_login_flow(
                        headers, url, captcha_url, pin_trigger_utc
                    )
            else:
                response, _, sess_id, pin_verified = self._perform_login_flow(
                    headers, url, captcha_url, pin_trigger_utc
                )

            success_checks = [
                'Hello' in response.text,
                'Confirm or change your customer data here' in response.text,
                'logout' in response.text.lower() and 'customer' in response.text.lower()
            ]

            if any(success_checks):
                logger.info(f"✅ 账号 {masked_email} 登录成功")
                self.sess_id = sess_id
                # 仅在确认登录成功后才持久化信任设备 Cookie，避免把失效 Cookie 写入缓存
                if pin_verified:
                    self._save_cookies()
                    logger.info("🍪 PIN 验证并登录成功，信任设备 Cookie 已保存，下次登录将跳过 PIN")
                return True

            logger.error(f"❌ 账号 {masked_email} 登录失败（未检测到登录成功标识）")
            return False

        except LoginFatalError as e:
            logger.error(f"❌ 账号 {masked_email} 登录终止: {e}")
            raise
        except Exception as e:
            logger.error(f"❌ 登录过程出现异常: {e}", exc_info=True)
            return False

    def update_info(self) -> bool:
        """按计划日期自动确认并保存用户资料（防止 EUserv 要求定期确认客户信息）"""
        _days_str = os.getenv("UPDATE_INFO_DAYS", "2,22")
        try:
            _update_days = {int(d.strip()) for d in _days_str.split(',') if d.strip().isdigit()}
        except Exception:
            _update_days = {2, 22}
        if not _update_days:
            _update_days = {2, 22}

        current_day = get_berlin_now().day
        if current_day not in _update_days:
            return True  # 非更新日直接跳过

        logger.info("正在确认/更新用户信息...")
        try:
            url = f"https://support.euserv.com/index.iphp?sess_id={self.sess_id}&action=show_customerdata"
            headers = {
                'user-agent': USER_AGENT,
                'host': 'support.euserv.com',
                'referer': f'https://support.euserv.com/index.iphp?sess_id={self.sess_id}&subaction=show_kwk_main'
            }

            response = self._request("GET", url, headers=headers)
            response.raise_for_status()

            soup = BeautifulSoup(response.text, 'lxml')

            def _val(name: str) -> str:
                tag = soup.find('input', {'name': name})
                return tag.get('value', '').strip() if tag else ''

            def _sel(selector: str) -> str:
                opt = soup.select_one(f'{selector} option[selected]')
                return opt.get('value', '') if opt else ''

            def _checkbox(name: str) -> Optional[str]:
                tag = soup.find('input', {'name': name, 'type': 'checkbox'})
                if tag and tag.get('checked') is not None:
                    return tag.get('value', '1')
                return None

            def _vals(name: str) -> List[str]:
                return [t.get('value', '').strip() for t in soup.find_all('input', {'name': name})]

            if not self.c_id:
                self.c_id = _val('c_id')

            c_ustid_text = [t.get('value', '') for t in soup.find_all('input', {'name': 'c_ustid[]'})]
            c_ustid_sel = []
            for s in soup.find_all('select', {'name': 'c_ustid[]'}):
                opt = s.find('option', selected=True)
                c_ustid_sel.append(opt.get('value', '') if opt else '')
            c_ustid_value = c_ustid_text + c_ustid_sel

            up_info_data = {
                'sess_id':                self.sess_id,
                'subaction':              'kc2_customer_data_update',
                'c_id':                   self.c_id,
                'c_fname':                _val('c_fname'),
                'c_lname':                _val('c_lname'),
                'c_org':                  _val('c_org'),
                'c_ustid[]':              c_ustid_value,
                'c_att':                  _sel('#c_att'),
                'c_street':               _val('c_street'),
                'c_streetno':             _val('c_streetno'),
                'c_postal':               _val('c_postal'),
                'c_city':                 _val('c_city'),
                'c_country':              _sel('#c_country'),
                'c_birthday[]':           _vals('c_birthday[]'),
                'c_phone_country_prefix': _val('c_phone_country_prefix'),
                'c_phone[]':              _vals('c_phone[]'),
                'c_phone_password':       _val('c_phone_password'),
                'c_fax_country_prefix':   _val('c_fax_country_prefix'),
                'c_fax[]':                _vals('c_fax[]'),
                'c_website':              _val('c_website'),
                'c_firstcontact':         _sel('#c_firstcontact'),
                'c_forumnick':            _val('c_forumnick'),
                'c_hrno':                 _val('c_hrno'),
                'c_hrcourt':              _val('c_hrcourt'),
                'c_taxid':                _val('c_taxid'),
                'c_identifier':           _val('c_identifier'),
                'c_birthplace':           _val('c_birthplace'),
                'c_country_of_birth':     _sel('#c_country_of_birth'),
            }

            for cb_name in ('c_tac_date', 'c_emailabo_contract', 'c_emailabo_products'):
                cb_val = _checkbox(cb_name)
                if cb_val is not None:
                    up_info_data[cb_name] = cb_val

            logger.info("提交保存用户信息...")
            response = self._request(
                "POST",
                'https://support.euserv.com/index.iphp',
                headers=headers,
                data=up_info_data,
            )
            response.raise_for_status()

            if 'customer data has been changed' in response.text:
                logger.info("✅ 保存用户信息成功")
                return True

            logger.warning(f"⚠️ 保存用户信息未检测到成功提示，响应摘要={response.text[:300]}")
            return False

        except Exception as e:
            logger.error(f"❌ 更新用户信息异常: {e}", exc_info=True)
            return False

    def get_servers(self) -> Optional[Dict[str, Tuple[bool, str]]]:
        """获取服务器列表。会话失效、请求或解析异常时返回 None，确认登录态有效且无机器时返回空字典 {}。"""
        masked_email = _mask_email(self.config.email)
        logger.info(f"正在获取账号 {masked_email} 的服务器列表...")

        if not self.sess_id:
            logger.error("❌ 未登录，无法获取服务器列表")
            return None

        # 显式携带 action=showorders 以稳定切回订单总览页：
        # 执行 choose_order（进入合同详情页）或 show_customerdata 后，服务端会保持当前视图上下文，
        # 仅请求裸 URL index.iphp?sess_id=... 不会渲染订单表格，但无需重新登录即可直接切回。
        url = f"https://support.euserv.com/index.iphp?sess_id={self.sess_id}&action=showorders"
        headers = {'user-agent': USER_AGENT, 'origin': 'https://www.euserv.com'}

        try:
            detail_response = self._request("GET", url, headers=headers)
            detail_response.raise_for_status()

            soup = BeautifulSoup(detail_response.text, 'lxml')
            all_tabs = soup.select('[id^="kc2_order_customer_orders_tab_content_"]')

            # 兜底检测登录态/页面结构：仅在缺失登出标识或存在明确登录表单时视为异常。
            # 注意：已登录的某些子页面内也会包含 input[name="password"]，不可单独据此判定会话失效。
            if not all_tabs:
                has_logout_link = (
                    'action=logout' in detail_response.text
                    or 'logout' in detail_response.text.lower()
                )
                has_login_form = (
                    'subaction" value="login"' in detail_response.text
                    or (
                        soup.find("input", {"name": "email"}) is not None
                        and soup.find("input", {"name": "password"}) is not None
                    )
                )
                if not has_logout_link or has_login_form:
                    page_title = soup.title.get_text(strip=True) if soup.title else ""
                    logger.error(
                        f"❌ 账号 {masked_email} 会话已失效或页面结构异常，无法解析服务器列表 "
                        f"(HTTP={detail_response.status_code}, title={page_title!r}, "
                        f"has_logout={has_logout_link}, has_login_form={has_login_form})"
                    )
                    return None

            servers: Dict[str, Tuple[bool, str]] = {}

            # 使用德国柏林当前日期与 EUserv 续期开放日期对比，避免跨时区凌晨提前误判
            berlin_today = get_berlin_now().date()

            for tab in all_tabs:
                for tr in tab.select('.kc2_order_table.kc2_content_table tr'):
                    server_id_cells = tr.select('.td-z1-sp1-kc')
                    if len(server_id_cells) != 1:
                        continue

                    action_container = tr.select_one('.td-z1-sp2-kc .kc2_order_action_container')
                    if action_container:
                        action_text = action_container.get_text(strip=True)
                    else:
                        action_cells = tr.select('.td-z1-sp2-kc')
                        if not action_cells:
                            continue
                        action_text = action_cells[-1].get_text(strip=True)
                    logger.debug(f"续期信息: {action_text}")

                    can_renew = False
                    can_renew_date = ""

                    if "Contract extension possible from" in action_text:
                        date_match = re.search(r'\b(\d{4}-\d{2}-\d{2})\b', action_text)
                        if date_match:
                            can_renew_date = date_match.group(1)
                            can_renew = berlin_today >= datetime.strptime(can_renew_date, "%Y-%m-%d").date()
                        else:
                            can_renew = False
                    else:
                        # 仅在存在明确的 Extend 按钮或续期动作文案时判定为可续期，避免未知状态盲目发起续期
                        has_extend_btn = tr.select_one('input[value*="Extend"]') is not None
                        if has_extend_btn or 'extend' in action_text.lower() or not action_text:
                            can_renew = True
                        else:
                            can_renew = False
                            logger.warning(f"⚠️ 订单 {server_id_cells[0].get_text(strip=True)} 状态非标准可续期文案: {action_text}")

                    server_id_text = server_id_cells[0].get_text(strip=True)
                    servers[server_id_text] = (can_renew, can_renew_date)

            logger.info(f"✅ 账号 {masked_email} 找到 {len(servers)} 台服务器（柏林当前日期: {berlin_today}）")
            return servers

        except Exception as e:
            logger.error(f"❌ 获取服务器列表失败: {e}", exc_info=True)
            return None

    def renew_server(self, order_id: str) -> bool:
        """续期指定服务器订单"""
        logger.info(f"正在续期服务器 {order_id}...")

        url = "https://support.euserv.com/index.iphp"
        headers = {
            'user-agent': USER_AGENT,
            'Host': 'support.euserv.com',
            'origin': 'https://support.euserv.com',
            'Referer': 'https://support.euserv.com/index.iphp'
        }

        try:
            # 步骤1: 选择订单
            logger.debug("步骤1: 选择订单...")
            data = {
                'Submit': 'Extend contract',
                'sess_id': self.sess_id,
                'ord_no': order_id,
                'subaction': 'choose_order',
                'show_contract_extension': '1',
                'choose_order_subaction': 'show_contract_details'
            }
            resp1 = self._request("POST", url, headers=headers, data=data)
            resp1.raise_for_status()

            # 步骤2 & 步骤3: 对收件箱加锁后触发并读取 PIN，避免多账号/多机器并发串码
            mailbox_lock = _get_mailbox_lock(self.config.imap_server, self.config.email_pin)
            with mailbox_lock:
                pin_trigger_utc = datetime.now(timezone.utc) - timedelta(seconds=5)
                logger.debug("步骤2: 触发发送续期 PIN...")
                data = {
                    'sess_id': self.sess_id,
                    'subaction': 'show_kc2_security_password_dialog',
                    'prefix': 'kc2_customer_contract_details_extend_contract_',
                    'type': '1'
                }
                resp2 = self._request("POST", url, headers=headers, data=data)
                resp2.raise_for_status()

                logger.info("⏳ 等待续期 PIN 邮件送达...（5 秒后开始轮询）")
                time.sleep(5)

                logger.debug("步骤3: 获取 PIN 码...")
                pin = get_euserv_pin(
                    self.config.email_pin,
                    self.config.email_password,
                    self.config.imap_server,
                    since_utc=pin_trigger_utc,
                )

            if not pin:
                logger.error("❌ 获取续期 PIN 码失败")
                return False

            # 步骤4: 验证 PIN 获取 token
            logger.debug("步骤4: 验证 PIN 获取 token...")
            data = {
                'sess_id': self.sess_id,
                'auth': pin,
                'subaction': 'kc2_security_password_get_token',
                'prefix': 'kc2_customer_contract_details_extend_contract_',
                'type': '1',
                'ident': 'kc2_customer_contract_details_extend_contract_' + order_id
            }
            resp3 = self._request("POST", url, headers=headers, data=data)
            resp3.raise_for_status()

            result = json.loads(resp3.text)
            if result.get('rs') != 'success':
                logger.error(f"❌ 获取 token 失败: {result.get('rs', 'unknown')}")
                if 'error' in result:
                    logger.error(f"错误信息: {result['error']}")
                return False

            token = result['token']['value']
            logger.debug(f"✅ 获取到 token: {token[:20]}...")
            time.sleep(2)

            # 步骤4.5: 获取续期确认弹窗
            logger.debug("步骤4.5: 获取续期确认弹窗...")
            data = {
                'sess_id': self.sess_id,
                'subaction': 'kc2_customer_contract_details_get_extend_contract_confirmation_dialog',
                'token': token
            }
            resp4 = self._request("POST", url, headers=headers, data=data)
            resp4.raise_for_status()

            # 步骤5: 提交续期请求（提交前记录 UTC 时间起点并预留 5 秒时钟偏移余量，用于过滤历史确认邮件）
            logger.debug("步骤5: 提交续期请求...")
            extend_submit_utc = datetime.now(timezone.utc) - timedelta(seconds=5)
            data = {
                'sess_id': self.sess_id,
                'ord_id': order_id,
                'subaction': 'kc2_customer_contract_details_extend_contract_term',
                'token': token
            }
            resp5 = self._request("POST", url, headers=headers, data=data)
            resp5.raise_for_status()

            # 检查步骤 5 响应体（若返回 JSON 且包含失败状态或 error 字段则直接判定失败）
            try:
                resp5_json = json.loads(resp5.text)
                if isinstance(resp5_json, dict):
                    if resp5_json.get('rs') not in (None, 'success') or resp5_json.get('error'):
                        logger.error(
                            f"❌ 服务器 {order_id} 续期提交返回业务错误: {resp5_json.get('error') or resp5_json.get('rs')}"
                        )
                        return False
                    if resp5_json.get('rs') == 'success':
                        logger.info(f"📨 服务器 {order_id} 续期提交接口返回成功 (rs=success)")
            except (ValueError, TypeError):
                # 非 JSON 响应记录摘要便于排障，并继续进入步骤 6 执行双重核验
                logger.debug(
                    f"服务器 {order_id} 续期提交返回非 JSON 响应摘要: {resp5.text[:200]!r}"
                )

            # 步骤6: 双阶段核验续期结果
            # 阶段 6A：优先轮询 EUserv 发送的续期成功确认邮件（更直接反映合同已在后端延期）
            logger.info(
                f"⏳ 等待服务器 {order_id} 续期确认邮件送达...（5 秒后开始轮询，最多约 25 秒）"
            )
            time.sleep(5)
            confirmed, extended_until = get_euserv_extension_confirmation(
                self.config.email_pin,
                self.config.email_password,
                self.config.imap_server,
                order_id,
                since_utc=extend_submit_utc,
                max_retries=5,
                retry_interval=5,
            )
            if confirmed:
                if extended_until:
                    logger.info(
                        f"✅ 服务器 {order_id} 已收到续期确认邮件（合同延期至: {extended_until}），续期验证通过"
                    )
                else:
                    logger.info(f"✅ 服务器 {order_id} 已收到续期确认邮件，续期验证通过")
                return True

            # 阶段 6B：在时间窗口内未收到确认邮件时，回退至面板 &action=showorders 订单列表核验
            logger.warning(
                f"⚠️ 服务器 {order_id} 在设定时间窗口内未收到续期确认邮件，回退至面板订单列表核验..."
            )
            servers_after = self.get_servers()
            if servers_after is None:
                logger.warning(f"⚠️ 服务器 {order_id} 第一次复查列表失败，5 秒后重试一次...")
                time.sleep(5)
                servers_after = self.get_servers()

            if servers_after is None or order_id not in servers_after:
                logger.error(f"❌ 服务器 {order_id} 续期后无法重新核验订单状态，按失败处理待人工确认")
                return False

            can_renew_after, new_date = servers_after[order_id]
            if not can_renew_after:
                logger.info(f"✅ 服务器 {order_id} 续期验证通过（新可续期日期: {new_date}）")
                return True
            logger.warning(f"⚠️ 服务器 {order_id} 续期后状态未变化，可能续期未生效（可续期日期: {new_date}）")
            return False

        except json.JSONDecodeError as e:
            logger.error(f"❌ JSON 解析失败: {e}", exc_info=True)
            return False
        except Exception as e:
            logger.error(f"❌ 服务器 {order_id} 续期失败: {e}", exc_info=True)
            return False


def send_bark(title: str, content: str, config: GlobalConfig) -> None:
    """发送 Bark 推送通知（网络异常或 HTTP 5xx 时最多重试 2 次）。"""
    if not config.bark_url:
        logger.debug("未配置 Bark URL，跳过 Bark 通知")
        return

    post_url = config.bark_url.rstrip('/')
    data = {
        "title": title,
        "body": content,
        "sound": "telegraph",
        "group": "EUserv",
        "icon": "https://www.euserv.com/favicon.ico"
    }

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            response = requests.post(post_url, json=data, timeout=20)
            if response.status_code == 200:
                result = response.json()
                if result.get('code') == 200:
                    logger.info("✅ Bark 推送发送成功")
                else:
                    logger.error(f"❌ Bark 推送失败: {result.get('message', '未知错误')}")
                return
            if response.status_code >= 500 and attempt < max_attempts:
                logger.warning(
                    f"⚠️ Bark 推送返回 HTTP {response.status_code}（第 {attempt}/{max_attempts} 次），2 秒后重试..."
                )
                time.sleep(2)
                continue
            logger.error(f"❌ Bark 推送失败: HTTP {response.status_code} - {response.text[:200]}")
            return
        except Exception as e:
            if attempt < max_attempts:
                logger.warning(f"⚠️ Bark 推送异常（第 {attempt}/{max_attempts} 次）: {e}，2 秒后重试...")
                time.sleep(2)
            else:
                logger.error(f"❌ Bark 推送异常（已重试 {max_attempts} 次）: {e}", exc_info=True)


def _split_message_chunks(message: str, max_len: int = TELEGRAM_MAX_LENGTH) -> List[str]:
    """按段落安全切分超长通知消息，避免超过 Telegram 4096 字符上限"""
    if len(message) <= max_len:
        return [message]

    chunks: List[str] = []
    current = ""
    for block in message.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= max_len:
            current = candidate
        else:
            if current:
                chunks.append(current)
            # 单个段落本身超长时按长度硬切分
            while len(block) > max_len:
                chunks.append(block[:max_len])
                block = block[max_len:]
            current = block
    if current:
        chunks.append(current)
    return chunks


def send_telegram(message: str, config: GlobalConfig) -> None:
    """发送 Telegram 通知（支持超长消息自动分段，并在网络异常或 HTTP 5xx 时最多重试 2 次）。"""
    if not config.telegram_bot_token or not config.telegram_chat_id:
        logger.debug("未配置 Telegram，跳过 Telegram 通知")
        return

    url = f"https://api.telegram.org/bot{config.telegram_bot_token}/sendMessage"
    chunks = _split_message_chunks(message)
    max_attempts = 3

    for idx, chunk in enumerate(chunks, start=1):
        data = {
            "chat_id": config.telegram_chat_id,
            "text": chunk,
            "parse_mode": "HTML"
        }
        for attempt in range(1, max_attempts + 1):
            try:
                response = requests.post(url, json=data, timeout=15)
                if response.status_code == 200:
                    suffix = f" ({idx}/{len(chunks)})" if len(chunks) > 1 else ""
                    logger.info(f"✅ Telegram 通知发送成功{suffix}")
                    break
                if response.status_code >= 500 and attempt < max_attempts:
                    logger.warning(
                        f"⚠️ Telegram 通知返回 HTTP {response.status_code}（第 {attempt}/{max_attempts} 次），2 秒后重试..."
                    )
                    time.sleep(2)
                    continue
                logger.error(f"❌ Telegram 通知失败: HTTP {response.status_code} - {response.text[:200]}")
                break
            except Exception as e:
                if attempt < max_attempts:
                    logger.warning(f"⚠️ Telegram 通知异常（第 {attempt}/{max_attempts} 次）: {e}，2 秒后重试...")
                    time.sleep(2)
                else:
                    logger.error(f"❌ Telegram 通知异常（已重试 {max_attempts} 次）: {e}", exc_info=True)


def send_notification(title: str, message: str, config: GlobalConfig) -> None:
    """统一发送通知（支持 Telegram 和 Bark）"""
    send_telegram(message, config)
    plain_message = html.unescape(re.sub(r'<[^>]+>', '', message))
    send_bark(title, plain_message, config)


def process_account(account_config: AccountConfig, global_config: GlobalConfig) -> Dict:
    """处理单个账号的登录、资料确认与服务器续期任务"""
    result = {
        'email': account_config.email,
        'success': False,
        'servers': {},
        'renew_results': [],
        'has_renew_failure': False,
        'error': None,
        'error_type': None,   # 'login' | 'get_servers' | 'no_servers' | 'exception'
    }

    euserv: Optional[EUserv] = None
    masked_email = _mask_email(account_config.email)
    try:
        # 登录重试：每次失败重建全新的 EUserv(Session) 实例并使用指数退避（5s -> 10s -> 20s -> 30s）；
        # 遇到密码错误或账号锁定等致命错误立即熔断停止重试。
        login_success = False
        last_login_error = "登录失败"

        for attempt in range(global_config.max_login_retries):
            if euserv is not None:
                euserv.close()
            if attempt > 0:
                delay = min(5 * (2 ** (attempt - 1)), 30)
                logger.info(
                    f"账号 {masked_email} 第 {attempt + 1}/{global_config.max_login_retries} 次登录尝试"
                    f"（等待 {delay} 秒）..."
                )
                time.sleep(delay)

            euserv = EUserv(account_config)
            try:
                if euserv.login():
                    login_success = True
                    break
            except LoginFatalError as fatal_err:
                last_login_error = str(fatal_err)
                break

        if not login_success or euserv is None:
            result['error'] = last_login_error
            result['error_type'] = 'login'
            return result

        # 更新用户信息（不影响续期主流程）
        if not euserv.update_info():
            logger.warning(f"⚠️ 账号 {masked_email} 更新用户信息失败，续期流程继续")

        # 获取服务器列表（区分接口异常 None 与无机器 {}）
        servers = euserv.get_servers()
        if servers is None:
            result['error'] = "获取服务器列表请求失败"
            result['error_type'] = 'get_servers'
            result['success'] = False
            return result

        result['servers'] = servers
        if not servers:
            result['error'] = "账号下未找到任何服务器"
            result['error_type'] = 'no_servers'
            result['success'] = True
            return result

        # 检查并续期
        for order_id, (can_renew, can_renew_date) in servers.items():
            logger.info(f"检查服务器: {order_id}")
            if can_renew:
                logger.info(f"⏰ 服务器 {order_id} 已到达可续期时间，开始续期...")
                if euserv.renew_server(order_id):
                    result['renew_results'].append({
                        'order_id': order_id,
                        'success': True,
                        'message': f"✅ 服务器 {order_id} 续期成功"
                    })
                else:
                    result['has_renew_failure'] = True
                    result['renew_results'].append({
                        'order_id': order_id,
                        'success': False,
                        'message': f"❌ 服务器 {order_id} 续期失败"
                    })
            else:
                logger.info(f"✓ 服务器 {order_id} 暂不需要续期（可续期日期: {can_renew_date}）")

        result['success'] = True

    except Exception as e:
        logger.error(f"处理账号 {masked_email} 时发生异常: {e}", exc_info=True)
        result['error'] = str(e)
        result['error_type'] = 'exception'
    finally:
        if euserv is not None:
            euserv.close()

    return result


def main() -> None:
    """主函数"""
    global_config = load_global_config()
    accounts = load_accounts_from_env()

    logger.info("=" * 60)
    logger.info("EUserv 多账号自动续期脚本（多线程版本）")
    logger.info(f"北京时间: {get_beijing_now().strftime('%Y-%m-%d %H:%M:%S (UTC+8)')}")
    logger.info(f"柏林时间: {get_berlin_now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info(f"有效账号数: {len(accounts)}")
    logger.info(f"最大并发线程: {global_config.max_workers}")
    logger.info("=" * 60)

    if not accounts:
        logger.error("❌ 未配置任何有效账号（请检查 EUSERV_EMAIL 与 EUSERV_PASSWORD）")
        sys.exit(1)

    all_results: List[Dict] = []
    worker_count = min(global_config.max_workers, len(accounts))
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        future_to_account = {
            executor.submit(process_account, account, global_config): account
            for account in accounts
        }

        for future in as_completed(future_to_account):
            account = future_to_account[future]
            try:
                all_results.append(future.result())
            except Exception as e:
                logger.error(f"处理账号 {_mask_email(account.email)} 时发生未预期的异常: {e}", exc_info=True)
                all_results.append({
                    'email': account.email,
                    'success': False,
                    'error': f"未预期的异常: {e}",
                    'error_type': 'exception',
                })

    # 生成汇总报告 & 按需通知
    logger.info("\n" + "=" * 60)
    logger.info("处理结果汇总")
    logger.info("=" * 60)

    notify_parts: List[str] = []
    time_str = get_beijing_now().strftime('%Y-%m-%d %H:%M:%S (UTC+8)')

    for result in all_results:
        email = result['email']
        safe_email = html.escape(str(email))
        logger.info(f"\n账号: {_mask_email(email)}")

        if not result['success']:
            error_type = result.get('error_type', 'exception')
            error_msg = result.get('error', '未知错误')
            safe_error = html.escape(str(error_msg))
            logger.error(f"  ❌ 处理失败: {error_msg}")

            if error_type == 'login':
                notify_parts.append(f"<b>📧 {safe_email}</b>\n  ❌ 登录处理失败: {safe_error}")
            elif error_type == 'get_servers':
                notify_parts.append(f"<b>📧 {safe_email}</b>\n  ❌ 获取服务器列表失败: {safe_error}")
            else:
                notify_parts.append(f"<b>📧 {safe_email}</b>\n  ❌ 处理异常: {safe_error}")
            continue

        servers = result.get('servers', {})
        logger.info(f"  服务器数量: {len(servers)}")

        if result.get('error_type') == 'no_servers':
            error_msg = result.get('error', '未找到任何服务器')
            logger.warning(f"  ⚠️ {error_msg}")
            notify_parts.append(f"<b>📧 {safe_email}</b>\n  ⚠️ {html.escape(str(error_msg))}")
            continue

        renew_results = result.get('renew_results', [])
        if renew_results:
            logger.info(f"  续期操作: {len(renew_results)} 个")
            renew_lines = []
            for rr in renew_results:
                logger.info(f"    {rr['message']}")
                renew_lines.append(f"  {html.escape(str(rr['message']))}")
            notify_parts.append(f"<b>📧 {safe_email}</b>\n" + "\n".join(renew_lines))
        else:
            logger.info("  ✓ 所有服务器均无需续期")
            for order_id, (_, can_renew_date) in servers.items():
                if can_renew_date:
                    logger.info(f"    订单 {order_id}: 可续期日期 {can_renew_date}")

    if notify_parts:
        header = f"<b>🔄 EUserv 续期通知</b>\n时间: {time_str}\n"
        message = header + "\n\n".join(notify_parts)
        send_notification("EUserv 续期通知", message, global_config)
    else:
        logger.info("✅ 本次无续期或异常事件，无需发送通知")

    logger.info("\n" + "=" * 60)
    logger.info("执行完成")
    logger.info("=" * 60)

    has_any_error = any(
        (not r.get('success')) or r.get('has_renew_failure')
        for r in all_results
    )
    sys.exit(1 if has_any_error else 0)


if __name__ == "__main__":
    main()
