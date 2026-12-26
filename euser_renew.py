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
from urllib.parse import urlparse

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

from dotenv import load_dotenv

if os.path.exists('dev.env'):
    load_dotenv('dev.env')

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
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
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
            with requests.get(ca_url, timeout=REQUEST_TIMEOUT, stream=True) as resp:
                if resp.status_code != 200:
                    logger.warning(f"⚠️ 下载 AIA 中间证书失败: {ca_url} (HTTP {resp.status_code})")
                    continue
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
                    logger.warning(f"⚠️ AIA 证书响应超过大小上限 ({AIA_MAX_CERT_BYTES} bytes)，已跳过: {ca_url}")
                    continue
                raw_bytes = b"".join(chunks)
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
    动态从环境变量加载账号，支持任意数量。
    第 1 个账号：EUSERV_EMAIL / EUSERV_PASSWORD / EMAIL_PIN / EMAIL_PASS / IMAP_SERVER
    第 N 个账号：EUSERV_EMAILN / EUSERV_PASSWORDN / EMAIL_PINN / EMAIL_PASSN / IMAP_SERVERN（N >= 2）
    只要 EUSERV_EMAIL 存在即继续读取，遇到第一个空缺则停止。
    """
    accounts: List[AccountConfig] = []
    i = 1
    while True:
        suffix = "" if i == 1 else str(i)
        email = os.getenv(f"EUSERV_EMAIL{suffix}")
        if not email or not email.strip():
            break
        password = os.getenv(f"EUSERV_PASSWORD{suffix}")
        if not password or not password.strip():
            logger.warning(f"⚠️ 账号 #{i} ({email.strip()}) 未配置 EUSERV_PASSWORD{suffix}，已跳过该账号")
            i += 1
            continue
        accounts.append(AccountConfig(
            email=email,
            password=password,
            email_pin=os.getenv(f"EMAIL_PIN{suffix}", ""),
            email_password=os.getenv(f"EMAIL_PASS{suffix}", ""),
            imap_server=os.getenv(f"IMAP_SERVER{suffix}", ""),
        ))
        i += 1
    return accounts


GLOBAL_CONFIG = load_global_config()
ACCOUNTS = load_accounts_from_env()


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


def recognize_and_calculate(captcha_image_url: str, session: requests.Session) -> Optional[str]:
    """识别并计算验证码（线程安全）"""

    def aggressive_digit_convert(text: str) -> str:
        """激进的数字转换：尽可能把所有字符转为数字"""
        result = []
        for char in text:
            if char.isdigit():
                result.append(char)
            elif char in _DIGIT_CORRECTIONS:
                result.append(_DIGIT_CORRECTIONS[char])
            elif char.upper() in _DIGIT_CORRECTIONS:
                result.append(_DIGIT_CORRECTIONS[char.upper()])
            else:
                result.append(char)
        return ''.join(result)

    logger.info("正在处理验证码...")
    try:
        logger.debug("尝试自动识别验证码...")
        response = session.get(captcha_image_url, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        img = Image.open(io.BytesIO(response.content)).convert('RGB')

        # 颜色过滤 + 二值化 + 去边框（优先使用 numpy 向量化一步处理）
        border = 10
        threshold = 200
        try:
            import numpy as np
            arr = np.array(img, dtype=np.uint8)
            # 保留橙色文字 (R>200, 100<G<220, B<80)，其余噪点置白
            fg_mask = (arr[:, :, 0] > 200) & (arr[:, :, 1] > 100) & (arr[:, :, 1] < 220) & (arr[:, :, 2] < 80)
            # 橙色文字灰度值 < 200，二值化后前景为 0（黑），背景为 255（白）
            gray = np.where(fg_mask, 0, 255).astype(np.uint8)
            # 去除四周 10px 边框
            gray[:border, :] = 255
            gray[-border:, :] = 255
            gray[:, :border] = 255
            gray[:, -border:] = 255
            img = Image.fromarray(gray, mode='L').point(lambda x: 0 if x < threshold else 255, '1')
        except ImportError:
            # numpy 不可用时回退到逐像素处理
            pixels = img.load()
            width, height = img.size
            for x in range(width):
                for y in range(height):
                    r, g, b = pixels[x, y]
                    if not (r > 200 and 100 < g < 220 and b < 80):
                        pixels[x, y] = (255, 255, 255)
            img = img.convert('L').point(lambda x: 0 if x < threshold else 255, '1')
            pixels = img.load()
            for x in range(width):
                for y in range(height):
                    if x < border or x >= width - border or y < border or y >= height - border:
                        pixels[x, y] = 255

        output = io.BytesIO()
        img.save(output, format='PNG')
        processed_bytes = output.getvalue()

        # OCR 识别（懒加载 + 加锁保证线程安全）
        ocr_engine = _get_ocr()
        with _ocr_lock:
            text = ocr_engine.classification(processed_bytes, png_fix=True).strip()

        logger.debug(f"OCR 原始识别: {text}")

        # 预处理：去除空格
        raw_text = text.strip().replace(' ', '')
        text_len = len(raw_text)

        logger.info(f"验证码长度: {text_len}, 内容: {raw_text}")

        # ===== 情况1：长度 >= 6，按纯字母数字验证码处理 =====
        if text_len >= 6:
            logger.info(f"检测到 >= 6 位验证码，按纯字母数字处理: {raw_text}")
            return raw_text.upper()  # 统一大写返回

        # ===== 情况2：长度 < 6，按运算验证码处理 =====
        logger.info(f"检测到 < 6 位验证码，按运算验证码处理: {raw_text}")

        # 尝试多种解析策略
        # 策略1：标准3位格式 (数字 运算符 数字)
        if text_len == 3:
            left_char, mid_char, right_char = raw_text[0], raw_text[1], raw_text[2]

            # 左右转数字，中间转运算符
            left_corrected = _DIGIT_CORRECTIONS.get(left_char, left_char)
            right_corrected = _DIGIT_CORRECTIONS.get(right_char, right_char)
            op_char = _OPERATOR_CORRECTIONS.get(mid_char, mid_char)

            logger.debug(f"3位纠正: '{left_char}'→'{left_corrected}' '{mid_char}'→'{op_char}' '{right_char}'→'{right_corrected}'")

            if left_corrected.isdigit() and right_corrected.isdigit():
                result = calculate_operation(int(left_corrected), op_char, int(right_corrected), raw_text)
                if result is not None:
                    return result

        # 策略2：正则匹配运算表达式（支持多位数）
        corrected_text = raw_text
        for old, new in _DIGIT_CORRECTIONS.items():
            corrected_text = corrected_text.replace(old, new)

        pattern = r'^(\d+)([+\-×*/÷:xX])(\d+)$'
        match = re.match(pattern, corrected_text)

        if match:
            left_str, op, right_str = match.groups()
            op = _OPERATOR_CORRECTIONS.get(op, op)

            left = int(left_str)
            right = int(right_str)

            logger.debug(f"正则匹配成功: {left} {op} {right}")
            result = calculate_operation(left, op, right, raw_text)
            if result is not None:
                return result

        # 策略3：激进纠正 - 强制把所有非数字转为数字，再尝试解析
        logger.warning("常规解析失败，尝试激进纠正...")
        aggressive_text = aggressive_digit_convert(raw_text)
        logger.debug(f"激进纠正结果: {raw_text} → {aggressive_text}")

        if aggressive_text.isdigit() and len(aggressive_text) >= 3:
            if len(aggressive_text) == 3:
                left = int(aggressive_text[0])
                right = int(aggressive_text[2])
                for op in ['+', '-', '×', '/']:
                    result = calculate_operation(left, op, right, raw_text, silent=True)
                    if result is not None and 0 <= int(result) <= 20:
                        logger.info(f"激进推断成功: {left} {op} {right} = {result}")
                        return result

        # 策略4：移除所有非数字非运算符字符后解析
        if not aggressive_text.isdigit():
            logger.warning(f"包含无法转换的字符: {aggressive_text}")
            cleaned = re.sub(r'[^0-9+\-×*/÷]', '', corrected_text)
            match = re.match(r'^(\d+)([+\-×*/÷])(\d+)$', cleaned)
            if match:
                left_str, op, right_str = match.groups()
                result = calculate_operation(int(left_str), op, int(right_str), raw_text)
                if result is not None:
                    logger.info(f"清理后解析成功: {cleaned}")
                    return result

        logger.warning(f"所有解析策略均失败，返回原始文本: {raw_text}")
        return raw_text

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
            logger.info(f"正在从邮箱 {email} 获取 PIN 码（第 {attempt}/{max_retries} 次）...")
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

    def _save_cookies(self) -> None:
        """将当前 session 的持久化 Cookie 保存到文件（保留完整属性并限制文件权限）"""
        try:
            now_ts = time.time()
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
                if c.expires is None or c.expires > now_ts
            ]
            with open(self.cookie_file, 'w', encoding='utf-8') as f:
                json.dump(cookies, f)
            try:
                os.chmod(self.cookie_file, 0o600)
            except OSError:
                pass
            self._has_saved_cookie = True
            logger.info(f"✅ 信任设备 Cookie 已保存: {self.cookie_file}")
        except Exception as e:
            logger.warning(f"⚠️ 保存 Cookie 失败: {e}")

    def _load_cookies(self) -> None:
        """从文件加载未过期的 Cookie 到 session，兼容旧版 name→value 格式"""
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
                    if expires is not None and expires <= now_ts:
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
        except Exception as e:
            logger.warning(f"⚠️ 加载 Cookie 失败: {e}")

    def _perform_login_flow(self, headers: Dict[str, str], url: str, captcha_url: str,
                            pin_trigger_utc: datetime) -> Tuple[requests.Response, BeautifulSoup, str]:
        """执行登录表单及可选验证码提交流程，返回最终响应、解析树和 sess_id"""
        try:
            sess = self.session.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
        except requests.exceptions.SSLError as ssl_err:
            # 当服务端漏发中间证书导致 TLS 校验失败时，尝试通过 AIA 自动补全中间证书并保持严格校验
            parsed = urlparse(url)
            host = parsed.hostname
            port = parsed.port or 443
            if host and self.session.verify is True:
                logger.warning(
                    f"⚠️ 检测到 {host}:{port} SSL 证书校验失败，尝试通过 AIA 自动补全缺失的中间证书..."
                )
                bundle_path = _get_aia_ca_bundle(host, port)
                if bundle_path:
                    # 应用到整个会话，后续登录、验证码、PIN、资料更新及续期请求均沿用该严格校验 CA bundle
                    self.session.verify = bundle_path
                    sess = self.session.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
                else:
                    raise ssl_err
            else:
                raise ssl_err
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
        self.session.get(logo_png_url, headers=headers, timeout=REQUEST_TIMEOUT)

        login_data = {
            'email': self.config.email,
            'password': self.config.password,
            'form_selected_language': 'en',
            'Submit': 'Login',
            'subaction': 'login',
            'sess_id': sess_id
        }

        logger.debug("提交登录表单...")
        response = self.session.post(url, headers=headers, data=login_data, timeout=REQUEST_TIMEOUT)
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
                if captcha_attempt > 0:
                    logger.warning(f"验证码未通过，第 {captcha_attempt + 1}/{max_captcha_retries} 次重试...")
                    time.sleep(3)

                captcha_code = recognize_and_calculate(captcha_url, self.session)
                if not captcha_code:
                    raise RuntimeError("验证码识别返回空结果")

                # 验证码通过后会立即触发服务端发送 PIN 邮件，更新触发时间戳
                pin_trigger_utc = datetime.now(timezone.utc) - timedelta(seconds=5)
                captcha_data = {
                    'subaction': 'login',
                    'sess_id': sess_id,
                    'captcha_code': captcha_code
                }
                response = self.session.post(url, headers=headers, data=captcha_data, timeout=REQUEST_TIMEOUT)
                response.raise_for_status()

                if 'Please check email address/customer ID and password' in response.text:
                    raise LoginFatalError("用户名或密码错误")
                if 'kc2_login_iplock_cdown' in response.text:
                    raise LoginFatalError("密码错误次数过多，账号或 IP 已被锁定，请稍后重试")

                if 'captcha' in response.text.lower():
                    logger.warning(f"❌ 验证码错误（第 {captcha_attempt + 1} 次）")
                    if captcha_attempt == max_captcha_retries - 1:
                        raise RuntimeError("验证码连续错误次数过多")
                else:
                    soup = BeautifulSoup(response.text, "lxml")
                    logger.info("✅ 验证码验证成功")
                    break

        # 处理邮件 PIN 验证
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
            response = self.session.post(url, headers=headers, data=login_confirm_data, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()

            # PIN 验证成功后保存信任设备 Cookie
            self._save_cookies()
            logger.info("🍪 PIN 验证完成，信任设备 Cookie 已保存，下次登录将跳过 PIN")

        return response, soup, sess_id

    def login(self) -> bool:
        """登录 EUserv（支持验证码、邮件 PIN 及信任设备 Cookie 持久化）"""
        logger.info(f"正在登录账号: {self.config.email}")

        headers = {
            'user-agent': USER_AGENT,
            'origin': 'https://www.euserv.com'
        }
        url = "https://support.euserv.com/index.iphp"
        captcha_url = "https://support.euserv.com/securimage_show.php"

        try:
            pin_trigger_utc = datetime.now(timezone.utc) - timedelta(seconds=5)
            # 若尚无本地 Cookie，很可能需要收取登录 PIN，提前按收件箱加锁避免多账号共用同一邮箱时互相串码
            if not self._has_saved_cookie:
                mailbox_lock = _get_mailbox_lock(self.config.imap_server, self.config.email_pin)
                with mailbox_lock:
                    pin_trigger_utc = datetime.now(timezone.utc) - timedelta(seconds=5)
                    response, _, sess_id = self._perform_login_flow(headers, url, captcha_url, pin_trigger_utc)
            else:
                response, _, sess_id = self._perform_login_flow(headers, url, captcha_url, pin_trigger_utc)

            success_checks = [
                'Hello' in response.text,
                'Confirm or change your customer data here' in response.text,
                'logout' in response.text.lower() and 'customer' in response.text.lower()
            ]

            if any(success_checks):
                logger.info(f"✅ 账号 {self.config.email} 登录成功")
                self.sess_id = sess_id
                return True

            logger.error(f"❌ 账号 {self.config.email} 登录失败（未检测到登录成功标识）")
            return False

        except LoginFatalError as e:
            logger.error(f"❌ 账号 {self.config.email} 登录终止: {e}")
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

            response = self.session.get(url=url, headers=headers, timeout=REQUEST_TIMEOUT)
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
            response = self.session.post(
                url='https://support.euserv.com/index.iphp',
                headers=headers,
                data=up_info_data,
                timeout=REQUEST_TIMEOUT,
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
        """获取服务器列表。请求或解析异常时返回 None，正常无机器时返回空字典 {}"""
        logger.info(f"正在获取账号 {self.config.email} 的服务器列表...")

        if not self.sess_id:
            logger.error("❌ 未登录，无法获取服务器列表")
            return None

        url = f"https://support.euserv.com/index.iphp?sess_id={self.sess_id}"
        headers = {'user-agent': USER_AGENT, 'origin': 'https://www.euserv.com'}

        try:
            detail_response = self.session.get(url=url, headers=headers, timeout=REQUEST_TIMEOUT)
            detail_response.raise_for_status()

            soup = BeautifulSoup(detail_response.text, 'lxml')
            servers: Dict[str, Tuple[bool, str]] = {}

            # 使用德国柏林当前日期与 EUserv 续期开放日期对比，避免跨时区凌晨提前误判
            berlin_today = get_berlin_now().date()

            all_tabs = soup.select('[id^="kc2_order_customer_orders_tab_content_"]')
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

                    can_renew = True
                    can_renew_date = ""

                    if "Contract extension possible from" in action_text:
                        date_match = re.search(r'\b(\d{4}-\d{2}-\d{2})\b', action_text)
                        if date_match:
                            can_renew_date = date_match.group(1)
                            can_renew = berlin_today >= datetime.strptime(can_renew_date, "%Y-%m-%d").date()
                        else:
                            can_renew = False

                    server_id_text = server_id_cells[0].get_text(strip=True)
                    servers[server_id_text] = (can_renew, can_renew_date)

            logger.info(f"✅ 账号 {self.config.email} 找到 {len(servers)} 台服务器（柏林当前日期: {berlin_today}）")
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
            resp1 = self.session.post(url, headers=headers, data=data, timeout=REQUEST_TIMEOUT)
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
                resp2 = self.session.post(url, headers=headers, data=data, timeout=REQUEST_TIMEOUT)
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
            resp3 = self.session.post(url, headers=headers, data=data, timeout=REQUEST_TIMEOUT)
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
            resp4 = self.session.post(url, headers=headers, data=data, timeout=REQUEST_TIMEOUT)
            resp4.raise_for_status()

            # 步骤5: 提交续期请求
            logger.debug("步骤5: 提交续期请求...")
            data = {
                'sess_id': self.sess_id,
                'ord_id': order_id,
                'subaction': 'kc2_customer_contract_details_extend_contract_term',
                'token': token
            }
            resp5 = self.session.post(url, headers=headers, data=data, timeout=REQUEST_TIMEOUT)
            resp5.raise_for_status()

            # 步骤6: 验证续期结果
            logger.debug("步骤6: 等待 10 秒后复查续期结果...")
            time.sleep(10)
            servers_after = self.get_servers()
            if servers_after is not None and order_id in servers_after:
                can_renew_after, new_date = servers_after[order_id]
                if not can_renew_after:
                    logger.info(f"✅ 服务器 {order_id} 续期验证通过（新可续期日期: {new_date}）")
                    return True
                logger.warning(f"⚠️ 服务器 {order_id} 续期后状态未变化，可能续期未生效（可续期日期: {new_date}）")
                return False

            logger.warning(f"⚠️ 服务器 {order_id} 续期后无法重新核验列表，但续期请求未报错，视为成功")
            return True

        except json.JSONDecodeError as e:
            logger.error(f"❌ JSON 解析失败: {e}", exc_info=True)
            return False
        except Exception as e:
            logger.error(f"❌ 服务器 {order_id} 续期失败: {e}", exc_info=True)
            return False


def send_bark(title: str, content: str, config: GlobalConfig) -> None:
    """发送 Bark 推送通知"""
    if not config.bark_url:
        logger.debug("未配置 Bark URL，跳过 Bark 通知")
        return

    try:
        post_url = config.bark_url.rstrip('/')
        data = {
            "title": title,
            "body": content,
            "sound": "telegraph",
            "group": "EUserv",
            "icon": "https://www.euserv.com/favicon.ico"
        }

        response = requests.post(post_url, json=data, timeout=20)
        if response.status_code == 200:
            result = response.json()
            if result.get('code') == 200:
                logger.info("✅ Bark 推送发送成功")
            else:
                logger.error(f"❌ Bark 推送失败: {result.get('message', '未知错误')}")
        else:
            logger.error(f"❌ Bark 推送失败: HTTP {response.status_code} - {response.text[:200]}")

    except Exception as e:
        logger.error(f"❌ Bark 推送异常: {e}", exc_info=True)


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
    """发送 Telegram 通知（支持超长消息自动分段发送）"""
    if not config.telegram_bot_token or not config.telegram_chat_id:
        logger.debug("未配置 Telegram，跳过 Telegram 通知")
        return

    url = f"https://api.telegram.org/bot{config.telegram_bot_token}/sendMessage"
    chunks = _split_message_chunks(message)

    for idx, chunk in enumerate(chunks, start=1):
        data = {
            "chat_id": config.telegram_chat_id,
            "text": chunk,
            "parse_mode": "HTML"
        }
        try:
            response = requests.post(url, json=data, timeout=15)
            if response.status_code == 200:
                suffix = f" ({idx}/{len(chunks)})" if len(chunks) > 1 else ""
                logger.info(f"✅ Telegram 通知发送成功{suffix}")
            else:
                logger.error(f"❌ Telegram 通知失败: HTTP {response.status_code} - {response.text[:200]}")
        except Exception as e:
            logger.error(f"❌ Telegram 通知异常: {e}", exc_info=True)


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
    try:
        # 登录重试：每次失败重建全新的 EUserv(Session) 实例，避免脏会话干扰；遇到密码错误或锁定立即停止重试
        login_success = False
        last_login_error = "登录失败"

        for attempt in range(global_config.max_login_retries):
            if euserv is not None:
                euserv.close()
            if attempt > 0:
                logger.info(f"账号 {account_config.email} 第 {attempt + 1}/{global_config.max_login_retries} 次登录尝试...")
                time.sleep(5)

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
            logger.warning(f"⚠️ 账号 {account_config.email} 更新用户信息失败，续期流程继续")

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
        logger.error(f"处理账号 {account_config.email} 时发生异常: {e}", exc_info=True)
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
    logger.info(f"本地时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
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
                logger.error(f"处理账号 {account.email} 时发生未预期的异常: {e}", exc_info=True)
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
    time_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    for result in all_results:
        email = result['email']
        safe_email = html.escape(str(email))
        logger.info(f"\n账号: {email}")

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
