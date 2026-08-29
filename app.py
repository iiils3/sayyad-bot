import asyncio
import base64
import hashlib
import hmac
import json
import os
import random
import re
import time
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from telethon import TelegramClient, functions
from telethon.sessions import StringSession

app = FastAPI(title='SAYYAD', version='1.0.0')

BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
API_ID = int(os.getenv('TELEGRAM_API_ID', '0') or '0')
API_HASH = os.getenv('TELEGRAM_API_HASH', '').strip()
OWNER_ENV = os.getenv('OWNER_CHAT_ID', '').strip()
SESSION_ENC_ENV = os.getenv('TELEGRAM_SESSION_ENC', '').strip()
SESSION_MASTER_KEY = os.getenv('SESSION_MASTER_KEY', '').strip()
ADMIN_KEY = os.getenv('ADMIN_KEY', '').strip()
EXTERNAL_HOST = os.getenv('RENDER_EXTERNAL_HOSTNAME', '').strip()
PUBLIC_BASE_URL = os.getenv('PUBLIC_BASE_URL', '').strip().rstrip('/')
if not PUBLIC_BASE_URL and EXTERNAL_HOST:
    PUBLIC_BASE_URL = f'https://{EXTERNAL_HOST}'

SESSION_FILE = Path('/tmp/sayyad_session.enc')
OWNER_FILE = Path('/tmp/sayyad_owner.txt')
owner_chat_id: str | None = OWNER_ENV or None
session_enc: str = SESSION_ENC_ENV
pending_auth: dict[str, Any] = {}
seen: set[str] = set()
stats = {'hunts': 0, 'checked': 0, 'found': 0, 'last_run': None}

WORDS = ['orbit','forge','pulse','swift','lumen','nova','vault','pixel','stack','cloud','noble','prime','craft','mesh','mint','flow','spark','drift','frame','logic','scope','quest','wave','byte','node','atlas','echo','zenith','vivid','apex','core','nexus','crown','pilot','boost','shift','link','grid','alpha','delta','vector','signal','glide','flare','brisk','fable','haven','ember','prism','rivet','quill','bloom','crest','tempo','muse','roam','clear','true','zen']
PREFIX = ['ne','ve','za','lu','no','vi','ex','ar','or','ka','sy','tri','quo','zen','neo','ava','ivo','uno']
SUFFIX = ['io','ly','ra','ro','ix','on','iq','sy','za','ex','ora','ify','bit','lab','hub','ai','go']
TRADEMARKS = {'telegram','google','apple','microsoft','openai','amazon','meta','facebook','instagram','whatsapp','rolex','nike','adidas','binance','tesla','netflix','spotify'}

def log_event(event: str, **data: Any) -> None:
    print(json.dumps({'event': event, **data}, ensure_ascii=False), flush=True)

def webhook_secret() -> str:
    return hashlib.sha256(('sayyad-webhook:' + BOT_TOKEN).encode()).hexdigest()[:48] if BOT_TOKEN else ''

def session_key() -> bytes:
    if not SESSION_MASTER_KEY:
        raise RuntimeError('SESSION_MASTER_KEY missing')
    key = base64.urlsafe_b64decode(SESSION_MASTER_KEY + '=' * (-len(SESSION_MASTER_KEY) % 4))
    if len(key) != 32:
        raise RuntimeError('SESSION_MASTER_KEY must decode to 32 bytes')
    return key

def encrypt_session(value: str) -> str:
    nonce = os.urandom(12)
    encrypted = AESGCM(session_key()).encrypt(nonce, value.encode(), b'sayyad-v1')
    return base64.urlsafe_b64encode(nonce + encrypted).decode().rstrip('=')

def decrypt_session(value: str) -> str:
    raw = base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
    return AESGCM(session_key()).decrypt(raw[:12], raw[12:], b'sayyad-v1').decode()

def current_session_string() -> str:
    global session_enc
    if not session_enc and SESSION_FILE.exists():
        try:
            session_enc = SESSION_FILE.read_text().strip()
        except Exception:
            pass
    if not session_enc:
        return ''
    try:
        return decrypt_session(session_enc)
    except Exception as exc:
        log_event('session_decrypt_failed', error=type(exc).__name__)
        return ''

def save_session_string(value: str) -> None:
    global session_enc
    session_enc = encrypt_session(value)
    SESSION_FILE.write_text(session_enc)
    log_event('session_saved_encrypted', length=len(session_enc))

def claim_owner(chat_id: str) -> None:
    global owner_chat_id
    owner_chat_id = chat_id
    OWNER_FILE.write_text(chat_id)
    log_event('OWNER_CLAIMED', chat_id=chat_id)

def load_owner() -> None:
    global owner_chat_id
    if not owner_chat_id and OWNER_FILE.exists():
        value = OWNER_FILE.read_text().strip()
        if value:
            owner_chat_id = value

def setup_key(chat_id: str) -> str:
    return hmac.new(BOT_TOKEN.encode(), f'setup:{chat_id}'.encode(), hashlib.sha256).hexdigest() if BOT_TOKEN else ''

def verify_setup_key(key: str) -> bool:
    load_owner()
    return bool(owner_chat_id and key and hmac.compare_digest(key, setup_key(owner_chat_id)))

async def bot_call(method: str, payload: dict[str, Any] | None = None) -> Any:
    if not BOT_TOKEN:
        raise RuntimeError('TELEGRAM_BOT_TOKEN missing')
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(f'https://api.telegram.org/bot{BOT_TOKEN}/{method}', json=payload or {})
    data = response.json()
    if not data.get('ok'):
        raise RuntimeError(data.get('description', 'Telegram Bot API error'))
    return data.get('result')

async def register_webhook() -> None:
    if not BOT_TOKEN or not PUBLIC_BASE_URL:
        log_event('webhook_skipped', bot=bool(BOT_TOKEN), public_base=bool(PUBLIC_BASE_URL))
        return
    url = f'{PUBLIC_BASE_URL}/telegram/{webhook_secret()}'
    result = await bot_call('setWebhook', {'url': url, 'allowed_updates': ['message','callback_query'], 'drop_pending_updates': False, 'max_connections': 20})
    log_event('webhook_registered', ok=bool(result), host=EXTERNAL_HOST or PUBLIC_BASE_URL)

def clean_username(value: str) -> str:
    return re.sub(r'[^a-z0-9_]', '', value.lower())[:32]

def pronounceable(value: str) -> bool:
    s = re.sub(r'[_0-9]', '', value)
    if len(s) < 4:
        return False
    vowels = len(re.findall(r'[aeiouy]', s))
    return vowels >= 1 and vowels / len(s) >= 0.18 and not re.search(r'[bcdfghjklmnpqrstvwxz]{4,}', s)

def score_username(value: str) -> int:
    s = clean_username(value)
    n = len(s)
    score = {5:25,6:22,7:18,8:14}.get(n, 8 if n == 9 else 3)
    word = s in WORDS
    brand = pronounceable(s)
    score += 25 if word else 20 if brand else 8
    score += 15 if brand else 4
    score += 7 if '_' not in s else 0
    score += 5 if not re.search(r'\d', s) else 0
    score += 3 if not re.search(r'(.)\1\1', s) else 0
    score += 15 if re.search(r'(ai|tech|pay|coin|bot|app|cloud|data|code|lab|hub|flow|link|node|byte)', s) else 12 if word else 10 if brand else 4
    score += 5 if brand else 1
    if any(tm in s for tm in TRADEMARKS):
        return 0
    if '_' in s:
        score -= 5
    if re.search(r'\d{3,}', s):
        score -= 8
    return max(0, min(100, score))

def estimate(value: str, score: int) -> dict[str, Any]:
    base = max(3.0, (score - 65) * 1.6 + (9 - len(value)) * 5)
    return {'quick':[round(base*0.45),round(base*0.75)],'fair':[round(base*0.8),round(base*1.45)],'patient':[round(base*1.4),round(base*2.5)],'confidence':58 if score>=90 else 48 if score>=85 else 38}

def candidate_pool(limit: int = 120) -> list[tuple[str,int]]:
    pool: set[str] = set()
    for word in WORDS:
        pool.add(word)
        for suffix in random.sample(SUFFIX, min(4, len(SUFFIX))):
            pool.add((word + suffix)[:9])
    while len(pool) < limit * 3:
        p, w, s = random.choice(PREFIX), random.choice(WORDS), random.choice(SUFFIX)
        pool.add((p + w[:max(2, 6-len(p))] + s)[:8])
    ranked = []
    for item in pool:
        u = clean_username(item)
        if 5 <= len(u) <= 9 and u not in seen:
            score = score_username(u)
            if score >= 82:
                ranked.append((u, score))
    ranked.sort(key=lambda x: x[1], reverse=True)
    return ranked[:limit]

def rpc_name(exc: Exception) -> str:
    return ' '.join([str(getattr(exc,'message','')), str(getattr(exc,'error_message','')), str(exc), type(exc).__name__]).upper()

async def create_user_client(session: str = '') -> TelegramClient:
    if not API_ID or not API_HASH:
        raise RuntimeError('Telegram API credentials missing')
    client = TelegramClient(StringSession(session), API_ID, API_HASH, connection_retries=2)
    await client.connect()
    return client

async def run_hunt(chat_id: str, max_checks: int = 10) -> None:
    stats['hunts'] += 1
    stats['last_run'] = int(time.time())
    session = current_session_string()
    if not session:
        await send_menu(chat_id, '⏳ لازم تربط حساب Telegram مرة واحدة قبل الفحص الحقيقي.')
        return
    await bot_call('sendMessage', {'chat_id': chat_id, 'text': '🎯 بدأت جولة صيد صغيرة ومحافظة على حدود Telegram…'})
    checked = 0
    found: list[tuple[str,int]] = []
    client = await create_user_client(session)
    try:
        if not await client.is_user_authorized():
            await send_menu(chat_id, '⚠️ جلسة Telegram تحتاج إعادة ربط.')
            return
        for username, score in candidate_pool():
            if checked >= max_checks:
                break
            seen.add(username)
            checked += 1
            stats['checked'] += 1
            try:
                available = await client(functions.account.CheckUsernameRequest(username=username))
                if available:
                    found.append((username, score))
            except Exception as exc:
                name = rpc_name(exc)
                if 'USERNAME_PURCHASE_AVAILABLE' in name or 'USERNAME_OCCUPIED' in name or 'USERNAME_INVALID' in name:
                    continue
                if 'FLOOD_WAIT' in name:
                    await bot_call('sendMessage', {'chat_id': chat_id, 'text': '⏳ Telegram طلب تهدئة مؤقتة. وقفت الجولة بأمان حتى ما نخاطر بالحساب.'})
                    break
                log_event('username_check_error', kind=type(exc).__name__)
    finally:
        await client.disconnect()
    if not found:
        await bot_call('sendMessage', {'chat_id': chat_id, 'text': f'فحصت {checked} مرشحين ممتازين، وماكو صيدة متاحة بهالجولة. ما أرسل أسماء تعبانة 😅'})
        return
    stats['found'] += len(found)
    for username, score in found:
        e = estimate(username, score)
        text = f"🎯 @{username}\n⭐ الجودة: {score}/100\n✅ Telegram: متاح لحظة الفحص\n💰 تقدير V1 (TON)\n• بيع سريع: {e['quick'][0]}–{e['quick'][1]}\n• سوق عادل: {e['fair'][0]}–{e['fair'][1]}\n• انتظار مشتري: {e['patient'][0]}–{e['patient'][1]}\n📊 الثقة: {e['confidence']}% — تقدير خوارزمي أولي"
        await bot_call('sendMessage', {'chat_id': chat_id, 'text': text})

async def send_menu(chat_id: str, text: str) -> None:
    ready = bool(current_session_string())
    rows: list[list[dict[str,str]]] = []
    if ready:
        rows.append([{'text':'🎯 ابدأ الصيد','callback_data':'hunt'},{'text':'📊 الحالة','callback_data':'status'}])
    else:
        if PUBLIC_BASE_URL:
            rows.append([{'text':'🔐 ربط حساب Telegram','url':f'{PUBLIC_BASE_URL}/setup?k={setup_key(chat_id)}'}])
        rows.append([{'text':'📊 الحالة','callback_data':'status'}])
    await bot_call('sendMessage', {'chat_id': chat_id, 'text': text, 'reply_markup': {'inline_keyboard': rows}})

def status_text() -> str:
    return f"📊 SAYYAD\nBotFather: {'✅' if BOT_TOKEN else '❌'}\nTelegram API: {'✅' if API_ID and API_HASH else '❌'}\nMTProto Session: {'✅' if current_session_string() else '⏳'}\nجولات الصيد: {stats['hunts']}\nتم فحص: {stats['checked']}\nصيدات متاحة: {stats['found']}"

SETUP_HTML = '''<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>SAYYAD — ربط Telegram</title><style>body{margin:0;background:#07110e;color:#e7f5ef;font-family:system-ui,-apple-system,sans-serif;min-height:100vh;display:grid;place-items:center}.card{width:min(92vw,460px);background:#0d1c17;border:1px solid #1e3a31;border-radius:22px;padding:22px;box-sizing:border-box}h1{margin:0 0 6px;font-size:24px}.sub{color:#9bb7ad;font-size:14px;line-height:1.7;margin-bottom:20px}.step{display:none}.step.active{display:block}label{display:block;margin:12px 0 7px}input{width:100%;box-sizing:border-box;background:#08130f;border:1px solid #28483d;color:#fff;border-radius:13px;padding:13px;font-size:16px;direction:ltr}button{width:100%;margin-top:14px;border:0;border-radius:13px;padding:13px;font-size:16px;font-weight:700;background:#23c88b;color:#062017}.msg{margin-top:14px;min-height:22px;color:#b8d2c8}.bad{color:#ff9d9d}.ok{color:#76e6b9}.note{font-size:12px;color:#78958b;line-height:1.6;margin-top:18px}</style></head><body><main class="card"><h1>🎯 SAYYAD</h1><div class="sub">ربط حساب Telegram للفحص الحقيقي. رمز الدخول وكلمة مرور 2FA تُستخدم لهذه الجلسة فقط ولا تُعرض داخل البوت.</div><section id="s1" class="step active"><label>رقم Telegram مع مفتاح الدولة</label><input id="phone" placeholder="+9647XXXXXXXXX"><button onclick="sendCode()">إرسال الرمز</button></section><section id="s2" class="step"><label>رمز Telegram</label><input id="code" inputmode="numeric" placeholder="12345"><button onclick="verifyCode()">تحقق</button></section><section id="s3" class="step"><label>كلمة مرور 2FA</label><input id="password" type="password"><button onclick="verifyPassword()">إكمال الربط</button></section><div id="msg" class="msg"></div><div class="note">لا ترسل رمز Telegram أو كلمة مرورك داخل المحادثة. أدخلها هنا فقط.</div></main><script>const key=new URLSearchParams(location.search).get('k')||'';const msg=(t,c='')=>{const e=document.getElementById('msg');e.textContent=t;e.className='msg '+c};const step=n=>{document.querySelectorAll('.step').forEach(x=>x.classList.remove('active'));document.getElementById('s'+n).classList.add('active')};async function post(path,body){const r=await fetch(path,{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({...body,key})});const d=await r.json();if(!r.ok)throw new Error(d.detail||d.error||'تعذر تنفيذ الطلب');return d}async function sendCode(){try{msg('جاري إرسال الرمز…');await post('/setup/send-code',{phone:document.getElementById('phone').value});step(2);msg('تم إرسال الرمز من Telegram.','ok')}catch(e){msg(e.message,'bad')}}async function verifyCode(){try{msg('جاري التحقق…');const d=await post('/setup/verify-code',{code:document.getElementById('code').value});if(d.need_password){step(3);msg('الحساب محمي بـ2FA.','ok')}else done()}catch(e){msg(e.message,'bad')}}async function verifyPassword(){try{msg('جاري التحقق…');await post('/setup/verify-password',{password:document.getElementById('password').value});done()}catch(e){msg(e.message,'bad')}}function done(){document.querySelector('.card').innerHTML='<h1>✅ تم الربط</h1><div class="sub">ارجع إلى بوت SAYYAD. صار الفحص الحقيقي جاهز.</div>'}</script></body></html>'''

@app.on_event('startup')
async def startup() -> None:
    load_owner()
    global session_enc
    if not session_enc and SESSION_FILE.exists():
        session_enc = SESSION_FILE.read_text().strip()
    try:
        await register_webhook()
    except Exception as exc:
        log_event('webhook_register_failed', error=str(exc)[:160])

@app.get('/', response_class=HTMLResponse)
async def root() -> str:
    return '<!doctype html><html lang="ar" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><body style="background:#07110e;color:#dff5ec;font-family:system-ui;padding:32px"><h1>🎯 SAYYAD</h1><p>Telegram Username Hunter — Render Edition</p><p>التحكم من البوت فقط.</p></body></html>'

@app.get('/health')
async def health() -> dict[str,Any]:
    return {'ok':True,'bot_configured':bool(BOT_TOKEN),'api_configured':bool(API_ID and API_HASH),'session_configured':bool(current_session_string()),'owner_configured':bool(owner_chat_id),'public_base_configured':bool(PUBLIC_BASE_URL)}

@app.get('/admin/session')
async def admin_session(k: str = '') -> dict[str,Any]:
    if not ADMIN_KEY or not hmac.compare_digest(k, ADMIN_KEY):
        raise HTTPException(403,'forbidden')
    return {'session_enc':session_enc,'owner_chat_id':owner_chat_id or ''}

@app.get('/setup', response_class=HTMLResponse)
async def setup(k: str = '') -> str:
    if not verify_setup_key(k):
        raise HTTPException(403,'رابط الإعداد غير صالح')
    return SETUP_HTML

@app.post('/setup/send-code')
async def send_code(request: Request) -> JSONResponse:
    body = await request.json()
    if not verify_setup_key(str(body.get('key',''))):
        raise HTTPException(403,'unauthorized')
    phone = re.sub(r'\s+','',str(body.get('phone','')))
    if not re.fullmatch(r'\+?[1-9]\d{7,14}', phone):
        raise HTTPException(400,'رقم الهاتف غير صحيح')
    client = await create_user_client('')
    try:
        sent = await client.send_code_request(phone)
        pending_auth.clear()
        pending_auth.update({'phone':phone,'phone_code_hash':sent.phone_code_hash,'session':client.session.save(),'expires_at':time.time()+600})
        return JSONResponse({'ok':True})
    finally:
        await client.disconnect()

@app.post('/setup/verify-code')
async def verify_code(request: Request) -> JSONResponse:
    body = await request.json()
    if not verify_setup_key(str(body.get('key',''))):
        raise HTTPException(403,'unauthorized')
    if not pending_auth or pending_auth.get('expires_at',0) < time.time():
        raise HTTPException(400,'انتهت صلاحية جلسة تسجيل الدخول')
    code = re.sub(r'\s+','',str(body.get('code','')))
    client = await create_user_client(str(pending_auth['session']))
    try:
        try:
            await client.sign_in(phone=str(pending_auth['phone']),code=code,phone_code_hash=str(pending_auth['phone_code_hash']))
        except Exception as exc:
            if 'SESSION_PASSWORD_NEEDED' in rpc_name(exc) or 'SessionPasswordNeeded' in type(exc).__name__:
                pending_auth['session'] = client.session.save()
                pending_auth['expires_at'] = time.time()+600
                return JSONResponse({'ok':True,'need_password':True})
            raise HTTPException(400,'رمز Telegram غير صحيح أو انتهت صلاحيته') from exc
        save_session_string(client.session.save())
        pending_auth.clear()
    finally:
        await client.disconnect()
    if owner_chat_id:
        await send_menu(owner_chat_id,'✅ تم ربط حساب Telegram بنجاح. الصيد الحقيقي صار جاهز.')
    return JSONResponse({'ok':True,'need_password':False})

@app.post('/setup/verify-password')
async def verify_password(request: Request) -> JSONResponse:
    body = await request.json()
    if not verify_setup_key(str(body.get('key',''))):
        raise HTTPException(403,'unauthorized')
    if not pending_auth or pending_auth.get('expires_at',0) < time.time():
        raise HTTPException(400,'انتهت صلاحية جلسة تسجيل الدخول')
    password = str(body.get('password',''))
    client = await create_user_client(str(pending_auth['session']))
    try:
        try:
            await client.sign_in(password=password)
        except Exception as exc:
            raise HTTPException(400,'كلمة مرور 2FA غير صحيحة') from exc
        save_session_string(client.session.save())
        pending_auth.clear()
    finally:
        await client.disconnect()
    if owner_chat_id:
        await send_menu(owner_chat_id,'✅ تم ربط حساب Telegram بنجاح. الصيد الحقيقي صار جاهز.')
    return JSONResponse({'ok':True})

@app.post('/telegram/{secret}')
async def telegram_webhook(secret: str, request: Request) -> JSONResponse:
    if not webhook_secret() or not hmac.compare_digest(secret, webhook_secret()):
        raise HTTPException(403,'forbidden')
    update = await request.json()
    message = update.get('message') or {}
    callback = update.get('callback_query') or {}
    chat = message.get('chat') or (callback.get('message') or {}).get('chat') or {}
    chat_id = str(chat.get('id',''))
    if not chat_id:
        return JSONResponse({'ok':True})
    load_owner()
    if not owner_chat_id and message.get('text') == '/start':
        claim_owner(chat_id)
    if not owner_chat_id or chat_id != owner_chat_id:
        await bot_call('sendMessage', {'chat_id':chat_id,'text':'هذا بوت خاص. الوصول مرفوض.'})
        return JSONResponse({'ok':True})
    if callback:
        try:
            await bot_call('answerCallbackQuery', {'callback_query_id':callback.get('id')})
        except Exception:
            pass
    text = str(message.get('text',''))
    data = str(callback.get('data',''))
    if text == '/start':
        await send_menu(chat_id,'🎯 أهلاً بك في SAYYAD.\nأفلتر الأسماء أولاً، وأفحص Telegram الحقيقي فقط للمرشحين الأقوياء.')
    elif data == 'status':
        await send_menu(chat_id,status_text())
    elif data == 'hunt' or text == '/hunt':
        asyncio.create_task(run_hunt(chat_id,10))
    else:
        await send_menu(chat_id,'استخدم الأزرار أدناه.')
    return JSONResponse({'ok':True})
