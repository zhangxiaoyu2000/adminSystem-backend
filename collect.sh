#!/usr/bin/env bash
# 采集云服务器运行状态，输出 JSON 到 stdout
# 用法: ./collect.sh
set -eu
# 注意：不使用 pipefail。并发运行时 head 提前关闭管道会触发 SIGPIPE，
# 若启用 pipefail 会导致整个脚本 rc!=0，API 误判采集失败。

json_escape() {
  # 转义 JSON 字符串中的特殊字符
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\r'/\\r}"
  s="${s//$'\t'/\\t}"
  printf '%s' "$s"
}

# 采集告警：前端据此区分「无数据」和「采集能力缺失」，不再静默显示暂无数据
collection_warnings=()
add_warning() {
  collection_warnings+=("$1")
}

build_warnings_json() {
  local out="" w first=1
  if [ ${#collection_warnings[@]} -gt 0 ]; then
    for w in "${collection_warnings[@]}"; do
      if [ $first -eq 1 ]; then first=0; else out="$out,"; fi
      out="$out\"$(json_escape "$w")\""
    done
  fi
  printf '[%s]' "$out"
}

# ---------- 系统信息 ----------
hostname_val=$(hostname 2>/dev/null || echo "unknown")
os_name=$( . /etc/os-release 2>/dev/null && echo "$PRETTY_NAME" || echo "unknown" )
kernel=$(uname -r 2>/dev/null || echo "unknown")
arch=$(uname -m 2>/dev/null || echo "unknown")
uptime_sec=$(cat /proc/uptime 2>/dev/null | awk '{print int($1)}' || echo 0)
boot_time=$(date -d "@$(( $(date +%s) - uptime_sec ))" '+%Y-%m-%d %H:%M:%S' 2>/dev/null || echo "")
now=$(date '+%Y-%m-%d %H:%M:%S %Z' 2>/dev/null || echo "")

# ---------- CPU ----------
cpu_model=$(grep -m1 'model name' /proc/cpuinfo 2>/dev/null | cut -d: -f2- | xargs || echo "unknown")
cpu_cores=$(nproc 2>/dev/null || grep -c ^processor /proc/cpuinfo 2>/dev/null || echo 0)
load1=$(awk '{print $1}' /proc/loadavg 2>/dev/null || echo 0)
load5=$(awk '{print $2}' /proc/loadavg 2>/dev/null || echo 0)
load15=$(awk '{print $3}' /proc/loadavg 2>/dev/null || echo 0)
# CPU 使用率：取 /proc/stat 两个瞬间差值
read cpu_idle_prev cpu_total_prev <<< $(awk '/^cpu /{idle=$5+$6; total=$2+$3+$4+$5+$6+$7+$8+$9+$10; print idle, total}' /proc/stat)
sleep 1
read cpu_idle_now cpu_total_now <<< $(awk '/^cpu /{idle=$5+$6; total=$2+$3+$4+$5+$6+$7+$8+$9+$10; print idle, total}' /proc/stat)
cpu_total_diff=$((cpu_total_now - cpu_total_prev))
cpu_idle_diff=$((cpu_idle_now - cpu_idle_prev))
if [ "$cpu_total_diff" -gt 0 ]; then
  cpu_usage=$(awk -v t="$cpu_total_diff" -v i="$cpu_idle_diff" 'BEGIN{printf "%.1f", (1 - i/t)*100}')
else
  cpu_usage="0.0"
fi

# ---------- 内存 ----------
mem_total_kb=$(awk '/MemTotal/{print $2}' /proc/meminfo)
mem_avail_kb=$(awk '/MemAvailable/{print $2}' /proc/meminfo)
[ -z "$mem_avail_kb" ] && mem_avail_kb=$(awk '/MemFree/{print $2}' /proc/meminfo)
mem_used_kb=$((mem_total_kb - mem_avail_kb))
mem_total_mb=$((mem_total_kb / 1024))
mem_used_mb=$((mem_used_kb / 1024))
mem_avail_mb=$((mem_avail_kb / 1024))
mem_usage_pct=$(awk -v u="$mem_used_kb" -v t="$mem_total_kb" 'BEGIN{printf "%.1f", u/t*100}')
swap_total_kb=$(awk '/SwapTotal/{print $2}' /proc/meminfo)
swap_free_kb=$(awk '/SwapFree/{print $2}' /proc/meminfo)

# ---------- 磁盘 ----------
# 兼容容器 overlay 根分区与业务挂载；排除 /etc/hosts 等 bind mount 伪文件系统
disk_json=$(df -kP 2>/dev/null | awk 'NR>1 && ($1 ~ /^\/dev\// || $1=="overlay") && $6 !~ /^\/(etc|proc|sys|dev)(\/|$)/ {
  pct=$5; gsub(/%/,"",pct);
  mount=$6;
  printf "%s{\"path\":\"%s\",\"total_mb\":%d,\"used_mb\":%d,\"avail_mb\":%d,\"usage_pct\":%.1f}", (n++?",":""), mount, int($2/1024), int($3/1024), int($4/1024), pct
}' )
disk_json="[$disk_json]"
if [ "$disk_json" = "[]" ]; then
  add_warning "未发现业务挂载（df 未返回 /dev/* 或 overlay）"
fi

# ---------- 网络 ----------
# 默认网卡流量（取 eth0 或路由默认网卡）
iface=$(ip route 2>/dev/null | awk '/^default/{print $5; exit}')
[ -z "$iface" ] && iface=$(ls /sys/class/net 2>/dev/null | grep -m1 -v lo || echo "eth0")
rx_prev=$(cat /sys/class/net/$iface/statistics/rx_bytes 2>/dev/null || echo 0)
tx_prev=$(cat /sys/class/net/$iface/statistics/tx_bytes 2>/dev/null || echo 0)
sleep 0.5
rx_now=$(cat /sys/class/net/$iface/statistics/rx_bytes 2>/dev/null || echo 0)
tx_now=$(cat /sys/class/net/$iface/statistics/tx_bytes 2>/dev/null || echo 0)
rx_rate=$(( (rx_now - rx_prev) / 1 ))
tx_rate=$(( (tx_now - tx_prev) / 1 ))
ip_addr=$(hostname -I 2>/dev/null | awk '{print $1}' || echo "")

# ---------- 进程 ----------
proc_total=$(ls -d /proc/[0-9]* 2>/dev/null | wc -l)
top_procs=""
if command -v ps >/dev/null 2>&1; then
  top_procs=$(ps -eo pid,comm,%cpu,%mem --sort=-%cpu 2>/dev/null | head -6 | tail -5 | awk '
    NR>0 {printf "%s{\"pid\":%s,\"name\":\"%s\",\"cpu_pct\":%s,\"mem_pct\":%s}", (n++?",":""), $1, $2, $3, $4}' )
fi
if [ -z "$top_procs" ]; then
  add_warning "ps 不可用或未返回进程，Top CPU 使用 /proc 回退"
  if command -v python3 >/dev/null 2>&1; then
    top_procs=$(python3 - <<'PY' 2>/dev/null
import json, os, time

def snapshot():
    out = {}
    for name in os.listdir('/proc'):
        if not name.isdigit():
            continue
        try:
            with open('/proc/%s/stat' % name, 'r') as fh:
                parts = fh.read().split()
            with open('/proc/%s/statm' % name, 'r') as fh:
                rss_pages = int(fh.read().split()[1])
            out[int(name)] = (
                int(parts[13]) + int(parts[14]),  # utime + stime
                rss_pages * os.sysconf('SC_PAGE_SIZE'),
                parts[1].strip('()') or name,
            )
        except Exception:
            continue
    return out

first = snapshot()
time.sleep(0.5)
second = snapshot()
try:
    with open('/proc/meminfo', 'r') as fh:
        total_mem = next(int(line.split()[1]) * 1024 for line in fh if line.startswith('MemTotal:'))
except Exception:
    total_mem = 0
hz = float(os.sysconf('SC_CLK_TCK') or 100)
rows = []
for pid, (ticks, rss, name) in second.items():
    prev = first.get(pid)
    delta = max(ticks - (prev[0] if prev else ticks), 0)
    cpu = delta / hz / 0.5 * 100.0
    mem = (rss / total_mem * 100.0) if total_mem else 0.0
    rows.append({"pid": pid, "name": name, "cpu_pct": round(cpu, 1), "mem_pct": round(mem, 1)})
rows.sort(key=lambda item: item["cpu_pct"], reverse=True)
print(json.dumps(rows[:5]))
PY
)
  else
    add_warning "python3 不可用，无法从 /proc 回退采集 Top CPU"
  fi
fi
[ -z "$top_procs" ] && top_procs="[]"
case "$top_procs" in
  \[*) ;;
  *) top_procs="[$top_procs]" ;;
esac

# ---------- 关键服务 ----------
if ! command -v systemctl >/dev/null 2>&1; then
  add_warning "systemctl 不可用，服务状态使用 pgrep 回退（仅能识别 active/unknown）"
fi
services=$(for svc in sshd docker nginx; do
  if command -v systemctl >/dev/null 2>&1; then
    if systemctl is-active --quiet "$svc" 2>/dev/null; then st="active"; else st="inactive"; fi
  elif pgrep -x "$svc" >/dev/null 2>&1; then
    st="active"
  else
    st="unknown"
  fi
  printf '"%s":"%s",' "$svc" "$st"
done | sed 's/,$//')
services="{$services}"

# ---------- TCP 连接数 / 端口明细 ----------
est_conns=$(ss -ant 2>/dev/null | grep -c ESTAB || echo 0)
listen_ports=$(ss -tln 2>/dev/null | awk 'NR>1{print $4}' | sed 's/.*://' | sort -n -u | tr '\n' ',' | sed 's/,$//')
# 80/8000 端口连接数（按状态统计）
port80_conns=$(ss -ant 2>/dev/null | awk '$4 ~ /:80$/{n++} END{print n+0}')
port8000_conns=$(ss -ant 2>/dev/null | awk '$4 ~ /:8000$/{n++} END{print n+0}')
# 磁盘 inode 使用率
inode_pct=$(df -iP 2>/dev/null | awk 'NR>1 && $1 ~ /^\/dev\// {p=$5; gsub(/%/,"",p); if(p>m)m=p} END{printf "%.1f", m+0}')

# ---------- 安全相关（失败登录、可疑连接） ----------
failed_ssh=0
[ -f /var/log/secure ] && failed_ssh=$(grep -c "Failed password" /var/log/secure 2>/dev/null || echo 0)
if ! command -v ss >/dev/null 2>&1; then
  add_warning "ss 不可用，来源 IP/连接明细可能缺失"
fi
# 只统计已建立连接的对端 IP，并过滤 0.0.0.0、*、回环地址
top_src_ips=$(ss -H -ant 2>/dev/null | awk '
  $1=="ESTAB" {
    split($5,a,":");
    ip=a[1];
    sub(/^::ffff:/,"",ip);
    if (ip!="" && ip!="*" && ip!="0.0.0.0" && ip!="::1" && ip!="::" && ip !~ /^127\./) print ip
  }' | sort | uniq -c | sort -rn | head -5 | awk '{printf "%s{\"ip\":\"%s\",\"count\":%s}", (n++?",":""), $2, $1}')
top_src_ips="[$top_src_ips]"

# ---------- 输出 JSON ----------
cat <<EOF
{
  "timestamp": "$(json_escape "$now")",
  "host": {
    "hostname": "$(json_escape "$hostname_val")",
    "ip": "$(json_escape "$ip_addr")",
    "os": "$(json_escape "$os_name")",
    "kernel": "$(json_escape "$kernel")",
    "arch": "$(json_escape "$arch")",
    "uptime_sec": $uptime_sec,
    "boot_time": "$(json_escape "$boot_time")"
  },
  "cpu": {
    "model": "$(json_escape "$cpu_model")",
    "cores": $cpu_cores,
    "usage_pct": $cpu_usage,
    "load_1min": $load1,
    "load_5min": $load5,
    "load_15min": $load15
  },
  "memory": {
    "total_mb": $mem_total_mb,
    "used_mb": $mem_used_mb,
    "available_mb": $mem_avail_mb,
    "usage_pct": $mem_usage_pct,
    "swap_total_kb": $swap_total_kb,
    "swap_free_kb": $swap_free_kb
  },
  "disk": $disk_json,
  "network": {
    "interface": "$(json_escape "$iface")",
    "rx_bytes_per_sec": $rx_rate,
    "tx_bytes_per_sec": $tx_rate,
    "established_conns": $est_conns,
    "listen_ports": "$(json_escape "$listen_ports")",
    "port_80_conns": $port80_conns,
    "port_8000_conns": $port8000_conns,
    "port_traffic": {"80": $port80_conns, "8000": $port8000_conns}
  },
  "processes": {
    "total": $proc_total,
    "top_cpu": $top_procs
  },
  "services": $services,
  "loadavg": {
    "1min": $load1,
    "5min": $load5,
    "15min": $load15
  },
  "disk_inode": {
    "max_usage_pct": $inode_pct
  },
  "security": {
    "failed_ssh_logins": $failed_ssh,
    "top_source_ips": $top_src_ips
  },
  "collection_warnings": $(build_warnings_json)
}
EOF
