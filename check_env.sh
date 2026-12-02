#!/usr/bin/env bash
echo "=== inotify 限制 ==="
cat /proc/sys/fs/inotify/max_user_watches 2>/dev/null
cat /proc/sys/fs/inotify/max_user_instances 2>/dev/null
echo "=== 当前 inotify 使用（按进程） ==="
for p in /proc/[0-9]*; do
  n=$(ls -1 "$p/fd" 2>/dev/null | wc -l)
  if [ "$n" -gt 100 ]; then echo "$n $(cat $p/comm 2>/dev/null) pid=${p##*/}"; fi
done | sort -rn | head -15
echo "=== 系统 fd 限制 ==="
ulimit -n
cat /proc/sys/fs/file-nr 2>/dev/null
echo "=== opencode service.json / cli.json ==="
cat /root/.config/opencode/service.json 2>/dev/null
cat /root/.config/opencode/cli.json 2>/dev/null
echo "=== 磁盘 inode ==="
df -i / | tail -1
echo "=== 内存 ==="
free -m | head -2
echo "=== opencode 版本/安装方式 ==="
ls -la /root/.opencode/bin/
echo "DONE"
