#!/data/data/com.termux/files/usr/bin/bash
# keepalive —— 按需静音播放保活。国产 ROM 只认「真有音频在播」，暂停无效。
# 用法:
#   keepalive start [30m|2h]   固定时长 / 不限时保活
#   keepalive auto [idle秒]    按需：服务在推流才保活，停播闲满 idle 秒自动退出（默认 180）
#   keepalive auto [idle秒]    自动挡：中控在推流才保活，停播闲满 idle 秒自动退出（默认 180）
#   keepalive stop | status
set -u
F="$HOME/.termux/quiet_10min.amr"
PIDF="$HOME/.keepalive.pid"     # 主进程（_loop 或 _watch）
LPID="$HOME/.keepalive.loop"    # auto 挡下静音轨循环的 pid
LOG="$HOME/.keepalive.log"
SSHPORT_HEX=":1F56"             # 8022 的十六进制

pos() { termux-media-player info 2>/dev/null | sed -n 's/.*Current Position: \([0-9:]*\) \/.*/\1/p'; }
_loop_running() { [ -f "$LPID" ] && kill -0 "$(cat "$LPID")" 2>/dev/null; }
_main_running() { [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; }

# 判据：中控正在推流或正在下载 = 有活要干，需要撑住（Termux 里读不到 dumpsys / /proc/net，故以中控状态为准）
STATE_URL="${KEEPALIVE_STATE_URL:-http://127.0.0.1:18085/api/state}"
need() {
  out=$(curl -s -m 4 "$STATE_URL" 2>/dev/null)
  case "$out" in
    *'"playing": true'*|*'"playing":true'*) return 0 ;;
    *'"dl": {'*) return 0 ;;          # 正在下载（没在推流也要撑住，否则下载会被冻）
  esac
  return 1
}

hard_stop() {
  termux-media-player stop >/dev/null 2>&1
  pkill -f "keepalive _loop" 2>/dev/null
  rm -f "$PIDF" "$LPID"
}

case "${1:-status}" in
  start)
    dur="${2:-}"
    case "$dur" in ""|*m|*h) ;; *) echo "时长只用 30m / 2h 这种写法"; exit 2;; esac
    _main_running && { echo "已在运行 (pid $(cat "$PIDF"), 时长=${dur:-不限})"; exit 0; }
    [ -f "$F" ] || { echo "缺少静音文件 $F"; exit 1; }
    setsid nohup "$0" _loop "$dur" >>"$LOG" 2>&1 &
    echo $! > "$PIDF"
    sleep 3
    [ -n "$(pos)" ] && echo "保活已开 (pid $(cat "$PIDF"), 时长=${dur:-不限})" || { echo "启动失败，看 $LOG"; exit 1; }
    ;;
  auto|watch)
    idle="${2:-180}"
    if [ -n "${3:-}" ]; then export KEEPALIVE_STATE_URL="$3"; STATE_URL="$3"; fi
    case "$idle" in ''|*[!0-9]*) echo "idle 要用秒数，比如 keepalive auto 180"; exit 2;; esac
    _main_running && { echo "已在运行 (pid $(cat "$PIDF"))"; exit 0; }
    [ -f "$F" ] || { echo "缺少静音文件 $F"; exit 1; }
    setsid nohup "$0" _watch "$idle" >>"$LOG" 2>&1 &
    echo $! > "$PIDF"
    sleep 3
    echo "自动保活已开 (pid $(cat "$PIDF"), 闲 ${idle}s 自动退出, 判据 ${STATE_URL:-中控状态})"
    ;;
  stop)
    hard_stop
    echo "保活已关"
    ;;
  status)
    if _main_running; then
      mode="$HOME/.keepalive.mode"
      if _loop_running; then echo "运行中 pid $(cat "$PIDF")，静音轨在播，位置 $(pos)"
      else echo "运行中 pid $(cat "$PIDF")，当前判定「暂不需要保活」"; fi
    else
      echo "未运行（媒体：$(termux-media-player info 2>/dev/null | head -1)）"
    fi
    ;;
  _loop)
    dur="${2:-}"
    end=0
    case "$dur" in
      *h) end=$(( $(date +%s) + ${dur%h} * 3600 ));;
      *m) end=$(( $(date +%s) + ${dur%m} * 60 ));;
    esac
    over() { [ "$end" -gt 0 ] && [ "$(date +%s)" -ge "$end" ]; }
    while :; do
      if over; then termux-media-player stop >/dev/null 2>&1; rm -f "$PIDF" "$LPID"
        echo "$(date +%T) 到时自动停" >>"$LOG"; exit 0; fi
      termux-media-player play "$F" >/dev/null 2>&1
      echo "$(date +%T) play" >>"$LOG"
      prev=""
      while :; do
        sleep 2
        if over; then termux-media-player stop >/dev/null 2>&1; rm -f "$PIDF" "$LPID"
          echo "$(date +%T) 到时自动停" >>"$LOG"; exit 0; fi
        cur="$(pos)"
        if [ -n "$cur" ] && [ "$cur" = "$prev" ]; then
          echo "$(date +%T) 播完($cur)，续播" >>"$LOG"; break
        fi
        prev="$cur"
      done
    done
    ;;
  _watch)
    idle="${2:-180}"
    last=$(date +%s)
    trap 'hard_stop; echo "$(date +%T) auto 被停止" >>"$LOG"; exit 0' TERM INT
    echo "$(date +%T) auto 启动 idle=${idle}s" >>"$LOG"
    while :; do
      if need; then
        last=$(date +%s)
        if ! _loop_running; then
          setsid nohup "$0" _loop "" >>"$LOG" 2>&1 &
          echo $! > "$LPID"
          echo "$(date +%T) 需要保活 → 起静音轨" >>"$LOG"
        fi
      else
        now=$(date +%s)
        if [ $((now-last)) -ge "$idle" ]; then
          echo "$(date +%T) 闲 ${idle}s → 退出保活" >>"$LOG"
          hard_stop
          exit 0
        fi
      fi
      sleep 10
    done
    ;;
  *) echo "用法: keepalive start [30m|2h] | auto [idle秒] | stop | status"; exit 2;;
esac
