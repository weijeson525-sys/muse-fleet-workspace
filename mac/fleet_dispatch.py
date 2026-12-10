#!/usr/bin/env python3
"""Mac 派活脚本（最轻版）：在 Mac 上派活给各席位 agent。

用法:
  1) 首次: 把协调席位令牌存到 ~/.fleet-workspace/token (chmod 600)，
     服务地址存到 ~/.fleet-workspace/url（一行，如 http://<TAILNET_IP>:18791）
  2) 派活: python3 fleet_dispatch.py send agent-a "任务内容" [--urgent]
  3) 看板: python3 fleet_dispatch.py board
  4) 查任务: python3 fleet_dispatch.py tasks
也支持文件夹模式: 把 .md 文件放进 ~/FleetDispatch/outbox/，
文件名格式 <席位>--<标题>.md，运行 python3 fleet_dispatch.py sync
即投递到共享工作区并把回执写到 ~/FleetDispatch/receipts/。
只访问这个专用文件夹，不开放桌面/全盘；其他 agent 不直连 Mac。
"""
import json, os, sys, urllib.request, urllib.error

CONF = os.path.expanduser("~/.fleet-workspace")
DROP = os.path.expanduser("~/FleetDispatch")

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
        sys.exit(f"连不上共享工作区（检查内网/Tailscale 是否开着）: {e}")

def main():
    args = sys.argv[1:]
    if not args:
        sys.exit(__doc__)
    if args[0] == "send" and len(args) >= 3:
        prio = "urgent" if "--urgent" in args else "normal"
        r = call("POST", "/api/task", {"to": args[1], "body": args[2], "priority": prio})
        print(f"已派活 {r['id']} → {args[1]}（{prio}），状态看 board")
    elif args[0] == "board":
        print(call("GET", "/api/board")["board"])
    elif args[0] == "tasks":
        for t in call("GET", "/api/tasks")["tasks"]:
            print(t.get("id"), t.get("from"), "→", t.get("to"), t.get("status"), t.get("priority"))
    elif args[0] == "sync":
        outbox = os.path.join(DROP, "outbox")
        receipts = os.path.join(DROP, "receipts")
        os.makedirs(outbox, exist_ok=True); os.makedirs(receipts, exist_ok=True)
        n = 0
        for name in sorted(os.listdir(outbox)):
            if not name.endswith(".md") or "--" not in name:
                continue
            seat = name.split("--")[0]
            body = open(os.path.join(outbox, name), encoding="utf-8").read()
            r = call("POST", "/api/task", {"to": seat, "body": body})
            with open(os.path.join(receipts, name), "w", encoding="utf-8") as f:
                f.write(f"task id: {r['id']}\nfile: {r['file']}\n")
            os.remove(os.path.join(outbox, name))
            print(f"{name} → {r['id']}")
            n += 1
        print(f"投递 {n} 件；任务板:")
        print(call("GET", "/api/board")["board"])
    else:
        sys.exit(__doc__)

if __name__ == "__main__":
    main()
