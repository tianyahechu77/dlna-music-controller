#!/bin/sh
# DLNA 音乐中控 启停脚本
D="${DLNA_HOME:-$(cd "$(dirname "$0")" && pwd)}"
P="${DLNA_PORT:-18085}"
case "$1" in
  start)
    [ -f "$D/zuk_music.py" ] && APP="$D/zuk_music.py" || APP="$D/dlna_music.py"
    for p in $(netstat -tlnp 2>/dev/null | grep ":$P " | awk '{print $NF}' | cut -d/ -f1 | sort -u); do kill -9 $p 2>/dev/null; done
    sleep 1
    nohup setsid python3 "$APP" >"$D/srv.log" 2>&1 &
    disown 2>/dev/null
    for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
      sleep 1
      netstat -tlnp 2>/dev/null | grep -q ":$P " && { echo "已启动: http://$(ip -4 addr 2>/dev/null | grep -o 'inet [0-9.]*' | awk '{print $2}' | grep -v '^127' | head -1):$P"; exit 0; }
    done
    echo "启动失败"; tail -5 "$D/srv.log"
    ;;
  stop)
    for p in $(netstat -tlnp 2>/dev/null | grep ":$P " | awk '{print $NF}' | cut -d/ -f1 | sort -u); do kill -9 $p 2>/dev/null; done
    echo "已停止" ;;
  status)
    netstat -tlnp 2>/dev/null | grep -q ":$P " && echo "运行中" || echo "未运行" ;;
  log) tail -n 30 "$D/srv.log" ;;
  *) echo "用法: ctl.sh start|stop|status|log" ;;
esac
