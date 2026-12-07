"""Local web GUI for Inbox Manager (Flask).

A tiny web app bound to 127.0.0.1 — opens in your browser, so copy / paste /
select work on any keyboard layout. Manage mailboxes and sender keywords, paste
one or many "mail:pass" lines, and test the IMAP connection.

Writes to the same SQLite store as the bot (the worker re-reads accounts about
every 15 seconds, so changes apply without a restart).

    python gui.py
"""
from __future__ import annotations

import json
import threading
import webbrowser
from pathlib import Path

from flask import Flask, jsonify, render_template_string, request

from src.crypto import Cipher
from src.imap_client import ImapAccountClient, check_proxy, parse_proxy_line
from src.storage import Storage, guess_imap

BASE = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = 8765
DELETE_MODES = ("trash", "permanent", "off")


def _read_config() -> dict:
    cfg = BASE / "config.json"
    if cfg.exists():
        try:
            return json.loads(cfg.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _default_mode() -> str:
    """Standard deletion mode for newly added mailboxes (from config.json)."""
    m = _read_config().get("defaults", {}).get("delete_mode", "permanent")
    return m if m in DELETE_MODES else "permanent"


def _paths() -> tuple[Path, Path]:
    st = _read_config().get("storage", {})
    db = BASE / st.get("db_path", "data/inbox_manager.db")
    key = BASE / st.get("key_path", "secret.key")
    return db, key


def _proxy() -> dict | None:
    p = _read_config().get("proxy", {})
    if not p.get("enabled") or not p.get("host"):
        return None
    return {
        "host": p["host"],
        "port": int(p.get("port", 1080)),
        "user": p.get("user") or None,
        "password": p.get("password") or None,
    }


def parse_credential(line: str) -> tuple[str, str] | None:
    """Split 'mail:pass' on the FIRST colon. Returns (email, password) or None."""
    line = line.strip()
    if ":" not in line:
        return None
    email, password = line.split(":", 1)
    email = email.strip()
    if "@" not in email or not password:
        return None
    return email, password


db_path, key_path = _paths()
storage = Storage(db_path, Cipher(key_path))
app = Flask(__name__)


def _account_json(a) -> dict:
    return {
        "email": a.email,
        "password": a.password,
        "enabled": a.enabled,
        "delete_mode": a.delete_mode,
        "imap_host": a.imap_host,
        "imap_port": a.imap_port,
        "keywords": a.keywords,
    }


@app.get("/")
def index():
    return render_template_string(PAGE, modes=DELETE_MODES, default_mode=_default_mode())


@app.get("/api/accounts")
def api_accounts():
    # Served to localhost only; password included so you can copy mail:pass.
    return jsonify([_account_json(a) for a in storage.get_accounts()])


@app.post("/api/accounts")
def api_save():
    d = request.get_json(force=True)
    email = (d.get("email") or "").strip()
    password = d.get("password") or ""
    host = (d.get("host") or "").strip()
    port = int(d.get("port") or 993)
    mode = d.get("delete_mode") or _default_mode()
    if not email:
        return jsonify(error="Нужен e-mail"), 400

    if not host:
        guess = guess_imap(email)
        if not guess:
            return jsonify(error="Неизвестный провайдер — укажите IMAP хост"), 400
        host, port = guess

    exists = storage.account_exists(email)
    if exists:
        # empty password = keep the stored one
        storage.update_account(email, password or None, host, port, mode)
        return jsonify(ok=True, action="updated")
    if not password:
        return jsonify(error="Для нового ящика нужен пароль"), 400
    storage.add_account(email, password, host, port, mode)
    return jsonify(ok=True, action="added")


@app.post("/api/accounts/bulk")
def api_bulk():
    text = (request.get_json(force=True).get("text") or "")
    added = updated = 0
    bad: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parsed = parse_credential(line)
        if not parsed:
            bad.append(line.strip())
            continue
        email, password = parsed
        guess = guess_imap(email)
        if not guess:
            bad.append(f"{email} (неизвестный провайдер)")
            continue
        host, port = guess
        if storage.account_exists(email):
            storage.update_account(email, password, host, port)
            updated += 1
        else:
            storage.add_account(email, password, host, port, _default_mode())
            added += 1
    return jsonify(ok=True, added=added, updated=updated, bad=bad)


@app.delete("/api/accounts/<path:email>")
def api_delete(email: str):
    return jsonify(ok=storage.remove_account(email))


@app.post("/api/accounts/<path:email>/keywords")
def api_kw_add(email: str):
    kw = (request.get_json(force=True).get("keyword") or "").strip()
    if not kw:
        return jsonify(error="Пустое слово"), 400
    return jsonify(ok=storage.add_keyword(email, kw))


@app.delete("/api/accounts/<path:email>/keywords")
def api_kw_del(email: str):
    kw = (request.get_json(force=True).get("keyword") or "").strip()
    return jsonify(ok=storage.remove_keyword(email, kw))


@app.post("/api/test")
def api_test():
    d = request.get_json(force=True)
    email = (d.get("email") or "").strip()
    password = d.get("password") or ""
    host = (d.get("host") or "").strip()
    port = int(d.get("port") or 993)

    if not host:
        guess = guess_imap(email)
        if guess:
            host, port = guess
    # existing account with empty password -> use stored password
    if not password:
        acc = storage.get_account(email)
        if acc:
            password = acc.password
            host = host or acc.imap_host
            port = port or acc.imap_port
    if not (email and password and host):
        return jsonify(ok=False, message="Нужны e-mail, пароль и хост")

    proxy = storage.effective_proxy(_proxy())
    try:
        client = ImapAccountClient(host, port, email, password, proxy=proxy)
        client.connect()
        client.close()
        via = " (через прокси)" if proxy else ""
        return jsonify(ok=True, message=f"Подключение успешно: {email} @ {host}{via}")
    except Exception as e:  # noqa: BLE001 - surface the real reason
        return jsonify(ok=False, message=str(e))


@app.get("/api/traffic")
def api_traffic():
    return jsonify(storage.traffic_summary())


@app.get("/api/proxies")
def api_proxies():
    return jsonify(
        mode=storage.get_setting("proxy_mode", "off"),
        active_id=storage.get_setting("active_proxy_id"),
        items=storage.list_proxies(),
    )


@app.post("/api/proxies/bulk")
def api_proxies_bulk():
    text = request.get_json(force=True).get("text") or ""
    added = 0
    bad: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        p = parse_proxy_line(line)
        if not p:
            bad.append(line.strip())
            continue
        storage.add_proxy(p["host"], p["port"], p["user"], p["password"])
        added += 1
    return jsonify(ok=True, added=added, bad=bad)


@app.delete("/api/proxies/<int:proxy_id>")
def api_proxy_delete(proxy_id: int):
    return jsonify(ok=storage.remove_proxy(proxy_id))


@app.post("/api/proxies/mode")
def api_proxy_mode():
    on = bool(request.get_json(force=True).get("on"))
    storage.set_setting("proxy_mode", "on" if on else "off")
    return jsonify(ok=True, mode="on" if on else "off")


@app.post("/api/proxies/active")
def api_proxy_active():
    pid = request.get_json(force=True).get("id")
    storage.set_active_proxy(int(pid) if pid else None)
    return jsonify(ok=True)


@app.post("/api/proxies/<int:proxy_id>/check")
def api_proxy_check(proxy_id: int):
    p = storage.get_proxy(proxy_id)
    if not p:
        return jsonify(ok=False, message="Прокси не найден"), 404
    res = check_proxy(p)
    storage.set_proxy_status(proxy_id, res["status"])
    return jsonify(ok=res["imap993_ok"], **res)


PAGE = """<!doctype html>
<html lang="ru"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Inbox Manager</title>
<style>
  :root { --bg:#0f1115; --card:#1a1d24; --line:#2a2f3a; --fg:#e6e8ec; --mut:#9aa3b2;
          --acc:#4c8dff; --ok:#2faa5e; --bad:#d6484b; }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--fg);
         font-family:system-ui,Segoe UI,Roboto,sans-serif; }
  .wrap { max-width:1000px; margin:0 auto; padding:16px; display:grid;
          grid-template-columns:300px 1fr; gap:16px; }
  @media (max-width:760px){ .wrap{ grid-template-columns:1fr; } }
  h1 { font-size:18px; margin:4px 0 12px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:10px;
          padding:14px; margin-bottom:14px; }
  label { display:block; font-size:12px; color:var(--mut); margin:8px 0 3px; }
  input,select,textarea,button { font:inherit; }
  input,select,textarea { width:100%; padding:8px 10px; border-radius:7px;
          border:1px solid var(--line); background:#0d0f13; color:var(--fg); }
  textarea { resize:vertical; }
  button { cursor:pointer; border:1px solid var(--line); background:#232732;
          color:var(--fg); border-radius:7px; padding:8px 12px; }
  button.p { background:var(--acc); border-color:var(--acc); color:#fff; }
  button.d { background:#3a2326; border-color:#5a2e31; }
  .row { display:flex; gap:8px; flex-wrap:wrap; margin-top:10px; }
  .list { list-style:none; margin:0; padding:0; }
  .list li { padding:9px 10px; border:1px solid var(--line); border-radius:7px;
          margin-bottom:6px; cursor:pointer; font-size:14px; }
  .list li:hover { border-color:var(--acc); }
  .list li.sel { border-color:var(--acc); background:#172033; }
  .tag { display:inline-block; font-size:11px; color:var(--mut); margin-left:6px; }
  .kw { display:flex; gap:6px; flex-wrap:wrap; }
  .kw span { background:#232732; border:1px solid var(--line); border-radius:999px;
          padding:4px 10px; font-size:13px; }
  .kw span b { color:var(--bad); cursor:pointer; margin-left:6px; }
  #msg { font-size:13px; margin-top:8px; min-height:18px; }
  .ok{color:var(--ok);} .bad{color:var(--bad);}
  small { color:var(--mut); }
</style></head>
<body><div class="wrap">
  <div>
    <h1>Ящики</h1>
    <div class="card">
      <ul class="list" id="accs"></ul>
      <button onclick="clearForm()">+ Новый ящик</button>
    </div>
  </div>
  <div>
    <h1>Inbox Manager</h1>
    <div class="card">
      <label>Вставьте mail:pass (можно несколько строк)</label>
      <textarea id="bulk" rows="3" placeholder="user@web.de:пароль&#10;user2@gmx.de:пароль2"></textarea>
      <div class="row"><button class="p" onclick="bulkAdd()">Добавить из строк</button></div>
      <small>Разбивается по первому двоеточию. IMAP-хост определяется автоматически.</small>
    </div>

    <div class="card">
      <label>E-mail</label><input id="email">
      <label>Пароль <small>(лежит сохранённый; пусто при сохранении = не менять)</small></label>
      <div style="display:flex; gap:8px">
        <input id="pass" type="password" style="flex:1">
        <button onclick="copyCred()" title="Скопировать как mail:pass" style="white-space:nowrap">⧉ mail:pass</button>
      </div>
      <label><input type="checkbox" style="width:auto" onchange="pass.type=this.checked?'text':'password'"> показать пароль</label>
      <label>IMAP хост <small>(пусто = авто)</small></label><input id="host">
      <label>Порт</label><input id="port" value="993">
      <label>Режим удаления</label>
      <select id="mode">{% for m in modes %}<option {{'selected' if m==default_mode else ''}}>{{m}}</option>{% endfor %}</select>
      <div class="row">
        <button class="p" onclick="save()">Сохранить</button>
        <button onclick="testConn()">Проверить подключение</button>
        <button class="d" onclick="del()">Удалить</button>
      </div>
      <div id="msg"></div>
    </div>

    <div class="card">
      <label>Ключевые слова (отправитель/тема; пусто = пересылать всё; можно через запятую)</label>
      <div class="kw" id="kws"></div>
      <div class="row">
        <input id="kw" placeholder="например: rechnung, mahnung, @client.de"
               onkeydown="if(event.key==='Enter')addKw()">
        <button onclick="addKw()">Добавить</button>
      </div>
    </div>

    <div class="card">
      <label>Трафик <small>(оценка по размеру писем; через прокси фактически +10–30%)</small></label>
      <div id="traffic"><small>Загрузка...</small></div>
      <div class="row"><button onclick="loadTraffic()">Обновить</button></div>
    </div>

    <div class="card">
      <label><input type="checkbox" id="pxmode" style="width:auto" onchange="toggleMode()">
        использовать прокси</label>
      <label>Добавить прокси построчно — <small>ip:port или ip:port:login:pass</small></label>
      <textarea id="pxbulk" rows="3" placeholder="1.2.3.4:1080&#10;1.2.3.4:1080:login:pass"></textarea>
      <div class="row">
        <button class="p" onclick="addProxies()">Добавить</button>
        <button onclick="checkAll()">Проверить все (993)</button>
      </div>
      <ul class="list" id="pxlist"></ul>
      <small>Проверка: доступность прокси + выход на порт 993 (IMAP) через него.</small>
    </div>
  </div>
</div>
<script>
const $ = id => document.getElementById(id);
const DEFAULT_MODE = "{{default_mode}}";
let accounts = [], current = null;

async function api(method, url, body){
  const r = await fetch(url, {method,
    headers:{'Content-Type':'application/json'},
    body: body?JSON.stringify(body):undefined});
  return r.json();
}
function msg(t, cls){ const m=$('msg'); m.textContent=t; m.className=cls||''; }

async function load(){
  accounts = await api('GET','/api/accounts');
  const ul=$('accs'); ul.innerHTML='';
  accounts.forEach(a=>{
    const li=document.createElement('li');
    li.innerHTML = a.email + '<span class="tag">['+(a.enabled?'on':'off')+'] '+a.delete_mode+'</span>';
    if(current===a.email) li.className='sel';
    li.onclick=()=>select(a.email);
    ul.appendChild(li);
  });
}
function select(email){
  current=email;
  const a=accounts.find(x=>x.email===email);
  $('email').value=a.email; $('pass').value=a.password||'';
  $('host').value=a.imap_host; $('port').value=a.imap_port; $('mode').value=a.delete_mode;
  renderKw(a.keywords);
  load();
}
function clearForm(){
  current=null;
  ['email','pass','host','kw'].forEach(i=>$(i).value='');
  $('port').value='993'; $('mode').value=DEFAULT_MODE; renderKw([]); load();
}
function renderKw(list){
  const el=$('kws'); el.innerHTML='';
  (list||[]).forEach(k=>{
    const s=document.createElement('span');
    s.textContent=k;
    const b=document.createElement('b'); b.textContent='x';
    b.onclick=()=>delKw(k); s.appendChild(b); el.appendChild(s);
  });
}
async function save(){
  const r=await api('POST','/api/accounts',{
    email:$('email').value, password:$('pass').value, host:$('host').value,
    port:$('port').value, delete_mode:$('mode').value});
  if(r.error){ msg(r.error,'bad'); return; }
  msg(r.action==='added'?'Добавлен':'Обновлён','ok');
  current=$('email').value; load();
}
async function del(){
  if(!$('email').value) return;
  if(!confirm('Удалить ящик '+$('email').value+'?')) return;
  await api('DELETE','/api/accounts/'+encodeURIComponent($('email').value));
  clearForm(); msg('Удалён','ok');
}
async function bulkAdd(){
  const r=await api('POST','/api/accounts/bulk',{text:$('bulk').value});
  let t='Добавлено '+r.added+', обновлено '+r.updated;
  if(r.bad&&r.bad.length) t+='; не распознано: '+r.bad.length;
  msg(t, r.bad&&r.bad.length?'bad':'ok'); $('bulk').value=''; load();
}
async function copyCred(){
  const cred=$('email').value.trim()+':'+$('pass').value;
  if(!$('email').value.trim()){ msg('Нет e-mail','bad'); return; }
  try{ await navigator.clipboard.writeText(cred); msg('Скопировано: '+$('email').value,'ok'); }
  catch(e){
    const t=document.createElement('textarea'); t.value=cred; document.body.appendChild(t);
    t.select(); document.execCommand('copy'); t.remove(); msg('Скопировано','ok');
  }
}
async function testConn(){
  msg('Проверка подключения...','');
  const r=await api('POST','/api/test',{
    email:$('email').value, password:$('pass').value,
    host:$('host').value, port:$('port').value});
  msg(r.message, r.ok?'ok':'bad');
}
async function addKw(){
  if(!current){ msg('Сначала сохраните ящик','bad'); return; }
  const NL=String.fromCharCode(10);
  const parts=$('kw').value.replace(/,/g,NL).split(NL).map(s=>s.trim()).filter(Boolean);
  if(!parts.length) return;
  for(const p of parts){
    await api('POST','/api/accounts/'+encodeURIComponent(current)+'/keywords',{keyword:p});
  }
  $('kw').value=''; await load(); select(current);
  msg('Добавлено слов: '+parts.length,'ok');
}
async function delKw(kw){
  await api('DELETE','/api/accounts/'+encodeURIComponent(current)+'/keywords',{keyword:kw});
  await load(); select(current);
}
function hb(n){ n=Number(n||0); const u=['B','KB','MB','GB','TB']; let i=0;
  while(n>=1024&&i<u.length-1){ n/=1024; i++; } return (i?n.toFixed(1):n|0)+' '+u[i]; }
async function loadTraffic(){
  const t=await api('GET','/api/traffic');
  let h='Сегодня: ↓'+hb(t.today.down)+' ↑'+hb(t.today.up)+' · писем '+t.today.emails+'<br>'+
        'Всего: ↓'+hb(t.total.down)+' ↑'+hb(t.total.up)+' · писем '+t.total.emails;
  if(t.per_account&&t.per_account.length){
    h+='<hr style="border-color:#2a2f3a">';
    t.per_account.slice(0,15).forEach(a=>{ h+=a.email+': ↓'+hb(a.down)+' ↑'+hb(a.up)+'<br>'; });
  }
  $('traffic').innerHTML=h;
}
async function loadProxies(){
  const d=await api('GET','/api/proxies');
  $('pxmode').checked = d.mode==='on';
  const ul=$('pxlist'); ul.innerHTML='';
  (d.items||[]).forEach(p=>{
    const li=document.createElement('li'); li.style.cursor='default';
    const active=String(p.id)===String(d.active_id);
    const auth=p.has_pass?' 🔑':'';
    const head=document.createElement('label'); head.style.cursor='pointer';
    head.innerHTML='<input type="radio" name="px" '+(active?'checked':'')+
      ' style="width:auto" onclick="setActive('+p.id+')"> '+p.host+':'+p.port+auth+
      '  <small>'+(p.last_status||'не проверен')+'</small>';
    li.appendChild(head);
    const row=document.createElement('div'); row.className='row';
    const bc=document.createElement('button'); bc.textContent='Проверить'; bc.onclick=()=>checkProxy(p.id);
    const bd=document.createElement('button'); bd.className='d'; bd.textContent='Удалить'; bd.onclick=()=>delProxy(p.id);
    row.appendChild(bc); row.appendChild(bd); li.appendChild(row);
    ul.appendChild(li);
  });
}
async function addProxies(){
  const r=await api('POST','/api/proxies/bulk',{text:$('pxbulk').value});
  $('pxbulk').value='';
  msg('Прокси добавлено: '+r.added+(r.bad&&r.bad.length?'; не распознано: '+r.bad.length:''),
      r.bad&&r.bad.length?'bad':'ok');
  loadProxies();
}
async function delProxy(id){ await api('DELETE','/api/proxies/'+id); loadProxies(); }
async function setActive(id){ await api('POST','/api/proxies/active',{id:id}); }
async function toggleMode(){ await api('POST','/api/proxies/mode',{on:$('pxmode').checked});
  msg($('pxmode').checked?'Прокси включён':'Прокси выключен','ok'); }
async function checkProxy(id){
  msg('Проверка прокси...','');
  const r=await api('POST','/api/proxies/'+id+'/check');
  msg(r.status+(r.error?(' — '+r.error):''), r.imap993_ok?'ok':'bad'); loadProxies();
}
async function checkAll(){
  msg('Проверка всех прокси...','');
  const d=await api('GET','/api/proxies');
  for(const p of (d.items||[])){ await api('POST','/api/proxies/'+p.id+'/check'); }
  msg('Проверка завершена','ok'); loadProxies();
}
load(); loadTraffic(); loadProxies();
</script>
</body></html>"""


def main() -> None:
    url = f"http://{HOST}:{PORT}"
    print(f"Inbox Manager web GUI: {url}")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host=HOST, port=PORT, debug=False)


if __name__ == "__main__":
    main()
