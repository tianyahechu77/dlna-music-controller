#!/bin/sh
# 音频流保活开关（与 zuk_music.py 共用同一份状态，改完立刻生效）
# 用法: keepalive.sh start   # 常开（后台一直持有唤醒锁）
#       keepalive.sh auto    # 按需（推荐：推流/下载时才持有，停播自动释放）
#       keepalive.sh stop    # 关闭并释放
#       keepalive.sh status  # 看当前状态
API=http://127.0.0.1:18085/api/keepalive
case "$1" in
  start)  wget -qO- --header 'Content-Type: application/json' --post-data '{"mode":"always"}' $API; echo ;;
  auto)   wget -qO- --header 'Content-Type: application/json' --post-data '{"mode":"auto"}' $API; echo ;;
  stop)   wget -qO- --header 'Content-Type: application/json' --post-data '{"mode":"off"}' $API; echo ;;
  status|"") wget -qO- $API; echo ;;
  *) echo "用法: keepalive.sh start|auto|stop|status" ;;
esac
