#!/usr/bin/env bash
# 安装 MariaDB（MySQL 兼容）+ pymysql，初始化数据库与专用账号
set -e

DB_ROOT_PW='SmDB_2026_9kL3mN'
DB_APP_USER='smapp'
DB_APP_PW='SmApp_2026_7qW2rT'

echo "=== 1. 安装 mariadb-server / mariadb ==="
yum install -y mariadb-server mariadb > /tmp/db_install.log 2>&1
tail -5 /tmp/db_install.log

echo "=== 2. 启动服务并设置开机自启 ==="
systemctl start mariadb
systemctl enable mariadb 2>/dev/null || true
sleep 2
systemctl is-active mariadb

echo "=== 3. 设置 root 密码 ==="
mysqladmin -uroot password "$DB_ROOT_PW" 2>/dev/null || echo "root 密码可能已设置，跳过"

echo "=== 4. 创建数据库与专用账号 ==="
mysql -uroot -p"$DB_ROOT_PW" <<SQL
CREATE DATABASE IF NOT EXISTS server_monitor DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
GRANT ALL PRIVILEGES ON server_monitor.* TO '${DB_APP_USER}'@'localhost' IDENTIFIED BY '${DB_APP_PW}';
FLUSH PRIVILEGES;
SQL
echo "数据库与账号已创建"

echo "=== 5. 安装 pymysql（Python3.6 兼容版）==="
python3 -m pip install "pymysql==0.9.3" -i https://mirrors.aliyun.com/pypi/simple/ --trusted-host mirrors.aliyun.com > /tmp/pymysql_install.log 2>&1 || tail -10 /tmp/pymysql_install.log

echo "=== 6. 验证 ==="
python3 -c "import pymysql; print('pymysql', pymysql.__version__)"
mysql -uroot -p"$DB_ROOT_PW" -e "SHOW DATABASES LIKE 'server_monitor';"
echo "=== DONE ==="
