#!/bin/bash
# Запуск веб-интерфейса TikTok Explorer
# Перед запуском задайте sessionid из cookies TikTok:
#   F12 -> Application -> Cookies -> tiktok.com -> sessionid

export TT_SESSIONID="${TT_SESSIONID:?Задайте TT_SESSIONID: export TT_SESSIONID='value_from_cookie'}"
export TT_UA="${TT_UA:-Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36}"

PORT="${1:-8080}"
echo "Откройте http://localhost:$PORT"
exec python3 "$(dirname "$0")/server.py" "$PORT"
