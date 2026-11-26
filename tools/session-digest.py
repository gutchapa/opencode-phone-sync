#!/usr/bin/env python3
"""Compact, phone-friendly digest of OpenCode sessions.

Unlike the chat UI, this shows outcomes instead of a wall of tool cards:
what you asked -> what the agent said -> one line of tools -> files touched.

Usage:
  python3 tools/session-digest.py                 # digest of latest session
  python3 tools/session-digest.py --turns 5       # last 5 turns
  python3 tools/session-digest.py --session <id>  # specific session
  python3 tools/session-digest.py --list          # list sessions
  python3 tools/session-digest.py --serve 8899    # live mobile page
"""

import argparse
import base64
import datetime
import html
import json
import mimetypes
import os
import re
import sys
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SERVICE_FILE = os.path.expanduser("~/.config/opencode/service.json")
DEFAULT_SERVER = "http://127.0.0.1:49374"
UPLOAD_DIR = os.environ.get("OPENCODE_UPLOAD_DIR") or "/root/opencode-uploads"
MAX_UPLOAD = 25 * 1024 * 1024
INLINE_LIMIT = 12 * 1024 * 1024


def config():
    """Candidate server passwords, service file first.

    The environment may carry an unrelated OPENCODE_PASSWORD, so try each.
    """
    out = []
    try:
        with open(SERVICE_FILE) as f:
            out.append(json.load(f).get("password", ""))
    except Exception:
        pass
    for key in ("OPENCODE_SERVER_PASSWORD", "OPENCODE_PASSWORD"):
        if os.environ.get(key):
            out.append(os.environ[key])
    seen, uniq = set(), []
    for p in out:
        if p and p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


class Api:
    def __init__(self, server, passwords):
        self.server = server.rstrip("/")
        self.passwords = passwords or [""]

    def get(self, path, **params):
        url = self.server + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        last = None
        for password in self.passwords:
            req = urllib.request.Request(url)
            if password:
                token = base64.b64encode(f"opencode:{password}".encode()).decode()
                req.add_header("Authorization", "Basic " + token)
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                last = e
                if e.code != 401:
                    raise
        raise last

    def post(self, path, payload):
        url = self.server + path
        body = json.dumps(payload).encode()
        last = None
        for password in self.passwords:
            req = urllib.request.Request(url, data=body, method="POST")
            req.add_header("Content-Type", "application/json")
            if password:
                token = base64.b64encode(f"opencode:{password}".encode()).decode()
                req.add_header("Authorization", "Basic " + token)
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as e:
                last = e
                if e.code != 401:
                    raise
        raise last


def sessions(api, directory, limit=30):
    data = api.get("/api/session", directory=directory, limit=limit).get("data", [])
    return data


def messages(api, sid, limit=200):
    data = api.get(f"/api/session/{sid}/message", limit=limit).get("data", [])
    return sorted(data, key=lambda m: (m.get("time") or {}).get("created", 0))


SHORT_KEYS = {
    "shell": "command",
    "read": "filePath",
    "edit": "filePath",
    "write": "filePath",
    "glob": "pattern",
    "grep": "pattern",
    "list": "path",
    "webfetch": "url",
    "websearch": "query",
    "task": "description",
}


def tool_detail(part):
    state = part.get("state") or {}
    inp = state.get("input") or {}
    key = SHORT_KEYS.get(part.get("name"), "")
    value = inp.get(key, "") if key else ""
    if isinstance(value, str):
        value = " ".join(value.split())
        value = re.sub(r"\s*<<\s*'?[A-Za-z_]+'?.*$", " ...", value)
        if len(value) > 70:
            value = value[:67] + "..."
    return value


def tool_ok(part):
    state = part.get("state") or {}
    return state.get("status") != "error"


def split_turns(msgs):
    turns = []
    current = None
    for m in msgs:
        if m.get("type") == "user":
            current = {"user": m, "assistant": []}
            turns.append(current)
        elif m.get("type") == "assistant":
            if current is None:
                current = {"user": None, "assistant": []}
                turns.append(current)
            current["assistant"].append(m)
    return turns


def summarize(turn):
    user = turn["user"]
    prose, tools, files, errors = [], [], [], 0
    cost = 0.0
    finish = None
    start = (user or {}).get("time", {}).get("created")
    end = None
    for m in turn["assistant"]:
        t = m.get("time") or {}
        end = t.get("completed") or t.get("created") or end
        cost += m.get("cost") or 0
        finish = m.get("finish") or finish
        for p in m.get("content") or []:
            if p.get("type") == "text" and (p.get("text") or "").strip():
                prose.append(p["text"].strip())
            elif p.get("type") == "tool":
                if not tool_ok(p):
                    errors += 1
                tools.append({
                    "name": p.get("name", "?"),
                    "detail": tool_detail(p),
                    "ok": tool_ok(p),
                })
                if p.get("name") in ("edit", "write"):
                    fp = (p.get("state") or {}).get("input", {}).get("filePath")
                    if fp and fp not in files:
                        files.append(fp)
    return {
        "user_text": (user or {}).get("text", ""),
        "user_time": start,
        "prose": "\n\n".join(prose),
        "tools": tools,
        "files": files,
        "errors": errors,
        "finish": finish,
        "cost": cost,
        "start": start,
        "end": end,
    }


def clock(ms):
    if not ms:
        return ""
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%H:%M")


def tool_line(tools):
    if not tools:
        return ""
    counts = {}
    for t in tools:
        counts[t["name"]] = counts.get(t["name"], 0) + 1
    parts = [f"{n}x{k}" if k > 1 else n for n, k in sorted(counts.items())]
    return f"{len(tools)} tools - " + ", ".join(parts)


def text_digest(session, turns, max_turns=8):
    out = []
    title = session.get("title") or session.get("id")
    out.append(f"# {title}")
    model = ""
    for t in turns:
        for m in t["assistant"]:
            if m.get("model"):
                model = m["model"].get("id", "")
                break
        if model:
            break
    out.append(f"{len(turns)} turns | {model or '?'} | {clock(session.get('time', {}).get('updated'))}")
    for t in turns[-max_turns:]:
        s = summarize(t)
        out.append("")
        out.append(f"## You {clock(s['user_time'])}")
        out.append(s["user_text"][:500] or "(no prompt)")
        out.append("")
        out.append("Outcome")
        if s["prose"]:
            out.append(s["prose"] if len(s["prose"]) < 3000 else s["prose"][:3000] + "\n[...]")
        else:
            out.append("(no written outcome)")
        line = tool_line(s["tools"])
        if line:
            out.append("")
            out.append(line)
            for i, tool in enumerate(s["tools"][:12]):
                mark = "ok" if tool["ok"] else "FAIL"
                detail = f" {tool['detail']}" if tool["detail"] else ""
                out.append(f"  [{mark}] {tool['name']}{detail}")
            if len(s["tools"]) > 12:
                out.append(f"  ... {len(s['tools']) - 12} more")
        if s["files"]:
            out.append("")
            out.append("Files: " + ", ".join(s["files"][:8]))
        if s["errors"]:
            out.append(f"Errors: {s['errors']}")
    return "\n".join(out)


PAGE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="dark">
<title>{title}</title>
<style>
  :root {{ --bg:#0b0f14; --card:#141a22; --line:#222c38; --dim:#7d8b9c; --text:#e8eef6;
           --accent:#ff8a3d; --ok:#4ade80; --bad:#f87171; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--text);
         font:15px/1.55 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
         padding:0 12px calc(150px + env(safe-area-inset-bottom)); }}
  header {{ position:sticky; top:0; z-index:2; background:rgba(11,15,20,.94);
           backdrop-filter:blur(8px); border-bottom:1px solid var(--line);
           margin:0 -12px 12px; padding:10px 14px; }}
  h1 {{ font-size:15px; margin:0 0 3px; font-weight:600; }}
  .meta {{ color:var(--dim); font-size:12px; display:flex; gap:8px; flex-wrap:wrap; }}
  .dot {{ color:var(--ok); }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:12px;
           padding:12px 14px; margin:0 0 10px; }}
  .you {{ color:var(--dim); font-size:12px; letter-spacing:.06em; text-transform:uppercase; }}
  .prompt {{ margin:2px 0 10px; font-weight:500; word-break:break-word; }}
  .outcome {{ white-space:pre-wrap; word-break:break-word; }}
  .empty {{ color:var(--dim); font-style:italic; }}
  .tools {{ margin-top:10px; font-size:12px; color:var(--dim); }}
  .tools summary {{ cursor:pointer; }}
  .tools ul {{ margin:6px 0 0; padding-left:18px; }}
  .tools li {{ margin:2px 0; word-break:break-all; }}
  .fail {{ color:var(--bad); }}
  .files {{ margin-top:8px; display:flex; gap:6px; flex-wrap:wrap; }}
  .chip {{ font:11px ui-monospace,monospace; background:#1b2430; border:1px solid var(--line);
           padding:2px 7px; border-radius:999px; color:#b9c6d6; }}
  .foot {{ margin-top:10px; font-size:11px; color:var(--dim);
          display:flex; justify-content:space-between; gap:8px; }}
  .card.user {{ background:#16233a; border-color:#2b4463; }}
  footer {{ color:var(--dim); font-size:11px; text-align:center; margin-top:18px; }}
  #composer {{ position:fixed; left:0; right:0; bottom:0; display:flex; gap:8px; align-items:flex-end;
              padding:10px 12px calc(10px + env(safe-area-inset-bottom));
              background:rgba(11,15,20,.96); border-top:1px solid var(--line);
              backdrop-filter:blur(10px); }}
  #text {{ flex:1; resize:none; max-height:120px; min-height:44px; background:#171f29; color:var(--text);
           border:1px solid var(--line); border-radius:12px; padding:11px 12px; font:inherit; }}
  #text:focus {{ outline:none; border-color:#3a4a5f; }}
  #send {{ width:44px; height:44px; border-radius:50%; border:0; background:var(--accent); color:#111;
           font-size:19px; font-weight:700; flex:none; }}
  #send:disabled {{ opacity:.45; }}
  #send.stop {{ background:var(--text); color:#111; font-size:15px; }}
  #attach {{ width:44px; height:44px; border-radius:50%; border:1px solid var(--line); background:#171f29;
             color:var(--dim); flex:none; display:grid; place-items:center; }}
  #attach:active, #attach:hover {{ color:var(--text); border-color:#3a4a5f; }}
  #attachBar {{ position:fixed; left:0; right:0; bottom:calc(64px + env(safe-area-inset-bottom));
                display:none; gap:8px; flex-wrap:wrap; padding:8px 12px; background:rgba(11,15,20,.96); }}
  #attachBar .chip {{ cursor:pointer; }}
  #err {{ position:fixed; left:12px; right:12px; bottom:calc(74px + env(safe-area-inset-bottom));
          color:var(--bad); font-size:12px; text-align:center; }}
  #dot.busy {{ color:var(--accent); }}
  body.embed {{ padding:0 6px 6px; }}
  body.embed header, body.embed footer, body.embed #composer,
  body.embed #attachBar, body.embed #err {{ display:none !important; }}
</style></head>
<body>
<header>
  <h1>{title}</h1>
  <div class="meta"><span class="dot" id="dot">&#9679;</span> <span id="state">{state}</span> &middot; {n} turns &middot; <span id="model">{model}</span> &middot; <span id="upd">{updated}</span></div>
</header>
<div id="feed">{feed}</div>
<footer>digest view &middot; auto-refresh 4s</footer>
<div id="err"></div>
<div id="attachBar"></div>
<form id="composer" autocomplete="off">
  <input type="file" id="filePick" multiple hidden
         accept="image/*,application/pdf,text/*,.md,.txt,.json,.csv,.py,.js,.ts,.tsx,.jsx">
  <button id="attach" type="button" aria-label="Attach file">
    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor"
         stroke-width="2" stroke-linecap="round" aria-hidden="true">
      <path d="M21.4 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.2-9.19a4 4 0 1 1 5.65 5.66l-9.2 9.19a2 2 0 0 1-2.82-2.83l8.49-8.48"/>
    </svg>
  </button>
  <textarea id="text" rows="1" placeholder="Message"></textarea>
  <button id="send" type="button" aria-label="Send">&#8593;</button>
</form>
<script>
const EMBED = new URLSearchParams(location.search).get("embed") === "1";
if (EMBED) document.body.classList.add("embed");
let sid = {sid_json};
let working = false;
let lastPayload = "";
const base = location.pathname.endsWith("/") ? location.pathname : location.pathname + "/";
const qs = () => sid ? "?session=" + encodeURIComponent(sid) : location.search;
async function poll() {{
  try {{
    const r = await fetch(base + "api/digest" + qs(), {{cache:"no-store"}});
    const d = await r.json();
    if (d.session) sid = d.session;
    document.getElementById("state").textContent = d.state;
    document.getElementById("dot").classList.toggle("busy", d.state === "working");
    working = d.state === "working";
    btn.classList.toggle("stop", working);
    btn.textContent = working ? "\u25A0" : "\u2191";
    btn.setAttribute("aria-label", working ? "Stop" : "Send");
    if (d.html !== lastPayload) {{
      const feed = document.getElementById("feed");
      const nearBottom = innerHeight + scrollY > document.body.scrollHeight - 120;
      feed.innerHTML = d.html;
      lastPayload = d.html;
      document.getElementById("upd").textContent = d.updated;
      document.getElementById("model").textContent = d.model;
      document.title = d.title;
      if (nearBottom) scrollTo(0, document.body.scrollHeight);
    }}
  }} catch (e) {{}}
  setTimeout(poll, 4000);
}}
const ta = document.getElementById("text");
const btn = document.getElementById("send");
const err = document.getElementById("err");
const pick = document.getElementById("filePick");
const attachBtn = document.getElementById("attach");
const bar = document.getElementById("attachBar");
let pending = [];
attachBtn.addEventListener("click", () => pick.click());
pick.addEventListener("change", () => {{
  for (const f of pick.files) {{
    if (pending.length >= 8) {{ err.textContent = "max 8 attachments"; break; }}
    if (f.size > 25 * 1024 * 1024) {{ err.textContent = f.name + " is over 25 MB"; continue; }}
    pending.push(f);
  }}
  pick.value = ""; renderPending();
}});
function renderPending() {{
  bar.innerHTML = "";
  bar.style.display = pending.length ? "flex" : "none";
  pending.forEach((f, i) => {{
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.textContent = f.name + " ×";
    chip.addEventListener("click", () => {{ pending.splice(i, 1); renderPending(); }});
    bar.appendChild(chip);
  }});
}}
function size() {{ ta.style.height = "auto"; ta.style.height = Math.min(ta.scrollHeight, 120) + "px"; }}
ta.addEventListener("input", size);
ta.addEventListener("keydown", e => {{
  if (e.key === "Enter" && !e.shiftKey) {{ e.preventDefault(); send(); }}
}});
document.getElementById("composer").addEventListener("submit", e => {{ e.preventDefault(); send(); }});
btn.addEventListener("click", e => {{ e.preventDefault(); if (working) stop(); else send(); }});
async function stop() {{
  btn.disabled = true; err.textContent = "";
  try {{
    const r = await fetch(base + "api/stop" + qs(), {{
      method: "POST", headers: {{"Content-Type": "application/json"}}, body: "{{}}"
    }});
    if (!r.ok) throw new Error((await r.text()).slice(0, 200));
    setTimeout(poll, 300);
  }} catch (e) {{
    err.textContent = "stop failed: " + e.message;
  }} finally {{ btn.disabled = false; }}
}}
async function send() {{
  const text = ta.value.trim();
  const files = pending.slice();
  if (!text && !files.length) return;
  btn.disabled = true; attachBtn.disabled = true; err.textContent = "";
  try {{
    const saved = [];
    for (const f of files) {{
      const u = await fetch(base + "api/upload?name=" + encodeURIComponent(f.name), {{
        method: "POST", headers: {{"Content-Type": "application/octet-stream"}}, body: f
      }});
      if (!u.ok) throw new Error(await u.text());
      saved.push(await u.json());
    }}
    const r = await fetch(base + "api/send" + qs(), {{
      method: "POST", headers: {{"Content-Type": "application/json"}},
      body: JSON.stringify({{text, files: saved}})
    }});
    if (!r.ok) throw new Error((await r.text()).slice(0, 200));
    ta.value = ""; size(); pending = []; renderPending();
    setTimeout(poll, 400);
  }} catch (e) {{
    err.textContent = "send failed: " + e.message;
  }} finally {{ btn.disabled = false; attachBtn.disabled = false; ta.focus(); }}
}}
poll();
if (EMBED) {{
  const report = () => parent.postMessage(
    {{type: "digest-height", height: document.documentElement.scrollHeight}}, location.origin);
  new ResizeObserver(report).observe(document.body);
  addEventListener("resize", report);
  report();
}}
</script>
</body></html>"""


def esc(s):
    return html.escape(s or "")


def html_feed(turns, max_turns=8):
    blocks = []
    for t in turns[-max_turns:]:
        s = summarize(t)
        tools_html = ""
        if s["tools"]:
            lis = []
            for tool in s["tools"][:40]:
                cls = "" if tool["ok"] else ' class="fail"'
                detail = f" {esc(tool['detail'])}" if tool["detail"] else ""
                mark = "ok" if tool["ok"] else "FAIL"
                lis.append(f'<li{cls}>[{mark}] {esc(tool["name"])}{detail}</li>')
            tools_html = (
                f'<details class="tools"><summary>{esc(tool_line(s["tools"]))}</summary>'
                f'<ul>{"".join(lis)}</ul></details>'
            )
        files_html = ""
        if s["files"]:
            chips = "".join(f'<span class="chip">{esc(os.path.basename(f))}</span>' for f in s["files"][:8])
            files_html = f'<div class="files">{chips}</div>'
        prose = esc(s["prose"]) if s["prose"] else '<span class="empty">no written outcome</span>'
        user_time = esc(clock(s["user_time"]))
        reply_time = esc(clock(s["end"] or s["user_time"]))
        blocks.append(
            f'<div class="card user"><div class="outcome">{esc((s["user_text"] or "(no prompt)")[:500])}</div>'
            f'<div class="foot"><span>me</span><span>{user_time}</span></div></div>'
        )
        blocks.append(
            f'<div class="card assistant"><div class="outcome">{prose}</div>'
            f'{tools_html}{files_html}'
            f'<div class="foot"><span>you</span><span>{reply_time}</span></div></div>'
        )
    return "".join(blocks)


class NotFound(Exception):
    pass


def pick_session(api, directory, query):
    if query:
        for s in sessions(api, directory, 100):
            if s["id"] == query or query.lower() in (s.get("title") or "").lower():
                return s
        # Sessions from another directory/project are not in the filtered list;
        # fetch by id so any session the phone app shows can be digested.
        if query.startswith("ses_"):
            try:
                found = api.get(f"/api/session/{query}")
                s = found.get("data") if isinstance(found, dict) else None
                if isinstance(s, dict) and s.get("id"):
                    return s
            except Exception:
                pass
        raise NotFound(f"no session matching {query!r} in {directory}")
    data = sessions(api, directory, 30)
    if not data:
        raise NotFound(f"no sessions for {directory}")
    return max(data, key=lambda s: (s.get("time") or {}).get("updated", 0))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default=os.environ.get("OPENCODE_SERVER", DEFAULT_SERVER))
    ap.add_argument("--directory", default=os.getcwd())
    ap.add_argument("--session")
    ap.add_argument("--turns", type=int, default=8)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--serve", type=int, metavar="PORT")
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args()

    api = Api(args.server, config())

    if args.list:
        for s in sessions(api, args.directory, 50):
            t = s.get("time") or {}
            upd = clock(t.get("updated"))
            busy = " (busy)" if t.get("busy") and not t.get("idle") else ""
            print(f'{s["id"]}  {upd}  {s.get("title","")}{busy}')
        return

    if args.serve:
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _session(self):
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                query = (qs.get("session") or [None])[0]
                return pick_session(api, args.directory, query)

            def do_GET(self):
                path = urllib.parse.urlparse(self.path).path
                try:
                    sid = self._session()
                    msgs = messages(api, sid["id"])
                    turns = split_turns(msgs)
                    t = sid.get("time") or {}
                    state = "working" if t.get("busy") and not t.get("idle") else "idle"
                    model = ""
                    for turn in turns:
                        for m in turn["assistant"]:
                            if m.get("model"):
                                model = m["model"].get("id", "")
                                break
                        if model:
                            break
                    if path.rstrip("/").endswith("api/digest"):
                        body = json.dumps({
                            "title": sid.get("title") or sid["id"],
                            "session": sid["id"],
                            "model": model,
                            "state": state,
                            "updated": clock(t.get("updated")),
                            "html": html_feed(turns, args.turns),
                        }).encode()
                        ctype = "application/json"
                    elif path.rstrip("/").endswith("raw"):
                        body = text_digest(sid, turns, args.turns).encode()
                        ctype = "text/plain; charset=utf-8"
                    else:
                        body = PAGE.format(
                            title=esc(sid.get("title") or sid["id"]),
                            state=state, n=len(turns), model=esc(model),
                            updated=esc(clock(t.get("updated"))),
                            feed=html_feed(turns, args.turns),
                            sid_json=json.dumps(sid["id"]),
                        ).encode()
                        ctype = "text/html; charset=utf-8"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                except Exception as e:
                    self.send_response(500)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(f"{type(e).__name__}: {e}".encode())

            def do_POST(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path.rstrip("/")
                try:
                    if path.endswith("api/upload"):
                        return self._upload(parsed)
                    if path.endswith("api/stop"):
                        qs = urllib.parse.parse_qs(parsed.query)
                        query = (qs.get("session") or [None])[0]
                        session = pick_session(api, args.directory, query)
                        result = api.post(f"/api/session/{session['id']}/interrupt", {})
                        interrupted = False
                        if isinstance(result, dict):
                            payload = result.get("data")
                            interrupted = bool(payload.get("interrupted")) if isinstance(payload, dict) else bool(result.get("interrupted"))
                        out = json.dumps({"ok": True, "interrupted": interrupted}).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(out)
                        return
                    if not path.endswith("api/send"):
                        self.send_response(404)
                        self.end_headers()
                        return
                    length = int(self.headers.get("Content-Length") or 0)
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    text = (payload.get("text") or "").strip()
                    meta = payload.get("files") or []
                    if not text and not meta:
                        self.send_response(400)
                        self.send_header("Content-Type", "text/plain")
                        self.end_headers()
                        self.wfile.write(b"empty message")
                        return
                    qs = urllib.parse.parse_qs(parsed.query)
                    query = (qs.get("session") or [None])[0]
                    session = pick_session(api, args.directory, query)

                    saved, inline = [], []
                    for f in meta[:8]:
                        p = f.get("path")
                        if not p or not os.path.isfile(p):
                            continue
                        size = os.path.getsize(p)
                        if size > MAX_UPLOAD:
                            continue
                        saved.append(f"- {p}")
                        mime = f.get("mime") or mimetypes.guess_type(p)[0] or "application/octet-stream"
                        if mime.startswith("image/") and size <= INLINE_LIMIT and mime != "image/svg+xml":
                            with open(p, "rb") as fh:
                                b64 = base64.b64encode(fh.read()).decode()
                            inline.append({
                                "uri": f"data:{mime};base64,{b64}",
                                "source": {"type": "inline"},
                                "name": f.get("name") or os.path.basename(p),
                            })
                    if saved:
                        text = (text + "\n\n" if text else "") + "Files saved on the server:\n" + "\n".join(saved) + \
                               "\n\nUse these paths with your tools; do not assume their contents."
                    body_in = {"text": text}
                    if inline:
                        body_in["files"] = inline
                    api.post(f"/api/session/{session['id']}/prompt", body_in)
                    body = json.dumps({"ok": True, "session": session["id"]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                except NotFound as e:
                    msg = str(e).encode()
                    self.send_response(404)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(msg)
                except Exception as e:
                    msg = f"{type(e).__name__}: {e}".encode()
                    self.send_response(500)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(msg)

            def _upload(self, parsed):
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0 or length > MAX_UPLOAD:
                    self.send_response(413)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(b"file too large or empty")
                    return
                name = urllib.parse.parse_qs(parsed.query).get("name", ["file"])[0]
                base = os.path.basename(name.replace("\\", "/"))
                base = re.sub(r"[^A-Za-z0-9._-]", "_", base).lstrip(".")[:120] or "file"
                stamp = time.strftime("%Y%m%d-%H%M%S")
                dest = os.path.join(UPLOAD_DIR, f"{stamp}-{uuid.uuid4().hex[:4]}-{base}")
                os.makedirs(UPLOAD_DIR, mode=0o700, exist_ok=True)
                with open(dest, "wb") as fh:
                    fh.write(self.rfile.read(length))
                os.chmod(dest, 0o600)
                out = json.dumps({
                    "path": dest,
                    "name": base,
                    "bytes": length,
                    "mime": mimetypes.guess_type(base)[0] or "application/octet-stream",
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(out)

        srv = ThreadingHTTPServer((args.host, args.serve), Handler)
        print(f"digest on http://{args.host}:{args.serve}/  ({args.directory})", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return

    try:
        session = pick_session(api, args.directory, args.session)
    except NotFound as e:
        raise SystemExit(str(e))
    print(text_digest(session, split_turns(messages(api, session["id"])), args.turns))


if __name__ == "__main__":
    main()
