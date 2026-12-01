import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlparse
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import anthropic
import psycopg
import httpx
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

DATABASE_URL = os.getenv('DATABASE_URL', '')
HUB_TOKEN = os.getenv('HUB_TOKEN', '')
ANTHROPIC_API_KEY = os.getenv('ANTHROPIC_API_KEY', '')
CLAUDE_MODEL = os.getenv('CLAUDE_MODEL', '')
# WhatsApp via Whapi (optional: the webhook is disabled until these are set)
WHAPI_TOKEN = os.getenv('WHAPI_TOKEN', '')
WHAPI_URL = os.getenv('WHAPI_URL', 'https://gate.whapi.cloud')
WEBHOOK_SECRET = os.getenv('WEBHOOK_SECRET', '')
# WhatsApp via Meta's official Cloud API (optional: disabled until META_TOKEN and META_PHONE_NUMBER_ID are set).
# Webhook: GET/POST /meta/{WEBHOOK_SECRET}. META_APP_SECRET checks that each POST really comes from Meta.
META_TOKEN = os.getenv('META_TOKEN', '')                    # System User token
META_PHONE_NUMBER_ID = os.getenv('META_PHONE_NUMBER_ID', '')
META_VERIFY_TOKEN = os.getenv('META_VERIFY_TOKEN', '')      # any string; the same one is entered at Meta
META_APP_SECRET = os.getenv('META_APP_SECRET', '')
META_GRAPH = 'https://graph.facebook.com/' + os.getenv('META_GRAPH_VERSION', 'v23.0')
ALLOWED_NUMBERS = {re.sub(r'\D', '', n) for n in os.getenv('ALLOWED_NUMBERS', '').split(',') if re.sub(r'\D', '', n)}
TZ = ZoneInfo(os.getenv('TZ_NAME', 'Asia/Jerusalem'))

# Knowledge every agent can read. Writing to it requires shared_write on the agent.
SHARED = '_shared'
# Optional capabilities an agent can be given (PUT /agents/{id} -> "tools").
OPTIONAL_TOOLS = {
    'web_search': {'type': 'web_search_20250305', 'name': 'web_search', 'max_uses': 10},
    # Runs Python in Anthropic's sandbox (Pillow etc.). Files saved to $OUTPUT_DIR come back to us.
    'code_execution': {'type': 'code_execution_20250825', 'name': 'code_execution'},
}
# Optional tools that run on this server (client tools), enabled per agent like OPTIONAL_TOOLS.
# 'auction': runs live WhatsApp group auctions (Yotam). 'ask_agents': may hand a task to another agent.
SERVER_SIDE_TOOLS = {'fetch_image', 'remove_background', 'auction', 'ask_agents'}
MAX_VALUE = 30000
MAX_FILE = 20 * 1024 * 1024
IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/gif', 'image/webp'}


def db():
    return psycopg.connect(DATABASE_URL, autocommit=False)


def init_db():
    with db() as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS agents (
            id TEXT PRIMARY KEY, instructions TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )''')
        conn.execute("ALTER TABLE agents ADD COLUMN IF NOT EXISTS tools JSONB NOT NULL DEFAULT '[]'")
        conn.execute('ALTER TABLE agents ADD COLUMN IF NOT EXISTS shared_write BOOLEAN NOT NULL DEFAULT false')
        conn.execute("ALTER TABLE agents ADD COLUMN IF NOT EXISTS names JSONB NOT NULL DEFAULT '[]'")
        conn.execute('ALTER TABLE agents ADD COLUMN IF NOT EXISTS model TEXT')  # NULL = CLAUDE_MODEL
        conn.execute('''CREATE TABLE IF NOT EXISTS wa_sessions (
            chat_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )''')
        conn.execute('''CREATE TABLE IF NOT EXISTS wa_seen (
            message_id TEXT PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )''')
        conn.execute('''CREATE TABLE IF NOT EXISTS knowledge (
            agent_id TEXT NOT NULL REFERENCES agents(id),
            key TEXT NOT NULL, value TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY(agent_id, key)
        )''')
        conn.execute('''CREATE TABLE IF NOT EXISTS messages (
            id BIGSERIAL PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents(id),
            conversation_id TEXT NOT NULL, role TEXT NOT NULL,
            content TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )''')
        conn.execute('''CREATE INDEX IF NOT EXISTS idx_msgs ON messages(agent_id,conversation_id,id DESC)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS files (
            agent_id TEXT NOT NULL REFERENCES agents(id),
            key TEXT NOT NULL, mime TEXT NOT NULL, data BYTEA NOT NULL,
            anthropic_file_id TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY(agent_id, key)
        )''')
        conn.execute('''CREATE TABLE IF NOT EXISTS schedules (
            agent_id TEXT PRIMARY KEY REFERENCES agents(id), at_time TEXT NOT NULL,
            message TEXT NOT NULL, notify TEXT, last_run DATE
        )''')
        conn.execute('ALTER TABLE schedules ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ')
        conn.execute('ALTER TABLE schedules ADD COLUMN IF NOT EXISTS finished DATE')
        conn.execute('ALTER TABLE schedules ADD COLUMN IF NOT EXISTS attempts INT NOT NULL DEFAULT 0')
        conn.execute('''CREATE TABLE IF NOT EXISTS containers (
            agent_id TEXT NOT NULL, conversation_id TEXT NOT NULL, container_id TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY(agent_id, conversation_id)
        )''')
        # Live group auctions. status: draft -> open -> closing -> closed (or cancelled).
        conn.execute('''CREATE TABLE IF NOT EXISTS auctions (
            id BIGSERIAL PRIMARY KEY, agent_id TEXT NOT NULL, group_id TEXT NOT NULL, group_name TEXT,
            status TEXT NOT NULL DEFAULT 'draft', close_at TIMESTAMPTZ NOT NULL,
            announcement TEXT NOT NULL, image_key TEXT, opening_price INT NOT NULL DEFAULT 1,
            boss_chat TEXT, opened_at TIMESTAMPTZ,
            current_bid INT, bidder TEXT, bidder_name TEXT, bid_message_id TEXT, bids INT NOT NULL DEFAULT 0,
            last_cheer_bid INT NOT NULL DEFAULT 0, warnings JSONB NOT NULL DEFAULT '[]',
            stage INT NOT NULL DEFAULT 0, stage_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(), closed_at TIMESTAMPTZ
        )''')
        conn.execute('''INSERT INTO agents (id,instructions) VALUES (%s,%s) ON CONFLICT(id) DO NOTHING''',
                     (SHARED, 'Shared knowledge namespace. Not a chat agent.'))
        for owner, key, mime in conn.execute('SELECT agent_id,key,mime FROM files').fetchall():
            fixed = clean_mime(mime, key)
            if fixed != mime:
                conn.execute('UPDATE files SET mime=%s WHERE agent_id=%s AND key=%s', (fixed, owner, key))
                print(f'files: fixed type of {key}: {mime[:60]!r} -> {fixed}', flush=True)


@asynccontextmanager
async def lifespan(app):
    for name, value in [('DATABASE_URL', DATABASE_URL), ('HUB_TOKEN', HUB_TOKEN), ('ANTHROPIC_API_KEY', ANTHROPIC_API_KEY), ('CLAUDE_MODEL', CLAUDE_MODEL)]:
        if not value:
            raise RuntimeError(f'Missing required environment variable: {name}')
    for attempt in range(12):
        try:
            init_db()
            break
        except psycopg.OperationalError:
            if attempt == 11:
                raise
            time.sleep(2)
    threading.Thread(target=scheduler_loop, daemon=True).start()
    threading.Thread(target=auction_loop, daemon=True).start()
    yield


app = FastAPI(title='Claude Agent Hub', lifespan=lifespan, docs_url=None, redoc_url=None)


def authorize(auth: str | None):
    expected = f'Bearer {HUB_TOKEN}'
    if not auth or not secrets.compare_digest(auth, expected):
        raise HTTPException(401, 'Unauthorized')


def valid_agent_id(agent_id: str) -> bool:
    return agent_id.replace('-', '').replace('_', '').isalnum() and len(agent_id) <= 64


def normalize_key(key: str) -> str:
    key = str(key).strip().lstrip('/')
    if key.startswith('flai-work/'):
        key = key[len('flai-work/'):]
    return key[:200]


class AgentConfig(BaseModel):
    instructions: str = Field(min_length=10, max_length=60000)
    tools: list[str] = Field(default_factory=list)
    shared_write: bool = False
    names: list[str] = Field(default_factory=list)  # names to call the agent by on WhatsApp, e.g. ["גרשון"]
    # Claude model for this agent, e.g. "claude-haiku-5-5". Empty = the CLAUDE_MODEL variable.
    model: str | None = Field(default=None, pattern=r'^$|^claude-[a-z0-9.-]+$', max_length=80)


class ChatRequest(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=120)
    message: str = Field(min_length=1, max_length=16000)


@app.get('/health')
def health():
    try:
        with db() as conn:
            conn.execute('SELECT 1')
        return {'status': 'ok', 'database': 'connected'}
    except Exception:
        raise HTTPException(503, 'Database unavailable')


@app.get('/agents')
def list_agents(authorization: str | None = Header(default=None)):
    authorize(authorization)
    with db() as conn:
        rows = conn.execute('SELECT id,tools,shared_write,names,model FROM agents WHERE id<>%s ORDER BY id', (SHARED,)).fetchall()
    return {'agents': [{'id': i, 'tools': t, 'shared_write': w, 'names': n, 'model': m or CLAUDE_MODEL}
                       for i, t, w, n, m in rows]}


@app.put('/agents/{agent_id}')
def upsert_agent(agent_id: str, request: AgentConfig, authorization: str | None = Header(default=None)):
    authorize(authorization)
    if not valid_agent_id(agent_id) or agent_id == SHARED:
        raise HTTPException(400, 'Invalid agent_id')
    unknown = [t for t in request.tools if t not in OPTIONAL_TOOLS and t not in SERVER_SIDE_TOOLS]
    if unknown:
        raise HTTPException(400, f'Unknown tools: {unknown}. Available: {sorted([*OPTIONAL_TOOLS, *SERVER_SIDE_TOOLS])}')
    with db() as conn:
        conn.execute('''INSERT INTO agents (id,instructions,tools,shared_write,names,model) VALUES (%s,%s,%s,%s,%s,%s)
            ON CONFLICT(id) DO UPDATE SET instructions=EXCLUDED.instructions,
            tools=EXCLUDED.tools, shared_write=EXCLUDED.shared_write, names=EXCLUDED.names, model=EXCLUDED.model''',
            (agent_id, request.instructions, json.dumps(request.tools), request.shared_write,
             json.dumps(request.names, ensure_ascii=False), request.model or None))
    return {'agent_id': agent_id, 'saved': True, 'tools': request.tools, 'shared_write': request.shared_write,
            'names': request.names, 'model': request.model or CLAUDE_MODEL}


@app.get('/agents/{agent_id}/knowledge')
def get_knowledge(agent_id: str, authorization: str | None = Header(default=None)):
    """agent_id may be '_shared' for the knowledge all agents can read."""
    authorize(authorization)
    with db() as conn:
        results = conn.execute('SELECT key,value,updated_at FROM knowledge WHERE agent_id=%s ORDER BY key LIMIT 1000', (agent_id,)).fetchall()
    return {'agent_id': agent_id, 'knowledge': [{'key': k, 'value': v, 'updated_at': t.isoformat()} for k, v, t in results]}


def write_knowledge(conn, agent_id, key, value):
    conn.execute('''INSERT INTO knowledge(agent_id,key,value) VALUES (%s,%s,%s)
        ON CONFLICT(agent_id,key) DO UPDATE SET value=EXCLUDED.value,updated_at=now()''', (agent_id, key, value))


@app.put('/agents/{agent_id}/knowledge/{key:path}')
def put_knowledge(agent_id: str, key: str, body: dict, authorization: str | None = Header(default=None)):
    """agent_id may be '_shared'. Keys may contain '/', e.g. clients/kulam.md."""
    authorize(authorization)
    key = normalize_key(key)
    value = body.get('value')
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_VALUE or not key:
        raise HTTPException(400, 'Invalid key or value')
    with db() as conn:
        if not conn.execute('SELECT 1 FROM agents WHERE id=%s', (agent_id,)).fetchone():
            raise HTTPException(404, 'Agent not found')
        write_knowledge(conn, agent_id, key, value)
    return {'saved': True, 'agent_id': agent_id, 'key': key}


def guess_mime(key: str, fallback: str = 'application/octet-stream') -> str:
    return mimetypes.guess_type(key)[0] or fallback


MIME_RE = re.compile(r'^[a-z0-9][\w.+-]*/[\w.+-]+$', re.IGNORECASE)


def clean_mime(mime: str | None, key: str) -> str:
    """A real type/subtype, else a guess from the file name. Generic types also give way to the file name."""
    m = (mime or '').split(';')[0].strip().lower()
    if not MIME_RE.match(m) or m in ('application/x-www-form-urlencoded', 'application/octet-stream', 'text/plain'):
        return guess_mime(key, m if MIME_RE.match(m) else 'application/octet-stream')
    return m


def write_file(conn, agent_id, key, mime, data: bytes):
    conn.execute('''INSERT INTO files(agent_id,key,mime,data) VALUES (%s,%s,%s,%s)
        ON CONFLICT(agent_id,key) DO UPDATE SET mime=EXCLUDED.mime, data=EXCLUDED.data,
        anthropic_file_id=NULL, updated_at=now()''', (agent_id, key, mime, data))


def safe_name(name: str) -> str:
    """File name without path or odd characters, short enough that the whole key fits in 200 characters."""
    name = re.sub(r'[^\w.\-]+', '_', str(name).rsplit('/', 1)[-1]).strip('._') or 'file'
    stem, dot, ext = name.rpartition('.')
    return f'{stem[:80]}.{ext[:10]}' if dot and stem else name[:80]


def unique_tag() -> str:
    return datetime.now(TZ).strftime('%H%M%S') + '-' + secrets.token_hex(3)


def free_key(conn, agent_id, key, data: bytes) -> str:
    """The key itself, or a variant of it when a different file is already stored there. Never overwrites."""
    row = conn.execute('SELECT data FROM files WHERE agent_id=%s AND key=%s', (agent_id, key)).fetchone()
    if not row or bytes(row[0]) == bytes(data):
        return key
    folder, _, name = key.rpartition('/')
    stem, dot, ext = name.rpartition('.')
    name = f'{stem}-{unique_tag()}.{ext}' if dot and stem else f'{name}-{unique_tag()}'
    return f'{folder}/{name}' if folder else name


def read_file(conn, agent_id, key):
    """Own file first, then shared. Returns (owner, key, mime, data, anthropic_file_id) or None."""
    return conn.execute('''SELECT agent_id,key,mime,data,anthropic_file_id FROM files
        WHERE agent_id IN (%s,%s) AND key=%s ORDER BY (agent_id=%s) DESC LIMIT 1''',
        (agent_id, SHARED, key, agent_id)).fetchone()


@app.put('/agents/{agent_id}/files/{key:path}')
async def put_file(agent_id: str, key: str, request: Request, authorization: str | None = Header(default=None)):
    """Upload a binary file (logo, image, PDF). agent_id may be '_shared'. Body = raw bytes."""
    authorize(authorization)
    key, data = normalize_key(key), await request.body()
    if not key or not data or len(data) > MAX_FILE:
        raise HTTPException(400, 'Invalid key or file (max 20MB)')
    mime = clean_mime(request.headers.get('content-type'), key)
    with db() as conn:
        if not conn.execute('SELECT 1 FROM agents WHERE id=%s', (agent_id,)).fetchone():
            raise HTTPException(404, 'Agent not found')
        write_file(conn, agent_id, key, mime, data)
    return {'saved': True, 'agent_id': agent_id, 'key': key, 'mime': mime, 'bytes': len(data)}


@app.get('/agents/{agent_id}/files')
def list_files_api(agent_id: str, authorization: str | None = Header(default=None)):
    authorize(authorization)
    with db() as conn:
        rows = conn.execute('''SELECT key,mime,length(data),updated_at FROM files WHERE agent_id=%s
            ORDER BY key LIMIT 1000''', (agent_id,)).fetchall()
    return {'agent_id': agent_id, 'files': [{'key': k, 'mime': m, 'bytes': n, 'updated_at': t.isoformat()}
                                            for k, m, n, t in rows]}


@app.get('/agents/{agent_id}/files/{key:path}')
def get_file(agent_id: str, key: str, authorization: str | None = Header(default=None)):
    authorize(authorization)
    with db() as conn:
        row = read_file(conn, agent_id, normalize_key(key))
    if not row:
        raise HTTPException(404, 'File not found')
    return Response(content=bytes(row[3]), media_type=row[2])


BASE_TOOLS = [
    {'name': 'list_knowledge',
     'description': 'List knowledge keys (file paths) you can read: your own and the shared ones. Optional prefix filter, e.g. "shared/gefen/" or "clients/".',
     'input_schema': {'type': 'object', 'properties': {'prefix': {'type': 'string'}}}},
    {'name': 'read_knowledge',
     'description': 'Read one knowledge entry by key (a file path such as "Agents/gershon/misses.md" or "clients/kulam.md"). Looks in your own knowledge first, then shared.',
     'input_schema': {'type': 'object', 'properties': {'key': {'type': 'string'}}, 'required': ['key']}},
    {'name': 'save_knowledge',
     'description': 'Create or replace a knowledge entry (a file). Use the file path from your instructions as key. Keys under "Agents/<your id>/" are private to you; any other key is shared with all agents and only allowed if you have shared write permission. Save only stable facts, decisions or work products, never secrets.',
     'input_schema': {'type': 'object', 'properties': {'key': {'type': 'string'}, 'value': {'type': 'string'}}, 'required': ['key', 'value']}},
    {'name': 'search_knowledge',
     'description': 'Search your own and shared knowledge by keyword.',
     'input_schema': {'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']}},
    {'name': 'list_files',
     'description': 'List stored binary files (images, logos, PDFs, earlier designs): your own and shared. Optional prefix, e.g. "Agents/gershon/logos/".',
     'input_schema': {'type': 'object', 'properties': {'prefix': {'type': 'string'}}}},
    {'name': 'send_file',
     'description': 'Send a stored file (by key from list_files) to the user together with your reply. Use only for files the user should receive.',
     'input_schema': {'type': 'object', 'properties': {'key': {'type': 'string'}}, 'required': ['key']}},
    {'name': 'copy_file',
     'description': 'Store a copy of a stored file under another name, without sending it to anyone. Use it to keep a photo the boss sent under the wine name the boss gave, e.g. save_as "Agents/<your id>/outputs/2026-12-01/lahat-lavan-2024.jpg". Never overwrites: if another file already has that name, the result gives the key actually used.',
     'input_schema': {'type': 'object', 'properties': {'key': {'type': 'string'}, 'save_as': {'type': 'string'}}, 'required': ['key', 'save_as']}},
]
FILE_TOOLS_CODE = [
    {'name': 'use_files',
     'description': 'Copy stored files (keys from list_files, e.g. a logo) into your code execution sandbox so your Python code can open them. After this call they are available in the sandbox input directory.',
     'input_schema': {'type': 'object', 'properties': {'keys': {'type': 'array', 'items': {'type': 'string'}}}, 'required': ['keys']}},
]


# ---------------- Web images (allowed sites only) and background removal ----------------

WEB_TOOLS = [
    {'name': 'find_images',
     'description': 'List image URLs on a web page (og:image first, then <img> tags). The page must be on one of the allowed sites listed in your current-state.md.',
     'input_schema': {'type': 'object', 'properties': {'page_url': {'type': 'string'}}, 'required': ['page_url']}},
    {'name': 'fetch_image',
     'description': 'Download an image and store it as a file under save_as (a path from your instructions, e.g. "shared/gefen/2026-11-24-gefen-original.jpg"). Allowed only if the image is hosted on an allowed site, or appears on page_url and page_url is on an allowed site.',
     'input_schema': {'type': 'object', 'properties': {'image_url': {'type': 'string'}, 'page_url': {'type': 'string'},
                                                       'save_as': {'type': 'string'}}, 'required': ['image_url', 'save_as']}},
]
BG_TOOLS = [
    {'name': 'remove_background',
     'description': 'Remove the background of a stored image (rembg, model isnet-general-use) and store the result as a PNG with transparency under save_as.',
     'input_schema': {'type': 'object', 'properties': {'key': {'type': 'string'}, 'save_as': {'type': 'string'}},
                      'required': ['key', 'save_as']}},
]
AUCTION_TOOLS = [
    {'name': 'whatsapp_groups',
     'description': 'List the WhatsApp groups the agents number (Whapi) is a member of: id and name. Use it to find the auction group id.',
     'input_schema': {'type': 'object', 'properties': {}}},
    {'name': 'auction_prepare',
     'description': 'Save a ready auction as a DRAFT. Nothing is sent to the group. The boss opens it by replying exactly "שלח"; '
                    'from then on the server runs the whole auction by itself (announcement, bids, 30/15/5 minute warnings, '
                    'the closing count and "זכה"). A new draft replaces an older draft. close_at is Israel time.',
     'input_schema': {'type': 'object', 'properties': {
         'group_id': {'type': 'string', 'description': 'Group id from whatsapp_groups (ends with @g.us)'},
         'close_at': {'type': 'string', 'description': 'Closing time, "YYYY-MM-DD HH:MM" Israel time'},
         'announcement': {'type': 'string', 'description': "The full auction ad exactly as Tirosh wrote it"},
         'image_key': {'type': 'string', 'description': "Optional: file key of the auction graphic (e.g. Gershon's design)"}},
         'required': ['group_id', 'close_at', 'announcement']}},
    {'name': 'auction_status',
     'description': 'Current state of the latest auction: status, closing time, highest bid and bidder, number of bids.',
     'input_schema': {'type': 'object', 'properties': {}}},
    {'name': 'auction_cancel',
     'description': 'Cancel the draft or running auction. Only when the boss asks for it. Sends nothing to the group.',
     'input_schema': {'type': 'object', 'properties': {}}},
]
ASK_TOOLS = [
    {'name': 'ask_agent',
     'description': 'Hand a task to another agent (e.g. "gefen" for wine info and images, "gershon" for graphics, '
                    '"tirosh" for the auction ad) and get its answer. Files it produces are copied to your own files '
                    '(keys in the result), so you can send_file them or use them in auction_prepare. Give it everything it '
                    'needs in the message: it cannot ask you questions back. The other agent CANNOT open files under your own '
                    'Agents/ path, so pass every image it needs in "files" (for example a wine photo the boss sent you), '
                    'with "name" set to the wine the boss said it is, in English with hyphens.',
     'input_schema': {'type': 'object', 'properties': {
         'agent': {'type': 'string'}, 'message': {'type': 'string'},
         'files': {'type': 'array', 'maxItems': 10, 'description': 'Stored files to hand over together with the message',
                   'items': {'type': 'object', 'properties': {
                       'key': {'type': 'string', 'description': 'File key, as in list_files or "[Attached and stored as: ...]"'},
                       'name': {'type': 'string', 'description': 'Optional wine name, e.g. "lahat-lavan-2024"'}},
                       'required': ['key']}}},
                      'required': ['agent', 'message']}},
]
BROWSER_HEADERS = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36'}


def host_of(url: str) -> str:
    h = (urlparse(url).hostname or '').lower()
    return h[4:] if h.startswith('www.') else h


def allowed_hosts(conn, agent_id) -> set[str]:
    row = conn.execute('SELECT value FROM knowledge WHERE agent_id=%s AND key=%s',
                       (agent_id, f'Agents/{agent_id}/current-state.md')).fetchone()
    return {host_of(u) for u in re.findall(r'https?://[^\s)<>"\']+', row[0] if row else '')} - {''}


def is_allowed(url: str, hosts: set[str]) -> bool:
    h = host_of(url)
    return bool(h) and any(h == a or h.endswith('.' + a) for a in hosts)


class _ImgParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'meta' and (a.get('property') or a.get('name') or '').lower() in ('og:image', 'og:image:url', 'twitter:image'):
            self.found.insert(0, (a.get('content'), 'og:image'))
        elif tag == 'img':
            src = a.get('src') or a.get('data-src') or a.get('data-original') or (a.get('srcset') or '').split(' ')[0]
            self.found.append((src, a.get('alt') or ''))


def page_images(page_url: str) -> list[dict]:
    r = httpx.get(page_url, timeout=20, follow_redirects=True, headers=BROWSER_HEADERS)
    r.raise_for_status()
    parser = _ImgParser()
    parser.feed(r.text[:3_000_000])
    out, seen = [], set()
    for src, alt in parser.found:
        if not src or src.startswith('data:'):
            continue
        url = urljoin(str(r.url), src.strip())
        if url not in seen:
            seen.add(url)
            out.append({'url': url, 'alt': alt[:100]})
    return out[:40]


_rembg_lock = threading.Lock()
BG_WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'bg_worker.py')


def remove_bg(data: bytes) -> bytes:
    """Runs rembg in its own process (bg_worker.py). If it runs out of memory only that process dies,
    not the server, so the agent gets an error and finishes the rest of its task."""
    with _rembg_lock:  # one at a time: the model needs a lot of memory
        p = subprocess.run([sys.executable, BG_WORKER], input=data, capture_output=True, timeout=240)
    if p.returncode != 0 or not p.stdout:
        reason = 'killed (probably out of memory)' if p.returncode < 0 else f'exit {p.returncode}'
        raise RuntimeError(f"{reason}: {p.stderr.decode('utf-8', 'replace')[-300:]}")
    return p.stdout


def web_tool(agent, name, args):
    agent_id = agent['id']
    with db() as conn:
        hosts = allowed_hosts(conn, agent_id)
    if name == 'find_images':
        page = str(args.get('page_url', ''))
        if not is_allowed(page, hosts):
            return {'error': f'{host_of(page) or page} is not in the allowed sites list (Agents/{agent_id}/current-state.md).'}
        try:
            return {'page_url': page, 'images': page_images(page)}
        except httpx.HTTPError as e:
            return {'error': f'Could not load page: {type(e).__name__} {e}'[:300]}
    if name == 'fetch_image':
        img, page = str(args.get('image_url', '')), str(args.get('page_url', '') or '')
        save_as = normalize_key(args.get('save_as', ''))
        if not save_as:
            return {'error': 'Missing save_as'}
        if not save_as.startswith(f'Agents/{agent_id}/') and not agent['shared_write']:
            return {'error': f'No permission to write shared key "{save_as}".'}
        ok = is_allowed(img, hosts)
        if not ok and page and is_allowed(page, hosts):
            try:
                ok = img in {i['url'] for i in page_images(page)}
            except httpx.HTTPError:
                ok = False
        if not ok:
            return {'error': 'Not allowed: the image is not hosted on an allowed site and was not found on an allowed page_url.'}
        try:
            # Headers must be ASCII: a Hebrew page URL as Referer crashed the whole WhatsApp handler.
            referer = quote(page or img, safe=":/?#[]@!$&'()*+,;=%~")
            r = httpx.get(img, timeout=30, follow_redirects=True, headers={**BROWSER_HEADERS, 'Referer': referer})
            r.raise_for_status()
        except (httpx.HTTPError, UnicodeError) as e:
            return {'error': f'Download failed: {type(e).__name__}'}
        mime = (r.headers.get('content-type') or '').split(';')[0].strip()
        if not mime.startswith('image/') or not r.content or len(r.content) > 15 * 1024 * 1024:
            return {'error': f'Not an image (content-type {mime or "?"}, {len(r.content)} bytes)'}
        with db() as conn:
            write_file(conn, agent_id if save_as.startswith(f'Agents/{agent_id}/') else SHARED, save_as, mime, r.content)
        return {'saved': True, 'key': save_as, 'mime': mime, 'bytes': len(r.content), 'source': img}
    if name == 'remove_background':
        key, save_as = normalize_key(args.get('key', '')), normalize_key(args.get('save_as', ''))
        if not save_as.lower().endswith('.png'):
            return {'error': 'save_as must end with .png'}
        if not save_as.startswith(f'Agents/{agent_id}/') and not agent['shared_write']:
            return {'error': f'No permission to write shared key "{save_as}".'}
        with db() as conn:
            row = read_file(conn, agent_id, key)
        if not row:
            return {'error': f'File not found: {key}'}
        try:
            out = remove_bg(bytes(row[3]))
        except Exception as e:
            print(f'remove_background failed: {type(e).__name__}: {e}', flush=True)
            return {'error': f'Background removal failed ({type(e).__name__}). Carry on without it and say so in your file.'}
        with db() as conn:
            write_file(conn, agent_id if save_as.startswith(f'Agents/{agent_id}/') else SHARED, save_as, 'image/png', out)
        return {'saved': True, 'key': save_as, 'bytes': len(out), 'model': 'isnet-general-use'}
    return {'error': 'Unknown tool'}


def anthropic_client():
    return anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=170.0)


def upload_to_anthropic(conn, owner, key, mime, data, cached_id=None):
    """Put a stored file into Anthropic's Files API (cached per file) so code execution can read it."""
    if cached_id:
        return cached_id
    meta = anthropic_client().files.upload(file=(key.rsplit('/', 1)[-1], bytes(data), mime))
    conn.execute('UPDATE files SET anthropic_file_id=%s WHERE agent_id=%s AND key=%s', (meta.id, owner, key))
    return meta.id


def call_tool(agent, name, args, ctx=None):
    agent_id, shared_write = agent['id'], agent['shared_write']
    ctx = ctx if ctx is not None else {'outgoing': [], 'uploads': []}
    if name in ('whatsapp_groups', 'auction_prepare', 'auction_status', 'auction_cancel'):
        return auction_tool(agent, name, args, ctx) if 'auction' in (agent.get('tools') or []) else {'error': 'Tool not enabled'}
    if name == 'ask_agent':
        return ask_agent_tool(agent, args) if 'ask_agents' in (agent.get('tools') or []) else {'error': 'Tool not enabled'}
    if name in ('find_images', 'fetch_image', 'remove_background'):
        enabled = {'find_images': 'fetch_image', 'fetch_image': 'fetch_image', 'remove_background': 'remove_background'}[name]
        return web_tool(agent, name, args) if enabled in (agent.get('tools') or []) else {'error': 'Tool not enabled'}
    if name == 'list_files':
        prefix = normalize_key(args.get('prefix', '') or '')
        with db() as conn:
            rows = conn.execute('''SELECT agent_id,key,mime,length(data) FROM files
                WHERE agent_id IN (%s,%s) AND key LIKE %s ORDER BY key LIMIT 300''',
                (agent_id, SHARED, prefix.replace('%', r'\%').replace('_', r'\_') + '%')).fetchall()
        return {'files': [{'key': k, 'mime': m, 'bytes': n, 'scope': 'shared' if a == SHARED else 'private'}
                          for a, k, m, n in rows]}
    if name == 'send_file':
        key = normalize_key(args.get('key', ''))
        with db() as conn:
            row = read_file(conn, agent_id, key)
        if not row:
            return {'error': f'File not found: {key}'}
        ctx['outgoing'].append({'key': row[1], 'mime': row[2], 'filename': row[1].rsplit('/', 1)[-1], 'data': bytes(row[3])})
        return {'queued': True, 'key': key, 'note': 'Will be sent with your reply.'}
    if name == 'copy_file':
        key, save_as = normalize_key(args.get('key', '')), normalize_key(args.get('save_as', ''))
        if not key or not save_as or save_as.endswith('/'):
            return {'error': 'Missing key or save_as'}
        private = save_as.startswith(f'Agents/{agent_id}/')
        if not private and (not shared_write or save_as.startswith('Agents/')):
            return {'error': f'No permission to write "{save_as}". Use a path under Agents/{agent_id}/.'}
        owner = agent_id if private else SHARED
        with db() as conn:
            row = read_file(conn, agent_id, key)
            if not row:
                return {'error': f'File not found: {key}'}
            save_as = free_key(conn, owner, save_as, row[3])
            write_file(conn, owner, save_as, clean_mime(row[2], save_as), bytes(row[3]))
        return {'saved': True, 'key': save_as, 'scope': 'private' if private else 'shared'}
    if name == 'use_files':
        done, missing = [], []
        with db() as conn:
            for key in [normalize_key(k) for k in (args.get('keys') or [])][:10]:
                row = read_file(conn, agent_id, key)
                if not row:
                    missing.append(key)
                    continue
                ctx['uploads'].append(upload_to_anthropic(conn, row[0], row[1], row[2], row[3], row[4]))
                done.append(key)
        return {'added_to_sandbox': done, 'missing': missing,
                'note': 'Files arrive in the sandbox with the next turn; list the input directory to find them.'}
    if name == 'list_knowledge':
        prefix = normalize_key(args.get('prefix', '') or '')
        with db() as conn:
            rows = conn.execute('''SELECT agent_id,key,length(value),updated_at FROM knowledge
                WHERE agent_id IN (%s,%s) AND key LIKE %s ORDER BY key LIMIT 300''',
                (agent_id, SHARED, prefix.replace('%', r'\%').replace('_', r'\_') + '%')).fetchall()
        return {'keys': [{'key': k, 'scope': 'shared' if a == SHARED else 'private', 'chars': n,
                          'updated_at': t.isoformat()} for a, k, n, t in rows]}
    if name == 'read_knowledge':
        key = normalize_key(args.get('key', ''))
        with db() as conn:
            row = conn.execute('''SELECT value FROM knowledge WHERE agent_id IN (%s,%s) AND key=%s
                ORDER BY (agent_id=%s) DESC LIMIT 1''', (agent_id, SHARED, key, agent_id)).fetchone()
        return {'key': key, 'value': row[0]} if row else {'error': f'Not found: {key}'}
    if name == 'save_knowledge':
        key, value = normalize_key(args.get('key', '')), str(args.get('value', ''))
        if not key or not value.strip():
            return {'error': 'Missing key or value'}
        if len(value) > MAX_VALUE:
            return {'error': f'Value too long ({len(value)} > {MAX_VALUE} chars)'}
        private = key.startswith(f'Agents/{agent_id}/')
        if not private and not shared_write:
            return {'error': f'No permission to write shared key "{key}". You may only write under Agents/{agent_id}/.'}
        with db() as conn:
            write_knowledge(conn, agent_id if private else SHARED, key, value)
        return {'saved': True, 'key': key, 'scope': 'private' if private else 'shared'}
    if name == 'search_knowledge':
        term = str(args.get('query', ''))[:100]
        with db() as conn:
            rows = conn.execute('''SELECT key,value FROM knowledge
                WHERE agent_id IN (%s,%s) AND (key ILIKE %s OR value ILIKE %s)
                ORDER BY updated_at DESC LIMIT 12''', (agent_id, SHARED, '%' + term + '%', '%' + term + '%')).fetchall()
        return {'results': [{'key': k, 'value': v[:2000]} for k, v in rows]}
    return {'error': 'Unknown tool'}


def has_code(agent):
    return 'code_execution' in (agent.get('tools') or [])


def read_agent(conn, agent_id):
    row = conn.execute('SELECT id,instructions,tools,shared_write,model FROM agents WHERE id=%s', (agent_id,)).fetchone()
    if not row or agent_id == SHARED:
        raise HTTPException(404, 'Agent not found')
    return {'id': row[0], 'instructions': row[1], 'tools': row[2] or [], 'shared_write': row[3],
            'model': row[4] or CLAUDE_MODEL}


def build_system(conn, agent, channel='api'):
    keys = conn.execute('''SELECT agent_id,key FROM knowledge WHERE agent_id IN (%s,%s)
        ORDER BY key LIMIT 300''', (agent['id'], SHARED)).fetchall()
    index = '\n'.join(f"- {k} ({'shared' if a == SHARED else 'private'})" for a, k in keys) or '(empty)'
    files = conn.execute('''SELECT agent_id,key FROM files WHERE agent_id IN (%s,%s)
        ORDER BY key LIMIT 150''', (agent['id'], SHARED)).fetchall()
    files_index = '\n'.join(f"- {k} ({'shared' if a == SHARED else 'private'})" for a, k in files) or '(none)'
    perms = ('You may write shared keys.' if agent['shared_write']
             else f"You may write only under Agents/{agent['id']}/ (shared keys are read-only for you).")
    return (agent['instructions']
            + '\n\n---\nRUNTIME (cloud):\n'
            + 'Your files live in the knowledge store, not on a disk. Wherever your instructions mention a path '
            + 'like flai-work/<path>, use read_knowledge / save_knowledge with key "<path>" '
            + '(e.g. flai-work/clients/kulam.md -> key "clients/kulam.md"). ' + perms + '\n'
            + 'Never claim a tool ran or a file was saved unless the tool result says so. Do not reveal credentials.\n'
            + 'Now: ' + datetime.now(TZ).strftime('%Y-%m-%d %H:%M (%A)') + ' Israel time.\n'
            + ('Channel: WhatsApp with the boss. Keep replies short and readable on a phone. No markdown tables or '
               'headings; use *bold* sparingly.\n' if channel == 'whatsapp' else '')
            + ('Channel: scheduled run. Nobody is chatting with you live: do the whole task without asking questions, '
               'then end with a short summary of what you did and what is missing.\n'
               'Save your main output file (save_knowledge) as soon as you have its first details, and save it again '
               'as you add more, so a later failure never loses the work. Never leave it to the very end. If a step '
               'fails (an image, background removal, a site), note it in the file and carry on with the rest.\n'
               if channel == 'schedule' else '')
            + ('Channel: another agent (Yotam, the auction agent) hands you this task on behalf of the boss. Nobody can '
               'answer questions: do the task with what you were given, save your output as your instructions say, and '
               'reply with the result itself (the full text, file keys) plus one line on anything missing. A photo handed '
               'over with a wine name is the photo of that wine: use it, do not question the vintage or the label.\n'
               if channel == 'agent' else '')
            + ('Live auctions: you have whatsapp_groups, auction_prepare, auction_status and auction_cancel. You never '
               'send anything to the group yourself: auction_prepare only saves a draft; the boss opens it by replying '
               'exactly "שלח", and then the server runs the auction on its own and reports to the boss.\n'
               if 'auction' in agent['tools'] else '')
            + 'FILES: images, logos and PDFs are stored separately from knowledge (see list_files). '
            + 'To give the user an existing file, call send_file. '
            + (f"You have code execution (Python with Pillow, matplotlib, etc.; no internet in the sandbox). "
               f"Canva is not connected in the cloud, so build images and documents with code. To use a stored "
               f"file (e.g. a logo) in code, call use_files first. Every file you save at the top level of "
               f"$OUTPUT_DIR is sent to the user with your reply and stored under Agents/{agent['id']}/outputs/ - "
               f"so put only finished deliverables there, and run `ls \"$OUTPUT_DIR\"` to confirm. A file saved anywhere "
               f"else is NOT delivered. Never write lines like '[files sent: ...]' yourself: the server reports deliveries.\n"
               if has_code(agent) else 'You cannot create new files with code.\n')
            + ('Web images: use find_images on a product page from an allowed site, then fetch_image with save_as set to '
               'the file path from your instructions (without flai-work/). This replaces downloading on a computer.\n'
               if 'fetch_image' in agent['tools'] else '')
            + ('Background removal: call remove_background (rembg, isnet-general-use) instead of running rembg yourself.\n'
               if 'remove_background' in agent['tools'] else '')
            + 'KNOWLEDGE INDEX:\n' + index + '\nFILES INDEX:\n' + files_index)


def collect_file_ids(block) -> list[str]:
    """file_ids of files code execution left in $OUTPUT_DIR (they sit inside *code_execution_tool_result blocks)."""
    if 'code_execution_tool_result' not in getattr(block, 'type', ''):
        return []
    found = []
    def walk(x):
        if isinstance(x, dict):
            if isinstance(x.get('file_id'), str):
                found.append(x['file_id'])
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(block.model_dump())
    return found


def user_content(agent, message, attachments, conn):
    """Text plus attachments: images are shown to Claude; with code execution, every file also goes to the sandbox."""
    if not attachments:
        return message
    notes = ', '.join(a['key'] for a in attachments)
    content = [{'type': 'text', 'text': (message or '(נשלח קובץ בלי טקסט)') + f'\n\n[Attached and stored as: {notes}]'}]
    for a in attachments:
        if a['mime'] in IMAGE_TYPES and len(a['data']) <= 5 * 1024 * 1024:
            content.append({'type': 'image', 'source': {'type': 'base64', 'media_type': a['mime'],
                                                        'data': base64.b64encode(a['data']).decode()}})
        elif a['mime'] == 'application/pdf' and len(a['data']) <= 20 * 1024 * 1024:
            content.append({'type': 'document', 'source': {'type': 'base64', 'media_type': 'application/pdf',
                                                           'data': base64.b64encode(a['data']).decode()}})
        if has_code(agent):
            content.append({'type': 'container_upload',
                            'file_id': upload_to_anthropic(conn, a['owner'], a['key'], a['mime'], a['data'])})
    return content


# ---------------- Prompt caching ----------------
# Every step of a run resends the tools, the system prompt and the whole conversation so far. With two cache
# breakpoints (end of the system prompt, end of the latest message) Anthropic stores that prefix for 5 minutes and
# later steps pay the cache-read price for it instead of the full input price.
CACHE = {'type': 'ephemeral'}
CACHEABLE_BLOCKS = {'text', 'tool_result', 'image', 'document'}


def cached_system(system: str) -> list:
    return [{'type': 'text', 'text': system, 'cache_control': CACHE}]


def with_cache_breakpoint(messages: list) -> list:
    """Copy of messages with one cache breakpoint on the last block that can carry it (older ones removed:
    the API allows at most 4 breakpoints per request)."""
    out = []
    for m in messages:
        content = m['content']
        if isinstance(content, list):
            content = [{k: v for k, v in b.items() if k != 'cache_control'} if isinstance(b, dict) else b for b in content]
        out.append({'role': m['role'], 'content': content})
    for m in reversed(out):
        if isinstance(m['content'], str):
            if m['content'].strip():
                m['content'] = [{'type': 'text', 'text': m['content'], 'cache_control': CACHE}]
                return out
            continue
        for b in reversed(m['content']):
            if isinstance(b, dict) and b.get('type') in CACHEABLE_BLOCKS and not (b.get('type') == 'text' and not b.get('text')):
                b['cache_control'] = CACHE
                return out
    return out


def usage_note(usage) -> str:
    g = lambda k: getattr(usage, k, 0) or 0
    return (f"in {g('input_tokens')} + cache write {g('cache_creation_input_tokens')} + "
            f"cache read {g('cache_read_input_tokens')}, out {g('output_tokens')}")


def run_agent(agent_id: str, conversation_id: str, message: str, channel: str = 'api',
              attachments: list | None = None) -> dict:
    """Runs one turn. attachments: [{'key','mime','data'}] already stored in the files table for this agent.
    Returns {'text': str, 'files': [{'key','mime','filename','data'}]}."""
    attachments = attachments or []
    client = anthropic_client()
    with db() as conn:
        agent = read_agent(conn, agent_id)
        system = build_system(conn, agent, channel)
        history = conn.execute('''SELECT role,content FROM (SELECT id,role,content FROM messages
            WHERE agent_id=%s AND conversation_id=%s ORDER BY id DESC LIMIT 16) t ORDER BY id''',
            (agent_id, conversation_id)).fetchall()
        row = conn.execute('SELECT container_id FROM containers WHERE agent_id=%s AND conversation_id=%s',
                           (agent_id, conversation_id)).fetchone() if has_code(agent) else None
        try:
            first = user_content(agent, message, [dict(a, owner=agent_id) for a in attachments], conn)
        except anthropic.APIError as e:
            raise HTTPException(502, f'Could not upload attachment to Claude: {e}')
    container = row[0] if row else None
    tools = BASE_TOOLS + (FILE_TOOLS_CODE if has_code(agent) else []) + \
        (WEB_TOOLS if 'fetch_image' in agent['tools'] else []) + \
        (BG_TOOLS if 'remove_background' in agent['tools'] else []) + \
        (AUCTION_TOOLS if 'auction' in agent['tools'] else []) + \
        (ASK_TOOLS if 'ask_agents' in agent['tools'] and channel != 'agent' else []) + \
        [OPTIONAL_TOOLS[t] for t in agent['tools'] if t in OPTIONAL_TOOLS]
    messages = [{'role': role, 'content': content} for role, content in history]
    messages.append({'role': 'user', 'content': first})
    ctx = {'outgoing': [], 'uploads': []}
    texts, generated, tools_used = [], [], []
    try:
        for _ in range(40 if channel == 'schedule' else 16):
            kwargs = dict(model=agent['model'], max_tokens=8000, system=cached_system(system),
                          messages=with_cache_breakpoint(messages), tools=tools)
            if container:
                kwargs['container'] = container
            try:
                result = client.messages.create(**kwargs)
            except anthropic.BadRequestError as e:
                if container and 'container' in str(e).lower():
                    container = None  # expired container: start a fresh one
                    kwargs.pop('container')
                    result = client.messages.create(**kwargs)
                else:
                    raise
            if getattr(result, 'container', None) and getattr(result.container, 'id', None):
                container = result.container.id
            blocks = result.content
            texts += [b.text for b in blocks if b.type == 'text']
            for b in blocks:
                generated += [f for f in collect_file_ids(b) if f not in generated]
            tool_calls = [b for b in blocks if b.type == 'tool_use']
            used = [getattr(b, 'name', b.type) for b in blocks if b.type in ('tool_use', 'server_tool_use')]
            print(f"agent {agent_id}: stop={result.stop_reason} tokens {usage_note(result.usage)}", flush=True)
            if used:
                tools_used += used
                print(f"agent {agent_id}: tools {used}", flush=True)
            if not tool_calls and result.stop_reason != 'pause_turn':
                break
            content = [b.model_dump(exclude_none=True) for b in blocks]
            if tool_calls:
                # A user turn (our tool results) is about to follow, so any server tool still waiting for its
                # result (e.g. bash_code_execution cut off by pause_turn or max_tokens) must go, or the API
                # rejects the request with "tool use ... without a corresponding ..._tool_result block".
                done = {c.get('tool_use_id') for c in content if c.get('type', '').endswith('_tool_result')}
                orphans = [c.get('name') for c in content if c.get('type') == 'server_tool_use' and c.get('id') not in done]
                if orphans:
                    print(f"agent {agent_id}: dropped unfinished server tools {orphans}", flush=True)
                    content = [c for c in content if not (c.get('type') == 'server_tool_use' and c.get('id') not in done)]
            messages.append({'role': 'assistant', 'content': content})
            if tool_calls:
                results = [{'type': 'tool_result', 'tool_use_id': b.id,
                            'content': json.dumps(call_tool(agent, b.name, b.input, ctx), ensure_ascii=False)}
                           for b in tool_calls]
                results += [{'type': 'container_upload', 'file_id': f} for f in ctx['uploads']]
                ctx['uploads'] = []
                messages.append({'role': 'user', 'content': results})
            # pause_turn (long server-side tool): send the conversation back as is to let Claude continue.
        else:
            raise HTTPException(502, 'Agent tool loop exceeded')

        # Files code execution produced: download, store under Agents/<id>/outputs/<date>/, send with the reply.
        day = datetime.now(TZ).strftime('%Y-%m-%d')
        for fid in generated:
            meta = client.files.retrieve_metadata(fid)
            data = client.files.download(fid).read()
            name = re.sub(r'[^\w.\-]+', '_', getattr(meta, 'filename', None) or fid)
            key = f'Agents/{agent_id}/outputs/{day}/{name}'
            mime = getattr(meta, 'mime_type', None) or guess_mime(name)
            with db() as conn:
                write_file(conn, agent_id, key, mime, data)
            ctx['outgoing'].append({'key': key, 'mime': mime, 'filename': name, 'data': data})
    except anthropic.APIStatusError as e:
        print(f'Claude API error {e.status_code}: {e.message}', flush=True)
        raise HTTPException(502, f'Claude API error {e.status_code}: {e.message} (model={agent['model']})')
    except anthropic.APIError as e:
        print(f'Claude API error: {type(e).__name__}: {e}', flush=True)
        raise HTTPException(502, f'Claude API error: {type(e).__name__} (model={agent['model']})')

    # The model must not announce deliveries itself (it copies the history note format); the server does it.
    answer = re.sub(r'^\s*[\[(⟦]\s*(files sent|system: files delivered)[^\n]*$', '', '\n'.join(texts),
                    flags=re.IGNORECASE | re.MULTILINE).strip()
    sent = [f['key'] for f in ctx['outgoing']]
    if has_code(agent) and not generated and re.search(r'(הנה|מצורפ|שלחתי|attached|here is)', answer, re.IGNORECASE):
        print(f'agent {agent_id}: reply sounds like a file was delivered, but no file reached $OUTPUT_DIR', flush=True)
    user_log = message + (f"\n[attached: {', '.join(a['key'] for a in attachments)}]" if attachments else '')
    bot_log = (answer or '(no text)') + (f"\n(system: files delivered by the server: {', '.join(sent)})" if sent
                                         else ('\n(system: no file was delivered in this turn)' if has_code(agent) else ''))
    with db() as conn:
        conn.execute('INSERT INTO messages(agent_id,conversation_id,role,content) VALUES (%s,%s,%s,%s)', (agent_id, conversation_id, 'user', user_log))
        conn.execute('INSERT INTO messages(agent_id,conversation_id,role,content) VALUES (%s,%s,%s,%s)', (agent_id, conversation_id, 'assistant', bot_log))
        if container:
            conn.execute('''INSERT INTO containers(agent_id,conversation_id,container_id) VALUES (%s,%s,%s)
                ON CONFLICT(agent_id,conversation_id) DO UPDATE SET container_id=EXCLUDED.container_id, updated_at=now()''',
                (agent_id, conversation_id, container))
    return {'text': answer, 'files': ctx['outgoing'], 'tools': tools_used}


@app.post('/agents/{agent_id}/chat')
def chat(agent_id: str, request: ChatRequest, authorization: str | None = Header(default=None)):
    authorize(authorization)
    result = run_agent(agent_id, request.conversation_id, request.message)
    return {'agent_id': agent_id, 'conversation_id': request.conversation_id, 'reply': result['text'],
            'files': [{'key': f['key'], 'mime': f['mime'], 'url': f"/agents/{agent_id}/files/{f['key']}"}
                      for f in result['files']]}


# ---------------- WhatsApp (Whapi) ----------------

def whapi_send_text(to: str, body: str):
    body = re.sub(r'\*\*(.+?)\*\*', r'*\1*', body or '').strip() or '(אין תשובה)'
    for i in range(0, len(body), 4000):
        r = httpx.post(f'{WHAPI_URL}/messages/text', timeout=30,
                       headers={'Authorization': f'Bearer {WHAPI_TOKEN}'},
                       json={'to': to, 'body': body[i:i + 4000]})
        if r.status_code >= 300:
            print(f'Whapi send failed {r.status_code}: {r.text[:300]}', flush=True)


def whapi_send_file(to: str, f: dict, caption: str = ''):
    """Image endpoint for images, document endpoint for everything else. Tries a base64 data URI first,
    then multipart upload, and logs Whapi's answer if both fail."""
    f = dict(f, mime=clean_mime(f['mime'], f['filename']))
    kind = 'image' if f['mime'] in IMAGE_TYPES else 'document'
    url, headers = f'{WHAPI_URL}/messages/{kind}', {'Authorization': f'Bearer {WHAPI_TOKEN}'}
    extra = {'caption': caption} if caption else {}
    if kind == 'document':
        extra['filename'] = f['filename']
    data_uri = f"data:{f['mime']};name={f['filename']};base64," + base64.b64encode(f['data']).decode()
    r = httpx.post(url, timeout=120, headers=headers, json={'to': to, 'media': data_uri, **extra})
    if r.status_code < 300:
        print(f"WA file sent: {f['filename']} ({len(f['data'])} bytes)", flush=True)
        return True
    first = f'{r.status_code}: {r.text[:200]}'
    r = httpx.post(url, timeout=120, headers=headers, data={'to': to, **extra},
                   files={'media': (f['filename'], f['data'], f['mime'])})
    if r.status_code < 300:
        return True
    print(f"Whapi file send failed for {f['key']} (json {first}) (multipart {r.status_code}: {r.text[:200]})", flush=True)
    return False


# ---------------- Meta WhatsApp Cloud API ----------------
# chat ids: "meta:<number>" for the Meta number, "<number>@s.whatsapp.net" for Whapi.
META_IMAGE_TYPES = {'image/jpeg', 'image/png'}  # what Meta accepts as an image message; the rest go as documents


def wa_text(body: str) -> str:
    return re.sub(r'\*\*(.+?)\*\*', r'*\1*', body or '').strip() or '(אין תשובה)'


def meta_post(payload: dict) -> bool:
    r = httpx.post(f'{META_GRAPH}/{META_PHONE_NUMBER_ID}/messages', timeout=30,
                   headers={'Authorization': f'Bearer {META_TOKEN}'}, json={'messaging_product': 'whatsapp', **payload})
    if r.status_code >= 300:
        print(f'Meta send failed {r.status_code}: {r.text[:300]}', flush=True)
        return False
    return True


def meta_send_text(to: str, body: str):
    body = wa_text(body)
    for i in range(0, len(body), 4000):  # Meta's limit is 4096 characters
        meta_post({'to': to, 'type': 'text', 'text': {'body': body[i:i + 4000], 'preview_url': False}})


def meta_send_file(to: str, f: dict, caption: str = '') -> bool:
    """Upload the file to Meta, then send it as an image (jpeg/png) or a document."""
    mime = clean_mime(f['mime'], f['filename'])
    r = httpx.post(f'{META_GRAPH}/{META_PHONE_NUMBER_ID}/media', timeout=120,
                   headers={'Authorization': f'Bearer {META_TOKEN}'},
                   data={'messaging_product': 'whatsapp', 'type': mime},
                   files={'file': (f['filename'], f['data'], mime)})
    if r.status_code >= 300 or not r.json().get('id'):
        print(f"Meta upload failed for {f['key']}: {r.status_code} {r.text[:200]}", flush=True)
        return False
    media = {'id': r.json()['id'], **({'caption': caption} if caption else {})}
    if mime in META_IMAGE_TYPES:
        ok = meta_post({'to': to, 'type': 'image', 'image': media})
    else:
        ok = meta_post({'to': to, 'type': 'document', 'document': {**media, 'filename': f['filename']}})
    if ok:
        print(f"Meta file sent: {f['filename']} ({len(f['data'])} bytes)", flush=True)
    return ok


def meta_fetch_media(media: dict):
    """Incoming image/document: ask Graph for the file's URL, then download it with the token."""
    try:
        r = httpx.get(f"{META_GRAPH}/{media['id']}", timeout=20, headers={'Authorization': f'Bearer {META_TOKEN}'})
        url = r.json().get('url') if r.status_code < 300 else None
        if not url:
            print(f'Meta media: lookup {r.status_code} {r.text[:150]}', flush=True)
            return None
        r = httpx.get(url, timeout=httpx.Timeout(20, read=60), headers={'Authorization': f'Bearer {META_TOKEN}'})
        if r.status_code < 300 and r.content and len(r.content) <= MAX_FILE:
            return r.content
        print(f'Meta media: download {r.status_code}, {len(r.content)} bytes', flush=True)
    except httpx.HTTPError as e:
        print(f'Meta media: failed: {type(e).__name__}', flush=True)
    return None


def send_text(chat_id: str, body: str):
    if chat_id.startswith('meta:'):
        return meta_send_text(chat_id[5:], body)
    return whapi_send_text(chat_id, body)


def send_file(chat_id: str, f: dict, caption: str = '') -> bool:
    if chat_id.startswith('meta:'):
        return meta_send_file(chat_id[5:], f, caption)
    return whapi_send_file(chat_id, f, caption)


def notify_chat(number: str) -> str | None:
    """Where scheduled-run notices go: the Meta number when it is set up, else Whapi."""
    if META_TOKEN and META_PHONE_NUMBER_ID:
        return 'meta:' + number
    return number + '@s.whatsapp.net' if WHAPI_TOKEN else None


def route(conn, chat_id: str, text: str):
    """Pick the agent: a message that starts with an agent's name switches to it; otherwise stay with the last one."""
    agents = conn.execute('SELECT id,names FROM agents WHERE id<>%s', (SHARED,)).fetchall()
    first, _, rest = text.strip().partition(' ')
    word = first.strip(',:.!?;-').lower()
    for agent_id, names in agents:
        if word and word in {agent_id.lower(), *[n.lower() for n in (names or [])]}:
            conn.execute('''INSERT INTO wa_sessions(chat_id,agent_id) VALUES (%s,%s)
                ON CONFLICT(chat_id) DO UPDATE SET agent_id=EXCLUDED.agent_id, updated_at=now()''', (chat_id, agent_id))
            return agent_id, rest.strip()
    row = conn.execute('SELECT agent_id FROM wa_sessions WHERE chat_id=%s', (chat_id,)).fetchone()
    return (row[0] if row else None), text.strip()


def agents_menu(conn) -> str:
    rows = conn.execute("SELECT id,names FROM agents WHERE id NOT IN (%s,'ping') ORDER BY id", (SHARED,)).fetchall()
    names = [(n[0] if n else i) for i, n in rows]
    return 'עם מי לדבר? התחל את ההודעה בשם הסוכן: ' + ', '.join(names) + '.'


def fetch_media(m: dict):
    """Download an incoming image/document: first the direct link (Auto Download), then Whapi's GET /media/{id}."""
    media = m.get(m.get('type')) or {}
    attempts = []
    if media.get('link'):
        attempts.append(('link', media['link'], {}))
    if media.get('id'):
        attempts.append(('media-api', f"{WHAPI_URL}/media/{media['id']}", {'Authorization': f'Bearer {WHAPI_TOKEN}'}))
    for label, url, headers in attempts:
        t = time.time()
        try:
            r = httpx.get(url, timeout=httpx.Timeout(20, read=45), follow_redirects=True, headers=headers)
            if r.status_code < 300 and r.content:
                if len(r.content) > MAX_FILE:
                    raise ValueError('file larger than 20MB')
                print(f'WA media: got {len(r.content)} bytes via {label} in {time.time() - t:.1f}s', flush=True)
                return r.content, media
            print(f'WA media: {label} -> {r.status_code} {r.text[:150]}', flush=True)
        except httpx.HTTPError as e:
            print(f'WA media: {label} failed after {time.time() - t:.1f}s: {type(e).__name__}', flush=True)
    return None, media


def handle_whatsapp(chat_id: str, text: str, media_msg: dict | None = None):
    """One incoming WhatsApp message, from Whapi or Meta. Meta messages carry media_msg = {'meta': {...}}."""
    try:
        with db() as conn:
            agent_id, message = route(conn, chat_id, text)
            menu = agents_menu(conn)
        if not agent_id:
            return send_text(chat_id, menu + (' (את הקובץ שלח שוב אחרי שבחרת)' if media_msg else ''))
        attachments = []
        if media_msg:
            if 'meta' in media_msg:
                media = media_msg['meta']
                data = meta_fetch_media(media)
            else:
                data, media = fetch_media(media_msg)
            if data is None:
                return send_text(chat_id, 'לא הצלחתי להוריד את הקובץ. נסה לשלוח שוב.')
            mime = (media.get('mime_type') or '').split(';')[0] or 'application/octet-stream'
            ext = mimetypes.guess_extension(mime) or ''
            # Not from the message id: ids of one sender end with the same characters, so photos overwrote each other.
            name = safe_name(media.get('filename') or f"{media_msg.get('type') or 'file'}-{unique_tag()}{ext}")
            key = f"Agents/{agent_id}/inbox/{datetime.now(TZ).strftime('%Y-%m-%d')}/{name}"
            with db() as conn:
                key = free_key(conn, agent_id, key, data)
                write_file(conn, agent_id, key, mime, data)
            attachments.append({'key': key, 'mime': mime, 'data': data})
        elif not message:
            return send_text(chat_id, 'כאן. מה צריך?')
        if message.strip() in APPROVE_WORDS and not attachments:
            # The boss approves a prepared auction. Done by the server, never by the model.
            with db() as conn:
                runs_auctions = 'auction' in (read_agent(conn, agent_id)['tools'] or [])
            reply = open_auction(agent_id, chat_id) if runs_auctions else None
            if reply:
                return send_text(chat_id, reply)
        number = re.sub(r'\D', '', chat_id.split('@')[0])
        print(f'WA: -> {agent_id} via {"meta" if chat_id.startswith("meta:") else "whapi"}, '
              f'text {len(message)} chars, attachments {len(attachments)}', flush=True)
        # Same conversation for a person on either number, so history carries over.
        result = run_agent(agent_id, 'wa:' + number, message, channel='whatsapp', attachments=attachments)
        print(f"WA: <- {agent_id}, reply {len(result['text'])} chars, files {[f['filename'] for f in result['files']]}", flush=True)
        if result['text'] or not result['files']:
            send_text(chat_id, result['text'])
        failed = [f['filename'] for f in result['files'] if not send_file(chat_id, f)]
        if failed:
            send_text(chat_id, 'לא הצלחתי לשלוח: ' + ', '.join(failed) + '. הקבצים נשמרו בשרת.')
    except HTTPException as e:
        print(f'WhatsApp handling failed: {e.detail}', flush=True)
        send_text(chat_id, f'משהו נכשל בשרת: {e.detail}')
    except Exception as e:
        print(f'WhatsApp handling crashed: {type(e).__name__}: {e}', flush=True)
        send_text(chat_id, f'משהו נכשל בשרת ({type(e).__name__}). נסה שוב בעוד רגע.')


@app.post('/whapi/{secret}')
async def whapi_webhook(secret: str, request: Request, background: BackgroundTasks):
    if not WEBHOOK_SECRET or not WHAPI_TOKEN or not secrets.compare_digest(secret, WEBHOOK_SECRET):
        raise HTTPException(404, 'Not Found')
    payload = await request.json()
    for m in payload.get('messages') or []:
        if m.get('from_me'):
            continue  # our own messages
        if str(m.get('chat_id', '')).endswith('@g.us'):
            # Groups: only bids in a running auction count (any group member may bid); everything else is ignored.
            if m.get('type') == 'text':
                with db() as conn:
                    fresh = conn.execute('INSERT INTO wa_seen(message_id) VALUES (%s) ON CONFLICT DO NOTHING RETURNING 1',
                                         (str(m.get('id')),)).fetchone()
                if fresh:
                    background.add_task(handle_group_message, m)
            continue
        sender = re.sub(r'\D', '', str(m.get('from', '')))
        if sender not in ALLOWED_NUMBERS:
            print(f'WhatsApp: ignored message from unapproved number ending {sender[-4:]}', flush=True)
            continue
        with db() as conn:
            fresh = conn.execute('INSERT INTO wa_seen(message_id) VALUES (%s) ON CONFLICT DO NOTHING RETURNING 1',
                                 (str(m.get('id')),)).fetchone()
        if not fresh:
            continue  # Whapi retry of a message we already handled
        if m.get('type') == 'text':
            text = (m.get('text') or {}).get('body', '')
        elif m.get('type') == 'link_preview':
            text = (m.get('link_preview') or {}).get('body', '')
        elif m.get('type') in ('image', 'document'):
            caption = (m.get(m['type']) or {}).get('caption', '') or ''
            background.add_task(handle_whatsapp, m['chat_id'], caption, m)
            continue
        else:
            background.add_task(whapi_send_text, m['chat_id'], 'כרגע אני מבין טקסט, תמונות ומסמכים. הודעות קוליות יגיעו בשלב הבא.')
            continue
        if text.strip():
            background.add_task(handle_whatsapp, m['chat_id'], text)
    return {'ok': True}


def meta_enabled(secret: str) -> bool:
    return bool(WEBHOOK_SECRET and META_TOKEN and META_PHONE_NUMBER_ID
                and secrets.compare_digest(secret, WEBHOOK_SECRET))


@app.get('/meta/{secret}')
def meta_verify(secret: str, request: Request):
    """Meta checks the callback URL once, when the webhook is configured: echo hub.challenge."""
    q = request.query_params
    if (meta_enabled(secret) and META_VERIFY_TOKEN and q.get('hub.mode') == 'subscribe'
            and secrets.compare_digest(q.get('hub.verify_token', ''), META_VERIFY_TOKEN)):
        return Response(content=q.get('hub.challenge', ''), media_type='text/plain')
    raise HTTPException(403, 'Verification failed')


@app.post('/meta/{secret}')
async def meta_webhook(secret: str, request: Request, background: BackgroundTasks):
    if not meta_enabled(secret):
        raise HTTPException(404, 'Not Found')
    raw = await request.body()
    if not META_APP_SECRET:
        print('Meta webhook: META_APP_SECRET is not set, refusing unsigned events', flush=True)
        raise HTTPException(403, 'App secret not configured')
    expected = 'sha256=' + hmac.new(META_APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(request.headers.get('x-hub-signature-256', ''), expected):
        print('Meta webhook: bad signature, ignored', flush=True)
        raise HTTPException(403, 'Bad signature')
    payload = json.loads(raw or b'{}')
    for entry in payload.get('entry') or []:
        for change in entry.get('changes') or []:
            value = change.get('value') or {}
            if str((value.get('metadata') or {}).get('phone_number_id', '')) != str(META_PHONE_NUMBER_ID):
                continue  # another number on the same account
            for m in value.get('messages') or []:
                sender = re.sub(r'\D', '', str(m.get('from', '')))
                if sender not in ALLOWED_NUMBERS:
                    print(f'Meta: ignored message from unapproved number ending {sender[-4:]}', flush=True)
                    continue
                with db() as conn:
                    fresh = conn.execute('INSERT INTO wa_seen(message_id) VALUES (%s) ON CONFLICT DO NOTHING RETURNING 1',
                                         (str(m.get('id')),)).fetchone()
                if not fresh:
                    continue  # Meta retry of a message we already handled
                chat_id, kind = 'meta:' + sender, m.get('type')
                if kind == 'text':
                    text = (m.get('text') or {}).get('body', '')
                    if text.strip():
                        background.add_task(handle_whatsapp, chat_id, text)
                elif kind in ('image', 'document'):
                    media = m.get(kind) or {}
                    background.add_task(handle_whatsapp, chat_id, media.get('caption', '') or '', {'type': kind, 'meta': media})
                else:
                    background.add_task(send_text, chat_id, 'כרגע אני מבין טקסט, תמונות ומסמכים. הודעות קוליות יגיעו בשלב הבא.')
    return {'ok': True}


# ---------------- Agent to agent (Yotam asks Gefen, Gershon, Tirosh) ----------------

MAX_HANDOVER = 20 * 1024 * 1024  # all files of one request together


def hand_over_files(conn, agent, target_id, files, message):
    """Copies the caller's files into the target agent's inbox. files: [{'key','name'?}] from ask_agent. Files under
    the caller's own path that the message only mentions are added too. Returns (attachments, notes, missing)."""
    wanted = {}
    for f in (files if isinstance(files, list) else []):
        f = f if isinstance(f, dict) else {'key': f}
        key = normalize_key(f.get('key') or '')
        if key:
            wanted[key] = str(f.get('name') or '').strip()
    explicit = set(wanted)
    for key in re.findall(rf"Agents/{re.escape(agent['id'])}/[\w./\-]+", message):
        wanted.setdefault(normalize_key(key.rstrip('./-')), '')
    attachments, notes, missing = [], [], []
    day = datetime.now(TZ).strftime('%Y-%m-%d')
    for key, name in list(wanted.items())[:10]:
        row = read_file(conn, agent['id'], key)
        if not row:
            if key in explicit:  # a path in the text may be a knowledge file or a folder, so only these are errors
                missing.append(key)
            continue
        original, data = key.rsplit('/', 1)[-1], bytes(row[3])
        if name:
            ext = original.rpartition('.')[2] if '.' in original else ''
            stem = re.sub(r'\.(jpe?g|png|webp|gif|pdf)$', '', name, flags=re.IGNORECASE)
            original = re.sub(r'\s+', '-', stem) + (f'.{ext}' if ext else '')
        new_key = free_key(conn, target_id, f'Agents/{target_id}/inbox/{day}/{safe_name(original)}', data)
        mime = clean_mime(row[2], new_key)
        write_file(conn, target_id, new_key, mime, data)
        attachments.append({'key': new_key, 'mime': mime, 'data': data})
        notes.append(f'{new_key} = {name or key}')
    return attachments, notes, missing


def ask_agent_tool(agent, args):
    target = str(args.get('agent', '')).strip().lower()
    message = str(args.get('message', '')).strip()
    if not message:
        return {'error': 'Missing message'}
    with db() as conn:
        rows = conn.execute('SELECT id,names FROM agents WHERE id<>%s', (SHARED,)).fetchall()
    ids = {i: i for i, _ in rows} | {n.lower(): i for i, ns in rows for n in (ns or [])}
    target_id = ids.get(target)
    if not target_id or target_id == agent['id']:
        return {'error': f'Unknown agent "{target}". Available: {sorted(i for i, _ in rows if i != agent["id"])}'}
    with db() as conn:
        attachments, notes, missing = hand_over_files(conn, agent, target_id, args.get('files'), message)
        if missing or sum(len(a['data']) for a in attachments) > MAX_HANDOVER:
            conn.rollback()
            return {'error': f'Files not found: {missing}. Check list_files for the exact keys.' if missing
                    else 'The files are too large together (max 20MB). Send fewer files.'}
    if notes:
        message += '\n\n[Files handed over by ' + agent['id'] + ': ' + '; '.join(notes) + ']'
    print(f"agent {agent['id']}: asks {target_id}, files {len(attachments)}", flush=True)
    try:
        result = run_agent(target_id, f"agent:{agent['id']}", message, channel='agent', attachments=attachments)
    except HTTPException as e:
        return {'error': f'{target_id} failed: {e.detail}'}
    # Copy its files to the caller, so send_file / auction_prepare can use them.
    day, copied = datetime.now(TZ).strftime('%Y-%m-%d'), []
    with db() as conn:
        for f in result['files']:
            key = f"Agents/{agent['id']}/from-{target_id}/{day}/{f['filename']}"
            write_file(conn, agent['id'], key, f['mime'], f['data'])
            copied.append(key)
    return {'agent': target_id, 'reply': result['text'], 'files': copied}


# ---------------- Live WhatsApp group auctions (Yotam) ----------------
# Bids and timing are handled by code, not by the model: fast, exact, and no tokens per bid.
# Flow: Yotam calls auction_prepare (draft) -> the boss replies "שלח" -> announcement goes to the group ->
# every valid bid (multiple of 10, higher than the last) is recorded -> 30/15/5 minute warnings ->
# at closing time "X₪ פעם ראשונה.." / שניה / שלישית, 10 seconds apart, restarting on a higher bid -> "זכה".

WARNINGS = [(30, 'חצי שעה לסגירת המכרז'), (15, '15 דקות לסגירת המכרז'), (5, '5 דקות לסגירת המכרז')]
COUNT = ['פעם ראשונה..', 'פעם שניה..', 'פעם שלישית..']
COUNT_GAP = 10  # seconds between the closing calls
CHEERS = ['הופה', 'יפהההה', 'אני מזהה נחישות']
APPROVE_WORDS = {'שלח', 'שלח!', 'שלח.'}
_cheer_rng = __import__('random').Random()


def whapi_post_text(to: str, body: str, quoted: str | None = None) -> str | None:
    """Send text, optionally as a reply to a message. Returns the sent message id, or None on failure."""
    payload = {'to': to, 'body': body}
    for attempt in ([dict(payload, quoted=quoted)] if quoted else []) + [payload]:
        try:
            r = httpx.post(f'{WHAPI_URL}/messages/text', timeout=20,
                           headers={'Authorization': f'Bearer {WHAPI_TOKEN}'}, json=attempt)
        except httpx.HTTPError as e:
            print(f'auction: send failed: {type(e).__name__}', flush=True)
            continue
        if r.status_code < 300:
            try:
                return str((r.json().get('message') or {}).get('id') or 'sent')
            except ValueError:
                return 'sent'
        print(f'auction: Whapi {r.status_code}: {r.text[:200]}', flush=True)
    return None


def parse_bid(text: str) -> int | None:
    """A bid is a message that is only an amount: "80", "80₪", "80 ש"ח", "1,200". Anything else is chat."""
    t = re.sub(r'(₪|ש["״\']?ח|שקלים|שקל|nis|ils)', '', (text or '').strip().lower())
    t = re.sub(r'[\s,.]', '', t)
    return int(t) if t.isdigit() and len(t) <= 7 else None


def ils(n) -> str:
    return f'{n:,}₪'


def boss_notify(chat: str | None, text: str):
    if chat:
        try:
            send_text(chat, text)
        except Exception as e:
            print(f'auction: could not notify the boss: {type(e).__name__}', flush=True)


def latest_auction(conn, agent_id, statuses=('draft', 'open', 'closing')):
    return conn.execute('''SELECT id,status,group_id,group_name,close_at,current_bid,bidder_name,bidder,bids,image_key
        FROM auctions WHERE agent_id=%s AND status = ANY(%s) ORDER BY id DESC LIMIT 1''',
        (agent_id, list(statuses))).fetchone()


def whapi_groups() -> list[dict]:
    r = httpx.get(f'{WHAPI_URL}/groups', params={'count': 100}, timeout=20,
                  headers={'Authorization': f'Bearer {WHAPI_TOKEN}'})
    r.raise_for_status()
    return [{'id': g.get('id'), 'name': g.get('name') or g.get('subject') or ''} for g in (r.json().get('groups') or [])]


def auction_tool(agent, name, args, ctx):
    agent_id = agent['id']
    if name == 'whatsapp_groups':
        if not WHAPI_TOKEN:
            return {'error': 'Whapi is not configured on the server'}
        try:
            return {'groups': whapi_groups()}
        except (httpx.HTTPError, ValueError) as e:
            return {'error': f'Could not list groups: {type(e).__name__}'}
    with db() as conn:
        if name == 'auction_status':
            for statuses in (('draft', 'open', 'closing'), ('closed', 'cancelled')):
                row = latest_auction(conn, agent_id, statuses)
                if row:
                    i, st, g, gname, close, bid, bname, bnum, n, img = row
                    return {'id': i, 'status': st, 'group': gname or g, 'close_at': close.astimezone(TZ).strftime('%Y-%m-%d %H:%M'),
                            'highest_bid': bid, 'bidder': bname or (bnum[-4:] if bnum else None), 'bids': n, 'image_key': img}
            return {'status': 'none'}
        if name == 'auction_cancel':
            row = conn.execute('''UPDATE auctions SET status='cancelled', closed_at=now() WHERE agent_id=%s
                AND status IN ('draft','open','closing') RETURNING id,status''', (agent_id,)).fetchall()
            return {'cancelled': [r[0] for r in row]} if row else {'error': 'No draft or running auction'}
        # auction_prepare
        group_id = str(args.get('group_id', '')).strip()
        if not group_id.endswith('@g.us'):
            return {'error': 'group_id must be a group id from whatsapp_groups (ends with @g.us)'}
        try:
            close = datetime.strptime(str(args.get('close_at', '')).strip(), '%Y-%m-%d %H:%M').replace(tzinfo=TZ)
        except ValueError:
            return {'error': 'close_at must look like "2026-11-29 22:00" (Israel time)'}
        if close <= datetime.now(TZ) + timedelta(minutes=1):
            return {'error': 'close_at is not in the future'}
        announcement = str(args.get('announcement', '')).strip()
        if len(announcement) < 10:
            return {'error': 'Missing announcement'}
        image_key = normalize_key(args.get('image_key') or '') or None
        if image_key and not conn.execute('SELECT 1 FROM files WHERE key=%s', (image_key,)).fetchone():
            return {'error': f'Image not found: {image_key}'}
        if conn.execute("SELECT 1 FROM auctions WHERE group_id=%s AND status IN ('open','closing')", (group_id,)).fetchone():
            return {'error': 'An auction is already running in this group'}
        group_name = None
        try:
            group_name = next((g['name'] for g in whapi_groups() if g['id'] == group_id), None)
        except Exception:
            pass
        conn.execute("UPDATE auctions SET status='cancelled', closed_at=now() WHERE agent_id=%s AND status='draft'", (agent_id,))
        aid = conn.execute('''INSERT INTO auctions(agent_id,group_id,group_name,close_at,announcement,image_key)
            VALUES (%s,%s,%s,%s,%s,%s) RETURNING id''', (agent_id, group_id, group_name, close, announcement, image_key)).fetchone()[0]
    return {'saved_draft': aid, 'group': group_name or group_id, 'close_at': close.strftime('%Y-%m-%d %H:%M'),
            'image_key': image_key, 'note': 'Nothing was sent. Tell the boss to reply exactly "שלח" to open the auction.'}


def open_auction(agent_id: str, boss_chat: str) -> str | None:
    """The boss wrote "שלח": open the latest draft. Returns the reply for the boss, or None if there is no draft."""
    with db() as conn:
        row = conn.execute('''SELECT id,group_id,group_name,close_at,announcement,image_key FROM auctions
            WHERE agent_id=%s AND status='draft' ORDER BY id DESC LIMIT 1 FOR UPDATE''', (agent_id,)).fetchone()
        if not row:
            return None
        aid, group, gname, close, text, image_key = row
        if close <= datetime.now(TZ) + timedelta(minutes=1):
            return f'שעת הסגירה ({close.astimezone(TZ):%H:%M}) כבר עברה. תגיד לי שעה חדשה ואכין מחדש.'
        img = conn.execute('SELECT key,mime,data FROM files WHERE key=%s ORDER BY (agent_id=%s) DESC LIMIT 1',
                           (image_key, agent_id)).fetchone() if image_key else None
        if img and not whapi_send_file(group, {'key': img[0], 'mime': img[1], 'filename': img[0].rsplit('/', 1)[-1],
                                                'data': bytes(img[2])}):
            return 'לא הצלחתי לשלוח את התמונה לקבוצה, אז לא פתחתי את המכרז. נסה "שלח" שוב.'
        if not whapi_post_text(group, wa_text(text)):
            return 'לא הצלחתי לשלוח את המודעה לקבוצה, אז לא פתחתי את המכרז. נסה "שלח" שוב.'
        conn.execute('''UPDATE auctions SET status='open', opened_at=now(), boss_chat=%s, current_bid=NULL
            WHERE id=%s''', (boss_chat, aid))
    print(f'auction {aid}: opened in {group}', flush=True)
    return (f'המכרז נפתח{" בקבוצה " + gname if gname else ""}. סגירה ב-{close.astimezone(TZ):%H:%M}. '
            f'מכאן אני מנהל לבד: אזהרות, ספירה ו"זכה". אעדכן אותך בסוף, ועל כל הצעה לא תקפה.')


def handle_group_message(m: dict):
    """A message in a WhatsApp group (Whapi). Only matters if an auction is running there."""
    group, text = str(m.get('chat_id', '')), ((m.get('text') or {}).get('body') or '')
    amount = parse_bid(text)
    if amount is None:
        return
    sender = re.sub(r'\D', '', str(m.get('from', '')))
    name = str(m.get('from_name') or '')[:60]
    with db() as conn:
        row = conn.execute('''SELECT id,status,current_bid,opening_price,boss_chat,last_cheer_bid,bids FROM auctions
            WHERE group_id=%s AND status IN ('open','closing') ORDER BY id DESC LIMIT 1 FOR UPDATE''', (group,)).fetchone()
        if not row:
            return
        aid, status, current, opening, boss, last_cheer, nbids = row
        floor = current if current is not None else opening
        if amount % 10 != 0 or amount <= floor:
            why = 'לא מתחלקת ב-10' if amount % 10 else f'לא גבוהה מ-{ils(floor)}'
            boss_notify(boss, f'הצעה לא תקפה במכרז מ-{name or "משתתף"} ({sender[-4:]}): {ils(amount)}, {why}. '
                              f'התעלמתי. ההצעה המובילה: {ils(current) if current else "אין עדיין"}.')
            return
        conn.execute('''UPDATE auctions SET current_bid=%s, bidder=%s, bidder_name=%s, bid_message_id=%s, bids=bids+1
            WHERE id=%s''', (amount, sender, name, str(m.get('id') or ''), aid))
        print(f'auction {aid}: bid {amount} from ...{sender[-4:]}', flush=True)
        if status == 'closing':  # a higher bid during the count: start again from "פעם ראשונה"
            conn.execute('UPDATE auctions SET stage=1, stage_at=now() WHERE id=%s', (aid,))
            whapi_post_text(group, f'{ils(amount)} {COUNT[0]}')
        elif current is not None and amount - current > 20 and nbids - last_cheer >= 2 and _cheer_rng.random() < 0.5:
            # Now and then (not every time, never twice in a row) cheer a jump of more than 20₪.
            conn.execute('UPDATE auctions SET last_cheer_bid=bids WHERE id=%s', (aid,))
            whapi_post_text(group, _cheer_rng.choice(CHEERS))


def auction_tick(now=None):
    now = now or datetime.now(TZ)
    with db() as conn:
        rows = conn.execute('''SELECT id FROM auctions WHERE status IN ('open','closing')''').fetchall()
    for (aid,) in rows:
        with db() as conn:
            row = conn.execute('''SELECT status,group_id,close_at,opened_at,current_bid,bidder,bidder_name,bid_message_id,
                warnings,stage,stage_at,boss_chat,bids FROM auctions WHERE id=%s AND status IN ('open','closing')
                FOR UPDATE SKIP LOCKED''', (aid,)).fetchone()
            if not row:
                continue
            status, group, close, opened, bid, bidder, bname, bid_msg, warned, stage, stage_at, boss, nbids = row
            if status == 'open':
                warned = list(warned or [])
                for minutes, text in WARNINGS:
                    at = close - timedelta(minutes=minutes)
                    # Only warnings that fall after the opening, and not ones already well past (e.g. after a restart).
                    if minutes not in warned and opened <= at <= now < close and now - at < timedelta(minutes=3):
                        whapi_post_text(group, text)
                        warned.append(minutes)
                    elif minutes not in warned and now - at >= timedelta(minutes=3):
                        warned.append(minutes)
                conn.execute('UPDATE auctions SET warnings=%s WHERE id=%s', (json.dumps(warned), aid))
                if now >= close:
                    if bid is None:
                        conn.execute("UPDATE auctions SET status='closed', closed_at=now() WHERE id=%s", (aid,))
                        boss_notify(boss, 'המכרז נסגר בלי אף הצעה. לא שלחתי כלום לקבוצה. מה לעשות?')
                        continue
                    conn.execute("UPDATE auctions SET status='closing', stage=1, stage_at=now() WHERE id=%s", (aid,))
                    whapi_post_text(group, f'{ils(bid)} {COUNT[0]}')
            elif status == 'closing' and stage_at and now >= stage_at + timedelta(seconds=COUNT_GAP):
                if stage < len(COUNT):
                    conn.execute('UPDATE auctions SET stage=%s, stage_at=now() WHERE id=%s', (stage + 1, aid))
                    whapi_post_text(group, f'{ils(bid)} {COUNT[stage]}')
                else:
                    conn.execute("UPDATE auctions SET status='closed', closed_at=now() WHERE id=%s", (aid,))
                    whapi_post_text(group, 'זכה', quoted=bid_msg or None)
                    print(f'auction {aid}: won at {bid} by ...{(bidder or "")[-4:]}', flush=True)
                    boss_notify(boss, f'המכרז נסגר: זכה {bname or "משתתף"} ({bidder}) ב-{ils(bid)}. '
                                      f'סה"כ {nbids} הצעות תקפות.')


def auction_loop():
    while True:
        try:
            auction_tick()
        except Exception as e:
            print(f'auction loop error: {type(e).__name__}: {e}', flush=True)
        time.sleep(1)


# ---------------- Schedules (e.g. Gefen every morning at 08:30) ----------------

class ScheduleConfig(BaseModel):
    at: str = Field(pattern=r'^([01]\d|2[0-3]):[0-5]\d$')  # HH:MM Israel time
    message: str = Field(min_length=1, max_length=2000)
    notify: str | None = None  # WhatsApp number to send the result to, e.g. 9725XXXXXXXX


@app.put('/agents/{agent_id}/schedule')
def put_schedule(agent_id: str, cfg: ScheduleConfig, authorization: str | None = Header(default=None)):
    authorize(authorization)
    notify = re.sub(r'\D', '', cfg.notify or '') or None
    with db() as conn:
        read_agent(conn, agent_id)
        conn.execute('''INSERT INTO schedules(agent_id,at_time,message,notify) VALUES (%s,%s,%s,%s)
            ON CONFLICT(agent_id) DO UPDATE SET at_time=EXCLUDED.at_time, message=EXCLUDED.message,
            notify=EXCLUDED.notify''', (agent_id, cfg.at, cfg.message, notify))
    return {'agent_id': agent_id, 'at': cfg.at, 'message': cfg.message, 'notify': notify}


@app.delete('/agents/{agent_id}/schedule')
def delete_schedule(agent_id: str, authorization: str | None = Header(default=None)):
    authorize(authorization)
    with db() as conn:
        conn.execute('DELETE FROM schedules WHERE agent_id=%s', (agent_id,))
    return {'deleted': True}


@app.get('/schedules')
def list_schedules(authorization: str | None = Header(default=None)):
    authorize(authorization)
    with db() as conn:
        rows = conn.execute('SELECT agent_id,at_time,message,notify,last_run FROM schedules ORDER BY at_time').fetchall()
    return {'schedules': [{'agent_id': a, 'at': t, 'message': m, 'notify': n, 'last_run': str(l) if l else None}
                          for a, t, m, n, l in rows]}


def run_log(agent_id: str, day: str, text: str):
    """Agents/<id>/runs/<day>.md: what the scheduled run did. Synced to flai-work like any private file."""
    try:
        with db() as conn:
            write_knowledge(conn, agent_id, f'Agents/{agent_id}/runs/{day}.md', text[:MAX_VALUE])
    except Exception as e:
        print(f'schedule: could not write run log: {type(e).__name__}: {e}', flush=True)


def run_scheduled(agent_id: str, message: str, notify: str | None):
    now = datetime.now(TZ)
    day, started = now.strftime('%Y-%m-%d'), now.strftime('%H:%M')
    print(f'schedule: running {agent_id}', flush=True)
    run_log(agent_id, day, f'# {agent_id}: scheduled run {day}\n\n- started: {started}\n- status: running '
            '(if it stays like this, the server stopped in the middle of the run)\n')
    try:
        result = run_agent(agent_id, f'schedule:{day}', message, channel='schedule')
        print(f"schedule: {agent_id} done, reply {len(result['text'])} chars", flush=True)
        with db() as conn:
            conn.execute('UPDATE schedules SET finished=%s WHERE agent_id=%s', (now.date(), agent_id))
        run_log(agent_id, day, f"# {agent_id}: scheduled run {day}\n\n- started: {started}\n"
                f"- finished: {datetime.now(TZ).strftime('%H:%M')}\n- status: done\n"
                f"- tools: {', '.join(result.get('tools') or []) or '(none)'}\n\n## Agent summary\n\n{result['text'] or '(no text)'}\n")
        chat = notify_chat(notify) if notify else None
        if chat:
            send_text(chat, result['text'])
            for f in result['files']:
                send_file(chat, f)
    except Exception as e:
        print(f'schedule: {agent_id} failed: {type(e).__name__}: {getattr(e, "detail", e)}', flush=True)
        run_log(agent_id, day, f"# {agent_id}: scheduled run {day}\n\n- started: {started}\n"
                f"- failed: {datetime.now(TZ).strftime('%H:%M')}\n- error: {type(e).__name__}: {getattr(e, 'detail', e)}\n")
        chat = notify_chat(notify) if notify else None
        if chat:
            send_text(chat, f'הריצה המתוזמנת של {agent_id} נכשלה: {getattr(e, "detail", type(e).__name__)}')


@app.post('/agents/{agent_id}/schedule/run')
def run_schedule_now(agent_id: str, background: BackgroundTasks, authorization: str | None = Header(default=None)):
    authorize(authorization)
    with db() as conn:
        row = conn.execute('SELECT message,notify FROM schedules WHERE agent_id=%s', (agent_id,)).fetchone()
    if not row:
        raise HTTPException(404, 'No schedule for this agent')
    background.add_task(run_scheduled, agent_id, row[0], row[1])
    return {'started': True, 'agent_id': agent_id}


def scheduler_tick(now=None) -> list:
    """Start every schedule that is due: once a day, at or after its time (up to 3 hours late, e.g. after a restart)."""
    now = now or datetime.now(TZ)
    started = []
    with db() as conn:
        # Due: not started today, or started today but never finished (the server restarted in the middle)
        # and the last attempt is over 30 minutes old: one retry, two attempts a day at most.
        stuck = now - timedelta(minutes=30)
        due = conn.execute('''SELECT agent_id,at_time,message,notify FROM schedules
            WHERE last_run IS NULL OR last_run < %s
               OR (last_run = %s AND (finished IS NULL OR finished < %s) AND attempts < 2 AND started_at < %s)''',
            (now.date(), now.date(), now.date(), stuck)).fetchall()
    for agent_id, at, message, notify in due:
        hh, mm = map(int, at.split(':'))
        start = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if not (start <= now <= start + timedelta(hours=3)):
            continue
        with db() as conn:  # claim atomically so a second replica would not run it too
            claimed = conn.execute('''UPDATE schedules
                SET attempts = CASE WHEN last_run = %s THEN attempts + 1 ELSE 1 END, last_run=%s, started_at=%s
                WHERE agent_id=%s AND (last_run IS NULL OR last_run < %s
                    OR (last_run = %s AND (finished IS NULL OR finished < %s) AND attempts < 2 AND started_at < %s))
                RETURNING 1''', (now.date(), now.date(), now, agent_id, now.date(), now.date(), now.date(), stuck)).fetchone()
        if claimed:
            threading.Thread(target=run_scheduled, args=(agent_id, message, notify), daemon=True).start()
            started.append(agent_id)
    return started


def scheduler_loop():
    while True:
        try:
            scheduler_tick()
        except Exception as e:
            print(f'scheduler error: {type(e).__name__}: {e}', flush=True)
        time.sleep(30)


# ---------------- Two-way sync with flai-work ----------------

@app.get('/sync/manifest')
def sync_manifest(authorization: str | None = Header(default=None)):
    """Every knowledge entry and file with its sha256, so the sync script can tell who changed what."""
    authorize(authorization)
    with db() as conn:
        k = conn.execute('''SELECT agent_id,key,encode(sha256(convert_to(value,'UTF8')),'hex'),updated_at
            FROM knowledge ORDER BY key''').fetchall()
        f = conn.execute('''SELECT agent_id,key,encode(sha256(data),'hex'),updated_at,mime FROM files ORDER BY key''').fetchall()
    return {'knowledge': [{'scope': a, 'key': key, 'sha256': h, 'updated_at': t.isoformat()} for a, key, h, t in k],
            'files': [{'scope': a, 'key': key, 'sha256': h, 'updated_at': t.isoformat(), 'mime': m} for a, key, h, t, m in f]}


@app.get('/agents/{agent_id}/knowledge/{key:path}')
def get_knowledge_entry(agent_id: str, key: str, authorization: str | None = Header(default=None)):
    authorize(authorization)
    with db() as conn:
        row = conn.execute('SELECT value FROM knowledge WHERE agent_id=%s AND key=%s', (agent_id, normalize_key(key))).fetchone()
    if not row:
        raise HTTPException(404, 'Not found')
    return Response(content=row[0].encode('utf-8'), media_type='text/plain; charset=utf-8')
