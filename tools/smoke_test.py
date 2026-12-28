#!/usr/bin/env python3
"""SPELLCODE 스모크 테스트 (Playwright + 크롬).

  python3 tools/smoke_test.py                 # public/ 을 임시 정적 서버로 띄워서 검사
  python3 tools/smoke_test.py --url http://localhost:3000/   # 떠 있는 서버를 검사

  크롬 실행 파일은 환경변수 CHROME_PATH 로 지정합니다 (없으면 Playwright 기본 크롬).
  종료 코드: 실패가 하나라도 있으면 1.

검사 항목은 '기존 동작'을 기준으로 합니다. 측정값(리스너 수 등)은 PASS/FAIL 이 아니라
INFO 로 출력하고 전후 비교에 씁니다.
"""
import argparse
import functools
import http.server
import os
import random
import socket
import subprocess
import sys
import threading
import time
import urllib.request

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC = os.path.join(ROOT, "public")


class Results:
    def __init__(self):
        self.rows = []

    def check(self, name, ok, detail=""):
        self.rows.append(("PASS" if ok else "FAIL", name, detail))

    def info(self, name, detail):
        self.rows.append(("INFO", name, detail))

    def failed(self):
        return [r for r in self.rows if r[0] == "FAIL"]

    def print(self):
        for status, name, detail in self.rows:
            print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))
        print(f"\n{len(self.rows)} 항목, 실패 {len(self.failed())}")


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def serve_public():
    handler = functools.partial(QuietHandler, directory=PUBLIC)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}/index.html"


def wait_for(pg, js, timeout_s=10.0, step_ms=100):
    end = time.time() + timeout_s
    while time.time() < end:
        try:
            if pg.evaluate(js):
                return True
        except Exception:
            pass
        pg.wait_for_timeout(step_ms)
    return False


def scene_ready(pg):
    return wait_for(pg, "() => { const s = window.Rune && window.Rune.scene && window.Rune.scene(); return !!(s && s.player && s.player.c); }")


def player_pos(pg):
    return pg.evaluate("() => { const p = window.Rune.scene().player; return [p.x, p.y, p.c.hp]; }")


def hold(pg, key, ms):
    pg.keyboard.down(key)
    pg.wait_for_timeout(ms)
    pg.keyboard.up(key)
    pg.wait_for_timeout(150)


def window_listener_count(cdp, expr):
    res = cdp.send("Runtime.evaluate", {"expression": expr, "objectGroup": "smoke"})
    oid = res["result"].get("objectId")
    if not oid:
        return None
    lst = cdp.send("DOMDebugger.getEventListeners", {"objectId": oid, "depth": 0})
    return len(lst["listeners"])


def menu_visible(pg):
    return wait_for(pg, "() => { const r = document.getElementById('start-menu'); return !!r && !r.classList.contains('sm-gone') && !r.classList.contains('sm-off'); }", timeout_s=8)


def exit_to_menu(pg):
    """게임 안에서 나가기 메뉴로 시작 화면에 돌아온다 (일시정지 창이 뜨면 나가기 버튼을 누른다)."""
    pg.evaluate("() => document.querySelector('.menu-btn[data-menu=\"exit\"]').click()")
    pg.wait_for_timeout(300)
    if pg.evaluate("() => { const e = document.querySelector('.pause-exit'); return !!e && !e.closest('[hidden]'); }"):
        pg.evaluate("() => document.querySelector('.pause-exit').click()")
    return menu_visible(pg)


def run(url, res):
    errors = []
    with sync_playwright() as p:
        launch = {"headless": True, "args": ["--no-sandbox", "--autoplay-policy=no-user-gesture-required"]}
        if os.environ.get("CHROME_PATH"):
            launch["executable_path"] = os.environ["CHROME_PATH"]
        b = p.chromium.launch(**launch)
        ctx = b.new_context(viewport={"width": 1280, "height": 720})
        pg = ctx.new_page()
        pg.on("pageerror", lambda e: errors.append(str(e)[:160]))
        pg.goto(url, wait_until="load", timeout=60000)
        pg.wait_for_timeout(2000)

        # 1. 부팅과 시작 메뉴
        keys = pg.eval_on_selector_all(".sm-item", "els => els.map(e => e.dataset.key)")
        need = ["single", "multi", "training", "codex", "settings"]
        res.check("부팅: 시작 메뉴 항목", all(k in keys for k in need), f"found={keys}")
        res.check("부팅: 페이지 예외 없음", not errors, "; ".join(errors[:3]))

        # 2. 시작 메뉴의 도감·설정 패널 (게임 진입 전에 검사)
        panel_errors_before = len(errors)
        for key in ["codex", "settings"]:
            pg.click('.sm-item[data-key="%s"]' % key)
            pg.wait_for_timeout(400)
            opened = pg.evaluate("() => !!document.querySelector('.guide-box, .settings-panel, .codex-panel')")
            res.check(f"패널: {key} 열림", opened)
            pg.keyboard.press("Escape")
            pg.wait_for_timeout(300)
        res.check("패널: 열고 닫는 동안 페이지 예외 없음", len(errors) == panel_errors_before,
                  "; ".join(errors[panel_errors_before:][:2]))

        # 3. 훈련장 진입, 이동, 점프
        pg.click('.sm-item[data-key="training"]')
        ok = scene_ready(pg)
        res.check("훈련장: 장면과 플레이어 생성", ok)
        if not ok:
            return
        hp0 = player_pos(pg)[2]
        res.check("훈련장: 플레이어 체력 > 0", hp0 > 0, f"hp={hp0}")

        x0 = player_pos(pg)[0]
        pg.focus("body")
        hold(pg, "KeyD", 600)
        x1 = player_pos(pg)[0]
        res.check("이동: D 키(오른쪽)로 x 증가", x1 - x0 > 20, f"x {x0:.0f}->{x1:.0f}")
        hold(pg, "KeyA", 900)
        x2 = player_pos(pg)[0]
        res.check("이동: A 키(왼쪽)로 x 감소", x1 - x2 > 20, f"x {x1:.0f}->{x2:.0f}")

        pg.wait_for_timeout(400)
        y0 = player_pos(pg)[1]
        pg.keyboard.down("Space")
        ys = []
        for _ in range(12):
            ys.append(player_pos(pg)[1])
            pg.wait_for_timeout(40)
        pg.keyboard.up("Space")
        res.check("점프: 스페이스로 y 감소(위로 뜸)", min(ys) < y0 - 20, f"y0={y0:.0f} min={min(ys):.0f}")

        # 4. 나가기 → 시작 메뉴
        res.check("나가기: 시작 메뉴로 돌아옴", exit_to_menu(pg))

        # 5. 리스너 누수 측정 (INFO): 훈련장을 5번 들어갔다 나올 때 window 리스너 수 변화
        cdp = ctx.new_cdp_session(pg)
        loop_errors_before = len(errors)
        base = window_listener_count(cdp, "window")
        for _ in range(5):
            pg.click('.sm-item[data-key="training"]')
            scene_ready(pg)
            exit_to_menu(pg)
        after = window_listener_count(cdp, "window")
        delta = None if base is None or after is None else after - base
        res.info("리스너: window 리스너 수 (훈련장 5회 왕복 전후)", f"before={base} after={after} delta={delta}")
        res.check("훈련장 5회 왕복 뒤 예외 없음", len(errors) == loop_errors_before,
                  "; ".join(errors[loop_errors_before:][:2]))

        b.close()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_multi(res):
    """server.js 를 띄우고 두 브라우저가 같은 결투 코드로 들어가 매치가 시작되는지 본다.
    server.js 는 ws 패키지가 필요하다 (환경변수 NODE_PATH 로 찾는 위치를 줄 수 있음)."""
    port = free_port()
    env = dict(os.environ, PORT=str(port))
    srv = subprocess.Popen(["node", "server.js"], cwd=ROOT, env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        base = f"http://127.0.0.1:{port}/"
        ready = False
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "healthz", timeout=1)
                ready = True
                break
            except Exception:
                time.sleep(0.2)
        res.check("멀티: 서버 기동 (/healthz)", ready)
        if not ready:
            out = srv.stderr.read1(2000) if srv.stderr else b""
            res.check("멀티: 서버 로그", False, out.decode("utf-8", "replace")[:200])
            return
        code = "smoke-" + "".join(random.choices("abcdefghijklmnopqrstuvwxyz", k=6))
        with sync_playwright() as p:
            launch = {"headless": True, "args": ["--no-sandbox"]}
            if os.environ.get("CHROME_PATH"):
                launch["executable_path"] = os.environ["CHROME_PATH"]
            b = p.chromium.launch(**launch)
            pages = []
            for _ in range(2):
                ctx = b.new_context(viewport={"width": 1280, "height": 720})
                pg = ctx.new_page()
                pg.goto(base, wait_until="load", timeout=60000)
                pg.wait_for_timeout(1500)
                pg.click('.sm-item[data-key="multi"]')
                pg.wait_for_selector(".duel-code", state="visible", timeout=10000)
                pg.evaluate("() => { window.__matchStart = 0; window.addEventListener('rune:match-start', () => window.__matchStart++); }")
                pg.fill(".duel-code", code)
                pg.click(".duel-go")
                pages.append(pg)
            ok = False
            for _ in range(150):
                if all(pg.evaluate("() => window.__matchStart || 0") >= 1 for pg in pages):
                    ok = True
                    break
                pages[0].wait_for_timeout(100)
            res.check("멀티: 같은 코드 두 명 매치 시작", ok, f"code={code}")
            if ok:
                pages[0].wait_for_timeout(1000)
                both_scene = all(pg.evaluate("() => { const s = window.Rune.scene(); return !!(s && s.pvp); }") for pg in pages)
                res.check("멀티: 두 화면 모두 결투 상태 생성", both_scene)
            b.close()
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", help="검사할 주소 (없으면 public/ 을 임시 서버로 띄움)")
    ap.add_argument("--multi", action="store_true", help="server.js 를 띄워 멀티 결투 매치 시작까지 검사 (ws 필요)")
    args = ap.parse_args()
    httpd = None
    url = args.url
    if not url:
        httpd, url = serve_public()
    res = Results()
    try:
        run(url, res)
    finally:
        if httpd:
            httpd.shutdown()
    if args.multi:
        run_multi(res)
    res.print()
    sys.exit(1 if res.failed() else 0)


if __name__ == "__main__":
    main()
