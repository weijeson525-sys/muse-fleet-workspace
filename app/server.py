#!/usr/bin/env python3
"""Fleet shared workspace service (pilot, stage 0+1).

Python stdlib only. Per-seat bearer tokens (SHA-256 hashes on disk),
directory-scope permissions, path-escape rejection, secret inbound scan,
soft delete, task state machine, audit log, sentinel (auto-ack, ntfy
notify, board + wake ledger with budget circuit breaker).
Command execution is intentionally NOT implemented.
"""
import hashlib, hmac, json, os, re, secrets, shutil, threading, time
import urllib.request, urllib.error
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

ROOT = os.environ.get("FWS_ROOT", "/srv/fleet-workspace")
DATA = os.path.join(ROOT, "data")
STATE = os.path.join(ROOT, "state")
HOST = os.environ.get("FWS_HOST", "0.0.0.0")
PORT = int(os.environ.get("FWS_PORT", "18791"))
MAX_WRITE = 10 * 1024 * 1024
LOCK = threading.RLock()
TZ = timezone(timedelta(hours=float(os.environ.get("FWS_TZ_OFFSET_HOURS", "0"))))

# Seats are configurable: FWS_SEATS="coordinator,agent-a,agent-b"
SEATS = tuple(x.strip() for x in os.environ.get(
    "FWS_SEATS", "coordinator,agent-a,agent-b").split(",") if x.strip())
ADMIN_SEAT = os.environ.get("FWS_ADMIN_SEAT", "coordinator")
# scope: (read_prefixes, write_prefixes); "" = whole data tree
def scopes_for(seat):
    if seat == ADMIN_SEAT:
        return ([""], [""])
    return (
        ["shared", "tasks", "decisions", "archive", "board.md",
         f"inbox/{seat}", f"outbox/{seat}", f"drafts/{seat}",
         f"deliverables/{seat}", "deliverables"],
        [f"inbox/{seat}", f"outbox/{seat}", f"drafts/{seat}",
         f"deliverables/{seat}", "tasks"],
    )

SECRET_PATTERNS = [
    re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"),
    re.compile(r"(?i)(api[_-]?key|secret|password|passwd|access[_-]?token)\s*[:=]\s*\S{8,}"),
    re.compile(r"\bfws_[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bmfa_[A-Za-z0-9_-]{20,}"),
    re.compile(r"\btk_[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{30,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{30,}"),
]
SECRET_FILENAMES = re.compile(r"(?i)(^|/)(\.env|id_rsa|id_ed25519|credentials[^/]*|[^/]*\.(pem|key|p12))$")

def now_iso():
    return datetime.now(TZ).isoformat(timespec="seconds")

def redact(s):
    s = re.sub(r"\b(fws|mfa|tk)_[A-Za-z0-9_-]+", r"\1_***", str(s))
    s = re.sub(r"(?i)(password|secret|api[_-]?key)\s*[:=]\s*\S+", r"\1=***", s)
    return s

def audit(seat, action, path, result, detail=""):
    os.makedirs(STATE, exist_ok=True)
    rec = {"ts": now_iso(), "seat": seat, "action": action,
           "path": redact(path), "result": result, "detail": redact(detail)[:200]}
    with LOCK:
        with open(os.path.join(STATE, "audit.log"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

# ---------- tokens ----------
def tokens_path():
    return os.path.join(STATE, "tokens.json")

def load_tokens():
    try:
        with open(tokens_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}

def save_tokens(t):
    os.makedirs(STATE, exist_ok=True)
    tmp = tokens_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(t, f, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, tokens_path())

def issue_token(seat):
    tok = "fws_" + secrets.token_urlsafe(32)
    with LOCK:
        t = load_tokens()
        t[seat] = {"hash": hashlib.sha256(tok.encode()).hexdigest(),
                   "enabled": True, "created": now_iso()}
        save_tokens(t)
    return tok

def revoke_token(seat):
    with LOCK:
        t = load_tokens()
        if seat in t:
            t[seat]["enabled"] = False
            save_tokens(t)
            return True
    return False

def auth_seat(header):
    if not header or not header.startswith("Bearer "):
        return None
    digest = hashlib.sha256(header[7:].strip().encode()).hexdigest()
    for seat, rec in load_tokens().items():
        if rec.get("enabled") and hmac.compare_digest(digest, rec.get("hash", "")):
            return seat
    return None

# ---------- paths ----------
class Denied(Exception):
    def __init__(self, code, msg):
        self.code, self.msg = code, msg

def resolve(rel, seat, write=False):
    if rel is None:
        rel = ""
    rel = rel.strip().replace("\\", "/")
    if rel.startswith("/") or "\x00" in rel or re.match(r"^[A-Za-z]:", rel):
        raise Denied(400, "path must be relative")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise Denied(400, "path escapes root")
    clean = "/".join(parts)
    reads, writes = scopes_for(seat)
    prefixes = writes if write else reads
    if not any(p == "" or clean == p or clean.startswith(p + "/") for p in prefixes):
        raise Denied(403, "out of scope")
    target = os.path.join(DATA, *parts) if parts else DATA
    # symlink escape: realpath of existing ancestor chain must stay in DATA
    real_data = os.path.realpath(DATA)
    probe = target
    while not os.path.lexists(probe) and probe != DATA:
        probe = os.path.dirname(probe)
    real_probe = os.path.realpath(probe)
    if real_probe != real_data and not real_probe.startswith(real_data + os.sep):
        raise Denied(403, "symlink escapes root")
    if os.path.islink(target):
        raise Denied(403, "symlink not allowed")
    return clean, target

def scan_secret(rel, content_bytes):
    if SECRET_FILENAMES.search(rel):
        raise Denied(403, "secret-like filename rejected")
    try:
        text = content_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return
    for pat in SECRET_PATTERNS:
        if pat.search(text):
            raise Denied(403, "secret-like content rejected")

def atomic_write(path, data_bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + f".tmp{os.getpid()}-{threading.get_ident()}"
    with open(tmp, "wb") as f:
        f.write(data_bytes)
    os.replace(tmp, path)

# ---------- tasks ----------
TASK_STATES = ["new", "acked", "doing", "blocked", "done", "cancelled"]
TRANSITIONS = {
    "new": {"acked", "cancelled"},
    "acked": {"doing", "blocked", "cancelled"},
    "doing": {"blocked", "done", "cancelled"},
    "blocked": {"doing", "cancelled"},
    "done": set(), "cancelled": set(),
}
HDR_RE = re.compile(r"^([a-z_]+):\s*(.*)$")

def parse_task(text):
    meta, body, in_hdr = {}, [], True
    for line in text.splitlines():
        if in_hdr and line.strip() == "---":
            in_hdr = False
            continue
        m = HDR_RE.match(line) if in_hdr else None
        if m:
            meta[m.group(1)] = m.group(2).strip()
        else:
            in_hdr = False
            body.append(line)
    return meta, "\n".join(body).strip()

def render_task(meta, body):
    order = ["id", "from", "to", "type", "priority", "status", "owner",
             "created", "due", "reply_to", "acked_at", "updated_at"]
    lines = [f"{k}: {meta[k]}" for k in order if meta.get(k)]
    lines += [f"{k}: {v}" for k, v in meta.items() if k not in order]
    return "\n".join(lines) + "\n---\n" + body + "\n"

def list_tasks():
    out = []
    tdir = os.path.join(DATA, "tasks")
    if os.path.isdir(tdir):
        for name in sorted(os.listdir(tdir)):
            if name.endswith(".md"):
                try:
                    with open(os.path.join(tdir, name), encoding="utf-8") as f:
                        meta, body = parse_task(f.read())
                    meta["_file"] = f"tasks/{name}"
                    meta["_body"] = body
                    out.append(meta)
                except OSError:
                    pass
    return out

def find_task(tid):
    for t in list_tasks():
        if t.get("id") == tid:
            return t
    return None

def set_task_status(tid, new_status, seat, system=False):
    with LOCK:
        t = find_task(tid)
        if not t:
            raise Denied(404, "task not found")
        cur = t.get("status", "new")
        if new_status not in TRANSITIONS.get(cur, set()):
            raise Denied(409, f"illegal transition {cur} -> {new_status}")
        if not system and seat != ADMIN_SEAT and t.get("to") != seat and t.get("from") != seat:
            raise Denied(403, "not your task")
        meta = {k: v for k, v in t.items() if not k.startswith("_")}
        meta["status"] = new_status
        meta["updated_at"] = now_iso()
        if new_status == "acked":
            meta["acked_at"] = now_iso()
        if new_status == "doing":
            meta["owner"] = seat if not system else meta.get("to", "")
        path = os.path.join(DATA, t["_file"])
        atomic_write(path, render_task(meta, t["_body"]).encode())
        audit(seat, "task_status", t["_file"], "ok", f"{cur}->{new_status}")
        return meta

# ---------- sentinel ----------
def ledger_path():
    return os.path.join(STATE, "ledger.json")

def load_ledger():
    try:
        with open(ledger_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}

def record_wake(priority):
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    with LOCK:
        led = load_ledger()
        day = led.setdefault(today, {"wakes": 0, "urgent": 0, "normal": 0, "low": 0, "suppressed": 0})
        day["wakes"] += 1
        day[priority if priority in day else "normal"] += 1
        tmp = ledger_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(led, f, indent=1)
        os.replace(tmp, ledger_path())
        return day

def budget_ok(priority):
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    day = load_ledger().get(today, {"wakes": 0, "urgent": 0})
    if day["wakes"] >= 40:
        return False
    if priority == "urgent" and day["wakes"] >= 10 and day["urgent"] / max(day["wakes"], 1) > 0.2:
        return False
    return True

def ntfy_notify(seat, title, body):
    """Notify via an ntfy-compatible server if configured in state/ntfy.json
    (never in the workspace data tree).
    Returns (sent: bool, detail: str)."""
    cfg_path = os.path.join(STATE, "ntfy.json")
    try:
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return False, "ntfy not configured"
    url = cfg.get("url", "").rstrip("/") + "/" + cfg.get("topic_prefix", "in-") + seat
    env = {"v": 1, "type": "msg", "mid": "fws-" + secrets.token_hex(3),
           "from": cfg.get("from", ADMIN_SEAT), "to": seat, "ts": now_iso(),
           "subject": title, "body": body}
    req = urllib.request.Request(url, data=json.dumps(env, ensure_ascii=False).encode(),
                                 method="POST",
                                 headers={"Authorization": "Bearer " + cfg.get("token", ""),
                                          "X-Tags": "fleet-workspace"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200, f"http {r.status}"
    except Exception as e:  # noqa: BLE001
        return False, type(e).__name__

def gen_board():
    tasks = list_tasks()
    lines = [f"# 任务板（{now_iso()} 生成）", ""]
    by_status = {}
    for t in tasks:
        by_status.setdefault(t.get("status", "?"), []).append(t)
    for st in TASK_STATES:
        items = by_status.get(st, [])
        lines.append(f"## {st}（{len(items)}）")
        for t in items:
            lines.append(f"- `{t.get('id')}` {t.get('from')}→{t.get('to')} "
                         f"[{t.get('priority')}] {t.get('_body','').splitlines()[0][:60] if t.get('_body') else ''}")
        lines.append("")
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    day = load_ledger().get(today, {})
    total_bytes = sum(os.path.getsize(os.path.join(b, f))
                      for b, _, fs in os.walk(DATA) for f in fs
                      if not os.path.islink(os.path.join(b, f)))
    lines.append(f"工作区磁盘：{total_bytes/1024/1024:.1f} MB / 5120 MB 上限"
                 f"{'（超限告警！）' if total_bytes > 5*1024**3 else ''}")
    lines.append(f"今日唤醒账：总 {day.get('wakes',0)}（urgent {day.get('urgent',0)} / "
                 f"normal {day.get('normal',0)} / low {day.get('low',0)}），预算上限 40，"
                 f"熔断抑制 {day.get('suppressed',0)}")
    atomic_write(os.path.join(DATA, "board.md"), ("\n".join(lines) + "\n").encode())

_seen = {}
def sentinel_once():
    """Auto-ack new tasks, notify, remind. Zero model tokens."""
    for t in list_tasks():
        tid, status = t.get("id"), t.get("status")
        if not tid:
            continue
        prev = _seen.get(tid)
        if status == "new" and prev != "new":
            try:
                set_task_status(tid, "acked", "sentinel", system=True)
            except Denied:
                continue
            prio = t.get("priority", "normal")
            to = t.get("to", "")
            if prio == "low":
                record_wake("low")
                audit("sentinel", "notify", tid, "digest-only")
            elif budget_ok(prio):
                sent, detail = ntfy_notify(to, f"新任务 {tid}",
                    f"{t.get('from')}→{to} [{prio}] {t.get('_body','')[:200]}（工作区 tasks/）")
                record_wake(prio)
                audit("sentinel", "notify", tid, "sent" if sent else "failed", detail)
            else:
                with LOCK:
                    led = load_ledger()
                    today = datetime.now(TZ).strftime("%Y-%m-%d")
                    led.setdefault(today, {"wakes": 0, "urgent": 0, "normal": 0, "low": 0, "suppressed": 0})
                    led[today]["suppressed"] += 1
                    tmp = ledger_path() + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(led, f, indent=1)
                    os.replace(tmp, ledger_path())
                audit("sentinel", "notify", tid, "suppressed-budget")
            _seen[tid] = "acked"
        elif prev != status:
            _seen[tid] = status
    gen_board()

def sentinel_loop():
    while True:
        try:
            sentinel_once()
        except Exception as e:  # noqa: BLE001
            audit("sentinel", "loop", "", "error", type(e).__name__)
        time.sleep(10)

# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def seat_or_401(self):
        seat = auth_seat(self.headers.get("Authorization", ""))
        if not seat:
            self.reply(401, {"error": "unauthorized"})
        return seat

    def body_json(self):
        n = int(self.headers.get("Content-Length", 0))
        if n > MAX_WRITE:
            raise Denied(413, "too large")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/health":
                return self.reply(200, {"ok": True, "service": "fleet-workspace", "ts": now_iso()})
            seat = self.seat_or_401()
            if not seat:
                return
            if u.path == "/api/list":
                clean, target = resolve(q.get("path", [""])[0], seat)
                if not os.path.isdir(target):
                    raise Denied(404, "not a directory")
                entries = []
                for name in sorted(os.listdir(target)):
                    p = os.path.join(target, name)
                    entries.append({"name": name, "dir": os.path.isdir(p) and not os.path.islink(p),
                                    "size": os.path.getsize(p) if os.path.isfile(p) else None})
                audit(seat, "list", clean, "ok")
                return self.reply(200, {"path": clean, "entries": entries})
            if u.path == "/api/read":
                clean, target = resolve(q.get("path", [""])[0], seat)
                if not os.path.isfile(target) or os.path.islink(target):
                    raise Denied(404, "not a file")
                with open(target, "rb") as f:
                    data = f.read(MAX_WRITE)
                audit(seat, "read", clean, "ok")
                return self.reply(200, {"path": clean, "content": data.decode("utf-8", "replace")})
            if u.path == "/api/search":
                needle = q.get("q", [""])[0].lower()
                hits = []
                reads, _ = scopes_for(seat)
                for base, dirs, files in os.walk(DATA):
                    dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(base, d))]
                    for name in files:
                        rel = os.path.relpath(os.path.join(base, name), DATA)
                        try:
                            resolve(rel, seat)
                        except Denied:
                            continue
                        if needle in name.lower():
                            hits.append(rel)
                        if len(hits) >= 200:
                            break
                audit(seat, "search", needle, "ok", str(len(hits)))
                return self.reply(200, {"hits": hits})
            if u.path == "/api/tasks":
                tasks = [{k: v for k, v in t.items() if k != "_body"} | {"body": t.get("_body", "")}
                         for t in list_tasks()
                         if seat == ADMIN_SEAT or t.get("to") == seat or t.get("from") == seat]
                return self.reply(200, {"tasks": tasks})
            if u.path == "/api/board":
                gen_board()
                with open(os.path.join(DATA, "board.md"), encoding="utf-8") as f:
                    return self.reply(200, {"board": f.read()})
            return self.reply(404, {"error": "not found"})
        except Denied as e:
            return self.reply(e.code, {"error": e.msg})
        except Exception as e:  # noqa: BLE001
            return self.reply(500, {"error": type(e).__name__})

    def do_POST(self):
        u = urlparse(self.path)
        try:
            seat = self.seat_or_401()
            if not seat:
                return
            data = self.body_json()
            if u.path == "/api/write":
                clean, target = resolve(data.get("path", ""), seat, write=True)
                content = str(data.get("content", "")).encode()
                if len(content) > MAX_WRITE:
                    raise Denied(413, "too large")
                scan_secret(clean, content)
                with LOCK:
                    atomic_write(target, content)
                audit(seat, "write", clean, "ok", str(len(content)))
                return self.reply(200, {"path": clean, "bytes": len(content)})
            if u.path == "/api/mkdir":
                clean, target = resolve(data.get("path", ""), seat, write=True)
                os.makedirs(target, exist_ok=True)
                audit(seat, "mkdir", clean, "ok")
                return self.reply(200, {"path": clean})
            if u.path == "/api/delete":
                clean, target = resolve(data.get("path", ""), seat, write=True)
                if clean.startswith("trash/") or not os.path.exists(target):
                    raise Denied(404, "not found")
                dest = os.path.join(DATA, "trash",
                                    datetime.now(TZ).strftime("%Y%m%d-%H%M%S") + "-" + clean.replace("/", "__"))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with LOCK:
                    shutil.move(target, dest)
                audit(seat, "delete-trash", clean, "ok")
                return self.reply(200, {"trashed": clean})
            if u.path == "/api/task":
                to = str(data.get("to", "")).strip()
                if to not in SEATS:
                    raise Denied(400, "unknown seat")
                tid = str(data.get("id", "")).strip() or \
                    "t-" + datetime.now(TZ).strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
                if not re.fullmatch(r"[A-Za-z0-9._-]{3,64}", tid):
                    raise Denied(400, "bad id")
                if find_task(tid):
                    raise Denied(409, "duplicate task id")
                prio = data.get("priority", "normal")
                if prio not in ("urgent", "normal", "low"):
                    raise Denied(400, "bad priority")
                meta = {"id": tid, "from": seat, "to": to,
                        "type": data.get("type", "task"), "priority": prio,
                        "status": "new", "created": now_iso()}
                if data.get("due"):
                    meta["due"] = str(data["due"])
                if data.get("reply_to"):
                    meta["reply_to"] = str(data["reply_to"])
                body = str(data.get("body", "")).strip()
                scan_secret(f"tasks/{tid}.md", body.encode())
                fname = f"{datetime.now(TZ).strftime('%Y%m%d-%H%M')}-{seat}-{to}-{tid}.md"
                # deliver: task file in tasks/ + copy pointer in recipient inbox
                with LOCK:
                    if find_task(tid):
                        raise Denied(409, "duplicate task id")
                    atomic_write(os.path.join(DATA, "tasks", fname),
                                 render_task(meta, body).encode())
                    atomic_write(os.path.join(DATA, "inbox", to, fname),
                                 f"task: {tid}\nfile: tasks/{fname}\npriority: {prio}\n".encode())
                audit(seat, "task_create", tid, "ok", f"to={to} prio={prio}")
                threading.Thread(target=sentinel_once, daemon=True).start()
                return self.reply(200, {"id": tid, "file": f"tasks/{fname}"})
            if u.path == "/api/task/status":
                meta = set_task_status(str(data.get("id", "")), str(data.get("status", "")), seat)
                gen_board()
                return self.reply(200, {"id": meta["id"], "status": meta["status"]})
            return self.reply(404, {"error": "not found"})
        except Denied as e:
            return self.reply(e.code, {"error": e.msg})
        except Exception as e:  # noqa: BLE001
            return self.reply(500, {"error": type(e).__name__})

def ensure_layout():
    for d in ["shared", "tasks", "decisions", "archive", "trash"]:
        os.makedirs(os.path.join(DATA, d), exist_ok=True)
    for s in SEATS:
        for d in ["inbox", "outbox", "drafts", "deliverables"]:
            os.makedirs(os.path.join(DATA, d, s), exist_ok=True)
    os.makedirs(STATE, exist_ok=True)

def main():
    import signal
    signal.signal(signal.SIGTERM, lambda *a: os._exit(0))
    ensure_layout()
    gen_board()
    threading.Thread(target=sentinel_loop, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"fleet-workspace listening {HOST}:{PORT} root={ROOT}", flush=True)
    srv.serve_forever()

if __name__ == "__main__":
    main()
