# 🖥️ VPS 部署指南

本项目支持在 VPS 上通过一键脚本快速部署，内置 **Docker 容器模式** 与 **Python 本地模式**，安装后可随时自由切换。针对配置较低的机器（如 512MB~1GB 内存），推荐使用 **Python 本地模式** 以节省资源。

---

## 🛠️ 一键部署

使用以下命令进行安装（需 `root` 权限）：

```bash
wget https://raw.githubusercontent.com/dufei511/euserv_py/main/install.sh -O euserv_install.sh
chmod +x euserv_install.sh
./euserv_install.sh install
```

---

## 📋 日常管理

安装完成后，在终端任意位置输入快捷命令 `dj`（或 `./euserv_install.sh menu`）即可打开交互式管理面板，支持：

* 查看定时服务状态与下次执行时间
* 查看实时日志 / 立即触发执行续期（实时滚动输出日志）
* 增删改任意数量的 EUserv 账号、自定义 IMAP 服务器及 Telegram / Bark 推送配置
* 一键在线更新续期主脚本与管理面板自身
* 在 Docker 容器模式与本地 Python 模式之间无损切换
