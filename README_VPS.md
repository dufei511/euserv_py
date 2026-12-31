# 🖥️ VPS 部署指南

本项目支持在 VPS 上通过一键脚本快速部署，内置 **Docker 容器模式** 与 **Python 本地模式（独立 `.venv` 虚拟环境）**，安装后可随时自由切换。针对配置较低的机器（如 512MB~1GB 内存），推荐使用 **Python 本地模式** 以节省资源。

---

## 📋 环境要求

* **权限与组件**：需要 `root` 权限、`systemd` 与 `curl`。
* **系统兼容性**：
  * **Python 本地模式**：依赖统一隔离在 `/opt/euserv_renew/.venv` 中，不会污染系统全局 Python 环境；自动安装 Python 3.12 面向 **Debian / Ubuntu** 系，其他发行版推荐选择 **Docker 模式**（或手动安装 Python 3.10~3.12）。
  * **Docker 容器模式**：通用兼容主流 Linux 发行版（脚本会自动检测并安装 Docker / Docker Compose）。

---

## 🛠️ 一键部署

使用 `curl` 下载并安装（推荐，大部分系统预装）：

```bash
curl -fsSL https://raw.githubusercontent.com/dufei511/euserv_py/main/install.sh -o euserv_install.sh
chmod +x euserv_install.sh
./euserv_install.sh install
```

或使用 `wget` 下载：

```bash
wget https://raw.githubusercontent.com/dufei511/euserv_py/main/install.sh -O euserv_install.sh
chmod +x euserv_install.sh
./euserv_install.sh install
```

---

## 🎛️ 日常管理

安装完成后，在终端任意位置输入快捷命令 `dj`（或 `./euserv_install.sh menu`）即可打开交互式管理面板，支持：

* 查看定时服务状态与下次执行时间
* 查看实时日志 / 立即触发执行续期（实时滚动输出日志并提示退出码）
* 增删改任意数量的 EUserv 账号（支持自定义 IMAP 服务器；删除账号时自动清理对应 Cookie 缓存）
* 修改 Telegram / Bark 推送配置与高级运行参数（`MAX_WORKERS`、`MAX_LOGIN_RETRIES`、`UPDATE_INFO_DAYS`）
* 修改每日执行时间（优先显式按 **北京时间 `Asia/Shanghai`** 执行，并自动在设定小时后 `0~15 分钟` 内随机错峰；老版 systemd 自动降级并提示宿主机时区）
* 一键在线更新续期主脚本与管理面板自身（自动保留最近 3 份主脚本备份）
* 在 Docker 容器模式与本地 Python 模式之间无损切换

---

## 📁 目录结构与常用运维命令

| 路径 | 说明 |
| :--- | :--- |
| `/opt/euserv_renew/euser_renew.py` | 续期主脚本（更新时自动生成 `.bak.*` 备份，最多保留 3 份） |
| `/opt/euserv_renew/config.env` | 账号与参数配置文件（权限 `600`，双引号转义格式，免疫特殊字符） |
| `/opt/euserv_renew/cookies/` | 信任设备 Cookie 缓存目录 |
| `/opt/euserv_renew/.venv/` | 本地 Python 模式独立虚拟环境 |
| `/usr/local/bin/dj` | 快捷管理命令软链接（指向 `/opt/euserv_renew/manage.sh`） |

常用排查命令：

```bash
# 查看最近 100 条运行日志
journalctl -u euserv-renew.service -n 100 --no-pager

# 查看定时器下次执行时间
systemctl list-timers euserv-renew.timer --no-pager

# 卸载服务与所有本地配置
dj   # 选择 9（卸载服务）
```
