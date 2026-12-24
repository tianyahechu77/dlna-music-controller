#!/bin/sh
# ZUK 小爱音乐中控 启停  v2（支持按需唤醒）
D=/opt/xiaoyin
PORT=18085
MODE_FILE=$D/.mode
pids() { netstat -tlnp 2>/dev/null | grep ":$PORT " | awk '{print $NF}' | cut -d/ -f1 | sort -u; }
alive() { netstat -tlnp 2>/dev/null | grep -q ":$PORT "; }
waitup() { i=0; while [ $i -lt 24 ]; do alive && return 0; i=$((i+1)); sleep 0.5; done; return 1; }
state() {
  for p in $(pids); do
    tr '\0' ' ' < /proc/$p/cmdline 2>/dev/null | grep -q -- '--sleep' && { echo sleeper; return 0; }
  done
  alive && echo serve || echo none
}
killall_() { for p in $(pids); do kill -9 $p 2>/dev/null; done; sleep 1; }
IP=$(ip -4 addr show wlan0 2>/dev/null | grep -o 'inet [0-9.]*' | awk '{print $2}')
case "$1" in
  start)
    echo start > $MODE_FILE
    killall_
    nohup setsid python3 $D/zuk_music.py >$D/srv.log 2>&1 &
    disown 2>/dev/null
    if waitup; then echo "已启动(常驻): http://$IP:$PORT"; else echo "启动失败"; tail -5 $D/srv.log; fi
    ;;
  auto)
    echo auto > $MODE_FILE
    killall_
    nohup setsid env DLNA_ONDEMAND=1 python3 $D/zuk_music.py --sleep >$D/srv.log 2>&1 &
    disown 2>/dev/null
    if waitup; then echo "已启动(按需): http://$IP:$PORT　闲置自动休眠，访问即唤醒"; else echo "启动失败"; tail -5 $D/srv.log; fi
    ;;
  stop)
    killall_
    echo "已停止"
    ;;
  restart)
    want=$(cat $MODE_FILE 2>/dev/null || echo start)
    sh $0 stop; sleep 1
    sh $0 $want
    ;;
  status)
    case "$(state)" in
      serve)   echo "运行中（主服务常驻）" ;;
      sleeper) echo "待命中（休眠监听器，访问即唤醒）" ;;
      *)       echo "未运行" ;;
    esac
    for p in $(pids); do awk '/VmRSS/{printf "  RSS %s kB  pid %s\n",$2,'"$p"'}' /proc/$p/status; done
    ;;
  log) tail -n 30 $D/srv.log ;;
  *) echo "用法: ctl.sh start|auto|stop|restart|status|log" ;;
esac
