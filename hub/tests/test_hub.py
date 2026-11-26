"""관제판 인수 시험 (HEXAD_HUB_TASK.md §6, §8-7, D-017)
    python3 -m unittest -v tests/test_hub.py          (hub 폴더에서)
    python3 tests/test_hub.py --empty                 빈 구현 시험
가짜 화면 서버와 가짜 스냅샷을 임시 폴더에 만들어서 돈다. 실제 서버 화면은 건드리지 않는다.
"""
import http.client
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import hub  # noqa: E402


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class Fake(BaseHTTPRequestHandler):
    """가짜 화면: 경로마다 다르게 답한다."""
    def log_message(self, *a): pass

    def do_GET(self):
        p = self.path
        if p.startswith("/slow"):
            time.sleep(10); body, ct, extra = b"late", "text/plain", {}
        elif p.startswith("/deny"):
            body, ct, extra = b"<p>no frame</p>", "text/html", {"X-Frame-Options": "DENY"}
        elif p.startswith("/csp"):
            body, ct, extra = b"<p>csp</p>", "text/html", {"Content-Security-Policy": "frame-ancestors 'self'"}
        elif p.startswith("/health-warn"):
            body, ct, extra = json.dumps({"status": "warn", "summary": "주의 하나", "updated_at": datetime.now(timezone.utc).isoformat()}).encode(), "application/json", {}
        elif p.startswith("/health-money"):
            body, ct, extra = json.dumps({"status": "ok", "summary": "잔고 $1,234", "updated_at": datetime.now(timezone.utc).isoformat()}).encode(), "application/json", {}
        elif p.startswith("/health-secret"):
            body, ct, extra = json.dumps({"status": "ok", "summary": "key " + "sk-" + "ant-abcdefghijklmnopqrstuvwxyz0123", "updated_at": datetime.now(timezone.utc).isoformat()}).encode(), "application/json", {}
        elif p.startswith("/health-stale"):
            body, ct, extra = json.dumps({"status": "ok", "summary": "오래됨", "updated_at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()}).encode(), "application/json", {}
        elif p.startswith("/err"):
            self.send_response(500); self.end_headers(); return
        elif p.startswith("/redir"):
            self.send_response(302); self.send_header("Location", "/page"); self.end_headers(); return
        else:
            body, ct, extra = b"<h1>fake page " + p.encode() + b"</h1>", "text/html", {"Set-Cookie": "sid=leak"}
        self.send_response(200); self.send_header("Content-Type", ct)
        for k, v in extra.items(): self.send_header(k, v)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def do_POST(self):
        self.server.posts += 1
        self.send_response(200); self.end_headers()


SNAP = """# HEXAD 서버 스냅샷

## 경고
{warn}

## AOS (Haxa_Engine)
- 브랜치: x

## AAS (autopilot)
- 컨테이너: {aas}, 가동 1시간 0분, 재시작 {rs}회
- 진행: walk_forward_only · cycle 0 · parent -

## 서버
- load: 0.20 0.21 0.18 (코어 8)
- 디스크 (마운트 사용률 여유):
  - /           {disk}%   27G
  - /boot       19%  1.5G
"""


class HubTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fport = free_port()
        cls.fake = ThreadingHTTPServer(("127.0.0.1", cls.fport), Fake); cls.fake.posts = 0
        threading.Thread(target=cls.fake.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.shutdown()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.snap = os.path.join(self.tmp, "hexad_snapshot"); os.makedirs(self.snap)
        self.write_snap()
        self.screens = os.path.join(self.tmp, "screens.yaml")
        self.write_screens(self.base_screens())
        self.port = free_port()
        self.srv, self.reg, self.cfg = hub.make_server(self.screens, "127.0.0.1", self.port, self.snap, self.tmp, timeout=2.0, reload_every=0.2)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close(); shutil.rmtree(self.tmp)

    # ---------------------------------------------------------------- 도우미
    def write_snap(self, warn="- 없음", aas="running", rs=0, disk=72, last=None, ok=True):
        with open(os.path.join(self.snap, "SNAPSHOT.md"), "w") as f:
            f.write(SNAP.format(warn=warn, aas=aas, rs=rs, disk=disk))
        t = (last or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(os.path.join(self.snap, "history.log"), "w") as f:
            f.write(f"{t} {'ok' if ok else 'fail'} 4.2s redacted 4줄, 경고 0건\n")
        with open(os.path.join(self.snap, "docker.txt"), "w") as f:
            f.write("NAMES STATUS IMAGE\nomniscope_raw          Up 7 days (healthy)       c6bd\nrl_live_infer          Exited (1) 2 hours ago    x\n")

    def base_screens(self):
        f = f"http://127.0.0.1:{self.fport}"
        return [
            {"id": "server", "name": "서버", "group": "서버", "status": {"type": "snapshot", "item": "server"}},
            {"id": "snapshot", "name": "스냅샷", "group": "서버", "status": {"type": "snapshot", "item": "history"}},
            {"id": "omni", "name": "OMNI", "group": "OMNISCOPE", "status": {"type": "snapshot", "item": "container:omniscope_raw"}},
            {"id": "live", "name": "연습", "group": "AAS", "status": {"type": "snapshot", "item": "container:rl_live_infer"}},
            {"id": "aas", "name": "AAS", "group": "AAS", "status": {"type": "snapshot", "item": "aas"}},
            {"id": "page", "name": "가짜 화면", "group": "AAS", "url": f, "open": "embed", "status": {"type": "health", "path": "/"}},
            {"id": "warn", "name": "주의 화면", "group": "AAS", "url": f, "open": "newtab", "status": {"type": "health", "path": "/health-warn"}},
        ]

    def write_screens(self, items, raw=None):
        import yaml
        text = raw if raw is not None else yaml.safe_dump({"screens": items}, allow_unicode=True)
        with open(self.screens, "w") as f:
            f.write(text)
        st = os.stat(self.screens); os.utime(self.screens, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    def get(self, path, method="GET"):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        c.request(method, path); r = c.getresponse(); b = r.read(); c.close()
        return r.status, dict((k.lower(), v) for k, v in r.getheaders()), b

    def status(self):
        code, _, b = self.get("/api/status"); self.assertEqual(code, 200); return json.loads(b)

    def wait_for(self, pred, secs=3.0):
        end = time.time() + secs
        while time.time() < end:
            d = self.status()
            if pred(d): return d
            time.sleep(0.2)
        return self.status()

    # ---------------------------------------------------------------- 신호등 (§6)
    def test_lights_snapshot_cards(self):
        st = self.status()["status"]
        self.assertEqual(st["server"]["color"], "green")
        self.assertEqual(st["snapshot"]["color"], "green")
        self.assertEqual(st["omni"]["color"], "green")
        self.assertEqual(st["live"]["color"], "red")          # 꺼진 컨테이너
        self.assertEqual(st["aas"]["color"], "green")
        self.write_snap(disk=85, rs=2, last=datetime.now(timezone.utc) - timedelta(minutes=30))
        st = self.status()["status"]
        self.assertEqual(st["server"]["color"], "yellow")
        self.assertEqual(st["snapshot"]["color"], "yellow")
        self.assertEqual(st["aas"]["color"], "yellow")
        self.write_snap(disk=93, aas="exited", last=datetime.now(timezone.utc) - timedelta(hours=2))
        st = self.status()["status"]
        self.assertEqual(st["server"]["color"], "red")
        self.assertEqual(st["snapshot"]["color"], "red")
        self.assertEqual(st["aas"]["color"], "red")

    def test_lights_health_json(self):
        f = f"http://127.0.0.1:{self.fport}"
        self.write_screens(self.base_screens() + [
            {"id": "stale", "name": "s", "url": f, "open": "newtab", "status": {"type": "health", "path": "/health-stale"}},
            {"id": "e500", "name": "e", "url": f, "open": "newtab", "status": {"type": "health", "path": "/err"}},
        ])
        d = self.wait_for(lambda d: "e500" in d["status"])
        self.assertEqual(d["status"]["warn"]["color"], "yellow")
        self.assertEqual(d["status"]["page"]["color"], "green")
        self.assertEqual(d["status"]["stale"]["color"], "yellow")
        self.assertEqual(d["status"]["e500"]["color"], "red")

    # ---------------------------------------------------------------- 다시 읽기 (§8-3, §8-7)
    def test_add_and_remove_screen_without_restart(self):
        f = f"http://127.0.0.1:{self.fport}"
        self.write_screens(self.base_screens() + [{"id": "fake_new", "name": "새 화면", "group": "시험", "url": f, "open": "newtab", "status": {"type": "health", "path": "/"}}])
        d = self.wait_for(lambda d: any(s["id"] == "fake_new" for s in d["screens"]))
        self.assertTrue(any(s["id"] == "fake_new" for s in d["screens"]))
        self.assertIn("fake_new", d["status"])
        self.write_screens(self.base_screens())
        d = self.wait_for(lambda d: not any(s["id"] == "fake_new" for s in d["screens"]))
        self.assertFalse(any(s["id"] == "fake_new" for s in d["screens"]))

    def test_broken_yaml_keeps_previous_list(self):
        before = [s["id"] for s in self.status()["screens"]]
        self.write_screens(None, raw="screens:\n  - id: ok\n    name: [깨짐\n")
        d = self.wait_for(lambda d: d["error"])
        self.assertIn("screens.yaml 오류", d["error"])
        self.assertEqual([s["id"] for s in d["screens"]], before)
        self.write_screens(None, raw="screens:\n  - id: Bad-Id\n")
        d = self.wait_for(lambda d: d["error"] and "id" in d["error"])
        self.assertEqual([s["id"] for s in d["screens"]], before)
        self.assertEqual(self.get("/")[0], 200)                 # 관제판은 죽지 않음

    # ---------------------------------------------------------------- 시간 제한 (§8-4)
    def test_slow_screen_only_that_card_gray(self):
        f = f"http://127.0.0.1:{self.fport}"
        self.write_screens(self.base_screens() + [{"id": "slow", "name": "느림", "url": f, "open": "newtab", "status": {"type": "health", "path": "/slow"}}])
        self.wait_for(lambda d: "slow" in d["status"], secs=8)
        t0 = time.time(); d = self.status(); dt = time.time() - t0
        self.assertLess(dt, 3.0, f"첫 화면 응답 {dt:.1f}s")
        self.assertEqual(d["status"]["slow"]["color"], "gray")
        self.assertEqual(d["status"]["page"]["color"], "green")
        self.assertEqual(d["status"]["server"]["color"], "green")

    def test_no_response_red_option(self):
        port = free_port()  # 아무도 안 듣는 포트
        self.write_screens(self.base_screens() + [
            {"id": "dead_g", "name": "g", "url": f"http://127.0.0.1:{port}", "open": "newtab", "status": {"type": "health", "path": "/"}},
            {"id": "dead_r", "name": "r", "url": f"http://127.0.0.1:{port}", "open": "newtab", "status": {"type": "health", "path": "/"}, "lights": {"on_no_response": "red"}},
        ])
        d = self.wait_for(lambda d: "dead_r" in d["status"])
        self.assertEqual(d["status"]["dead_g"]["color"], "gray")
        self.assertEqual(d["status"]["dead_r"]["color"], "red")

    # ---------------------------------------------------------------- embed 판정 (§8-5)
    def test_frame_blocked_falls_back_to_newtab(self):
        f = f"http://127.0.0.1:{self.fport}"
        self.write_screens(self.base_screens() + [
            {"id": "deny", "name": "d", "url": f + "/deny", "open": "embed", "status": {"type": "health", "path": "/deny"}},
            {"id": "csp", "name": "c", "url": f + "/csp", "open": "embed", "status": {"type": "health", "path": "/csp"}},
        ])
        d = self.wait_for(lambda d: any(s["id"] == "csp" for s in d["screens"]))
        modes = {s["id"]: s["mode"] for s in d["screens"]}
        self.assertEqual(modes["deny"], "newtab_frame")
        self.assertEqual(modes["csp"], "newtab_frame")
        self.assertEqual(modes["page"], "embed")

    # ---------------------------------------------------------------- 범위 (§8-6)
    def test_scope_never_widened(self):
        self.assertTrue(hub.can_proxy("127.0.0.1", "http://127.0.0.1:18901"))
        self.assertTrue(hub.can_proxy("127.0.0.1", "http://100.108.93.27:8080"))
        self.assertFalse(hub.can_proxy("100.108.93.27", "http://127.0.0.1:18901"))
        self.assertFalse(hub.can_proxy("192.168.0.5", "http://100.108.93.27:8080"))
        self.cfg["bind"] = "100.108.93.27"      # 관제판을 Tailscale 에 연 것처럼
        d = self.status()
        self.assertEqual({s["id"]: s["mode"] for s in d["screens"]}["page"], "newtab_scope")
        code, _, _ = self.get("/s/page/")
        self.assertEqual(code, 403)
        with self.assertRaises(SystemExit):
            hub.make_server(self.screens, "0.0.0.0", free_port(), self.snap, self.tmp)

    def test_proxy_embed_page(self):
        code, h, b = self.get("/s/page/hello")
        self.assertEqual(code, 200)
        self.assertIn(b"fake page /hello", b)
        self.assertNotIn("set-cookie", h)                      # 쿠키는 넘기지 않음
        code, h, _ = self.get("/s/page/redir")
        self.assertEqual(h.get("location"), "/s/page/page")
        self.assertEqual(self.get("/s/warn/")[0], 404)         # newtab 화면은 중계 안 함
        self.assertEqual(self.get("/s/nope/")[0], 404)

    # ---------------------------------------------------------------- 보안 (§5, §6)
    def test_read_only(self):
        for m in ("POST", "PUT", "DELETE", "PATCH"):
            self.assertEqual(self.get("/", m)[0], 405)
            self.assertEqual(self.get("/s/page/x", m)[0], 405)
        self.assertEqual(self.fake.posts, 0)

    def test_no_secrets_or_money_in_responses(self):
        f = f"http://127.0.0.1:{self.fport}"
        self.write_screens(self.base_screens() + [
            {"id": "sec", "name": "s", "url": f, "open": "newtab", "status": {"type": "health", "path": "/health-secret"}},
            {"id": "money", "name": "m", "url": f, "open": "newtab", "status": {"type": "health", "path": "/health-money"}},
        ])
        d = self.wait_for(lambda d: "money" in d["status"])
        raw = json.dumps(d, ensure_ascii=False)
        self.assertNotIn("sk-ant-abcdefghij", raw)
        self.assertNotIn("1,234", raw)
        _, h, page = self.get("/")
        self.assertIn("frame-ancestors 'none'", h.get("content-security-policy", ""))
        self.assertIsNone(re.search(rb"KEY=|sk-[A-Za-z0-9]{20}", page))

    def test_real_screens_file_valid(self):
        with open(os.path.join(os.path.dirname(HERE), "screens.yaml"), encoding="utf-8") as fh:
            items = hub.parse_screens(fh.read())
        ids = {s["id"]: s for s in items}
        for must in ("server", "snapshot", "omniscope", "aas_autopilot", "aas_monitor", "aas_live", "portainer", "syncthing", "open_webui"):
            self.assertIn(must, ids)
        self.assertEqual(ids["portainer"]["open"], "newtab")
        self.assertEqual(ids["syncthing"]["open"], "newtab")
        self.assertEqual(ids["aas_live"]["lights"].get("on_no_response"), "red")
        for s in items:
            self.assertNotIn("0.0.0.0", s["url"] or "")


EMPTY = {  # 함수 -> 빈 구현. 각각 바꾸면 시험이 하나 이상 실패해야 한다
    "color_from_age": lambda *a, **k: "green",
    "snapshot_check": lambda *a, **k: ("green", "x"),
    "color_from_status_json": lambda *a, **k: ("green", "x"),
    "can_proxy": lambda *a, **k: True,
    "frame_blocked": lambda *a, **k: False,
    "scrub": lambda t: t,
    "check_all": lambda screens, cfg: {s["id"]: {"color": "green", "summary": "x", "checked_at": ""} for s in screens},
    "Registry.reload": lambda self, force=False: None,
}

if __name__ == "__main__" and "--empty" in sys.argv:
    caught = 0
    for name, fake in EMPTY.items():
        mod = hub
        if "." in name:
            cls, attr = name.split("."); target, orig = getattr(hub, cls), getattr(getattr(hub, cls), attr)
            setattr(target, attr, fake)
        else:
            target, attr, orig = hub, name, getattr(hub, name); setattr(hub, name, fake)
        res = unittest.TextTestRunner(stream=open(os.devnull, "w"), verbosity=0).run(unittest.defaultTestLoader.loadTestsFromTestCase(HubTest))
        setattr(target, attr, orig)
        bad = len(res.failures) + len(res.errors)
        print(("[잡음] " if bad else "[놓침] ") + f"{name} -> 실패 {bad}개")
        caught += 1 if bad else 0
    print(f"빈 구현 시험: {caught}/{len(EMPTY)} 잡음")
    sys.exit(0 if caught == len(EMPTY) else 1)
elif __name__ == "__main__":
    unittest.main(verbosity=2)
