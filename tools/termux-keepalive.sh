#!/data/data/com.termux/files/usr/bin/sh
# Termux 音频焦点保活（按需开关）
# 用途：国产 ROM（MIUI / HyperOS / EMUI / ColorOS）会冻结后台的 Python 进程，
#      普通 wake-lock 挡不住；持续播一段静音音频把本进程挂到「正在播放」，才不被杀。
# 用法：
#   ./termux-keepalive.sh start    # 开（推流期间才开）
#   ./termux-keepalive.sh stop     # 关（播完/暂停超过几分钟就关）
#   ./termux-keepalive.sh status
# 依赖：pkg install termux-api python（并在手机设置里允许 Termux:API 自启）
D="$HOME/.dlna-music"
WAV="$D/quiet.wav"
PIDF="$D/keepalive.pid"
mkdir -p "$D"

gen_wav() {
python3 - "$WAV" <<'PY'
import sys, wave
p = sys.argv[1]
w = wave.open(p, "wb")
w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
w.writeframes(b"\x00\x00" * 8000 * 120)   # 2 分钟静音 8kHz 单声道
w.close()
print("生成静音样本:", p)
PY
}

case "$1" in
  start)
    command -v termux-media-player >/dev/null 2>&1 || { echo "缺 termux-api：pkg install termux-api"; exit 1; }
    [ -f "$WAV" ] || gen_wav
    if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then echo "已在保活中"; exit 0; fi
    termux-wake-lock 2>/dev/null
    ( while :; do termux-media-player play "$WAV" >/dev/null 2>&1; sleep 1; done ) &
    echo $! > "$PIDF"
    echo "保活已开：静音循环 + wake-lock（进程 $(cat "$PIDF")）"
    ;;
  stop)
    if [ -f "$PIDF" ]; then kill "$(cat "$PIDF")" 2>/dev/null; rm -f "$PIDF"; fi
    termux-media-player stop >/dev/null 2>&1
    termux-wake-unlock 2>/dev/null
    echo "保活已关：静音停止 + 释放 wake-lock"
    ;;
  status)
    if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then echo "保活：开（$(cat "$PIDF")）"; else echo "保活：关"; fi
    ;;
  *) echo "用法: $0 start|stop|status" ;;
esac
