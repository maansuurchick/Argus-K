#!/bin/sh
# ============================================================================
# argus-k-panel.cgi — веб-панель Argus-K (CGI, BusyBox ash).
#
# Отдаёт SPA (настройки + дашборд + диагностика) и JSON-API. Работает под
# busybox httpd и uhttpd, CGI должен лежать в <docroot>/cgi-bin/.
#
# Безопасность:
#   - вход по паролю (PANEL_PASSWORD), сессия — кука + файл в /tmp.
#   - правит ТОЛЬКО ключи из $ALL_KEYS; значения чистятся от опасных символов.
#   - команды Argus-K передаются через $STATE_DIR/panel_cmd.txt (главный цикл
#     argus-k.sh их выполняет), панель не трогает внутренности напрямую.
# ============================================================================

# lighttpd/веб-сервер запускают CGI с минимальным PATH — добавляем Entware,
# иначе не найдутся jq/curl/sed и панель падает на "jq не установлен".
export PATH="/opt/bin:/opt/sbin:/bin:/sbin:/usr/bin:/usr/sbin:$PATH"

CONF_FILE="${CONF_FILE:-/opt/etc/argus-k.conf}"
PANEL_CONF="${PANEL_CONF:-/opt/etc/argus-k-panel.conf}"
SESSION_DIR="${SESSION_DIR:-/tmp/argus-k-panel}"
ARGUS_INIT="${ARGUS_INIT:-/opt/etc/init.d/S99argus}"
DEBUG_SCRIPT="${DEBUG_SCRIPT:-/opt/etc/argus-k-debug.sh}"
ARGUS_STATE="${ARGUS_STATE:-/tmp/argus-k}"
XRAY_API_PORT="${XRAY_API_PORT:-10085}"
CONFIG_DIR="${CONFIG_DIR:-/opt/etc/xray/configs}"
SPLIT_DOMAINS_FILE="${SPLIT_DOMAINS_FILE:-/opt/etc/argus-k-split-domains.txt}"
PING_OUT="/tmp/argus-k-panel/pings.json"

read_conf() {
    grep "^${1}=" "$2" 2>/dev/null | head -1 | sed -n 's/^[^=]*="\([^"]*\)".*$/\1/p'
}
PANEL_USER=$(read_conf PANEL_USER "$PANEL_CONF"); [ -z "$PANEL_USER" ] && PANEL_USER="admin"
PANEL_PASSWORD=$(read_conf PANEL_PASSWORD "$PANEL_CONF")
PANEL_PORT=$(read_conf PANEL_PORT "$PANEL_CONF"); [ -z "$PANEL_PORT" ] && PANEL_PORT="8081"
PANEL_BIND=$(read_conf PANEL_BIND "$PANEL_CONF"); [ -z "$PANEL_BIND" ] && PANEL_BIND="0.0.0.0"

mkdir -p "$SESSION_DIR"

command -v jq >/dev/null 2>&1 || {
    printf 'Content-Type: text/html; charset=utf-8\n\n'
    printf 'jq не установлен — веб-панель требует jq (opkg install jq).\n'
    exit 0
}

METHOD="${REQUEST_METHOD:-GET}"
QUERY="${QUERY_STRING:-}"
COOKIE="${HTTP_COOKIE:-}"
CLEN="${CONTENT_LENGTH:-0}"
[ -z "$CLEN" ] && CLEN=0

TOGGLE_KEYS="TG_TUNNEL_ENABLED SPLIT_ROUTING_ENABLED"
NUMERIC_KEYS="MAIN_LOOP_SLEEP HEALTH_CHECK_INTERVAL HEALTH_FAIL_THRESHOLD CONNECT_TIMEOUT TEST_MAX_TIME MIN_STABLE_SECONDS BG_MONITOR_INTERVAL WHITELIST_CONFIRM_SECONDS WHITELIST_EXIT_CONFIRM_SECONDS WHITELIST_CACHE_TTL WHITELIST_CACHE_TTL_ON TELEGRAM_IPS_TTL CONFIG_UPDATE_INTERVAL CONFIG_RETRY_BACKOFF MAX_CONFIGS_PER_SCAN HAPP_VER_OS"
ALL_KEYS="SUBSCRIPTION_URL HAPP_HWID HAPP_UA_DEVICE_ID HAPP_DEVICE_MODEL HAPP_DEVICE_NAME HAPP_VER_OS HAPP_VERSION HAPP_LOCALE TG_TOKEN TG_CHAT_IDS TG_TUNNEL_ENABLED SPLIT_ROUTING_ENABLED WAN_IF LOCAL_NET ROUTER_IP EXCLUDED_IPS WHITELIST_CANARIES Z2K_TYPE Z2K_INIT Z2K_STATUS_PATTERN MAIN_LOOP_SLEEP HEALTH_CHECK_INTERVAL HEALTH_FAIL_THRESHOLD CONNECT_TIMEOUT TEST_MAX_TIME MIN_STABLE_SECONDS BG_MONITOR_INTERVAL WHITELIST_CONFIRM_SECONDS WHITELIST_EXIT_CONFIRM_SECONDS WHITELIST_CACHE_TTL WHITELIST_CACHE_TTL_ON TELEGRAM_IPS_TTL CONFIG_UPDATE_INTERVAL CONFIG_RETRY_BACKOFF MAX_CONFIGS_PER_SCAN"

XRAY_BIN_LOCAL=$(command -v xray || echo "/opt/sbin/xray")

emit_headers() {
    case "$1" in
        html) printf '%s\n' "Content-Type: text/html; charset=utf-8" ;;
        json) printf '%s\n' "Content-Type: application/json; charset=utf-8" ;;
    esac
    printf '\n'
}

error_json() { emit_headers json; jq -n --arg e "$1" '{ok:false, error:$e}'; }
ok_json()     { emit_headers json; printf '{"ok":true%s}\n' "$1"; }

get_val() { read_conf "$1" "$CONF_FILE"; }

build_values_json() {
    local out="{}" k v
    for k in $ALL_KEYS; do
        v=$(get_val "$k")
        out=$(printf '%s' "$out" | jq --arg k "$k" --arg v "$v" '. + {($k):$v}')
    done
    printf '%s' "$out"
}

gen_token() { cat /proc/sys/kernel/random/uuid 2>/dev/null | tr -d '-' || od -An -N8 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n'; }
session_token() { printf '%s' "$COOKIE" | tr ';' '\n' | sed -n 's/^[[:space:]]*ArgusKSession=//p' | head -1; }
authed() { [ -z "$PANEL_PASSWORD" ] && return 0; echo "$PANEL_PASSWORD" | grep -q "ВСТАВЬТЕ_" && return 0; local t; t=$(session_token); [ -n "$t" ] && [ -f "$SESSION_DIR/$t" ]; }

sed_escape_repl() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/&/\\&/g' -e 's/|/\\|/g'; }
is_dirty() { printf '%s' "$1" | grep -qE '["`$;]'; }

validate_field() {
    local k="$1" v="$2"
    is_dirty "$v" && return 1
    case "$k" in
        SUBSCRIPTION_URL) [ -z "$v" ] || printf '%s' "$v" | grep -qE '^https?://' || return 1 ;;
        TG_TOKEN) [ -z "$v" ] || printf '%s' "$v" | grep -qE '^[0-9]{8,12}:[A-Za-z0-9_-]{30,}$' || return 1 ;;
        TG_CHAT_IDS|EXCLUDED_IPS) [ -z "$v" ] || printf '%s' "$v" | grep -qE '^-?[0-9]+([[:space:]]+-?[0-9]+)*$' || return 1 ;;
        WHITELIST_CANARIES) [ -z "$v" ] || printf '%s' "$v" | grep -qE '^[0-9.]+([[:space:]]+[0-9.]+)*$' || return 1 ;;
        LOCAL_NET) [ -z "$v" ] || printf '%s' "$v" | grep -qE '^[0-9.]+/[0-9]+$' || return 1 ;;
        Z2K_TYPE) printf '%s' "$v" | grep -qE '^(none|nfqws|nfqws2|zapret|z2k|b4|z4r|custom)$' || return 1 ;;
    esac
    case " $TOGGLE_KEYS " in *" $k "*) printf '%s' "$v" | grep -qE '^(yes|no)$' || return 1 ;; esac
    case " $NUMERIC_KEYS " in *" $k "*) [ -z "$v" ] || printf '%s' "$v" | grep -qE '^[0-9]+$' || return 1 ;; esac
    return 0
}

set_conf_key() {
    local k="$1" v="$2" esc
    esc=$(sed_escape_repl "$v")
    if grep -q "^${k}=" "$CONF_FILE"; then
        sed -i "s|^${k}=.*|${k}=\"${esc}\"|" "$CONF_FILE"
    else
        printf '%s="%s"\n' "$k" "$esc" >> "$CONF_FILE"
    fi
}

panel_cmd() { mkdir -p "$ARGUS_STATE"; printf '%s\n' "$1" > "$ARGUS_STATE/panel_cmd.txt"; }

# ============================ ДЕЙСТВИЯ ======================================

do_login() {
    local body pw t
    body=$(head -c "$CLEN" 2>/dev/null)
    pw=$(printf '%s' "$body" | jq -r '.password // empty' 2>/dev/null)
    if [ -n "$PANEL_PASSWORD" ] && [ "$pw" = "$PANEL_PASSWORD" ]; then
        t=$(gen_token); : > "$SESSION_DIR/$t"
        printf 'Set-Cookie: ArgusKSession=%s; Path=/; HttpOnly; Max-Age=86400\n' "$t"
        emit_headers json; printf '{"ok":true}\n'
    else
        error_json "неверный пароль"
    fi
}

do_logout() {
    local t; t=$(session_token); [ -n "$t" ] && rm -f "$SESSION_DIR/$t"
    printf 'Set-Cookie: ArgusKSession=; Path=/; Max-Age=0\n'
    emit_headers json; printf '{"ok":true}\n'
}

do_status() {
    authed || { error_json "не авторизован"; return; }
    local xray="stopped" proxy="off" cfg="" logt="" up="" xpid btime st hz
    [ -f "$ARGUS_STATE/xray_main.pid" ] && kill -0 "$(cat "$ARGUS_STATE/xray_main.pid" 2>/dev/null)" 2>/dev/null && xray="running"
    proxy=$(cat "$ARGUS_STATE/proxy_state.txt" 2>/dev/null || echo off)
    cfg=$(cat "$ARGUS_STATE/current_config.txt" 2>/dev/null)
    cfg="${cfg##*/}"
    # аптайм Xray: starttime (ticks) из /proc/<pid>/stat + btime из /proc/stat
    if [ "$xray" = "running" ]; then
        xpid=$(cat "$ARGUS_STATE/xray_main.pid" 2>/dev/null)
        btime=$(awk '/^btime/{print $2; exit}' /proc/stat 2>/dev/null)
        st=$(awk '{print $22}' "/proc/$xpid/stat" 2>/dev/null)
        hz=$(getconf CLK_TCK 2>/dev/null); [ -z "$hz" ] && hz=100
        if [ -n "$btime" ] && [ -n "$st" ] && [ "$hz" -gt 0 ] 2>/dev/null; then
            up=$(( $(date +%s) - btime - st / hz ))
        fi
    fi
    logt=$(tail -n 6 /tmp/argus-k.log 2>/dev/null)
    emit_headers json
    jq -n --arg x "$xray" --arg p "$proxy" --arg c "$cfg" --arg l "$logt" --arg u "${up:-0}" \
        --arg a "$([ -n "$PANEL_PASSWORD" ] && printf 1 || printf 0)" \
        '{ok:true, xray:$x, proxy:$p, config:$c, log:$l, up:($u|tonumber), auth:($a=="1")}'
}

do_configs() {
    authed || { error_json "не авторизован"; return; }
    local cur
    cur=$(cat "$ARGUS_STATE/current_config.txt" 2>/dev/null)
    cur="${cur##*/}"; cur="${cur#sub_}"; cur="${cur%.json}"
    emit_headers json
    ( cd "$CONFIG_DIR" 2>/dev/null && for f in *.json; do
        [ -f "$f" ] || continue
        n="${f#sub_}"; n="${n%.json}"
        printf '%s\n' "$n"
    done ) \
        | jq -R . | jq -s --arg cur "$cur" '{ok:true, current:$cur, configs:.}'
}

do_switch() {
    authed || { error_json "не авторизован"; return; }
    local body name
    body=$(head -c "$CLEN" 2>/dev/null)
    name=$(printf '%s' "$body" | jq -r '.name // empty' 2>/dev/null)
    [ -z "$name" ] && { error_json "имя конфига не задано"; return; }
    is_dirty "$name" && { error_json "недопустимое имя"; return; }
    panel_cmd "use $name"
    ok_json
}

do_mode() {
    authed || { error_json "не авторизован"; return; }
    local body mode
    body=$(head -c "$CLEN" 2>/dev/null)
    mode=$(printf '%s' "$body" | jq -r '.mode // empty' 2>/dev/null)
    case "$mode" in on|off|auto|next) ;; *) { error_json "недопустимый режим"; return; } ;; esac
    panel_cmd "$mode"
    ok_json
}

do_update() {
    authed || { error_json "не авторизован"; return; }
    panel_cmd "update"
    ok_json ',"started":true'
}

do_upgrade() {
    authed || { error_json "не авторизован"; return; }
    panel_cmd "upgrade"
    ok_json ',"started":true'
}

do_split() {
    authed || { error_json "не авторизован"; return; }
    local domains
    domains=$(grep -v '^[[:space:]]*#' "$SPLIT_DOMAINS_FILE" 2>/dev/null | grep -v '^[[:space:]]*$' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' | jq -R . | jq -sc .)
    [ -z "$domains" ] && domains="[]"
    emit_headers json
    printf '{"ok":true,"domains":%s}\n' "$domains"
}

do_split_add() {
    authed || { error_json "не авторизован"; return; }
    local body d
    body=$(head -c "$CLEN" 2>/dev/null)
    d=$(printf '%s' "$body" | jq -r '.domain // empty' 2>/dev/null | tr -cd 'a-zA-Z0-9.*_-')
    [ -z "$d" ] && { error_json "недопустимый домен"; return; }
    touch "$SPLIT_DOMAINS_FILE" 2>/dev/null
    grep -qx "$d" "$SPLIT_DOMAINS_FILE" 2>/dev/null || echo "$d" >> "$SPLIT_DOMAINS_FILE"
    ok_json
}

do_split_del() {
    authed || { error_json "не авторизован"; return; }
    local body d
    body=$(head -c "$CLEN" 2>/dev/null)
    d=$(printf '%s' "$body" | jq -r '.domain // empty' 2>/dev/null | tr -cd 'a-zA-Z0-9.*_-')
    [ -z "$d" ] && { error_json "недопустимый домен"; return; }
    grep -vx "$d" "$SPLIT_DOMAINS_FILE" > "$SPLIT_DOMAINS_FILE.tmp" 2>/dev/null && mv "$SPLIT_DOMAINS_FILE.tmp" "$SPLIT_DOMAINS_FILE"
    ok_json
}

do_chats() {
    authed || { error_json "не авторизован"; return; }
    local chats
    chats=$(get_val TG_CHAT_IDS | tr -s ' ' '\n' | grep -v '^$' | jq -R . | jq -sc .)
    [ -z "$chats" ] && chats="[]"
    emit_headers json
    printf '{"ok":true,"chats":%s}\n' "$chats"
}

do_chat_add() {
    authed || { error_json "не авторизован"; return; }
    local body c cur
    body=$(head -c "$CLEN" 2>/dev/null)
    c=$(printf '%s' "$body" | jq -r '.chat // empty' 2>/dev/null | tr -cd '0-9-')
    printf '%s' "$c" | grep -qE '^-?[0-9]{5,15}$' || { error_json "недопустимый chat id"; return; }
    cur=$(get_val TG_CHAT_IDS)
    if ! echo "$cur" | tr -s ' ' '\n' | grep -qx "$c"; then
        set_conf_key TG_CHAT_IDS "$(printf '%s %s' "$cur" "$c" | tr -s ' ' | sed 's/^ //;s/ $//')"
        chmod 600 "$CONF_FILE"
        panel_cmd "restart"
    fi
    ok_json ',"restarted":true'
}

do_chat_del() {
    authed || { error_json "не авторизован"; return; }
    local body c cur new
    body=$(head -c "$CLEN" 2>/dev/null)
    c=$(printf '%s' "$body" | jq -r '.chat // empty' 2>/dev/null | tr -cd '0-9-')
    printf '%s' "$c" | grep -qE '^-?[0-9]{5,15}$' || { error_json "недопустимый chat id"; return; }
    cur=$(get_val TG_CHAT_IDS)
    new=$(echo "$cur" | tr -s ' ' '\n' | grep -vx "$c" | tr '\n' ' ' | sed 's/ $//')
    set_conf_key TG_CHAT_IDS "$new"
    chmod 600 "$CONF_FILE"
    panel_cmd "restart"
    ok_json ',"restarted":true'
}

# Измеряет TCP-латентность до сервера каждого конфига.
run_ping() {
    local out="$PING_OUT" d="/tmp/argus-k-panel" name host port pids i kpid n key ms v t first
    mkdir -p "$d"
    rm -f "$d"/ping_*.t "$d"/name_*.t
    pids=""; i=0
    for f in "$CONFIG_DIR"/*.json; do
        [ -f "$f" ] || continue
        name=$(basename "$f"); name="${name#sub_}"; name="${name%.json}"
        host=$(jq -r '([.outbounds[]?.settings.vnext[]?.address, .outbounds[]?.settings.servers[]?.address] | map(select(length>0)) | .[0]) // ""' "$f" 2>/dev/null)
        port=$(jq -r '([.outbounds[]?.settings.vnext[]?.port, .outbounds[]?.settings.servers[]?.port] | map(select(. != null)) | .[0]) // ""' "$f" 2>/dev/null)
        i=$((i+1))
        printf '%s\n' "$name" > "$d/name_$i.t"
        if [ -n "$host" ] && [ -n "$port" ]; then
            # пинг в фоне (параллельно по всем конфигам)
            curl -o /dev/null -s -w "%{time_connect}" --connect-timeout 1 --max-time 2 "http://$host:$port/" >"$d/ping_$i.t" 2>/dev/null &
            pids="$pids $!"
        else
            printf 'x\n' > "$d/ping_$i.t"
        fi
    done
    # ждём все пинги, но не дольше ~3с: блокирующий DNS-резолв в РФ --max-time
    # может не оборвать, поэтому висящий curl добиваем по таймауту.
    ( sleep 3; for p in $pids; do kill "$p" 2>/dev/null; done ) &
    kpid=$!
    for p in $pids; do wait "$p" 2>/dev/null; done
    kill "$kpid" 2>/dev/null
    printf '{"ts":%s,"pings":{' "$(date +%s)" > "$out"
    first=1; n=1
    while [ $n -le $i ]; do
        name=$(cat "$d/name_$n.t" 2>/dev/null)
        t=$(cat "$d/ping_$n.t" 2>/dev/null)
        ms=$(awk -v t="$t" 'BEGIN{if(t+0 > 0.0005) printf "%.0f", t*1000; else print "x"}')
        key=$(printf '%s' "$name" | jq -R . 2>/dev/null)
        [ -z "$key" ] && key=$(printf '"%s"' "$name")
        [ "$ms" = "x" ] && v="null" || v="$ms"
        [ $first -eq 0 ] && printf ',' >> "$out"
        printf '%s:%s' "$key" "$v" >> "$out"
        first=0; n=$((n+1))
    done
    printf '}}\n' >> "$out"
}

do_ping() {
    authed || { error_json "не авторизован"; return; }
    run_ping
    emit_headers json
    if [ -f "$PING_OUT" ]; then cat "$PING_OUT"; else printf '{"ts":0,"pings":{}}\n'; fi
}

do_pings() {
    authed || { error_json "не авторизован"; return; }
    emit_headers json
    if [ -f "$PING_OUT" ]; then cat "$PING_OUT"; else printf '{"ts":0,"pings":{}}\n'; fi
}

do_diag() {
    authed || { error_json "не авторизован"; return; }
    local out
    if [ -f "$DEBUG_SCRIPT" ]; then
        out=$(sh "$DEBUG_SCRIPT" 2>&1 | head -c 8000)
    else
        out="диагностический скрипт не найден: $DEBUG_SCRIPT"
    fi
    emit_headers json
    printf '{"ok":true,"report":%s}\n' "$(printf '%s' "$out" | jq -Rsa .)"
}

do_log() {
    authed || { error_json "не авторизован"; return; }
    local out
    out=$(tail -n 60 /tmp/argus-k.log 2>/dev/null)
    emit_headers json
    printf '{"ok":true,"log":%s}\n' "$(printf '%s' "$out" | jq -Rsa .)"
}

do_traffic() {
    authed || { error_json "не авторизован"; return; }
    local up=0 down=0 err="" stats
    if [ -x "$XRAY_BIN_LOCAL" ]; then
        stats=$("$XRAY_BIN_LOCAL" api statsquery --server="127.0.0.1:$XRAY_API_PORT" -pattern "inbound>>>" 2>/dev/null)
        # API жив, если вернулся валидный JSON-объект ({} без счётчиков = 0 трафика,
        # это нормально; Xray регистрирует счётчики лениво, при первом трафике).
        if printf '%s' "$stats" | jq -e 'type == "object"' >/dev/null 2>&1; then
            up=$(printf '%s' "$stats" | jq '[.stat[]? | select(.name | endswith("traffic>>>uplink")) | (.value // 0)] | add // 0' 2>/dev/null)
            down=$(printf '%s' "$stats" | jq '[.stat[]? | select(.name | endswith("traffic>>>downlink")) | (.value // 0)] | add // 0' 2>/dev/null)
            [ -n "$up" ] || up=0
            [ -n "$down" ] || down=0
        else
            err="stats API недоступен (нужен рестарт Argus-K для включения)"
        fi
    else
        err="xray не найден"
    fi
    emit_headers json
    jq -n --argjson u "${up:-0}" --argjson d "${down:-0}" --arg e "$err" \
        '{ok:true, up:$u, down:$d, error:$e}'
}

do_save() {
    authed || { error_json "не авторизован"; return; }
    [ -f "$CONF_FILE" ] || { error_json "config не найден"; return; }
    local body k v
    body=$(head -c "$CLEN" 2>/dev/null)
    for k in $ALL_KEYS; do
        printf '%s' "$body" | jq -e --arg k "$k" 'has($k)' >/dev/null 2>&1 || continue
        v=$(printf '%s' "$body" | jq -r --arg k "$k" '.[$k] // empty' 2>/dev/null)
        [ -z "$v" ] && v=""
        validate_field "$k" "$v" || { error_json "недопустимое значение: $k"; return; }
    done
    for k in $ALL_KEYS; do
        printf '%s' "$body" | jq -e --arg k "$k" 'has($k)' >/dev/null 2>&1 || continue
        v=$(printf '%s' "$body" | jq -r --arg k "$k" '.[$k] // empty' 2>/dev/null)
        [ -z "$v" ] && v=""
        set_conf_key "$k" "$v"
    done
    chmod 600 "$CONF_FILE"
    panel_cmd "restart"
    ok_json ',"restarted":true'
}

# ============================ СТРАНИЦЫ ======================================

login_page() {
    emit_headers html
    cat << 'HTML'
<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Argus-K — вход</title>
<style>
*{box-sizing:border-box}body{margin:0;font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;background:#0a0a0a;color:#e6e9ef;display:flex;align-items:center;justify-content:center;min-height:100vh}
.card{background:#141414;border:1px solid #2a2a2a;border-radius:8px;padding:32px;width:340px}
.logo{font-size:20px;font-weight:700;margin-bottom:4px}.logo span{color:#1890ff}
.sub{color:#8c8c8c;font-size:13px;margin-bottom:20px}
input{width:100%;padding:10px;border-radius:6px;border:1px solid #303030;background:#0a0a0a;color:#e6e9ef;font-size:14px;outline:none}
input:focus{border-color:#1890ff}
button{width:100%;margin-top:12px;padding:10px;border:0;border-radius:6px;background:#1890ff;color:#fff;font-size:14px;font-weight:600;cursor:pointer}
button:hover{background:#4096ff}
.err{color:#ff4d4f;font-size:13px;margin-top:10px;min-height:18px}
</style></head><body>
<div class="card"><div class="logo">Argus-<span>K</span></div>
<div class="sub">Панель управления</div>
<input type="password" id="pw" placeholder="Пароль" autofocus>
<button onclick="login()">Войти</button><div class="err" id="err"></div></div>
<script>
async function login(){const r=await fetch(location.pathname+'?action=login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:document.getElementById('pw').value})});
if(r.ok){location.reload()}else{let j=await r.json().catch(()=>({}));document.getElementById('err').textContent=j.error||'Ошибка'}}
document.getElementById('pw').addEventListener('keydown',e=>{if(e.key==='Enter')login()});
</script></body></html>
HTML
}

main_page() {
    local vjson
    vjson=$(build_values_json)
    if [ -z "$vjson" ]; then emit_headers html; printf 'Не удалось собрать конфиг.\n'; return; fi
    emit_headers html
    cat << 'HTML_HEAD'
<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Argus-K — панель</title>
<style>
*{box-sizing:border-box}body{margin:0;font:14px/1.5 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;background:#0a0a0a;color:rgba(255,255,255,.85)}
.layout{display:flex;min-height:100vh}
.sider{width:190px;background:#000;flex:0 0 190px;display:flex;flex-direction:column;border-right:1px solid #1f1f1f}
.logo{height:56px;display:flex;align-items:center;padding:0 20px;font-size:17px;font-weight:700;color:#fff;border-bottom:1px solid #1f1f1f}
.logo b{color:#1890ff;margin-right:4px}
.nav{padding:12px 8px;flex:1}
.nav a{display:flex;align-items:center;height:40px;padding:0 12px;border-radius:6px;color:rgba(255,255,255,.65);cursor:pointer;font-size:13px;text-decoration:none;margin-bottom:2px}
.nav a:hover{color:#fff;background:#1f1f1f}
.nav a.active{color:#1890ff;background:rgba(24,144,255,.1)}
.nav a .ic{font-size:20px;width:24px;margin-right:10px;opacity:.85;text-align:center;flex:0 0 auto}
.main{flex:1;display:flex;flex-direction:column;min-width:0}
.header{height:56px;display:flex;align-items:center;justify-content:space-between;padding:0 24px;background:#000;border-bottom:1px solid #1f1f1f}
.crumbs{font-size:13px;color:#8c8c8c}.crumbs b{color:#fff;font-weight:500}
.header .btn{background:#141414;border:1px solid #303030;color:#e6e9ef;border-radius:6px;padding:6px 14px;font-size:13px;cursor:pointer}
.content{flex:1;padding:24px;overflow:auto}
.page{display:none}.page.active{display:block}
h1.page-title{font-size:20px;font-weight:600;margin:0 0 20px;color:#fff}
.grid{display:grid;gap:16px}
.grid-4{grid-template-columns:repeat(4,1fr)}.grid-3{grid-template-columns:repeat(3,1fr)}.grid-2{grid-template-columns:repeat(2,1fr)}
.menu-btn{display:none}.backdrop{display:none;position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:99}.backdrop.show{display:block}
@media(max-width:900px){.grid-4,.grid-3{grid-template-columns:repeat(2,1fr)}.menu-btn{display:flex;align-items:center;justify-content:center;width:40px;height:40px;background:transparent;border:1px solid #303030;border-radius:6px;color:#fff;font-size:20px;cursor:pointer;flex:0 0 auto}.sider{position:fixed;left:-230px;top:0;bottom:0;width:220px;flex:0 0 220px;z-index:100;transition:left .25s;box-shadow:2px 0 14px rgba(0,0,0,.55)}.sider.open{left:0}.sider .logo{font-size:17px;justify-content:flex-start;padding:0 20px}.sider .logo b{font-size:17px;margin-right:4px}.sider .nav a{justify-content:flex-start;padding:0 12px;height:44px}.sider .nav a span.txt{display:inline}.sider .nav a .ic{margin-right:10px;font-size:20px;width:24px}}
.card{background:#141414;border:1px solid #1f1f1f;border-radius:8px}
.card .hd{padding:12px 16px;font-size:14px;font-weight:600;color:#fff;border-bottom:1px solid #1f1f1f}
.card .bd{padding:16px}
.stat{padding:16px}.stat .lbl{font-size:12px;color:#8c8c8c}.stat .val{font-size:26px;font-weight:600;color:#fff;margin-top:2px}
.stat .dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px}
.dot.ok{background:#52c41a}.dot.warn{background:#faad14}.dot.err{background:#ff4d4f}.dot.off{background:#595959}
.big-num{font-size:26px;font-weight:600;color:#fff}.big-num small{font-size:13px;color:#8c8c8c;font-weight:400}
.mode-btn{flex:1;padding:12px;border-radius:6px;border:1px solid #303030;background:#1a1a1a;color:#e6e9ef;font-size:14px;font-weight:600;cursor:pointer;text-align:center}
.mode-btn:hover{border-color:#1890ff;color:#1890ff}
.mode-btn.on{background:#1890ff;border-color:#1890ff;color:#fff}
.row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:8px 0;border-bottom:1px solid #1d1d1d}
.row:last-child{border-bottom:0}
.row label{color:rgba(255,255,255,.7);flex:0 0 44%;font-size:13px}
.row input[type=text],.row input[type=password],.row input[type=number],.row select{flex:1;padding:8px 10px;border-radius:6px;border:1px solid #303030;background:#0a0a0a;color:#e6e9ef;font-size:13px;outline:none}
.row input:focus,.row select:focus{border-color:#1890ff}
.row .switch{position:relative;width:44px;height:24px;flex:0 0 44px}
.switch input{opacity:0;width:0;height:0}
.slider{position:absolute;inset:0;background:#303030;border-radius:22px;cursor:pointer;transition:.2s}
.slider:before{content:"";position:absolute;height:18px;width:18px;left:3px;top:3px;background:#8c8c8c;border-radius:50%;transition:.2s}
.switch input:checked+.slider{background:#1890ff}
.switch input:checked+.slider:before{transform:translateX(20px);background:#fff}
details summary{cursor:pointer;color:#8c8c8c;font-size:13px;padding:6px 0}
.cfg{display:flex;align-items:center;justify-content:space-between;padding:10px 16px;border-bottom:1px solid #1d1d1d}
.cfg:last-child{border-bottom:0}
.cfg .nm{font-size:13px;color:#e6e9ef}
.cfg .cur{font-size:11px;color:#52c41a;margin-left:8px}
.cfg.current{background:rgba(82,196,26,0.10)}
.cfg button{background:#1890ff;color:#fff;border:0;border-radius:6px;padding:5px 12px;font-size:12px;cursor:pointer}
.ping{font-size:12px;color:#8c8c8c;flex:0 0 auto;min-width:56px;text-align:right;margin-left:auto}
pre.log{background:#0a0a0a;border:1px solid #1f1f1f;border-radius:8px;padding:14px;font:12px/1.5 ui-monospace,Menlo,Consolas,monospace;color:#c7cedb;white-space:pre-wrap;word-break:break-word;max-height:60vh;overflow:auto}
.legend{display:flex;gap:20px;justify-content:center;font-size:12px;color:#8c8c8c;margin-top:8px}
.legend .d{width:8px;height:8px;border-radius:50%;display:inline-block;margin-right:6px}
.d.up{background:#13c2c2}.d.down{background:#1890ff}
.spin{color:#8c8c8c;font-size:13px;padding:20px;text-align:center}
.dg{font-size:13px;line-height:1.7;padding:2px 0;white-space:pre-wrap;word-break:break-word}
.dg.ok{color:#52c41a}.dg.err{color:#ff4d4f}.dg.warn{color:#faad14}.dg.info{color:#1890ff}.dg.plain{color:rgba(255,255,255,.72)}
.toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);background:#141414;border:1px solid #303030;padding:12px 20px;border-radius:8px;opacity:0;transition:.25s;pointer-events:none;z-index:99}
.toast.ok{border-color:#52c41a}.toast.err{border-color:#ff4d4f}
</style></head><body>
<div class="backdrop" id="backdrop" onclick="toggleMenu()"></div>
<div class="layout">
<aside class="sider" id="sider">
<div class="logo"><b>◆</b>Argus-K</div>
<nav class="nav">
<a data-page="dash" class="active"><span class="ic">◧</span><span class="txt">Дашборд</span></a>
<a data-page="settings"><span class="ic">⚙</span><span class="txt">Настройки</span></a>
<a data-page="configs"><span class="ic">⇄</span><span class="txt">Конфиги</span></a>
<a data-page="diag"><span class="ic">⌕</span><span class="txt">Диагностика</span></a>
<a data-page="log"><span class="ic">≡</span><span class="txt">Лог</span></a>
</nav>
</aside>
<div class="main">
<header class="header">
<div style="display:flex;align-items:center">
<button class="menu-btn" id="btn-menu" onclick="toggleMenu()">☰</button>
<div class="crumbs">Home / <b>Панель</b></div>
</div>
<button class="btn" id="btn-logout" onclick="logout()">Выйти</button>
</header>
<div class="content">

<section id="page-dash" class="page active">
<h1 class="page-title">Дашборд</h1>
<div class="grid grid-4">
<div class="card stat"><div class="lbl">Xray</div><div class="val"><span class="dot off" id="st-xray"></span><span id="st-xray-t">—</span></div></div>
<div class="card stat"><div class="lbl">Редирект (VPN)</div><div class="val"><span class="dot off" id="st-proxy"></span><span id="st-proxy-t">—</span></div></div>
<div class="card stat"><div class="lbl">Конфиг</div><div class="val" style="font-size:14px;line-height:1.3" id="st-config">—</div></div>
<div class="card stat"><div class="lbl">Режим</div><div class="val" style="font-size:14px" id="st-mode">—</div></div>
</div>

<div class="card" style="margin-top:16px"><div class="hd">Управление режимом</div>
<div class="bd" style="display:flex;gap:10px">
<button class="mode-btn" onclick="setMode('on')">▶️ ВКЛ прокси</button>
<button class="mode-btn" onclick="setMode('off')">⏹️ ВЫКЛ прокси</button>
<button class="mode-btn" onclick="setMode('auto')">🔄 АВТО</button>
<button class="mode-btn" onclick="setMode('next')">⏭️ След. конфиг</button>
</div></div>

<div class="grid grid-2" style="margin-top:16px">
<div class="card"><div class="hd">Трафик через VPN</div>
<div class="bd"><div class="big-num" id="tr-up">0 B</div><div class="lbl" style="font-size:12px;color:#8c8c8c">отправлено (uplink)</div>
<div class="big-num" style="margin-top:14px" id="tr-down">0 B</div><div class="lbl" style="font-size:12px;color:#8c8c8c">получено (downlink)</div><div class="lbl" id="tr-uptime" style="font-size:12px;color:#8c8c8c;margin-top:12px"></div></div></div>
<div class="card"><div class="hd">Скорость через VPN</div>
<div class="bd">
<div style="display:flex;gap:24px;margin-bottom:10px">
<div><div class="lbl" style="font-size:12px;color:#8c8c8c">Приём</div><div class="big-num" style="font-size:20px" id="sp-down">0 B/s</div></div>
<div><div class="lbl" style="font-size:12px;color:#8c8c8c">Отдача</div><div class="big-num" style="font-size:20px" id="sp-up">0 B/s</div></div>
</div>
<svg id="chart" width="100%" height="160" viewBox="0 0 600 160" preserveAspectRatio="none"></svg>
<div class="legend"><span><span class="d up"></span>Приём</span><span><span class="d down"></span>Отдача</span></div>
<div class="lbl" style="font-size:11px;color:#595959;text-align:center;margin-top:6px" id="tr-err"></div>
</div></div>
</div>
</section>

<section id="page-settings" class="page">
<h1 class="page-title">Настройки</h1>
<form id="f" onsubmit="return false"></form>
<div style="display:flex;gap:12px;margin-top:16px">
<button class="mode-btn on" onclick="save()">Сохранить и перезапустить</button>
</div>
<div class="card" style="margin-top:16px">
<div class="hd">Свои домены для split-routing</div>
<div class="bd">
<div class="lbl" style="font-size:12px;color:#8c8c8c;margin-bottom:10px;line-height:1.5">Домены, которые будут ходить напрямую (мимо VPN) — например, сайты банков и госуслуг, где VPN мешает. Вступают в силу после перезапуска Argus-K.</div>
<div style="display:flex;gap:8px;margin-bottom:12px">
<input type="text" id="split-input" placeholder="example.com" style="flex:1;padding:8px 10px;border-radius:6px;border:1px solid #303030;background:#0a0a0a;color:#e6e9ef;font-size:13px;outline:none">
<button class="mode-btn" style="flex:0 0 auto;padding:8px 16px" onclick="addDomain()">Добавить</button>
</div>
<input type="text" id="split-search" placeholder="Поиск по доменам…" style="width:100%;padding:8px 10px;border-radius:6px;border:1px solid #303030;background:#0a0a0a;color:#e6e9ef;font-size:13px;outline:none;margin-bottom:10px" oninput="renderDomains()">
<div id="split-list" class="spin">Загрузка…</div>
<div id="split-more" style="text-align:center;margin-top:8px;display:none"></div>
</div>
</div>
</section>

<section id="page-configs" class="page">
<h1 class="page-title">Конфиги VPN</h1>
<div class="card"><div class="hd">Список (текущий подсвечен)</div><div class="bd" style="padding:0" id="cfg-list"><div class="spin">Загрузка…</div></div></div>
<div style="display:flex;gap:12px;margin-top:16px"><button class="mode-btn" onclick="updateSub()">Обновить подписку</button><button class="mode-btn" onclick="upgradeArgus()">Обновить Argus-K</button></div>
</section>

<section id="page-diag" class="page">
<h1 class="page-title">Диагностика</h1>
<div style="margin-bottom:12px"><button class="mode-btn" style="flex:0 0 auto;padding:10px 20px" onclick="runDiag()">Запустить диагностику</button></div>
<div id="diag-out"><div class="spin">Нажмите «Запустить диагностику».</div></div>
</section>

<section id="page-log" class="page">
<h1 class="page-title">Лог Argus-K</h1>
<pre class="log" id="log-out">Загрузка…</pre>
</section>

</div></div></div>
<div class="toast" id="toast"></div>
<script>
HTML_HEAD

    printf 'const VALUES = %s;\n' "$vjson"

    cat << 'HTML_BODY'
const FIELDS=[
 {key:'SUBSCRIPTION_URL',label:'Ссылка на подписку',type:'text',s:'subscription'},
 {key:'HAPP_HWID',label:'HWID',type:'text',s:'subscription'},
 {key:'HAPP_UA_DEVICE_ID',label:'UA Device ID',type:'text',s:'subscription'},
 {key:'HAPP_DEVICE_MODEL',label:'Модель устройства',type:'text',s:'subscription'},
 {key:'HAPP_DEVICE_NAME',label:'Имя устройства',type:'text',s:'subscription'},
 {key:'HAPP_VERSION',label:'Версия Happ',type:'text',s:'subscription'},
 {key:'HAPP_VER_OS',label:'Версия ОС (Happ)',type:'text',s:'subscription'},
 {key:'HAPP_LOCALE',label:'Локаль',type:'text',s:'subscription'},
 {key:'TG_TOKEN',label:'Токен бота',type:'password',s:'telegram'},
 {key:'TG_TUNNEL_ENABLED',label:'Туннель для Telegram',type:'toggle',s:'telegram'},
 {key:'SPLIT_ROUTING_ENABLED',label:'Split routing RU-доменов',type:'toggle',s:'routing'},
 {key:'WAN_IF',label:'WAN-интерфейс',type:'text',s:'network'},
 {key:'LOCAL_NET',label:'Локальная сеть',type:'text',s:'network'},
 {key:'ROUTER_IP',label:'IP роутера',type:'text',s:'network'},
 {key:'EXCLUDED_IPS',label:'Исключённые IP',type:'text',s:'network'},
 {key:'WHITELIST_CANARIES',label:'Канарейки whitelist',type:'text',s:'network'},
 {key:'Z2K_TYPE',label:'Обходчик DPI',type:'select',s:'dpi',opts:['none','nfqws','nfqws2','zapret','z2k','b4','z4r','custom']},
 {key:'Z2K_INIT',label:'Путь к init-скрипту',type:'text',s:'dpi'},
 {key:'Z2K_STATUS_PATTERN',label:'Паттерн процесса',type:'text',s:'dpi'},
];
const TUNING=[
 {key:'MAIN_LOOP_SLEEP',label:'Интервал главного цикла (с)'},
 {key:'HEALTH_CHECK_INTERVAL',label:'Интервал health-check (циклы)'},
 {key:'HEALTH_FAIL_THRESHOLD',label:'Порог сбоев health-check'},
 {key:'CONNECT_TIMEOUT',label:'Таймаут подключения (с)'},
 {key:'TEST_MAX_TIME',label:'Макс. время теста конфига (с)'},
 {key:'MIN_STABLE_SECONDS',label:'Мин. время до переключения (с)'},
 {key:'BG_MONITOR_INTERVAL',label:'Интервал фонового скана (с)'},
 {key:'WHITELIST_CONFIRM_SECONDS',label:'Подтверждение входа в whitelist (с)'},
 {key:'WHITELIST_EXIT_CONFIRM_SECONDS',label:'Подтверждение выхода из whitelist (с)'},
 {key:'WHITELIST_CACHE_TTL',label:'Кэш whitelist off (с)'},
 {key:'WHITELIST_CACHE_TTL_ON',label:'Кэш whitelist on (с)'},
 {key:'TELEGRAM_IPS_TTL',label:'TTL списка IP Telegram (с)'},
 {key:'CONFIG_UPDATE_INTERVAL',label:'Интервал обновления конфигов (с)'},
 {key:'CONFIG_RETRY_BACKOFF',label:'Откат при неудаче обновления (с)'},
 {key:'MAX_CONFIGS_PER_SCAN',label:'Конфигов за фоновый скан'},
];
const SEC={subscription:'Подписка (Happ)',telegram:'Telegram',routing:'Маршрутизация',network:'Сеть',dpi:'Обходчик DPI',tuning:'Тюнинг'};
const form=document.getElementById('f');

function toast(m,ok){const t=document.getElementById('toast');t.textContent=m;t.className=ok?'ok':'err';t.style.opacity=1;setTimeout(()=>t.style.opacity=0,3500)}
function fmtB(n){if(n==null)n=0;const u=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<4){n/=1024;i++}return n.toFixed(n<10&&i>0?2:0)+' '+u[i]}

function toggleMenu(){document.getElementById('sider').classList.toggle('open');document.getElementById('backdrop').classList.toggle('show')}
function go(p){document.querySelectorAll('.nav a').forEach(x=>x.classList.remove('active'));const a=document.querySelector('.nav a[data-page="'+p+'"]');if(a)a.classList.add('active');document.querySelectorAll('.page').forEach(s=>s.classList.remove('active'));const pg=document.getElementById('page-'+p);if(pg)pg.classList.add('active');document.getElementById('sider').classList.remove('open');document.getElementById('backdrop').classList.remove('show')}
function nav(){document.querySelectorAll('.nav a').forEach(a=>{a.onclick=()=>{go(a.dataset.page);location.hash=a.dataset.page}})}
nav();
(function(){const h=(location.hash||'').replace('#','');if(['dash','settings','configs','diag','log'].indexOf(h)>=0)go(h)}());

function mkRow(f){const r=document.createElement('div');r.className='row';const l=document.createElement('label');l.textContent=f.label;r.appendChild(l);
 if(f.type==='toggle'){const sw=document.createElement('label');sw.className='switch';sw.innerHTML='<input type="checkbox" id="f_'+f.key+'"><span class="slider"></span>';r.appendChild(sw)}
 else if(f.type==='select'){const s=document.createElement('select');s.id='f_'+f.key;(f.opts||[]).forEach(o=>{const x=document.createElement('option');x.value=o;x.textContent=o;s.appendChild(x)});r.appendChild(s)}
 else{const i=document.createElement('input');i.id='f_'+f.key;i.type=f.type==='password'?'password':(f.type==='num'?'number':'text');r.appendChild(i)}
 return r}
function secCard(title){const c=document.createElement('div');c.className='card';c.style.marginTop='16px';const h=document.createElement('div');h.className='hd';h.textContent=title;c.appendChild(h);const b=document.createElement('div');b.className='bd';c.appendChild(b);return [c,b]}
function chatCard(){const c=document.createElement('div');c.className='card';c.style.marginTop='16px';const h=document.createElement('div');h.className='hd';h.textContent='Доступ к Telegram-боту';c.appendChild(h);const b=document.createElement('div');b.className='bd';b.innerHTML='<div class="lbl" style="font-size:12px;color:#8c8c8c;margin-bottom:10px;line-height:1.5">ID чатов, которым разрешено управлять ботом. Узнать свой ID: напишите @userinfobot в Telegram. После изменения — автоперезапуск.</div><div style="display:flex;gap:8px;margin-bottom:12px"><input type="text" id="chat-input" placeholder="515275977" style="flex:1;padding:8px 10px;border-radius:6px;border:1px solid #303030;background:#0a0a0a;color:#e6e9ef;font-size:13px;outline:none"><button class="mode-btn" style="flex:0 0 auto;padding:8px 16px" onclick="addChat()">Добавить</button></div><div id="chat-list" class="spin">Загрузка…</div>';c.appendChild(b);return c}
['subscription','telegram','routing','network','dpi'].forEach(k=>{const [c,b]=secCard(SEC[k]);FIELDS.filter(f=>f.s===k).forEach(f=>b.appendChild(mkRow(f)));form.appendChild(c);if(k==='telegram')form.appendChild(chatCard())});
const det=document.createElement('details');det.style.marginTop='16px';det.innerHTML='<summary>Тюнинг (расширенные параметры)</summary>';
const [tc,tb]=secCard(SEC.tuning);TUNING.forEach(f=>{tb.appendChild(mkRow(Object.assign({},f,{type:'num',s:'tuning'})))});det.appendChild(tc);form.appendChild(det);

for(const f of FIELDS){const el=document.getElementById('f_'+f.key);if(!el)continue;const v=VALUES[f.key]||'';if(f.type==='toggle')el.checked=(v==='yes');else el.value=v}
for(const f of TUNING){const el=document.getElementById('f_'+f.key);if(!el)continue;el.value=VALUES[f.key]||''}

function collect(){const o={};for(const f of FIELDS){const el=document.getElementById('f_'+f.key);if(f.type==='toggle')o[f.key]=el.checked?'yes':'no';else o[f.key]=el.value}for(const f of TUNING){o[f.key]=document.getElementById('f_'+f.key).value}return o}
async function save(){const r=await fetch(location.pathname+'?action=save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(collect())});let j;try{j=await r.json()}catch(e){toast('Ошибка сети',false);return}if(j.ok){toast('Сохранено, перезапуск…',true)}else{toast('Ошибка: '+(j.error||'?'),false)}}

async function refreshStatus(){let j;try{j=await(await fetch(location.pathname+'?action=status')).json()}catch(e){return}
 const xr=j.xray==='running';document.getElementById('st-xray').className='dot '+(xr?'ok':'err');document.getElementById('st-xray-t').textContent=xr?'Запущен':'Остановлен';
 document.getElementById('st-proxy').className='dot '+(j.proxy==='on'?'ok':'off');document.getElementById('st-proxy-t').textContent=j.proxy==='on'?'Вкл':'Выкл';
 document.getElementById('st-config').textContent=j.config||'—';document.getElementById('st-mode').textContent=(j.proxy==='on'?'VPN включён':'Прямой доступ');document.getElementById('btn-logout').style.display=j.auth?'':'none';const u=+j.up||0;document.getElementById('tr-uptime').textContent=u>0?('Аптайм: '+(Math.floor(u/86400)?Math.floor(u/86400)+'д ':'')+Math.floor(u%86400/3600)+'ч '+Math.floor(u%3600/60)+'м'):''}

async function setMode(m){const r=await fetch(location.pathname+'?action=mode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:m})});let j;try{j=await r.json()}catch(e){toast('Ошибка сети',false);return}if(j.ok){toast('Команда отправлена',true);setTimeout(refreshStatus,1500)}else{toast('Ошибка: '+j.error,false)}}

async function loadConfigs(){const j=await(await fetch(location.pathname+'?action=configs')).json();const el=document.getElementById('cfg-list');el.innerHTML='';
 if(!j.configs||!j.configs.length){el.innerHTML='<div class="spin">Конфигов нет</div>';return}
 j.configs.forEach(nm=>{const d=document.createElement('div');d.className='cfg';const nmEl=document.createElement('span');nmEl.className='nm';nmEl.textContent=nm;
  if(nm===j.current){d.className='cfg current';nmEl.innerHTML+='<span class="cur">● текущий</span>';}
  const p=document.createElement('span');p.className='ping';p.id='ping_'+nm;p.textContent='…';
  const b=document.createElement('button');b.textContent='Переключить';b.onclick=()=>{fetch(location.pathname+'?action=switch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:nm})}).then(r=>r.json()).then(x=>{toast(x.ok?'Переключаем…':'Ошибка: '+x.error,x.ok);setTimeout(loadConfigs,1500)})};
  d.appendChild(nmEl);d.appendChild(p);d.appendChild(b);el.appendChild(d)});
 doPing()}
async function doPing(){try{const j=await(await fetch(location.pathname+'?action=ping')).json();for(const k in (j.pings||{})){const el=document.getElementById('ping_'+k);if(!el)continue;const v=j.pings[k];el.textContent=(v==null||v<0)?'—':v+' ms';el.style.color=(v==null||v<0)?'#595959':(v<100?'#52c41a':(v<250?'#faad14':'#ff4d4f'))}}catch(e){}}

function esc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
function renderDiag(el,txt){const L=(txt||'').split('\n');let h='',cur=null,secs=[],summ=[];for(const ln of L){const m=ln.match(/^=== (.+) ===$/);if(m){if(cur)secs.push(cur);cur={t:m[1],it:[]};continue}if(/^=+$/.test(ln.trim())){if(cur){secs.push(cur);cur=null}continue}if(!ln.trim())continue;if(cur)cur.it.push(ln);else if(ln.includes('ВСЁ В ПОРЯДКЕ')||ln.includes('Ошибок:')||ln.includes('Предупреждений:'))summ.push(ln)}if(cur)secs.push(cur);if(summ.length){const c=summ[0].includes('❌')?'err':summ[0].includes('⚠️')?'warn':'ok';h+='<div class="card" style="margin-top:12px"><div class="bd" style="padding:16px"><div class="dg '+c+'" style="font-size:15px;font-weight:600">'+esc(summ.join(' ').replace(/^\s+/,''))+'</div></div></div>'}for(const s of secs){h+='<div class="card" style="margin-top:12px"><div class="hd">'+esc(s.t)+'</div><div class="bd" style="padding:8px 16px">';for(const it of s.it){const c=it.includes('❌')?'err':it.includes('⚠️')?'warn':it.includes('✅')?'ok':it.includes('ℹ️')?'info':'plain';h+='<div class="dg '+c+'">'+esc(it.replace(/^\s+/,''))+'</div>'}h+='</div></div>'}el.innerHTML=h||'<div class="spin">Нет данных</div>'}
async function runDiag(){const out=document.getElementById('diag-out');out.innerHTML='<div class="spin">Выполняется…</div>';let j;try{j=await(await fetch(location.pathname+'?action=diag')).json()}catch(e){out.innerHTML='<div class="dg err">Ошибка сети</div>';return}renderDiag(out,j.report||'')}

async function loadLog(){const j=await(await fetch(location.pathname+'?action=log')).json();document.getElementById('log-out').textContent=j.log||'(пусто)'}

const SAMPLES=[];let lastUp=null,lastDown=null;
function drawChart(){const svg=document.getElementById('chart');const W=600,H=160;let max=1;SAMPLES.forEach(s=>{if(s.u>max)max=s.u;if(s.d>max)max=s.d});
 const px=i=>i/((SAMPLES.length-1)||1)*(W-6)+3;
 function area(key){if(SAMPLES.length<2)return '';let p='M'+px(0)+' '+(H-3-SAMPLES[0][key]/max*(H-20));for(let i=1;i<SAMPLES.length;i++)p+=' L'+px(i)+' '+(H-3-SAMPLES[i][key]/max*(H-20));p+=' L'+px(SAMPLES.length-1)+' '+(H-3)+' L'+px(0)+' '+(H-3)+' Z';return p}
 svg.innerHTML='<line x1="3" y1="'+(H-3)+'" x2="'+(W-3)+'" y2="'+(H-3)+'" stroke="#303030"/>'
  +(SAMPLES.length>1?'<path d="'+area('d')+'" fill="rgba(24,144,255,.25)" stroke="#1890ff" stroke-width="1.5"/>':'')
  +(SAMPLES.length>1?'<path d="'+area('u')+'" fill="rgba(19,194,194,.25)" stroke="#13c2c2" stroke-width="1.5"/>':'')}
async function pollTraffic(){let j;try{j=await(await fetch(location.pathname+'?action=traffic')).json()}catch(e){return}
 if(j.error){document.getElementById('tr-err').textContent=j.error;return}document.getElementById('tr-err').textContent='';
 document.getElementById('tr-up').textContent=fmtB(j.up);document.getElementById('tr-down').textContent=fmtB(j.down);
 if(lastUp!=null){const du=Math.max(0,j.up-lastUp),dd=Math.max(0,j.down-lastDown);const spU=du/2,spD=dd/2;
  document.getElementById('sp-up').textContent=fmtB(spU)+'/s';document.getElementById('sp-down').textContent=fmtB(spD)+'/s';
  SAMPLES.push({u:spU,d:spD});if(SAMPLES.length>60)SAMPLES.shift();drawChart()}
 lastUp=j.up;lastDown=j.down}

refreshStatus();loadConfigs();loadDomains();loadChats();loadLog();setInterval(refreshStatus,5000);setInterval(loadLog,8000);setInterval(pollTraffic,2000);pollTraffic();

async function logout(){await fetch(location.pathname+'?action=logout');location.reload()}
async function updateSub(){const r=await fetch(location.pathname+'?action=update',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});let j;try{j=await r.json()}catch(e){return}toast(j.ok?'Обновление подписки запущено':'Ошибка',!!j.ok)}
async function upgradeArgus(){const r=await fetch(location.pathname+'?action=upgrade',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});let j;try{j=await r.json()}catch(e){return}toast(j.ok?'Самообновление запущено (см. лог)':'Ошибка',!!j.ok)}
let ALL_DOMAINS=[];let DOMAINS_EXPANDED=false;
function renderDomains(){const q=(document.getElementById('split-search').value||'').toLowerCase();const el=document.getElementById('split-list');const more=document.getElementById('split-more');let list=ALL_DOMAINS.filter(d=>d.toLowerCase().includes(q));if(!list.length){el.innerHTML='<div class="lbl" style="font-size:12px;color:#595959">Ничего не найдено</div>';more.style.display='none';return}const total=list.length;if(!DOMAINS_EXPANDED&&total>5)list=list.slice(0,5);el.innerHTML='';list.forEach(d=>{const row=document.createElement('div');row.className='cfg';const nm=document.createElement('span');nm.className='nm';nm.textContent=d;const b=document.createElement('button');b.textContent='Удалить';b.style.cssText='background:transparent;color:#ff4d4f;border:1px solid #ff4d4f';b.onclick=()=>delDomain(d);row.appendChild(nm);row.appendChild(b);el.appendChild(row)});if(total>5&&!q){more.style.display='block';more.innerHTML='<button class="mode-btn" style="flex:0 0 auto;padding:6px 16px" onclick="toggleDomains()">'+(DOMAINS_EXPANDED?'Свернуть':'Показать все ('+total+')')+'</button>'}else{more.style.display='none'}}
function toggleDomains(){DOMAINS_EXPANDED=!DOMAINS_EXPANDED;renderDomains()}
async function loadDomains(){let j;try{j=await(await fetch(location.pathname+'?action=split')).json()}catch(e){return}ALL_DOMAINS=j.domains||[];renderDomains()}
async function addDomain(){const d=document.getElementById('split-input').value.trim();if(!d){toast('Введите домен',false);return}let j;try{j=await(await fetch(location.pathname+'?action=splitadd',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({domain:d})})).json()}catch(e){return}if(j.ok){document.getElementById('split-input').value='';loadDomains();toast('Домен добавлен',true)}else{toast('Ошибка: '+(j.error||'?'),false)}}
async function delDomain(d){let j;try{j=await(await fetch(location.pathname+'?action=splitdel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({domain:d})})).json()}catch(e){return}if(j.ok){loadDomains();toast('Удалён',true)}else{toast('Ошибка',false)}}
async function loadChats(){let j;try{j=await(await fetch(location.pathname+'?action=chats')).json()}catch(e){return}const el=document.getElementById('chat-list');el.innerHTML='';if(!j.chats||!j.chats.length){el.innerHTML='<div class="lbl" style="font-size:12px;color:#595959">Пока никого</div>';return}j.chats.forEach(c=>{const row=document.createElement('div');row.className='cfg';const nm=document.createElement('span');nm.className='nm';nm.textContent=c;const b=document.createElement('button');b.textContent='Удалить';b.style.cssText='background:transparent;color:#ff4d4f;border:1px solid #ff4d4f';b.onclick=()=>delChat(c);row.appendChild(nm);row.appendChild(b);el.appendChild(row)})}
async function addChat(){const c=document.getElementById('chat-input').value.trim();if(!c){toast('Введите chat id',false);return}let j;try{j=await(await fetch(location.pathname+'?action=chatadd',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({chat:c})})).json()}catch(e){return}if(j.ok){document.getElementById('chat-input').value='';loadChats();toast('Добавлен, перезапуск…',true)}else{toast('Ошибка: '+(j.error||'?'),false)}}
async function delChat(c){let j;try{j=await(await fetch(location.pathname+'?action=chatdel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({chat:c})})).json()}catch(e){return}if(j.ok){loadChats();toast('Удалён, перезапуск…',true)}else{toast('Ошибка',false)}}
</script></body></html>
HTML_BODY
}

# ============================ РОУТИНГ =======================================

case "$METHOD" in
    POST)
        case "$QUERY" in
            action=login)  do_login ;;
            action=save)   do_save ;;
            action=switch) do_switch ;;
            action=mode)   do_mode ;;
            action=update) do_update ;;
            action=upgrade) do_upgrade ;;
            action=splitadd) do_split_add ;;
            action=splitdel) do_split_del ;;
            action=chatadd) do_chat_add ;;
            action=chatdel) do_chat_del ;;
            action=logout) do_logout ;;
            *) error_json "неизвестное действие" ;;
        esac ;;
    GET)
        case "$QUERY" in
            action=status) do_status ;;
            action=configs) do_configs ;;
            action=diag)   do_diag ;;
            action=log)    do_log ;;
            action=traffic) do_traffic ;;
            action=split)   do_split ;;
            action=chats)   do_chats ;;
            action=pings)   do_pings ;;
            action=ping)    do_ping ;;
            action=logout) do_logout ;;
            *)
                if authed; then main_page; else login_page; fi ;;
        esac ;;
    *)
        emit_headers json; printf '{"ok":false,"error":"method not allowed"}\n' ;;
esac
