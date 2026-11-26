#!/usr/bin/env python3
"""HEXAD 관제판 (Hub) v1 — HEXAD_HUB_TASK.md v1.1, HEXAD_HUB_STATUS_FORMAT.md

- 보기 전용. GET/HEAD 말고는 전부 거부한다. 버튼으로 무엇을 바꾸는 기능이 없다.
- 화면 목록은 screens.yaml 하나. 30초 안에 스스로 다시 읽는다(재시작 불필요). 잘못되면 이전 목록 유지 + 오류 표시.
- 상태 조회는 화면별 2초 제한, 병렬. 하나가 죽어도 그 카드만 회색.
- embed 는 관제판 바인딩 범위 <= 화면 바인딩 범위일 때만 중계한다(범위를 넓히지 않음, §8-6).
  embed 를 막는 화면(X-Frame-Options, CSP frame-ancestors)은 자동으로 새 탭 링크.
- 파일은 읽기 전용 마운트에서 읽기만. 응답에 비밀 모양 문자열이 있으면 가린다.
"""
from __future__ import annotations

import html
import http.client
import ipaddress
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

VERSION = "1.0"
COLORS = ("green", "yellow", "red", "gray")
SECRET_RE = re.compile(
    r"sk-ant-[A-Za-z0-9_-]{20,}|sk-proj-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9]{32,}|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|[0-9]{8,10}:[A-Za-z0-9_-]{35}|BEGIN [A-Z ]*PRIVATE KEY|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{36}"
    r"|0x[0-9a-fA-F]{64}|TESTSECRET-[A-Za-z0-9]+"
)
MONEY_RE = re.compile(r"(\$|USD|USDT|KRW|원|잔고|balance|포지션 크기|position size)", re.I)
ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def scrub(text: str) -> str:
    return SECRET_RE.sub("[가림]", text)


# --------------------------------------------------------------------------- 범위(scope)
def addr_scope(host: str) -> int:
    """1 = 서버 안(루프백), 2 = Tailscale(100.64/10, fd7a:115c:a1e0::/48), 3 = 그 밖(사설망·전체)."""
    host = host.strip("[]")
    if host in ("localhost",):
        return 1
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return 3
    if ip.is_loopback:
        return 1
    if ip in ipaddress.ip_network("100.64.0.0/10") or ip in ipaddress.ip_network("fd7a:115c:a1e0::/48"):
        return 2
    return 3


def can_proxy(hub_bind: str, target_url: str) -> bool:
    """관제판이 그 화면보다 넓게 열려 있으면 중계하지 않는다."""
    host = urllib.parse.urlsplit(target_url).hostname or ""
    return addr_scope(hub_bind) <= addr_scope(host)


# --------------------------------------------------------------------------- 화면 목록
class ScreensError(Exception):
    pass


def parse_screens(text: str) -> list[dict]:
    data = yaml.safe_load(text)
    if not isinstance(data, dict) or not isinstance(data.get("screens"), list):
        raise ScreensError("맨 위에 screens: 목록이 있어야 합니다")
    out, seen = [], set()
    for i, s in enumerate(data["screens"], 1):
        if not isinstance(s, dict):
            raise ScreensError(f"{i}번째 항목이 표가 아닙니다")
        sid = s.get("id")
        if not isinstance(sid, str) or not ID_RE.match(sid):
            raise ScreensError(f"{i}번째 항목의 id가 이상합니다: {sid!r}")
        if sid in seen:
            raise ScreensError(f"id가 겹칩니다: {sid}")
        seen.add(sid)
        open_ = s.get("open", "card" if not s.get("url") else "newtab")
        if open_ not in ("embed", "newtab", "card"):
            raise ScreensError(f"{sid}: open 은 embed | newtab 입니다")
        url = s.get("url")
        if url is not None:
            u = urllib.parse.urlsplit(str(url))
            if u.scheme not in ("http", "https") or not u.hostname:
                raise ScreensError(f"{sid}: url 이 이상합니다")
            if u.hostname in ("0.0.0.0", "::"):
                raise ScreensError(f"{sid}: 0.0.0.0 주소는 등록하지 않습니다")
        status = s.get("status") or {}
        if not isinstance(status, dict) or status.get("type", "none") not in ("health", "json_file", "mtime", "snapshot", "none"):
            raise ScreensError(f"{sid}: status.type 은 health | json_file | mtime | snapshot 입니다")
        lights = s.get("lights") or {}
        if not isinstance(lights, dict):
            raise ScreensError(f"{sid}: lights 는 표여야 합니다")
        if lights.get("on_no_response", "gray") not in ("gray", "red"):
            raise ScreensError(f"{sid}: on_no_response 는 gray | red 입니다")
        out.append({
            "id": sid, "name": str(s.get("name", sid)), "group": str(s.get("group", "기타")),
            "url": str(url) if url else None, "open": open_, "status": status, "lights": lights,
            "owner": str(s.get("owner", "")),
        })
    return out


class Registry:
    """screens.yaml 을 지켜보다가 바뀌면 다시 읽는다. 잘못되면 이전 목록을 그대로 쓴다."""

    def __init__(self, path: str):
        self.path = path
        self.screens: list[dict] = []
        self.error: str | None = None
        self.mtime: float | None = None
        self.lock = threading.Lock()
        self.reload(force=True)

    def reload(self, force: bool = False) -> None:
        try:
            m = os.stat(self.path).st_mtime_ns
        except OSError as e:
            with self.lock:
                self.error = f"screens.yaml 을 읽지 못함: {e.strerror}"
            return
        if not force and m == self.mtime:
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                screens = parse_screens(f.read())
        except (ScreensError, yaml.YAMLError, UnicodeDecodeError) as e:
            msg = str(e).splitlines()[0] if str(e) else type(e).__name__
            if isinstance(e, yaml.MarkedYAMLError) and e.problem_mark is not None:
                msg = f"{e.problem_mark.line + 1}번째 줄: {e.problem}"
            with self.lock:
                self.error = f"screens.yaml 오류 — 이전 목록을 씁니다 ({msg})"
                self.mtime = m
            return
        with self.lock:
            self.screens, self.error, self.mtime = screens, None, m

    def get(self) -> tuple[list[dict], str | None]:
        with self.lock:
            return list(self.screens), self.error


# --------------------------------------------------------------------------- 상태 판정
def color_from_status_json(obj: dict, lights: dict, now: datetime) -> tuple[str, str]:
    st = obj.get("status")
    summary = str(obj.get("summary", ""))[:80]
    if MONEY_RE.search(summary):
        summary = "(요약에 금액·잔고 표현이 있어 가림)"
    color = {"ok": "green", "warn": "yellow", "error": "red"}.get(st)
    if color is None:
        return "gray", "status 값이 ok·warn·error 가 아님"
    ts = obj.get("updated_at")
    if ts is not None:
        try:
            t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if t.tzinfo is None:
                return "gray", "updated_at 에 시간대가 없음"
            if (now - t).total_seconds() > float(lights.get("stale_after_s", 300)) and color == "green":
                return "yellow", f"갱신 멈춤 ({summary})"
        except ValueError:
            return "gray", "updated_at 형식이 이상함"
    return color, summary


def color_from_age(age_s: float, lights: dict) -> str:
    if age_s <= float(lights.get("green_within_s", 900)):
        return "green"
    if age_s <= float(lights.get("yellow_within_s", 3600)):
        return "yellow"
    return "red"


def snapshot_check(item: str, snap_dir: str, lights: dict, now: datetime) -> tuple[str, str]:
    """운영 스냅샷에서 읽는 정해진 항목."""
    if item == "history":
        p = os.path.join(snap_dir, "history.log")
        with open(p, encoding="utf-8") as f:
            last = f.read().strip().splitlines()[-1]
        t = datetime.fromisoformat(last.split()[0].replace("Z", "+00:00"))
        age = (now - t).total_seconds()
        color = color_from_age(age, {"green_within_s": 900, "yellow_within_s": 3600, **lights})
        if " ok " not in f" {last} ":
            color = "red"
        return color, f"마지막 스냅샷 {int(age // 60)}분 전"
    if item.startswith("container:"):
        name = item.split(":", 1)[1]
        with open(os.path.join(snap_dir, "docker.txt"), encoding="utf-8") as f:
            rows = [l for l in f.read().splitlines() if l.split() and l.split()[0] == name]
        if not rows:
            return "red", "컨테이너 없음"
        row = rows[0]
        if " Up " not in f" {row} ":
            return "red", "꺼져 있음"
        if "unhealthy" in row:
            return "yellow", "켜져 있음, 건강 검사 실패"
        up = re.search(r"Up ([^()]+?)(?:\s+\(|\s{2,}|$)", row)
        return "green", f"켜져 있음 ({up.group(1).strip() if up else '?'})" + (", 건강함" if "(healthy)" in row else "")
    with open(os.path.join(snap_dir, "SNAPSHOT.md"), encoding="utf-8") as f:
        snap = f.read()
    m = re.search(r"## 경고\n(.*?)(?:\n## |\Z)", snap, re.S)
    warns = [w.strip("- ").strip() for w in (m.group(1).strip().splitlines() if m else []) if w.strip() and w.strip() != "- 없음"]
    if item == "server":
        disk = [int(x) for x in re.findall(r"^\s*- /\S*\s+(\d+)%", snap, re.M)]
        top = max(disk) if disk else 0
        color = "green"
        if top >= float(lights.get("disk_red_pct", 90)):
            color = "red"
        elif top >= float(lights.get("disk_yellow_pct", 80)) or warns:
            color = "yellow"
        load = re.search(r"- load: ([\d.]+)", snap)
        return color, f"디스크 최고 {top}%, load {load.group(1) if load else '?'}, 경고 {len(warns)}건"
    if item == "aas":
        sec = re.search(r"## AAS.*?\n(.*?)(?:\n## |\Z)", snap, re.S)
        body = sec.group(1) if sec else ""
        running = "컨테이너: running" in body
        rs = re.search(r"재시작 (\d+)회", body)
        stage = re.search(r"진행: ([^\n·]+)", body)
        if not running:
            return "red", "autopilot 컨테이너가 꺼져 있음"
        color = "yellow" if (rs and int(rs.group(1)) > 0) or any("aas" in w.lower() for w in warns) else "green"
        return color, f"{stage.group(1).strip() if stage else '?'}, 재시작 {rs.group(1) if rs else '?'}회"
    raise ValueError(f"모르는 스냅샷 항목: {item}")


def http_probe(url: str, timeout: float) -> tuple[int, dict, bytes]:
    u = urllib.parse.urlsplit(url)
    conn_cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    kw = {"timeout": timeout}
    if u.scheme == "https":
        import ssl
        kw["context"] = ssl._create_unverified_context()  # 자체 서명(Portainer 등). 상태 확인만, 값을 보내지 않음
    conn = conn_cls(u.hostname, u.port, **kw)
    try:
        conn.request("GET", (u.path or "/") + (("?" + u.query) if u.query else ""), headers={"User-Agent": "hexad-hub"})
        r = conn.getresponse()
        body = r.read(65536)
        return r.status, {k.lower(): v for k, v in r.getheaders()}, body
    finally:
        conn.close()


def frame_blocked(headers: dict) -> bool:
    xfo = headers.get("x-frame-options", "").lower()
    if xfo in ("deny", "sameorigin"):
        return True
    csp = headers.get("content-security-policy", "").lower()
    m = re.search(r"frame-ancestors([^;]*)", csp)
    return bool(m) and "*" not in m.group(1)


def check_screen(s: dict, cfg: dict, now: datetime) -> dict:
    """화면 하나의 상태. 예외는 전부 회색으로 바꾼다(관제판은 죽지 않음)."""
    st, lights = s["status"], s["lights"]
    no_resp = lights.get("on_no_response", "gray")
    t = st.get("type", "none")
    try:
        if t == "health":
            base = st.get("url") or s["url"]
            code, headers, body = http_probe(urllib.parse.urljoin(base, st.get("path", "/")), cfg["timeout"])
            if code >= 400:
                return {"color": "red", "summary": f"응답 코드 {code}"}
            try:
                obj = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return {"color": "green", "summary": "응답 OK"}
            if isinstance(obj, dict) and "status" in obj:
                c, sm = color_from_status_json(obj, lights, now)
                return {"color": c, "summary": sm}
            return {"color": "green", "summary": "응답 OK"}
        if t == "json_file":
            with open(os.path.join(cfg["data_root"], st["path"]), encoding="utf-8") as f:
                obj = json.load(f)
            c, sm = color_from_status_json(obj, lights, now)
            return {"color": c, "summary": sm}
        if t == "mtime":
            age = time.time() - os.stat(os.path.join(cfg["data_root"], st["path"])).st_mtime
            return {"color": color_from_age(age, lights), "summary": f"{int(age // 60)}분 전 갱신"}
        if t == "snapshot":
            c, sm = snapshot_check(st.get("item", "server"), cfg["snapshot_dir"], lights, now)
            return {"color": c, "summary": sm}
        return {"color": "gray", "summary": "상태 출처 없음"}
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TimeoutError) as e:
        why = "시간 초과" if isinstance(e, TimeoutError) or "timed out" in str(e) else "확인 안 됨"
        return {"color": no_resp if no_resp in COLORS else "gray", "summary": why}


def check_all(screens: list[dict], cfg: dict) -> dict[str, dict]:
    now = now_utc()
    pool = cfg["pool"]
    futs = {s["id"]: pool.submit(check_screen, s, cfg, now) for s in screens}
    out = {}
    deadline = time.monotonic() + cfg["timeout"] + 0.5
    for sid, fu in futs.items():
        try:
            out[sid] = fu.result(timeout=max(0.01, deadline - time.monotonic()))
        except Exception:  # noqa: BLE001 — 늦거나 터진 화면은 그 카드만 회색
            out[sid] = {"color": "gray", "summary": "시간 초과"}
        out[sid]["summary"] = scrub(out[sid]["summary"])
        out[sid]["checked_at"] = now.strftime("%H:%M:%S UTC")
    return out


def embed_mode(s: dict, cfg: dict) -> str:
    """embed 로 등록됐어도 범위를 넓히거나 화면이 거부하면 newtab 으로 내린다."""
    if s["open"] != "embed" or not s["url"]:
        return s["open"] if s["url"] else "card"
    if not can_proxy(cfg["bind"], s["url"]):
        return "newtab_scope"
    cache = cfg["frame_cache"]
    hit = cache.get(s["url"])
    if hit and time.monotonic() - hit[1] < 300:
        return hit[0]
    try:
        _, headers, _ = http_probe(s["url"], cfg["timeout"])
        mode = "newtab_frame" if frame_blocked(headers) else "embed"
    except Exception:  # noqa: BLE001
        mode = "embed"  # 지금 죽어 있으면 일단 그대로(카드는 회색으로 보임)
    cache[s["url"]] = (mode, time.monotonic())
    return mode


# --------------------------------------------------------------------------- 화면(HTML)
PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>HEXAD 관제판</title>
<style>
:root{--bg:#f6f7f9;--fg:#1d2330;--mut:#667085;--card:#fff;--line:#e4e7ec;--green:#12b76a;--yellow:#f79009;--red:#f04438;--gray:#98a2b3}
@media (prefers-color-scheme:dark){:root{--bg:#0f1218;--fg:#e6e9ef;--mut:#98a2b3;--card:#171b24;--line:#262c38}}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 system-ui,sans-serif;background:var(--bg);color:var(--fg);display:flex;min-height:100vh}
nav{width:220px;flex:none;border-right:1px solid var(--line);padding:14px 10px;background:var(--card)}
nav h1{font-size:16px;margin:0 6px 12px}nav .g{color:var(--mut);font-size:12px;margin:12px 6px 4px}
nav a{display:flex;gap:8px;align-items:center;padding:6px;border-radius:6px;color:inherit;text-decoration:none}
nav a:hover,nav a.on{background:var(--bg)}main{flex:1;display:flex;flex-direction:column;min-width:0}
.bar{padding:8px 14px;border-bottom:1px solid var(--line);font-size:12px;color:var(--mut)}
.err{background:#fef3f2;color:#b42318;padding:8px 14px;border-bottom:1px solid #fecdca}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:12px;padding:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;cursor:pointer}
.card b{display:flex;gap:8px;align-items:center}.card p{margin:6px 0 0;color:var(--mut)}
.dot{width:10px;height:10px;border-radius:50%;flex:none}.green{background:var(--green)}.yellow{background:var(--yellow)}.red{background:var(--red)}.gray{background:var(--gray)}
iframe{flex:1;border:0;width:100%;background:#fff}.note{padding:24px;color:var(--mut)}.note a{color:inherit}
@media (max-width:700px){body{flex-direction:column}nav{width:auto;border-right:0;border-bottom:1px solid var(--line)}}
</style></head><body>
<nav><h1>HEXAD 관제판</h1><a href="#" data-id="" class="on"><span class="dot green"></span>첫 화면</a><div id="menu"></div></nav>
<main><div id="err"></div><div class="bar" id="bar">보기 전용 · 30초마다 갱신</div><div id="view" style="flex:1;display:flex;flex-direction:column"></div></main>
<script>
let S={screens:[],status:{},error:null},cur="";
const esc=t=>String(t).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function menu(){let g={},h="";S.screens.forEach(s=>{(g[s.group]=g[s.group]||[]).push(s)});
 for(const k in g){h+=`<div class="g">${esc(k)}</div>`;g[k].forEach(s=>{const c=(S.status[s.id]||{}).color||"gray";
 const tag=s.mode.startsWith("newtab")?" ↗":"";h+=`<a href="#${esc(s.id)}" data-id="${esc(s.id)}" class="${cur==s.id?"on":""}"><span class="dot ${c}"></span>${esc(s.name)}${tag}</a>`})}
 document.getElementById("menu").innerHTML=h;
 document.getElementById("err").innerHTML=S.error?`<div class="err">${esc(S.error)}</div>`:"";
 document.querySelectorAll("nav a").forEach(a=>a.onclick=e=>{e.preventDefault();go(a.dataset.id)})}
function home(){let h='<div class="cards">';S.screens.forEach(s=>{const st=S.status[s.id]||{color:"gray",summary:"확인 중"};
 h+=`<div class="card" data-id="${esc(s.id)}"><b><span class="dot ${st.color}"></span>${esc(s.name)}</b><p>${esc(st.summary)}</p><p style="font-size:12px">${esc(s.group)} · ${esc(s.owner)} · ${esc(st.checked_at||"")}</p></div>`});
 document.getElementById("view").innerHTML=h+"</div>";document.querySelectorAll(".card").forEach(c=>c.onclick=()=>go(c.dataset.id))}
function go(id){cur=id;menu();const s=S.screens.find(x=>x.id==id),v=document.getElementById("view");
 if(!s){home();return}
 if(s.mode=="embed"){v.innerHTML=`<iframe src="/s/${encodeURIComponent(s.id)}/" referrerpolicy="no-referrer"></iframe>`;return}
 const st=S.status[s.id]||{};let why={newtab_scope:"이 화면은 관제판보다 좁은 범위에서만 열려서 관제판이 중계하지 않습니다. SSH 터널로 여세요.",newtab_frame:"이 화면은 다른 페이지 안에 띄우는 것을 막아서 새 탭으로 엽니다.",newtab:"설정을 바꿀 수 있는 화면이라 새 탭으로만 엽니다.",card:"화면이 없는 항목입니다. 상태만 보여 줍니다."}[s.mode]||"";
 v.innerHTML=`<div class="note"><h2>${esc(s.name)}</h2><p><span class="dot ${st.color||"gray"}" style="display:inline-block"></span> ${esc(st.summary||"")}</p><p>${esc(why)}</p>${s.url?`<p><a href="${esc(s.url)}" target="_blank" rel="noopener noreferrer">${esc(s.url)} ↗</a></p>`:""}</div>`}
async function tick(){try{const r=await fetch("/api/status",{cache:"no-store"});S=await r.json();
 document.getElementById("bar").textContent=`보기 전용 · 30초마다 갱신 · 마지막 ${new Date().toLocaleTimeString()}`;menu();if(!cur)home()}catch(e){document.getElementById("bar").textContent="관제판 응답 없음"}}
const h=location.hash.slice(1);tick().then(()=>{if(h)go(h)});setInterval(tick,30000);
</script></body></html>"""


# --------------------------------------------------------------------------- 서버
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade", "content-length", "content-encoding"}


def make_handler(reg: Registry, cfg: dict):
    class H(BaseHTTPRequestHandler):
        server_version = f"hexad-hub/{VERSION}"
        sys_version = ""

        def log_message(self, fmt, *a):  # 비밀이 섞이지 않게 경로만
            sys.stderr.write(scrub("%s %s\n" % (self.command, self.path.split("?")[0])))

        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _refuse(self):
            self._send(405, "보기 전용입니다 (GET만 받습니다)\n".encode(), "text/plain; charset=utf-8", {"Allow": "GET, HEAD"})

        do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            screens, err = reg.get()
            if path == "/":
                return self._send(200, PAGE.encode(), "text/html; charset=utf-8",
                                  {"Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-src 'self'; frame-ancestors 'none'"})
            if path == "/health":
                return self._send(200, json.dumps({"status": "error" if err else "ok", "summary": err or f"화면 {len(screens)}개", "updated_at": now_utc().isoformat()}).encode(), "application/json")
            if path == "/api/status":
                st = check_all(screens, cfg)
                pub = [{"id": s["id"], "name": s["name"], "group": s["group"], "owner": s["owner"],
                        "url": s["url"], "mode": embed_mode(s, cfg)} for s in screens]
                return self._send(200, scrub(json.dumps({"screens": pub, "status": st, "error": err}, ensure_ascii=False)).encode(), "application/json; charset=utf-8")
            m = re.match(r"^/s/([a-z][a-z0-9_]*)(/.*)?$", path)
            if m:
                return self._proxy(m.group(1), m.group(2) or "/", screens)
            self._send(404, b"not found\n", "text/plain")

        def _proxy(self, sid: str, rest: str, screens: list[dict]):
            s = next((x for x in screens if x["id"] == sid), None)
            if not s or s["open"] != "embed" or not s["url"]:
                return self._send(404, "등록되지 않은 화면\n".encode(), "text/plain; charset=utf-8")
            if not can_proxy(cfg["bind"], s["url"]):
                return self._send(403, "범위를 넓히는 중계는 하지 않습니다\n".encode(), "text/plain; charset=utf-8")
            u = urllib.parse.urlsplit(s["url"])
            q = urllib.parse.urlsplit(self.path).query
            target = (u.path.rstrip("/") + rest) or "/"
            conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=10)
            try:
                hdr = {k: v for k, v in self.headers.items() if k.lower() not in HOP | {"host", "cookie", "authorization", "accept-encoding"}}
                conn.request("GET", target + (("?" + q) if q else ""), headers=hdr)
                r = conn.getresponse()
                body = r.read(20 * 1024 * 1024)
            except (OSError, http.client.HTTPException):
                return self._send(502, "화면이 응답하지 않습니다\n".encode(), "text/plain; charset=utf-8")
            finally:
                conn.close()
            extra = {}
            for k, v in r.getheaders():
                kl = k.lower()
                if kl in HOP or kl in ("set-cookie", "content-type", "x-frame-options", "content-security-policy"):
                    continue
                if kl == "location" and v.startswith("/"):
                    v = f"/s/{sid}{v}"
                extra[k] = v
            self._send(r.status, body, r.getheader("Content-Type", "application/octet-stream"), extra)

    return H


class WatchThread(threading.Thread):
    def __init__(self, reg: Registry, every: float):
        super().__init__(daemon=True)
        self.reg, self.every = reg, every

    def run(self):
        while True:
            time.sleep(self.every)
            self.reg.reload()


def make_server(screens_path: str, bind: str, port: int, snapshot_dir: str, data_root: str, timeout: float = 2.0, reload_every: float = 5.0):
    if bind in ("0.0.0.0", "::", ""):
        raise SystemExit("0.0.0.0 에는 열지 않습니다 (HEXAD_HUB_TASK §5-1)")
    reg = Registry(screens_path)
    cfg = {"bind": bind, "snapshot_dir": snapshot_dir, "data_root": data_root, "timeout": timeout,
           "pool": ThreadPoolExecutor(max_workers=16), "frame_cache": {}}
    srv = ThreadingHTTPServer((bind, port), make_handler(reg, cfg))
    srv.daemon_threads = True
    WatchThread(reg, reload_every).start()
    return srv, reg, cfg


def main():
    srv, _, _ = make_server(
        screens_path=os.environ.get("HUB_SCREENS", "/hub/screens.yaml"),
        bind=os.environ.get("HUB_BIND", "127.0.0.1"),
        port=int(os.environ.get("HUB_PORT", "18900")),
        snapshot_dir=os.environ.get("HUB_SNAPSHOT_DIR", "/ro/hexad_snapshot"),
        data_root=os.environ.get("HUB_DATA_ROOT", "/ro"),
    )
    print(f"HEXAD 관제판 {VERSION}: http://{srv.server_address[0]}:{srv.server_address[1]}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
