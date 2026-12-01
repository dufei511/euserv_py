#!/bin/bash

# EUserv 自动续期一键部署与管理脚本 V2.3
# 支持 Docker 和本地 Python 两种运行模式，可自由切换
# 支持任意数量多账号配置（与 euser_renew.py 环境变量完全兼容）
# 安装与日常管理（dj 命令）共用同一套核心逻辑，避免双份代码分叉

# 颜色定义
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

# 路径与常量定义
INSTALL_DIR="/opt/euserv_renew"
CONFIG_FILE="${INSTALL_DIR}/config.env"
SERVICE_NAME="euserv-renew"
COMPOSE_FILE="${INSTALL_DIR}/docker-compose.yml"
MANAGE_SCRIPT="${INSTALL_DIR}/manage.sh"
COMMAND_LINK="/usr/local/bin/dj"
MODE_FILE="${INSTALL_DIR}/.run_mode"
PYTHON_BIN_FILE="${INSTALL_DIR}/.python_bin"
GITHUB_REPO="https://raw.githubusercontent.com/dufei511/euserv_py/main"

PYTHON_TARGET="3.12"
PYTHON_BIN_NAME="python3.12"

print_info()    { echo -e "${BLUE}[INFO]${NC} $1"; }
print_success() { echo -e "${GREEN}[SUCCESS]${NC} $1"; }
print_warning() { echo -e "${YELLOW}[WARNING]${NC} $1"; }
print_error()   { echo -e "${RED}[ERROR]${NC} $1"; }

check_root() {
    if [[ $EUID -ne 0 ]]; then
        print_error "此脚本必须以 root 权限运行"
        exit 1
    fi
}

get_run_mode() {
    [[ -f "${MODE_FILE}" ]] && cat "${MODE_FILE}" || echo "none"
}

set_run_mode() {
    echo "$1" > "${MODE_FILE}"
}

get_python_path() {
    if [[ -f "${PYTHON_BIN_FILE}" ]]; then
        local saved_bin
        saved_bin=$(cat "${PYTHON_BIN_FILE}")
        if [[ -n "$saved_bin" ]] && command -v "$saved_bin" &>/dev/null; then
            command -v "$saved_bin"
            return
        fi
    fi
    for bin in python3.12 python3.11 python3.10 python3; do
        if command -v "$bin" &>/dev/null; then
            command -v "$bin"
            return
        fi
    done
    echo "/usr/bin/${PYTHON_BIN_NAME}"
}

get_compose_cmd() {
    if docker compose version &>/dev/null 2>&1; then
        echo "$(command -v docker) compose"
    elif command -v docker-compose &>/dev/null 2>&1; then
        command -v docker-compose
    else
        echo "/usr/local/bin/docker-compose"
    fi
}

create_directories() {
    print_info "创建项目目录..."
    mkdir -p "${INSTALL_DIR}"/{cookies,config}
    chmod 700 "${INSTALL_DIR}"
    print_success "目录创建完成"
}

download_scripts() {
    print_info "下载 EUserv 续期脚本和依赖文件..."
    if curl -fsSL "${GITHUB_REPO}/euser_renew.py" -o "${INSTALL_DIR}/euser_renew.py.tmp"; then
        mv "${INSTALL_DIR}/euser_renew.py.tmp" "${INSTALL_DIR}/euser_renew.py"
        chmod +x "${INSTALL_DIR}/euser_renew.py"
        print_success "主脚本下载成功"
    else
        rm -f "${INSTALL_DIR}/euser_renew.py.tmp"
        print_error "主脚本下载失败，请检查网络连接或 GitHub 是否可访问"
        return 1
    fi

    if curl -fsSL "${GITHUB_REPO}/requirements.txt" -o "${INSTALL_DIR}/requirements.txt.tmp"; then
        mv "${INSTALL_DIR}/requirements.txt.tmp" "${INSTALL_DIR}/requirements.txt"
        print_success "requirements.txt 下载成功"
    else
        rm -f "${INSTALL_DIR}/requirements.txt.tmp"
        print_warning "requirements.txt 下载失败，将写入与仓库一致的固定版本依赖列表"
        cat > "${INSTALL_DIR}/requirements.txt" <<'EOF'
ddddocr==1.5.6
Pillow==12.1.0
requests==2.32.5
beautifulsoup4==4.14.3
lxml==6.0.2
imap-tools
python-dotenv
numpy==1.26.4
EOF
    fi
}

# -------------------------------------------------------
# 安全读写 config.env 工具函数（使用 ENVIRON + awk 字面匹配，完全免疫 | / & \ $ 等特殊字符）
# 变量名后缀规则（与 euser_renew.py 完全一致）：
#   账号1 → 无后缀: EUSERV_EMAIL / EUSERV_PASSWORD / EMAIL_PASS(可选) / EMAIL_PIN(可选) / IMAP_SERVER(可选)
#   账号N → 后缀N:  EUSERV_EMAILN / EUSERV_PASSWORDN / ...
# -------------------------------------------------------
_suffix() {
    local idx=$1
    [[ "$idx" -eq 1 ]] && echo "" || echo "$idx"
}

# 动态统计配置文件中连续配置的账号数（无数量上限）
_count_accounts() {
    [[ ! -f "${CONFIG_FILE}" ]] && echo "0" && return
    awk '
        /^EUSERV_EMAIL=/ { has[1] = 1 }
        /^EUSERV_EMAIL[0-9]+=/ {
            line = $0
            sub(/^EUSERV_EMAIL/, "", line)
            sub(/=.*/, "", line)
            idx = line + 0
            if (idx >= 2) has[idx] = 1
        }
        END {
            n = 0
            while (has[n + 1]) n++
            print n
        }
    ' "${CONFIG_FILE}"
}

# 读取指定完整键的值
_get_raw_key() {
    local key=$1
    [[ ! -f "${CONFIG_FILE}" ]] && return
    KEY="$key" awk '
        BEGIN { prefix = ENVIRON["KEY"] "="; plen = length(prefix) }
        index($0, prefix) == 1 { val = substr($0, plen + 1) }
        END { if (val != "") print val }
    ' "${CONFIG_FILE}"
}

# 设置指定完整键的值（原子替换并保持 600 权限）
_set_raw_key() {
    local key=$1
    local value=$2
    touch "${CONFIG_FILE}"
    chmod 600 "${CONFIG_FILE}"
    KEY="$key" VAL="$value" awk '
        BEGIN { prefix = ENVIRON["KEY"] "="; found = 0 }
        index($0, prefix) == 1 {
            if (!found) {
                print prefix ENVIRON["VAL"]
                found = 1
            }
            next
        }
        { print }
        END {
            if (!found) print prefix ENVIRON["VAL"]
        }
    ' "${CONFIG_FILE}" > "${CONFIG_FILE}.tmp" \
        && chmod 600 "${CONFIG_FILE}.tmp" \
        && mv "${CONFIG_FILE}.tmp" "${CONFIG_FILE}"
}

# 删除指定完整键
_delete_raw_key() {
    local key=$1
    [[ ! -f "${CONFIG_FILE}" ]] && return
    KEY="$key" awk '
        BEGIN { prefix = ENVIRON["KEY"] "=" }
        index($0, prefix) == 1 { next }
        { print }
    ' "${CONFIG_FILE}" > "${CONFIG_FILE}.tmp" \
        && chmod 600 "${CONFIG_FILE}.tmp" \
        && mv "${CONFIG_FILE}.tmp" "${CONFIG_FILE}"
}

_get_field() {
    local prefix=$1 idx=$2
    local sfx
    sfx=$(_suffix "$idx")
    _get_raw_key "${prefix}${sfx}"
}

_set_field() {
    local prefix=$1 idx=$2 value=$3
    local sfx
    sfx=$(_suffix "$idx")
    _set_raw_key "${prefix}${sfx}" "$value"
}

_delete_account_fields() {
    local idx=$1
    local sfx
    sfx=$(_suffix "$idx")
    for prefix in EUSERV_EMAIL EUSERV_PASSWORD EMAIL_PASS EMAIL_PIN IMAP_SERVER; do
        _delete_raw_key "${prefix}${sfx}"
    done
    if [[ -f "${CONFIG_FILE}" ]]; then
        IDX="$idx" awk '
            $0 == "# 账号 " ENVIRON["IDX"] { next }
            { print }
        ' "${CONFIG_FILE}" > "${CONFIG_FILE}.tmp" \
            && chmod 600 "${CONFIG_FILE}.tmp" \
            && mv "${CONFIG_FILE}.tmp" "${CONFIG_FILE}"
    fi
}

_rename_account() {
    local from=$1 to=$2
    local sfx_from sfx_to
    sfx_from=$(_suffix "$from")
    sfx_to=$(_suffix "$to")
    for prefix in EUSERV_EMAIL EUSERV_PASSWORD EMAIL_PASS EMAIL_PIN IMAP_SERVER; do
        local old_key="${prefix}${sfx_from}"
        local new_key="${prefix}${sfx_to}"
        local val
        val=$(_get_raw_key "$old_key")
        _delete_raw_key "$old_key"
        if [[ -n "$val" ]]; then
            _set_raw_key "$new_key" "$val"
        fi
    done
    if [[ -f "${CONFIG_FILE}" ]]; then
        FROM="$from" TO="$to" awk '
            $0 == "# 账号 " ENVIRON["FROM"] { print "# 账号 " ENVIRON["TO"]; next }
            { print }
        ' "${CONFIG_FILE}" > "${CONFIG_FILE}.tmp" \
            && chmod 600 "${CONFIG_FILE}.tmp" \
            && mv "${CONFIG_FILE}.tmp" "${CONFIG_FILE}"
    fi
}

# -------------------------------------------------------
# 首次安装：录入多账号
# -------------------------------------------------------
configure_env() {
    print_info "配置账号信息..."
    echo ""

    local -a acc_emails=()
    local -a acc_passwords=()
    local -a acc_pin_emails=()
    local -a acc_pin_passes=()
    local account_index=1

    print_info "=== EUserv 账号配置（支持任意多个账号）==="
    echo ""

    while true; do
        print_info "--- 账号 #${account_index} ---"
        local acc_email acc_password acc_pin_email acc_pin_pass
        read -rp "  EUserv 登录邮箱: " acc_email
        read -rsp "  EUserv 登录密码: " acc_password
        echo ""
        read -rp "  接收PIN的邮箱 (直接回车则与登录邮箱相同): " acc_pin_email
        read -rsp "  接收PIN邮箱的IMAP/应用专用密码 (直接回车则与登录密码相同): " acc_pin_pass
        echo ""

        if [[ -z "$acc_email" || -z "$acc_password" ]]; then
            print_warning "登录邮箱和登录密码不能为空，请重新输入"
            continue
        fi

        acc_emails+=("$acc_email")
        acc_passwords+=("$acc_password")
        acc_pin_emails+=("$acc_pin_email")
        acc_pin_passes+=("$acc_pin_pass")
        account_index=$((account_index + 1))

        echo ""
        local add_more
        read -rp "  是否继续添加下一个账号? (y/N): " add_more
        [[ "$add_more" != "y" && "$add_more" != "Y" ]] && break
        echo ""
    done

    local total=${#acc_emails[@]}
    echo ""
    print_info "共录入 ${total} 个账号"

    echo ""
    print_info "=== 可选项：推送通知配置（不需要可直接回车跳过）==="
    local tg_bot_token tg_chat_id bark_url
    read -rp "Telegram Bot Token (可选): " tg_bot_token
    read -rp "Telegram Chat ID (可选): " tg_chat_id
    read -rp "Bark 推送 URL (可选): " bark_url
    echo ""

    cat > "${CONFIG_FILE}" <<'EOF'
# EUserv 多账号配置
# 账号1无数字后缀，账号2起追加数字: EUSERV_EMAIL2, EUSERV_EMAIL3 ...
# EMAIL_PIN / EMAIL_PASS / IMAP_SERVER 均为可选项；IMAP 地址默认自动推断
EOF
    chmod 600 "${CONFIG_FILE}"

    local i
    for ((i = 0; i < total; i++)); do
        local idx=$((i + 1))
        local sfx
        sfx=$(_suffix "$idx")
        echo "" >> "${CONFIG_FILE}"
        echo "# 账号 ${idx}" >> "${CONFIG_FILE}"
        _set_raw_key "EUSERV_EMAIL${sfx}" "${acc_emails[$i]}"
        _set_raw_key "EUSERV_PASSWORD${sfx}" "${acc_passwords[$i]}"
        if [[ -n "${acc_pin_passes[$i]}" ]]; then
            _set_raw_key "EMAIL_PASS${sfx}" "${acc_pin_passes[$i]}"
        fi
        if [[ -n "${acc_pin_emails[$i]}" && "${acc_pin_emails[$i]}" != "${acc_emails[$i]}" ]]; then
            _set_raw_key "EMAIL_PIN${sfx}" "${acc_pin_emails[$i]}"
        fi
    done

    echo "" >> "${CONFIG_FILE}"
    echo "# 推送通知配置（可选）" >> "${CONFIG_FILE}"
    [[ -n "$tg_bot_token" ]] && _set_raw_key "TG_BOT_TOKEN" "$tg_bot_token"
    [[ -n "$tg_chat_id" ]]   && _set_raw_key "TG_CHAT_ID" "$tg_chat_id"
    [[ -n "$bark_url" ]]     && _set_raw_key "BARK_URL" "$bark_url"

    chmod 600 "${CONFIG_FILE}"
    print_success "环境变量配置完成（共 ${total} 个账号）"
}

# -------------------------------------------------------
# Docker 与本地 Python 环境及定时任务配置
# -------------------------------------------------------
create_dockerfile() {
    print_info "创建 Dockerfile..."
    cat > "${INSTALL_DIR}/Dockerfile" <<'EOF'
FROM python:3.12-slim

RUN mkdir -p /app/cookies
WORKDIR /app

COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

ENV TZ=Asia/Shanghai
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

COPY euser_renew.py /app/

CMD ["python", "/app/euser_renew.py"]
EOF
    print_success "Dockerfile 创建完成（敏感配置仅在运行时通过 env_file 注入，不打包进镜像层）"
}

create_docker_compose() {
    local run_hour=$1
    print_info "创建 docker-compose 配置..."
    cat > "${COMPOSE_FILE}" <<EOF
services:
  euserv-renew:
    build:
      context: .
      dockerfile: Dockerfile
    container_name: euserv-renew
    restart: "no"
    env_file:
      - config.env
    volumes:
      - ./cookies:/app/cookies
      - ./euser_renew.py:/app/euser_renew.py:ro
    environment:
      - TZ=Asia/Shanghai
    security_opt:
      - no-new-privileges:true
    labels:
      - "euserv.schedule=${run_hour}"
EOF
    print_success "docker-compose 配置创建完成"
}

install_docker() {
    print_info "检查 Docker 环境..."
    if ! command -v docker &>/dev/null; then
        print_info "Docker 未安装，正在安装..."
        curl -fsSL https://get.docker.com | bash
        systemctl enable docker
        systemctl start docker
        print_success "Docker 安装完成"
    else
        print_success "Docker 已安装"
    fi
    if ! docker compose version &>/dev/null && ! command -v docker-compose &>/dev/null; then
        print_info "Docker Compose 未安装，正在安装..."
        curl -fsSL "https://github.com/docker/compose/releases/latest/download/docker-compose-$(uname -s)-$(uname -m)" \
            -o /usr/local/bin/docker-compose
        chmod +x /usr/local/bin/docker-compose
        print_success "Docker Compose 安装完成"
    else
        print_success "Docker Compose 已安装"
    fi
}

_do_install_python312() {
    # shellcheck disable=SC1091
    . /etc/os-release 2>/dev/null
    local os_id="${ID:-unknown}"
    local os_codename="${VERSION_CODENAME:-$(lsb_release -cs 2>/dev/null || echo "unknown")}"
    print_info "系统: ${os_id} ${os_codename}"
    apt-get update -qq 2>/dev/null || true

    if apt-get install -y python3.12 python3-pip 2>/dev/null; then
        apt-get install -y python3.12-distutils 2>/dev/null || true
        PYTHON_BIN_NAME="python3.12"
        print_success "Python 3.12 安装完成（系统源）"
        return 0
    fi
    if [[ "$os_id" == "ubuntu" ]]; then
        apt-get install -y software-properties-common -qq
        add-apt-repository -y ppa:deadsnakes/ppa
        apt-get update -qq
        if apt-get install -y python3.12 python3.12-distutils python3.12-venv python3-pip; then
            PYTHON_BIN_NAME="python3.12"
            print_success "Python 3.12 安装完成（deadsnakes）"
            return 0
        fi
    fi
    if [[ "$os_id" == "debian" ]]; then
        echo "deb http://deb.debian.org/debian ${os_codename}-backports main" \
            > /etc/apt/sources.list.d/backports.list
        apt-get update -qq
        if apt-get install -y -t "${os_codename}-backports" python3.12 python3-pip 2>/dev/null; then
            apt-get install -y -t "${os_codename}-backports" python3.12-distutils 2>/dev/null || true
            PYTHON_BIN_NAME="python3.12"
            print_success "Python 3.12 安装完成（backports）"
            return 0
        fi
    fi
    print_error "无法自动安装 Python 3.12，建议改用 Docker 模式"
    return 1
}

install_python() {
    print_info "检测 Python 环境..."

    local existing_python=""
    local existing_ver_minor=0

    for bin in python3.12 python3.11 python3.10 python3 python; do
        if command -v "$bin" &>/dev/null; then
            local _ver _major _minor
            _ver=$("$bin" -c "import sys; print('{}.{}'.format(*sys.version_info[:2]))" 2>/dev/null)
            _major=$(echo "$_ver" | cut -d. -f1)
            _minor=$(echo "$_ver" | cut -d. -f2)
            if [[ "$_major" == "3" && "$_minor" -ge 10 && "$_minor" -le 12 ]]; then
                existing_python="$bin"
                existing_ver_minor="$_minor"
                break
            fi
        fi
    done

    if [[ -n "$existing_python" ]]; then
        print_success "检测到兼容版本 Python 3.${existing_ver_minor} (${existing_python})，跳过安装"
        PYTHON_BIN_NAME="$existing_python"
    else
        _do_install_python312 || exit 1
    fi

    if ! command -v "${PYTHON_BIN_NAME}" &>/dev/null; then
        print_error "Python 安装失败，请改用 Docker 模式"
        exit 1
    fi

    echo "${PYTHON_BIN_NAME}" > "${PYTHON_BIN_FILE}"

    if ! "${PYTHON_BIN_NAME}" -m pip --version &>/dev/null 2>&1; then
        apt-get install -y python3-pip -qq 2>/dev/null || \
        curl -fsSL https://bootstrap.pypa.io/get-pip.py | "${PYTHON_BIN_NAME}"
    fi

    if [[ -f "${INSTALL_DIR}/requirements.txt" ]]; then
        "${PYTHON_BIN_NAME}" -m pip install -q -r "${INSTALL_DIR}/requirements.txt" \
        || "${PYTHON_BIN_NAME}" -m pip install -q -r "${INSTALL_DIR}/requirements.txt" --break-system-packages
        print_success "Python 依赖安装完成"
    else
        print_error "requirements.txt 不存在"
        exit 1
    fi
    print_success "Python 路径: $(get_python_path)"
}

write_systemd_timer() {
    local run_hour=$1
    cat > "/etc/systemd/system/${SERVICE_NAME}.timer" <<EOF
[Unit]
Description=EUserv Auto Renew Timer
Requires=${SERVICE_NAME}.service

[Timer]
OnCalendar=*-*-* ${run_hour}:00:00
Persistent=true

[Install]
WantedBy=timers.target
EOF
}

setup_docker_cron() {
    local run_hour=$1
    local compose_cmd
    compose_cmd=$(get_compose_cmd)
    print_info "构建 Docker 镜像..."
    (cd "${INSTALL_DIR}" && ${compose_cmd} -f "${COMPOSE_FILE}" build)
    cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=EUserv Auto Renew Service (Docker)
After=docker.service network-online.target
Requires=docker.service

[Service]
Type=oneshot
WorkingDirectory=${INSTALL_DIR}
ExecStart=${compose_cmd} -f ${COMPOSE_FILE} run --rm euserv-renew
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
    write_systemd_timer "$run_hour"
    systemctl daemon-reload
    systemctl enable "${SERVICE_NAME}.timer"
    systemctl restart "${SERVICE_NAME}.timer"
    print_success "Docker 模式定时任务设置完成（每天 ${run_hour}:00）"
}

setup_python_cron() {
    local run_hour=$1
    local python_path
    python_path=$(get_python_path)
    cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=EUserv Auto Renew Service (Python)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=${INSTALL_DIR}
EnvironmentFile=${CONFIG_FILE}
ExecStart=${python_path} ${INSTALL_DIR}/euser_renew.py
StandardOutput=journal
StandardError=journal
User=root

[Install]
WantedBy=multi-user.target
EOF
    write_systemd_timer "$run_hour"
    systemctl daemon-reload
    systemctl enable "${SERVICE_NAME}.timer"
    systemctl restart "${SERVICE_NAME}.timer"
    print_success "Python 模式定时任务设置完成（每天 ${run_hour}:00）"
}

# 实时输出 Python systemd oneshot 执行日志
run_python_service_with_live_logs() {
    journalctl -u "${SERVICE_NAME}.service" -f -n 0 --no-pager &
    local log_pid=$!
    systemctl start "${SERVICE_NAME}.service"
    local exit_code=$?
    sleep 1
    kill "$log_pid" 2>/dev/null
    wait "$log_pid" 2>/dev/null
    return $exit_code
}

install_command_link() {
    print_info "配置快捷管理命令 dj..."
    if [[ -f "$0" ]] && grep -q "EUserv 自动续期一键部署与管理脚本" "$0" 2>/dev/null; then
        if [[ "$(realpath "$0" 2>/dev/null)" != "$(realpath "${MANAGE_SCRIPT}" 2>/dev/null)" ]]; then
            cp "$0" "${MANAGE_SCRIPT}"
        fi
    else
        curl -fsSL "${GITHUB_REPO}/install.sh" -o "${MANAGE_SCRIPT}"
    fi
    chmod 700 "${MANAGE_SCRIPT}"
    ln -sf "${MANAGE_SCRIPT}" "${COMMAND_LINK}"
    print_success "快捷命令创建完成（终端输入 'dj' 打开管理面板）"
}

# -------------------------------------------------------
# 管理面板菜单与子功能
# -------------------------------------------------------
_list_accounts() {
    local count
    count=$(_count_accounts)
    if [[ "$count" -eq 0 ]]; then
        echo "  （暂无账号）"
        return
    fi
    local i
    for ((i = 1; i <= count; i++)); do
        local email pin_email imap_srv
        email=$(_get_field EUSERV_EMAIL "$i")
        pin_email=$(_get_field EMAIL_PIN "$i")
        imap_srv=$(_get_field IMAP_SERVER "$i")
        [[ -z "$pin_email" ]] && pin_email="（同登录邮箱）"
        if [[ -n "$imap_srv" ]]; then
            printf "  账号 #%-2s  登录: %-28s  PIN收件: %-22s  IMAP: %s\n" "$i" "$email" "$pin_email" "$imap_srv"
        else
            printf "  账号 #%-2s  登录: %-28s  PIN收件: %s\n" "$i" "$email" "$pin_email"
        fi
    done
}

_add_account() {
    echo ""
    local count new_idx
    count=$(_count_accounts)
    new_idx=$((count + 1))
    print_info "--- 添加账号 #${new_idx} ---"

    local new_email new_pass new_pin_email new_pin_pass new_imap
    read -rp "  EUserv 登录邮箱: " new_email
    read -rsp "  EUserv 登录密码: " new_pass; echo ""
    read -rp "  接收PIN的邮箱 (直接回车则与登录邮箱相同): " new_pin_email
    read -rsp "  接收PIN邮箱的IMAP/应用专用密码 (直接回车则与登录密码相同): " new_pin_pass; echo ""
    read -rp "  自定义 IMAP 服务器 (直接回车则自动推断): " new_imap

    if [[ -z "$new_email" || -z "$new_pass" ]]; then
        print_warning "登录邮箱和登录密码不能为空，已取消添加"
        return
    fi

    local sfx
    sfx=$(_suffix "$new_idx")
    {
        echo ""
        echo "# 账号 ${new_idx}"
    } >> "${CONFIG_FILE}"
    _set_raw_key "EUSERV_EMAIL${sfx}" "$new_email"
    _set_raw_key "EUSERV_PASSWORD${sfx}" "$new_pass"
    [[ -n "$new_pin_pass" ]] && _set_raw_key "EMAIL_PASS${sfx}" "$new_pin_pass"
    [[ -n "$new_pin_email" && "$new_pin_email" != "$new_email" ]] && _set_raw_key "EMAIL_PIN${sfx}" "$new_pin_email"
    [[ -n "$new_imap" ]] && _set_raw_key "IMAP_SERVER${sfx}" "$new_imap"

    print_success "账号 #${new_idx} 已添加: ${new_email}"
}

_delete_account() {
    echo ""
    local count
    count=$(_count_accounts)
    [[ "$count" -eq 0 ]] && print_warning "没有可删除的账号" && return
    _list_accounts
    echo ""
    local del_idx
    read -rp "请输入要删除的账号序号 (1-${count}，q取消): " del_idx
    [[ "$del_idx" == "q" || "$del_idx" == "Q" ]] && return
    if ! [[ "$del_idx" =~ ^[0-9]+$ ]] || [[ "$del_idx" -lt 1 || "$del_idx" -gt "$count" ]]; then
        print_warning "无效序号"
        return
    fi

    local del_email confirm
    del_email=$(_get_field EUSERV_EMAIL "$del_idx")
    read -rp "确定删除账号 #${del_idx} (${del_email})? (y/N): " confirm
    [[ "$confirm" != "y" && "$confirm" != "Y" ]] && return

    _delete_account_fields "$del_idx"

    local j=$del_idx
    while [[ $j -lt $count ]]; do
        _rename_account $((j + 1)) "$j"
        j=$((j + 1))
    done

    print_success "账号 #${del_idx} (${del_email}) 已删除，剩余 $((count - 1)) 个账号"
}

_edit_account() {
    echo ""
    local count
    count=$(_count_accounts)
    [[ "$count" -eq 0 ]] && print_warning "没有可修改的账号" && return
    _list_accounts
    echo ""
    local edit_idx
    read -rp "请输入要修改的账号序号 (1-${count}，q取消): " edit_idx
    [[ "$edit_idx" == "q" || "$edit_idx" == "Q" ]] && return
    if ! [[ "$edit_idx" =~ ^[0-9]+$ ]] || [[ "$edit_idx" -lt 1 || "$edit_idx" -gt "$count" ]]; then
        print_warning "无效序号"
        return
    fi

    local cur_email cur_pin cur_imap sfx
    cur_email=$(_get_field EUSERV_EMAIL "$edit_idx")
    cur_pin=$(_get_field EMAIL_PIN "$edit_idx")
    cur_imap=$(_get_field IMAP_SERVER "$edit_idx")
    sfx=$(_suffix "$edit_idx")

    echo ""
    echo "当前配置:"
    echo "  登录邮箱: ${cur_email}"
    echo "  PIN收件邮箱: ${cur_pin:-（同登录邮箱）}"
    echo "  IMAP服务器: ${cur_imap:-（自动推断）}"
    echo "（直接回车表示保持原值不变，输入 - 表示清空可选项）"
    echo ""

    local v
    read -rp "  新的登录邮箱: " v
    [[ -n "$v" ]] && _set_field EUSERV_EMAIL "$edit_idx" "$v"

    read -rsp "  新的登录密码: " v; echo ""
    [[ -n "$v" ]] && _set_field EUSERV_PASSWORD "$edit_idx" "$v"

    read -rp "  新的PIN收件邮箱 (输入 - 恢复同登录邮箱): " v
    if [[ "$v" == "-" ]]; then
        _delete_raw_key "EMAIL_PIN${sfx}"
    elif [[ -n "$v" ]]; then
        _set_field EMAIL_PIN "$edit_idx" "$v"
    fi

    read -rsp "  新的收件邮箱密码 (输入 - 恢复同登录密码): " v; echo ""
    if [[ "$v" == "-" ]]; then
        _delete_raw_key "EMAIL_PASS${sfx}"
    elif [[ -n "$v" ]]; then
        _set_field EMAIL_PASS "$edit_idx" "$v"
    fi

    read -rp "  新的自定义 IMAP 服务器 (输入 - 恢复自动推断): " v
    if [[ "$v" == "-" ]]; then
        _delete_raw_key "IMAP_SERVER${sfx}"
    elif [[ -n "$v" ]]; then
        _set_field IMAP_SERVER "$edit_idx" "$v"
    fi

    print_success "账号 #${edit_idx} 已更新"
}

_change_notify() {
    echo ""
    print_info "--- 修改推送配置（直接回车保持不变，输入 - 清除该项）---"
    local cur_tg_token cur_tg_chat cur_bark
    cur_tg_token=$(_get_raw_key "TG_BOT_TOKEN")
    cur_tg_chat=$(_get_raw_key "TG_CHAT_ID")
    cur_bark=$(_get_raw_key "BARK_URL")

    echo "  当前 TG_CHAT_ID: ${cur_tg_chat:-（未配置）}"
    echo "  当前 TG_BOT_TOKEN: ${cur_tg_token:+（已配置）}${cur_tg_token:-（未配置）}"
    echo "  当前 BARK_URL: ${cur_bark:-（未配置）}"
    echo ""

    local v
    read -rp "Telegram Bot Token: " v
    if [[ "$v" == "-" ]]; then _delete_raw_key "TG_BOT_TOKEN"
    elif [[ -n "$v" ]]; then _set_raw_key "TG_BOT_TOKEN" "$v"; fi

    read -rp "Telegram Chat ID: " v
    if [[ "$v" == "-" ]]; then _delete_raw_key "TG_CHAT_ID"
    elif [[ -n "$v" ]]; then _set_raw_key "TG_CHAT_ID" "$v"; fi

    read -rp "Bark 推送 URL: " v
    if [[ "$v" == "-" ]]; then _delete_raw_key "BARK_URL"
    elif [[ -n "$v" ]]; then _set_raw_key "BARK_URL" "$v"; fi

    print_success "推送配置已更新"
}

manage_accounts() {
    while true; do
        echo ""
        echo "===== 账号管理 ====="
        echo ""
        _list_accounts
        echo ""
        echo "  a. 添加账号    d. 删除账号    e. 修改账号"
        echo "  n. 修改推送配置    q. 返回主菜单"
        echo ""
        local sub
        read -rp "请选择操作 [a/d/e/n/q]: " sub
        case "$sub" in
            a|A) _add_account ;;
            d|D) _delete_account ;;
            e|E) _edit_account ;;
            n|N) _change_notify ;;
            q|Q) break ;;
            *) echo "无效选择" ;;
        esac
    done
}

show_status() {
    echo ""
    echo "===== 定时器状态 ====="
    systemctl status "${SERVICE_NAME}.timer" --no-pager
    echo ""
    echo "===== 下次执行时间 ====="
    systemctl list-timers "${SERVICE_NAME}.timer" --no-pager
    echo ""
    read -rp "按回车键返回菜单..." _
}

show_logs() {
    echo ""
    echo "===== 最近的日志 (按 Ctrl+C 返回菜单) ====="
    trap 'echo ""' INT
    journalctl -u "${SERVICE_NAME}.service" -n 100 -f --no-pager
    trap - INT
}

run_now() {
    echo ""
    local mode compose_cmd
    mode=$(get_run_mode)
    compose_cmd=$(get_compose_cmd)
    if [[ "$mode" == "docker" ]]; then
        echo "===== 立即执行续期任务 (Docker 模式) ====="
        (cd "${INSTALL_DIR}" && ${compose_cmd} -f "${COMPOSE_FILE}" run --rm euserv-renew)
    elif [[ "$mode" == "python" ]]; then
        echo "===== 立即执行续期任务 (Python 模式) ====="
        run_python_service_with_live_logs
    else
        print_warning "当前尚未完成运行模式配置"
    fi
    echo ""
    read -rp "按回车键返回菜单..." _
}

restart_service() {
    echo ""
    local mode compose_cmd
    mode=$(get_run_mode)
    compose_cmd=$(get_compose_cmd)
    if [[ "$mode" == "docker" ]]; then
        (cd "${INSTALL_DIR}" && ${compose_cmd} -f "${COMPOSE_FILE}" down && ${compose_cmd} -f "${COMPOSE_FILE}" build)
        systemctl restart "${SERVICE_NAME}.timer"
        print_success "Docker 镜像已重建并重启定时服务"
    elif [[ "$mode" == "python" ]]; then
        systemctl restart "${SERVICE_NAME}.timer"
        print_success "Python 定时服务已重启"
    fi
    sleep 2
}

change_schedule() {
    echo ""
    local new_hour
    read -rp "请输入新的每天执行时间 (0-23，建议 8-22 避开德国跨日时差): " new_hour
    if [[ "$new_hour" =~ ^[0-9]+$ ]] && [[ "$new_hour" -ge 0 && "$new_hour" -le 23 ]]; then
        write_systemd_timer "$new_hour"
        systemctl daemon-reload
        systemctl restart "${SERVICE_NAME}.timer"
        print_success "执行时间已修改为每天 ${new_hour}:00"
    else
        print_warning "无效的时间，请输入 0-23 之间的整数"
    fi
    sleep 2
}

update_script() {
    echo ""
    echo "===== 更新续期脚本与管理面板 ====="
    [[ -f "${INSTALL_DIR}/euser_renew.py" ]] && \
        echo "当前主脚本修改时间: $(stat -c %y "${INSTALL_DIR}/euser_renew.py" 2>/dev/null)"
    echo ""
    local confirm
    read -rp "确定从 GitHub 拉取最新版本? (y/N): " confirm
    [[ "$confirm" != "y" && "$confirm" != "Y" ]] && return

    if [[ -f "${INSTALL_DIR}/euser_renew.py" ]]; then
        cp "${INSTALL_DIR}/euser_renew.py" "${INSTALL_DIR}/euser_renew.py.bak.$(date +%Y%m%d_%H%M%S)"
        # 仅保留最近 3 份备份，防止磁盘堆积
        ls -1t "${INSTALL_DIR}"/euser_renew.py.bak.* 2>/dev/null | tail -n +4 | xargs -r rm -f
    fi

    if download_scripts; then
        # 同步更新管理脚本自身
        if curl -fsSL "${GITHUB_REPO}/install.sh" -o "${MANAGE_SCRIPT}.new" 2>/dev/null; then
            chmod 700 "${MANAGE_SCRIPT}.new"
            mv "${MANAGE_SCRIPT}.new" "${MANAGE_SCRIPT}"
            ln -sf "${MANAGE_SCRIPT}" "${COMMAND_LINK}"
            print_success "管理面板脚本 (dj) 已同步更新"
        else
            rm -f "${MANAGE_SCRIPT}.new"
        fi

        local mode compose_cmd
        mode=$(get_run_mode)
        compose_cmd=$(get_compose_cmd)
        if [[ "$mode" == "python" ]]; then
            local py_path
            py_path=$(get_python_path)
            "${py_path}" -m pip install -q -r "${INSTALL_DIR}/requirements.txt" \
            || "${py_path}" -m pip install -q -r "${INSTALL_DIR}/requirements.txt" --break-system-packages
        fi

        local r
        read -rp "是否立即应用更新并重启定时服务? (Y/n): " r
        if [[ "$r" != "n" && "$r" != "N" ]]; then
            if [[ "$mode" == "docker" ]]; then
                create_dockerfile
                local cur_hour
                cur_hour=$(grep "OnCalendar=" "/etc/systemd/system/${SERVICE_NAME}.timer" 2>/dev/null \
                    | sed 's/.*\*-\*-\* \([0-9]*\):00:00/\1/')
                create_docker_compose "${cur_hour:-10}"
                (cd "${INSTALL_DIR}" && ${compose_cmd} -f "${COMPOSE_FILE}" down && ${compose_cmd} -f "${COMPOSE_FILE}" build)
            fi
            systemctl restart "${SERVICE_NAME}.timer"
            print_success "服务已更新并重启"
        fi
    fi
    echo ""
    read -rp "按回车键返回菜单..." _
}

switch_mode() {
    echo ""
    echo "===== 切换运行模式 ====="
    local current_mode run_hour
    current_mode=$(get_run_mode)
    run_hour=$(grep "OnCalendar=" "/etc/systemd/system/${SERVICE_NAME}.timer" 2>/dev/null \
        | sed 's/.*\*-\*-\* \([0-9]*\):00:00/\1/')
    run_hour=${run_hour:-10}

    echo "当前模式: ${current_mode}"
    echo ""
    echo "1. Docker 容器模式  2. 本地 Python 模式  3. 返回菜单"
    local mode_choice
    read -rp "请选择 [1-3]: " mode_choice

    case "$mode_choice" in
        1)
            if [[ "$current_mode" == "docker" ]]; then
                echo "当前已是 Docker 模式"
                sleep 2
                return
            fi
            systemctl stop "${SERVICE_NAME}.timer" 2>/dev/null
            systemctl stop "${SERVICE_NAME}.service" 2>/dev/null
            install_docker
            create_dockerfile
            create_docker_compose "$run_hour"
            setup_docker_cron "$run_hour"
            set_run_mode "docker"
            print_success "已切换到 Docker 模式"
            ;;
        2)
            if [[ "$current_mode" == "python" ]]; then
                echo "当前已是 Python 模式"
                sleep 2
                return
            fi
            local compose_cmd
            compose_cmd=$(get_compose_cmd)
            [[ -f "${COMPOSE_FILE}" ]] && (cd "${INSTALL_DIR}" && ${compose_cmd} -f "${COMPOSE_FILE}" down 2>/dev/null)
            install_python
            setup_python_cron "$run_hour"
            set_run_mode "python"
            print_success "已切换到本地 Python 模式"
            local t
            read -rp "是否立即测试运行? (Y/n): " t
            if [[ "$t" != "n" && "$t" != "N" ]]; then
                run_python_service_with_live_logs
            fi
            ;;
        3) return ;;
        *) echo "无效选择"; sleep 2; return ;;
    esac
    echo ""
    read -rp "按回车键返回菜单..." _
}

uninstall() {
    echo ""
    local confirm
    read -rp "确定要卸载 EUserv 自动续期服务及所有本地配置吗? (y/N): " confirm
    if [[ "$confirm" == "y" || "$confirm" == "Y" ]]; then
        local compose_cmd
        compose_cmd=$(get_compose_cmd)
        systemctl stop "${SERVICE_NAME}.timer" 2>/dev/null
        systemctl disable "${SERVICE_NAME}.timer" 2>/dev/null
        systemctl stop "${SERVICE_NAME}.service" 2>/dev/null
        [[ -f "${COMPOSE_FILE}" ]] && (cd "${INSTALL_DIR}" && ${compose_cmd} -f "${COMPOSE_FILE}" down --rmi local -v 2>/dev/null)
        rm -f "/etc/systemd/system/${SERVICE_NAME}."{service,timer}
        systemctl daemon-reload
        rm -f "${COMMAND_LINK}"
        rm -rf "${INSTALL_DIR}"
        print_success "卸载完成!"
        exit 0
    fi
}

show_menu() {
    check_root
    while true; do
        clear
        local mode mode_display acc_count py_display
        mode=$(get_run_mode)
        acc_count=$(_count_accounts)
        py_display=$(basename "$(get_python_path)")
        case "$mode" in
            docker) mode_display="Docker 容器" ;;
            python) mode_display="本地 Python (${py_display})" ;;
            *)      mode_display="未配置" ;;
        esac
        echo "======================================"
        echo " EUserv 自动续期管理面板 V2.3"
        echo "======================================"
        echo " 当前运行模式: ${mode_display}"
        echo " 已配置账号数: ${acc_count} 个"
        echo "======================================"
        echo "1. 查看服务状态"
        echo "2. 查看实时日志"
        echo "3. 立即执行续期"
        echo "4. 重启服务"
        echo "5. 修改执行时间"
        echo "6. 管理账号与推送"
        echo "7. 更新续期脚本"
        echo "8. 切换运行模式"
        echo "9. 卸载服务"
        echo "0. 退出"
        echo "======================================"
        local choice
        read -rp "请选择操作 [0-9]: " choice
        case "$choice" in
            1) show_status ;;
            2) show_logs ;;
            3) run_now ;;
            4) restart_service ;;
            5) change_schedule ;;
            6) manage_accounts ;;
            7) update_script ;;
            8) switch_mode ;;
            9) uninstall ;;
            0) exit 0 ;;
            *) echo "无效选择"; sleep 1 ;;
        esac
    done
}

choose_run_mode() {
    echo "" >&2
    print_info "请选择运行模式:" >&2
    echo "1. Docker 容器模式 (推荐 2GB+ 内存 VPS)" >&2
    echo "2. 本地 Python 模式 (推荐 512MB-1GB 内存 VPS)" >&2
    echo "" >&2
    local mode_choice
    read -rp "请选择运行模式 [1/2]: " mode_choice
    case "$mode_choice" in
        1) echo "docker" ;;
        2) echo "python" ;;
        *) print_warning "无效选择，默认使用本地 Python 模式" >&2; echo "python" ;;
    esac
}

install() {
    check_root
    print_info "开始安装 EUserv 自动续期服务 V2.3..."
    echo ""

    if [[ -d "${INSTALL_DIR}" ]] || [[ -L "${COMMAND_LINK}" ]] || [[ -f "${COMMAND_LINK}" ]] || \
       systemctl list-unit-files 2>/dev/null | grep -q "${SERVICE_NAME}"; then
        print_warning "检测到已安装的组件，日常修改配置可直接运行 'dj' 命令"
        local force
        read -rp "是否覆盖重新安装? (y/N): " force
        [[ "$force" != "y" && "$force" != "Y" ]] && exit 0
    fi

    create_directories
    download_scripts || exit 1

    local run_mode
    run_mode=$(choose_run_mode)
    set_run_mode "$run_mode"

    configure_env

    echo ""
    local run_hour
    read -rp "请输入每天执行续期的小时 (0-23，默认 10，即北京时间 10:00): " run_hour
    run_hour=${run_hour:-10}
    if ! [[ "$run_hour" =~ ^[0-9]+$ ]] || [[ "$run_hour" -lt 0 || "$run_hour" -gt 23 ]]; then
        print_warning "无效时间，使用默认值 10"
        run_hour=10
    fi

    if [[ "$run_mode" == "docker" ]]; then
        install_docker
        create_dockerfile
        create_docker_compose "$run_hour"
        setup_docker_cron "$run_hour"
    else
        install_python
        setup_python_cron "$run_hour"
    fi

    install_command_link

    echo ""
    print_success "======================================"
    print_success " EUserv 自动续期服务安装完成 V2.3"
    print_success "======================================"
    echo " 运行模式: $(get_run_mode)"
    echo " 执行时间: 每天 ${run_hour}:00"
    echo " 快捷命令: dj"
    echo ""
    local test_now
    read -rp "是否立即测试运行一次? (y/N): " test_now
    if [[ "$test_now" == "y" || "$test_now" == "Y" ]]; then
        if [[ "$run_mode" == "docker" ]]; then
            local compose_cmd
            compose_cmd=$(get_compose_cmd)
            (cd "${INSTALL_DIR}" && ${compose_cmd} -f "${COMPOSE_FILE}" run --rm euserv-renew)
        else
            run_python_service_with_live_logs
        fi
    fi
}

show_help() {
    cat <<'EOF'
用法:
  ./install.sh [install]   安装 EUserv 自动续期服务
  ./install.sh menu        打开交互式管理面板（等同于 dj 命令）
  ./install.sh --help      显示此帮助信息
EOF
}

# 入口路由：通过软链 dj 调用或传入 menu 参数时打开管理面板
if [[ "$(basename "$0")" == "dj" ]]; then
    show_menu
else
    case "${1:-install}" in
        install) install ;;
        menu|manage) show_menu ;;
        -h|--help|help) show_help ;;
        *)
            print_error "未知参数: $1"
            show_help
            exit 1
            ;;
    esac
fi
