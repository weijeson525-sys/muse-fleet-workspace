#!/usr/bin/env python3
"""Mac「舰队工作台」↔ 共享工作区 单向同步（防冲突/防误删）。

复用桌面现成文件夹 ~/Desktop/舰队工作台（可用环境变量 FLEET_WORKBENCH 改），
不另建、不删除/移动任何现有文件：
- 盘点(默认 dry-run): python3 workbench_sync.py inventory
- 派件: 各席位「派件」子文件夹里的新 .md/.txt → 共享工作区对应收件箱任务
        python3 workbench_sync.py dispatch        （原文件不动，靠本地状态去重）
- 回执: 共享工作区任务状态/交付 → 写回对应席位「取件」子文件夹的新回执文件
        python3 workbench_sync.py receipts        （只新增文件，绝不覆盖/删除）
映射按文件夹名自动发现：含席位名（如 agent-a）且含「派件」的目录为派件口，
含席位名且含「取件」的为取件口；无席位名的派件口（如 00-驾驶舱派件口）
默认派给协调席位（环境变量 FLEET_DEFAULT_SEAT，默认 coordinator）。
席位清单可用环境变量 FLEET_SEATS 覆盖（逗号分隔）。
凭证: ~/.fleet-workspace/token (600) + ~/.fleet-workspace/url
"""
import hashlib, json, os, sys, urllib.request, urllib.error

DESK = os.path.expanduser(os.environ.get("FLEET_WORKBENCH", "~/Desktop/舰队工作台"))
CONF = os.path.expanduser("~/.fleet-workspace")
STATE_F = os.path.join(CONF, "workbench-state.json")
SEATS = [x.strip() for x in os.environ.get(
    "FLEET_SEATS", "coordinator,agent-a,agent-b").split(",") if x.strip()]
DEFAULT_SEAT = os.environ.get("FLEET_DEFAULT_SEAT", "coordinator")

def conf():
    url = open(os.path.join(CONF, "url"), encoding="utf-8").read().strip().rstrip("/")
    tok = open(os.path.join(CONF, "token"), encoding="utf-8").read().strip()
    return url, tok

def call(method, path, payload=None):
    url, tok = conf()
    req = urllib.request.Request(url + path, method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        sys.exit(f"失败 HTTP {e.code}: {e.read().decode()[:200]}")
    except Exception as e:
        sys.exit(f"连不上共享工作区（检查内网/Tailscale）: {e}")

def discover():
    """Return (dispatch_dirs, receipt_dirs): seat -> path. Read-only inventory."""
    disp, recv = {}, {}
    if not os.path.isdir(DESK):
        sys.exit(f"找不到 {DESK}")
    for base, dirs, _ in os.walk(DESK):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        rel = os.path.relpath(base, DESK)
        name = os.path.basename(base)
        seat = next((s for s in SEATS if s.upper() in name.upper() or s in rel.lower()), None)
        if "派件" in name:
            disp[seat or DEFAULT_SEAT] = base
        if "取件" in name and seat:
            recv[seat] = base
    return disp, recv

def load_state():
    try:
        return json.load(open(STATE_F, encoding="utf-8"))
    except Exception:
        return {"dispatched": {}, "receipts": {}}

def save_state(st):
    os.makedirs(CONF, exist_ok=True)
    with open(STATE_F, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)

def inventory():
    disp, recv = discover()
    print(f"舰队工作台: {DESK}")
    for base, dirs, files in os.walk(DESK):
        level = os.path.relpath(base, DESK).count(os.sep)
        print("  " * level + os.path.basename(base) + f"/  ({len(files)} 文件)")
    print("派件口映射:", {k: os.path.relpath(v, DESK) for k, v in disp.items()})
    print("取件口映射:", {k: os.path.relpath(v, DESK) for k, v in recv.items()})

def dispatch():
    disp, _ = discover()
    st = load_state()
    n = 0
    for seat, folder in sorted(disp.items()):
        for name in sorted(os.listdir(folder)):
            if not name.lower().endswith((".md", ".txt")):
                continue
            path = os.path.join(folder, name)
            if not os.path.isfile(path):
                continue
            digest = hashlib.sha256(open(path, "rb").read()).hexdigest()
            key = f"{seat}:{name}:{digest[:12]}"
            if key in st["dispatched"]:
                continue
            body = open(path, encoding="utf-8", errors="replace").read()
            r = call("POST", "/api/task", {"to": seat, "body": f"[{name}] {body}"})
            st["dispatched"][key] = r["id"]
            print(f"{name} → {seat} 任务 {r['id']}（原文件保留不动）")
            n += 1
    save_state(st)
    print(f"新派件 {n} 件")

def receipts():
    _, recv = discover()
    st = load_state()
    tasks = {t["id"]: t for t in call("GET", "/api/tasks")["tasks"]}
    n = 0
    for key, tid in st["dispatched"].items():
        t = tasks.get(tid)
        if not t:
            continue
        seat = t.get("to")
        folder = recv.get(seat)
        if not folder:
            continue
        marker = f"{tid}:{t.get('status')}"
        if st["receipts"].get(tid) == marker:
            continue
        fname = f"回执-{tid}-{t.get('status')}.md"
        dest = os.path.join(folder, fname)
        if os.path.exists(dest):
            continue  # never overwrite existing user files
        with open(dest, "w", encoding="utf-8") as f:
            f.write(f"任务 {tid}\n{ t.get('from')} → {seat}，状态 {t.get('status')}"
                    f"，优先级 {t.get('priority')}\n\n{t.get('body','')}\n")
        st["receipts"][tid] = marker
        print(f"回执写入 {os.path.relpath(dest, DESK)}")
        n += 1
    save_state(st)
    print(f"新回执 {n} 件；任务板:\n" + call("GET", "/api/board")["board"])

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "inventory"
    {"inventory": inventory, "dispatch": dispatch, "receipts": receipts}.get(
        cmd, lambda: sys.exit(__doc__))()
