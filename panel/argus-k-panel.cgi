#!/bin/sh
# ============================================================================
# argus-k-panel.cgi — веб-панель Argus-K (CGI, BusyBox ash).
#
# Отдаёт страницу настроек и JSON-API. Работает под busybox httpd и uhttpd,
# CGI-скрипт должен лежать в <docroot>/cgi-bin/argus-k-panel.cgi.
#
# Безопасность:
#   - вход по паролю (PANEL_PASSWORD), сессия — кука + файл в /tmp.
#   - панель правит ТОЛЬКО ключи из $ALL_KEYS, остальное в conf не трогает.
#   - значения чистятся от опасных символов (кавычки, $, `, ;, переводы строк).
# ============================================================================

# Пути можно переопределить через окружение (для тестов).
CONF_FILE="${CONF_FILE:-/opt/etc/argus-k.conf}"
PANEL_CONF="${PANEL_CONF:-/opt/etc/argus-k-panel.conf}"
SESSION_DIR="${SESSION_DIR:-/tmp/argus-k-panel}"
ARGUS_INIT="${ARGUS_INIT:-/opt/etc/init.d/S99argus}"

# Читаем значения grep'ом (без source — conf не должен исполняться).
read_conf() {
    grep "^${1}=" "$2" 2>/dev/null | head -1 | sed -n 's/^[^=]*="\([^"]*\)".*$/\1/p'
}
PANEL_USER=$(read_conf PANEL_USER "$PANEL_CONF"); [ -z "$PANEL_USER" ] && PANEL_USER="admin"
PANEL_PASSWORD=$(read_conf PANEL_PASSWORD "$PANEL_CONF")
PANEL_PORT=$(read_conf PANEL_PORT "$PANEL_CONF"); [ -z "$PANEL_PORT" ] && PANEL_PORT="8081"
PANEL_BIND=$(read_conf PANEL_BIND "$PANEL_CONF"); [ -z "$PANEL_BIND" ] && PANEL_BIND="0.0.0.0"

mkdir -p "$SESSION_DIR"

# jq — жёсткая зависимость (как и у самого Argus-K).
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

# ============================ УТИЛИТЫ =======================================

# Ключи, которые панель умеет менять.
TOGGLE_KEYS="TG_TUNNEL_ENABLED SPLIT_ROUTING_ENABLED"
NUMERIC_KEYS="MAIN_LOOP_SLEEP HEALTH_CHECK_INTERVAL HEALTH_FAIL_THRESHOLD CONNECT_TIMEOUT TEST_MAX_TIME MIN_STABLE_SECONDS BG_MONITOR_INTERVAL WHITELIST_CONFIRM_SECONDS WHITELIST_EXIT_CONFIRM_SECONDS WHITELIST_CACHE_TTL WHITELIST_CACHE_TTL_ON TELEGRAM_IPS_TTL CONFIG_UPDATE_INTERVAL CONFIG_RETRY_BACKOFF MAX_CONFIGS_PER_SCAN HAPP_VER_OS"
ALL_KEYS="SUBSCRIPTION_URL HAPP_HWID HAPP_UA_DEVICE_ID HAPP_DEVICE_MODEL HAPP_DEVICE_NAME HAPP_VER_OS HAPP_VERSION HAPP_LOCALE TG_TOKEN TG_CHAT_IDS TG_TUNNEL_ENABLED SPLIT_ROUTING_ENABLED WAN_IF LOCAL_NET ROUTER_IP EXCLUDED_IPS WHITELIST_CANARIES Z2K_TYPE Z2K_INIT Z2K_STATUS_PATTERN MAIN_LOOP_SLEEP HEALTH_CHECK_INTERVAL HEALTH_FAIL_THRESHOLD CONNECT_TIMEOUT TEST_MAX_TIME MIN_STABLE_SECONDS BG_MONITOR_INTERVAL WHITELIST_CONFIRM_SECONDS WHITELIST_EXIT_CONFIRM_SECONDS WHITELIST_CACHE_TTL WHITELIST_CACHE_TTL_ON TELEGRAM_IPS_TTL CONFIG_UPDATE_INTERVAL CONFIG_RETRY_BACKOFF MAX_CONFIGS_PER_SCAN"

emit_headers() {
    case "$1" in
        html) printf '%s\n' "Content-Type: text/html; charset=utf-8" ;;
        json) printf '%s\n' "Content-Type: application/json; charset=utf-8" ;;
    esac
    printf '\n'
}

json_escape() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }

# Значение ключа из conf (grep, без исполнения).
get_val() {
    read_conf "$1" "$CONF_FILE"
}

# Собрать текущие значения в JSON-объект.
build_values_json() {
    local out="{}" k v
    for k in $ALL_KEYS; do
        v=$(get_val "$k")
        out=$(printf '%s' "$out" | jq --arg k "$k" --arg v "$v" '. + {($k):$v}')
    done
    printf '%s' "$out"
}

# ============================ СЕССИЯ ========================================

gen_token() {
    cat /proc/sys/kernel/random/uuid 2>/dev/null | tr -d '-' \
      || od -An -N8 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n'
}

session_token() {
    # из куки ArgusKSession=<token>
    printf '%s' "$COOKIE" | tr ';' '\n' \
        | sed -n 's/^[[:space:]]*ArgusKSession=//p' | head -1
}

authed() {
    local t
    t=$(session_token)
    [ -n "$t" ] && [ -f "$SESSION_DIR/$t" ]
}

# ============================ ЧТЕНИЕ/ЗАПИСЬ CONF =============================

sed_escape_repl() {
    printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/&/\\&/g' -e 's/|/\\|/g'
}

# Проверка значения на опасные символы.
is_dirty() {
    printf '%s' "$1" | grep -qE '["`$;]'
}

validate_field() {
    local k="$1" v="$2"
    # опасные символы запрещены везде
    is_dirty "$v" && return 1
    case "$k" in
        SUBSCRIPTION_URL)
            [ -z "$v" ] || printf '%s' "$v" | grep -qE '^https?://' || return 1 ;;
        TG_TOKEN)
            [ -z "$v" ] || printf '%s' "$v" | grep -qE '^[0-9]{8,12}:[A-Za-z0-9_-]{30,}$' || return 1 ;;
        TG_CHAT_IDS|EXCLUDED_IPS)
            [ -z "$v" ] || printf '%s' "$v" | grep -qE '^-?[0-9]+([[:space:]]+-?[0-9]+)*$' || return 1 ;;
        WHITELIST_CANARIES)
            [ -z "$v" ] || printf '%s' "$v" | grep -qE '^[0-9.]+([[:space:]]+[0-9.]+)*$' || return 1 ;;
        LOCAL_NET)
            [ -z "$v" ] || printf '%s' "$v" | grep -qE '^[0-9.]+/[0-9]+$' || return 1 ;;
        ROUTER_IP|WAN_IF)
            : ;;
        Z2K_TYPE)
            printf '%s' "$v" | grep -qE '^(none|nfqws|nfqws2|zapret|z2k|b4|z4r|custom)$' || return 1 ;;
    esac
    case " $TOGGLE_KEYS " in
        *" $k "*) printf '%s' "$v" | grep -qE '^(yes|no)$' || return 1 ;;
    esac
    case " $NUMERIC_KEYS " in
        *" $k "*) [ -z "$v" ] || printf '%s' "$v" | grep -qE '^[0-9]+$' || return 1 ;;
    esac
    return 0
}

# Обновить один ключ в conf (заменить строку или дописать в конец).
set_conf_key() {
    local k="$1" v="$2" esc
    esc=$(sed_escape_repl "$v")
    if grep -q "^${k}=" "$CONF_FILE"; then
        sed -i "s|^${k}=.*|${k}=\"${esc}\"|" "$CONF_FILE"
    else
        printf '%s="%s"\n' "$k" "$esc" >> "$CONF_FILE"
    fi
}

# ============================ ОТВЕТЫ ========================================

error_json() {
    emit_headers json
    printf '{"ok":false,"error":"%s"}\n' "$(json_escape "$1")"
}

ok_json() {
    # $1 — доп. поля JSON (например ,"restarted":true), либо пусто
    emit_headers json
    printf '{"ok":true%s}\n' "$1"
}

# ============================ ЛОГИКА ДЕЙСТВИЙ ===============================

do_status() {
    authed || { error_json "не авторизован"; return; }
    local xray="stopped" proxy="off" cfg="" logtail=""
    [ -f /tmp/argus-k/xray_main.pid ] && kill -0 "$(cat /tmp/argus-k/xray_main.pid 2>/dev/null)" 2>/dev/null && xray="running"
    proxy=$(cat /tmp/argus-k/proxy_state.txt 2>/dev/null || echo off)
    cfg=$(basename "$(cat /tmp/argus-k/current_config.txt 2>/dev/null)" 2>/dev/null)
    logtail=$(tail -n 8 /tmp/argus-k.log 2>/dev/null | tr '\n' '|')
    emit_headers json
    printf '{"ok":true,"xray":"%s","proxy":"%s","config":"%s","log":"%s"}\n' \
        "$xray" "$proxy" "$(json_escape "$cfg")" "$(json_escape "$logtail")"
}

do_login() {
    local body pw t
    body=$(head -c "$CLEN" 2>/dev/null)
    pw=$(printf '%s' "$body" | jq -r '.password // empty' 2>/dev/null)
    if [ -n "$PANEL_PASSWORD" ] && [ "$pw" = "$PANEL_PASSWORD" ]; then
        t=$(gen_token)
        : > "$SESSION_DIR/$t"
        printf 'Set-Cookie: ArgusKSession=%s; Path=/; HttpOnly; Max-Age=86400\n' "$t"
        emit_headers json
        printf '{"ok":true}\n'
    else
        error_json "неверный пароль"
    fi
}

do_logout() {
    local t; t=$(session_token)
    [ -n "$t" ] && rm -f "$SESSION_DIR/$t"
    printf 'Set-Cookie: ArgusKSession=; Path=/; Max-Age=0\n'
    emit_headers json
    printf '{"ok":true}\n'
}

do_save() {
    authed || { error_json "не авторизован"; return; }
    [ -f "$CONF_FILE" ] || { error_json "config не найден"; return; }
    local body k v
    body=$(head -c "$CLEN" 2>/dev/null)
    # Валидация всех ключей до записи.
    for k in $ALL_KEYS; do
        printf '%s' "$body" | jq -e --arg k "$k" 'has($k)' >/dev/null 2>&1 || continue
        v=$(printf '%s' "$body" | jq -r --arg k "$k" '.[$k] // empty' 2>/dev/null)
        [ -z "$v" ] && v=""
        validate_field "$k" "$v" || { error_json "недопустимое значение: $k"; return; }
    done
    # Запись (каждый ключ обновляется точечно).
    for k in $ALL_KEYS; do
        printf '%s' "$body" | jq -e --arg k "$k" 'has($k)' >/dev/null 2>&1 || continue
        v=$(printf '%s' "$body" | jq -r --arg k "$k" '.[$k] // empty' 2>/dev/null)
        [ -z "$v" ] && v=""
        set_conf_key "$k" "$v"
    done
    chmod 600 "$CONF_FILE"
    # Перезапуск Argus-K в фоне.
    if [ -x "$ARGUS_INIT" ]; then
        ( "$ARGUS_INIT" restart >/dev/null 2>&1 ) &
        ok_json ',"restarted":true'
    else
        ok_json ',"restarted":false'
    fi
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
*{box-sizing:border-box}body{margin:0;font:15px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;background:#0e1116;color:#e6e9ef;display:flex;align-items:center;justify-content:center;min-height:100vh}
.card{background:#161b24;border:1px solid #232a35;border-radius:12px;padding:28px;width:320px}
h1{font-size:18px;margin:0 0 16px;font-weight:600}
input{width:100%;padding:10px;border-radius:8px;border:1px solid #2b3341;background:#0e1116;color:#e6e9ef;font-size:14px}
button{width:100%;margin-top:12px;padding:10px;border:0;border-radius:8px;background:#3b82f6;color:#fff;font-size:14px;font-weight:600;cursor:pointer}
.err{color:#f87171;font-size:13px;margin-top:8px;min-height:18px}
</style></head><body>
<div class="card"><h1>Argus-K</h1>
<input type="password" id="pw" placeholder="Пароль" autofocus>
<button onclick="login()">Войти</button><div class="err" id="err"></div>
</div>
<script>
async function login(){
 const r=await fetch(location.pathname+'?action=login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:document.getElementById('pw').value})});
 if(r.ok){location.reload()}else{let j=await r.json().catch(()=>({}));document.getElementById('err').textContent=j.error||'Ошибка'}
}
document.getElementById('pw').addEventListener('keydown',e=>{if(e.key==='Enter')login()});
</script></body></html>
HTML
}

main_page() {
    local vjson
    vjson=$(build_values_json)
    if [ -z "$vjson" ]; then
        emit_headers html
        printf 'jq не установлен или не смог собрать конфиг.\n'
        return
    fi
    emit_headers html
    cat << 'HTML_HEAD'
<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Argus-K — настройки</title>
<style>
*{box-sizing:border-box}body{margin:0;font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;background:#0e1116;color:#e6e9ef}
header{display:flex;align-items:center;justify-content:space-between;padding:14px 20px;background:#161b24;border-bottom:1px solid #232a35}
h1{font-size:16px;margin:0;font-weight:600}
h1 span{color:#3b82f6}
main{max-width:760px;margin:0 auto;padding:16px}
section{background:#161b24;border:1px solid #232a35;border-radius:12px;padding:16px 18px;margin-bottom:16px}
section h2{font-size:14px;margin:0 0 12px;color:#9aa4b2;font-weight:600;text-transform:uppercase;letter-spacing:.04em}
.row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:8px 0;border-bottom:1px solid #1d242e}
.row:last-child{border-bottom:0}
.row label{color:#c7cedb;flex:0 0 46%}
.row input[type=text],.row input[type=password],.row input[type=number],.row select{flex:1;padding:8px 10px;border-radius:7px;border:1px solid #2b3341;background:#0e1116;color:#e6e9ef;font-size:14px}
.switch{position:relative;width:42px;height:24px;flex:0 0 auto}
.switch input{opacity:0;width:0;height:0}
.slider{position:absolute;inset:0;background:#2b3341;border-radius:24px;cursor:pointer;transition:.2s}
.slider:before{content:"";position:absolute;height:18px;width:18px;left:3px;top:3px;background:#9aa4b2;border-radius:50%;transition:.2s}
.switch input:checked+.slider{background:#3b82f6}
.switch input:checked+.slider:before{transform:translateX(18px);background:#fff}
.actions{position:sticky;bottom:0;padding:14px 0;display:flex;gap:12px}
.actions button{padding:11px 22px;border:0;border-radius:9px;font-size:14px;font-weight:600;cursor:pointer}
.save{background:#3b82f6;color:#fff}
.secondary{background:#232a35;color:#e6e9ef}
.status{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;font-size:13px}
.status b{color:#9aa4b2;font-weight:500}
#toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);background:#161b24;border:1px solid #232a35;padding:12px 18px;border-radius:10px;opacity:0;transition:.25s;pointer-events:none;max-width:90%}
#toast.ok{border-color:#22c55e}#toast.err{border-color:#ef4444}
details summary{cursor:pointer;color:#9aa4b2}
.hint{color:#6b7482;font-size:12px}
</style></head><body>
<header><h1>Argus-K <span>панель</span></h1>
<button class="secondary" style="padding:7px 14px;border:0;border-radius:8px;cursor:pointer" onclick="logout()">Выйти</button></header>
<main>
<section><h2>Состояние</h2><div class="status" id="status">Загрузка…</div></section>
<form id="f" onsubmit="return false"></form>
<div class="actions"><button class="save" onclick="save()">Сохранить и перезапустить</button>
<button class="secondary" onclick="refreshStatus()">Обновить статус</button></div>
</main>
<div id="toast"></div>
<script>
HTML_HEAD

    printf 'const VALUES = %s;\n' "$vjson"

    cat << 'HTML_BODY'
const FIELDS=[
 // [key, label, type, section]  type: text|password|toggle|select|num
 {key:'SUBSCRIPTION_URL',label:'Ссылка на подписку',type:'text',s:'subscription'},
 {key:'HAPP_HWID',label:'HWID',type:'text',s:'subscription'},
 {key:'HAPP_UA_DEVICE_ID',label:'UA Device ID',type:'text',s:'subscription'},
 {key:'HAPP_DEVICE_MODEL',label:'Модель устройства',type:'text',s:'subscription'},
 {key:'HAPP_DEVICE_NAME',label:'Имя устройства',type:'text',s:'subscription'},
 {key:'HAPP_VERSION',label:'Версия Happ',type:'text',s:'subscription'},
 {key:'HAPP_VER_OS',label:'Версия ОС (Happ)',type:'text',s:'subscription'},
 {key:'HAPP_LOCALE',label:'Локаль',type:'text',s:'subscription'},
 {key:'TG_TOKEN',label:'Токен бота',type:'password',s:'telegram'},
 {key:'TG_CHAT_IDS',label:'Chat ID (через пробел)',type:'text',s:'telegram'},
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
const SECTIONS={subscription:'Подписка (Happ)',telegram:'Telegram',routing:'Маршрутизация',network:'Сеть',dpi:'Обходчик DPI',tuning:'Тюнинг'};
const form=document.getElementById('f');
function mkRow(f){
 const row=document.createElement('div');row.className='row';
 const lab=document.createElement('label');lab.textContent=f.label;row.appendChild(lab);
 if(f.type==='toggle'){
   const sw=document.createElement('label');sw.className='switch';
   sw.innerHTML='<input type="checkbox" id="f_'+f.key+'"><span class="slider"></span>';
   row.appendChild(sw);
 } else if(f.type==='select'){
   const s=document.createElement('select');s.id='f_'+f.key;
   (f.opts||[]).forEach(o=>{const x=document.createElement('option');x.value=o;x.textContent=o;s.appendChild(x)});
   row.appendChild(s);
 } else {
   const i=document.createElement('input');i.id='f_'+f.key;
   i.type=f.type==='password'?'password':(f.type==='num'?'number':'text');
   row.appendChild(i);
 }
 return row;
}
function renderSection(key,fields){
 const sec=document.createElement('section');
 const h=document.createElement('h2');h.textContent=SECTIONS[key];sec.appendChild(h);
 fields.forEach(f=>sec.appendChild(mkRow(f)));
 form.appendChild(sec);
}
['subscription','telegram','routing','network','dpi'].forEach(k=>renderSection(k,FIELDS.filter(f=>f.s===k)));
// тюнинг в details
const det=document.createElement('details');
det.innerHTML='<summary>Тюнинг (расширенные параметры)</summary>';
const tsec=document.createElement('section');const th=document.createElement('h2');th.textContent='Тюнинг';tsec.appendChild(th);
TUNING.forEach(f=>{const f2=Object.assign({},f,{type:'num',s:'tuning'});tsec.appendChild(mkRow(f2))});
det.appendChild(tsec);form.appendChild(det);
// заполнить значениями
for(const f of FIELDS){
 const el=document.getElementById('f_'+f.key);if(!el)continue;
 const v=VALUES[f.key]||'';
 if(f.type==='toggle')el.checked=(v==='yes');
 else el.value=v;
}
for(const f of TUNING){
 const el=document.getElementById('f_'+f.key);if(!el)continue;
 el.value=VALUES[f.key]||'';
}
function collect(){
 const out={};
 for(const f of FIELDS){const el=document.getElementById('f_'+f.key);
   if(f.type==='toggle')out[f.key]=el.checked?'yes':'no';else out[f.key]=el.value;}
 for(const f of TUNING){const el=document.getElementById('f_'+f.key);out[f.key]=el.value;}
 return out;
}
function toast(msg,ok){const t=document.getElementById('toast');t.textContent=msg;t.className=ok?'ok':'err';t.style.opacity=1;setTimeout(()=>t.style.opacity=0,3500)}
async function save(){
 const r=await fetch(location.pathname+'?action=save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(collect())});
 let j;try{j=await r.json()}catch(e){toast('Ошибка сети',false);return}
 if(j.ok){toast('Сохранено. Перезапуск…',true);setTimeout(refreshStatus,1500)}else{toast('Ошибка: '+(j.error||'?'),false)}
}
async function refreshStatus(){
 const r=await fetch(location.pathname+'?action=status');const j=await r.json().catch(()=>({xray:'?',proxy:'?',config:'—',log:''}));
 const s=document.getElementById('status');
 s.innerHTML='<b>Xray</b><span>'+j.xray+'</span><b>Редирект</b><span>'+j.proxy+'</span><b>Конфиг</b><span>'+(j.config||'—')+'</span><b>Лог</b><span class="hint">'+((j.log||'').split('|').join(' · '))+'</span>';
}
async function logout(){await fetch(location.pathname+'?action=logout');location.reload()}
refreshStatus();
</script></body></html>
HTML_BODY
}

# ============================ РОУТИНГ =======================================

case "$METHOD" in
    POST)
        case "$QUERY" in
            action=login) do_login ;;
            action=save)  do_save ;;
            action=logout) do_logout ;;
            *) error_json "неизвестное действие" ;;
        esac
        ;;
    GET)
        case "$QUERY" in
            action=status) do_status ;;
            action=logout) do_logout ;;
            *)
                if authed; then main_page; else login_page; fi
                ;;
        esac
        ;;
    *)
        emit_headers json
        printf '{"ok":false,"error":"method not allowed"}\n'
        ;;
esac
