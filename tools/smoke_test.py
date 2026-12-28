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


# 게임이 등록한 리스너 수만 센다. Playwright 가 조작 검사용으로 붙이는 리스너
# (타입이 __playwright 로 시작하거나 _hitTargetInterceptor 를 쓰는 것)는 뺀다.
GAME_LISTENERS_JS = """(() => {
  const count = (tgt) => {
    let n = 0;
    for (const [t, arr] of Object.entries(getEventListeners(tgt))) for (const l of arr) {
      if (t.startsWith('__playwright') || l.listener.toString().includes('_hitTargetInterceptor')) continue;
      n++;
    }
    return n;
  };
  return { window: count(window), document: count(document) };
})()"""


def game_listener_count(cdp, target="window"):
    res = cdp.send("Runtime.evaluate", {"expression": GAME_LISTENERS_JS, "includeCommandLineAPI": True, "returnByValue": True})
    val = res.get("result", {}).get("value")
    return None if not val else val[target]


def menu_visible(pg):
    return wait_for(pg, "() => { const r = document.getElementById('start-menu'); return !!r && !r.classList.contains('sm-gone') && !r.classList.contains('sm-off'); }", timeout_s=8)


def exit_to_menu(pg):
    """게임 안에서 나가기 메뉴로 시작 화면에 돌아온다 (일시정지 창이 뜨면 나가기 버튼을 누른다)."""
    pg.evaluate("() => document.querySelector('.menu-btn[data-menu=\"exit\"]').click()")
    pg.wait_for_timeout(300)
    if pg.evaluate("() => { const e = document.querySelector('.pause-exit'); return !!e && !e.closest('[hidden]'); }"):
        pg.evaluate("() => document.querySelector('.pause-exit').click()")
    return menu_visible(pg)


# 마법 검사: 기대값은 소스의 마법 정의(combo · manaCost · cooldown · duration)에서 옮겨 적었다.
# 키 대응: 주문 키 s1..s4 = J K L I, 조합 숫자 1..4 와 같은 순서 (applyB 의 KM.s1..s4 -> '1'..'4').
SPELL_KEY = {"1": "KeyJ", "2": "KeyK", "3": "KeyL", "4": "KeyI"}


def tap(pg, keys, gap_ms=120):
    for k in keys:
        pg.keyboard.press(k)
        pg.wait_for_timeout(gap_ms)


def cast(pg, combo, gap_ms=120):
    tap(pg, [SPELL_KEY[d] for d in combo], gap_ms)


def mana(pg):
    return pg.evaluate("() => window.Rune.scene().player.c.mana")


def buff_ids(pg):
    return pg.evaluate("() => [...window.Rune.scene().player.c.buffs.map.keys()]")


def sim_now(pg):
    """게임 내부 시계(ms). 헤드리스에서는 벽시계보다 느리게 가므로 지속·쿨타임은 이 값으로 잰다."""
    return pg.evaluate("() => window.Rune.scene().sim.now")


def cd_end(pg, spell_id):
    """쿨타임 종료 시각(게임 시계 ms). cooldownEnd 는 Map 이고 키는 spell.cdGroup ?? spell.id."""
    return pg.evaluate("(id) => { const m = window.Rune.scene().player.c.cooldownEnd; return m.has(id) ? m.get(id) : null; }", spell_id)


def fresh_training(b, url):
    ctx = b.new_context(viewport={"width": 1280, "height": 720})
    pg = ctx.new_page()
    pg.goto(url, wait_until="load", timeout=60000)
    pg.wait_for_timeout(1500)
    pg.click('.sm-item[data-key="training"]')
    scene_ready(pg)
    pg.wait_for_timeout(1200)
    pg.focus("body")
    return ctx, pg


def magic_tests(b, url, res):
    # M1. 백기 1221 (마나 10, 쿨 5초, 지속 6초): 조합 시전 -> 버프, 마나 소모, 쿨타임 길이
    ctx, pg = fresh_training(b, url)
    try:
        m_before = mana(pg)
        s_pre = sim_now(pg)
        cast(pg, "1221")
        pg.wait_for_timeout(250)
        drop = m_before - mana(pg)
        res.check("마법 백기(1221): 시전되어 버프 부착", "whiteFlag" in buff_ids(pg), f"buffs={buff_ids(pg)}")
        res.check("마법 백기(1221): 마나 소모 10 (재생 보정 ±2)", 8.0 <= drop <= 12.0, f"drop={drop:.2f}")
        end1 = cd_end(pg, "whiteFlag")
        cd_len = None if end1 is None else end1 - s_pre
        res.check("마법 백기(1221): 쿨타임 5초 (게임 시계, 오차 ±400ms)",
                  cd_len is not None and 4600 <= cd_len <= 5400, f"cooldown={cd_len}")

        # M2. 쿨타임 중 재시전은 막혀야 함: 쿨타임 종료 시각이 바뀌지 않음
        pg.wait_for_timeout(500)
        cast(pg, "1221")
        pg.wait_for_timeout(250)
        end2 = cd_end(pg, "whiteFlag")
        res.check("마법 백기(1221): 쿨타임 중 재시전 차단 (쿨타임 종료 시각 불변)",
                  end2 is not None and end2 == end1, f"before={end1} after={end2}")

        # M3. 지속 6초 (게임 시계): 버프가 붙은 시점부터 사라질 때까지
        # 기준점은 M1 에서 시전 직전에 잰 게임 시계(s_pre). 버프는 그 직후 붙는다.
        ok_end = wait_for(pg, "() => ![...window.Rune.scene().player.c.buffs.map.keys()].includes('whiteFlag')", timeout_s=60, step_ms=100)
        dur = sim_now(pg) - s_pre
        res.check("마법 백기(1221): 지속 6초 (게임 시계 기준, 허용 5600~6700ms) 뒤 소멸",
                  ok_end and 5600 <= dur <= 6700, f"observed={dur:.0f}ms")
    finally:
        ctx.close()

    # M4. 잘못된 조합 1223 은 백기가 아님: 백기 버프도, 백기 쿨타임도 생기지 않아야 함
    ctx, pg = fresh_training(b, url)
    try:
        cast(pg, "1223")
        pg.wait_for_timeout(300)
        res.check("마법 잘못된 조합(1223): 백기 버프 없음", "whiteFlag" not in buff_ids(pg), f"buffs={buff_ids(pg)}")
        res.check("마법 잘못된 조합(1223): 백기 쿨타임 없음", cd_end(pg, "whiteFlag") is None,
                  f"cooldown={cd_end(pg, 'whiteFlag')}")
    finally:
        ctx.close()

    # M5. 암석 투척 1111 (마나 15, 쿨 0): 시전 시 마나 소모
    ctx, pg = fresh_training(b, url)
    try:
        m_before = mana(pg)
        cast(pg, "1111")
        pg.wait_for_timeout(250)
        drop = m_before - mana(pg)
        res.check("마법 암석 투척(1111): 마나 소모 15 (재생 보정 ±2)", 13.0 <= drop <= 17.0, f"drop={drop:.2f}")
    finally:
        ctx.close()


def fullscreen_tests(b, url, res):
    """전체화면 요청은 사용자 입력(탭) 안에서만 일어나야 한다. 모바일 에뮬레이션에서는 탭 뒤 전체화면이 되고,
    마우스만 있는 데스크톱에서는 클릭해도 전체화면을 요청하지 않아야 한다."""
    ctx = b.new_context(viewport={"width": 844, "height": 390}, is_mobile=True, has_touch=True)
    pg = ctx.new_page()
    pg.goto(url, wait_until="load")
    pg.wait_for_timeout(1500)
    coarse = pg.evaluate("() => matchMedia('(pointer: coarse)').matches")
    res.check("전체화면: 모바일 에뮬레이션은 coarse 포인터", coarse)
    pg.touchscreen.tap(420, 200)
    pg.wait_for_timeout(800)
    res.check("전체화면: 모바일에서 첫 탭 뒤 전체화면", pg.evaluate("() => !!document.fullscreenElement"))
    ctx.close()
    ctx = b.new_context(viewport={"width": 1280, "height": 720})
    pg = ctx.new_page()
    pg.goto(url, wait_until="load")
    pg.wait_for_timeout(1500)
    pg.mouse.click(600, 300)
    pg.wait_for_timeout(500)
    res.check("전체화면: 데스크톱 마우스 클릭에서는 전체화면 요청 안 함",
              not pg.evaluate("() => !!document.fullscreenElement"))
    ctx.close()


def hud_log_tests(b, url, res):
    """상단 가운데 기록은 훈련장에서만 보여야 하고, 연습 모드와 결투에서는 보이지 않아야 한다."""
    def log_lines(pg):
        return pg.evaluate("() => [...document.querySelectorAll('.hud-top .log .line')].map((e) => e.textContent)")

    ctx = b.new_context(viewport={"width": 1280, "height": 720})
    pg = ctx.new_page()
    pg.goto(url, wait_until="load")
    pg.wait_for_timeout(1500)
    pg.evaluate("() => document.querySelector('.sm-item[data-key=\"training\"]').click()")
    scene_ready(pg)
    pg.evaluate("() => window.Rune.scene().hud.log('훈련장 기록 probe')")
    res.check("기록: 훈련장에서는 상단 기록이 보임", "훈련장 기록 probe" in log_lines(pg), str(log_lines(pg))[:80])
    ctx.close()

    ctx = b.new_context(viewport={"width": 1280, "height": 720})
    pg = ctx.new_page()
    pg.goto(url, wait_until="load")
    pg.wait_for_timeout(1500)
    pg.evaluate("() => document.querySelector('.sm-item[data-key=\"single\"]').click()")
    pg.wait_for_selector(".duel-ai", state="visible", timeout=10000)
    pg.evaluate("() => document.querySelector('.duel-ai[data-lv=\"easy\"]').click()")
    scene_ready(pg)
    pg.wait_for_timeout(800)
    pg.evaluate("() => window.Rune.scene().hud.log('연습 기록 probe')")
    res.check("기록: 연습 모드에서는 상단 기록이 보이지 않음", "연습 기록 probe" not in log_lines(pg), str(log_lines(pg))[:80])
    ctx.close()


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

        # 5. 리스너 누수 검사: 훈련장을 5번 들어갔다 나올 때 게임이 붙인 window 리스너 수가 그대로인지
        cdp = ctx.new_cdp_session(pg)
        loop_errors_before = len(errors)
        base = game_listener_count(cdp, "window")
        for _ in range(5):
            pg.click('.sm-item[data-key="training"]')
            scene_ready(pg)
            exit_to_menu(pg)
        after = game_listener_count(cdp, "window")
        delta = None if base is None or after is None else after - base
        res.check("훈련장 5회 왕복 뒤 게임 window 리스너 증가 없음 (수정 전 +15)", delta == 0,
                  f"before={base} after={after} delta={delta}")
        res.check("훈련장 5회 왕복 뒤 예외 없음", len(errors) == loop_errors_before,
                  "; ".join(errors[loop_errors_before:][:2]))

        # 7. 마법 검사 (마법마다 새 페이지에서 시작해 상태가 섞이지 않게 함)
        magic_errors_before = len(errors)
        magic_tests(b, url, res)
        res.check("마법 검사 동안 페이지 예외 없음", len(errors) == magic_errors_before,
                  "; ".join(errors[magic_errors_before:][:2]))

        # 8. 전체화면: 모바일(터치) 화면을 탭하면 전체화면, 데스크톱 마우스 클릭에서는 요청하지 않음
        fullscreen_tests(b, url, res)

        # 9. 상단 기록: 연습 모드에서만 보임
        hud_log_tests(b, url, res)

        b.close()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


WS_RECORD_JS = """
(() => {
  const Orig = window.WebSocket;
  window.__wsIn = [];
  function Recorded(url, protocols) {
    const ws = protocols === undefined ? new Orig(url) : new Orig(url, protocols);
    ws.addEventListener('message', (ev) => { try { window.__wsIn.push(JSON.parse(ev.data)); } catch (e) {} });
    return ws;
  }
  Recorded.prototype = Orig.prototype;
  Recorded.CONNECTING = 0; Recorded.OPEN = 1; Recorded.CLOSING = 2; Recorded.CLOSED = 3;
  window.WebSocket = Recorded;
})();
"""


def received(pg, t=None):
    return pg.evaluate("(t) => window.__wsIn.filter(m => !t || m.t === t)", t)


def exchange_tests(pages, res):
    """A(첫 번째 화면)의 움직임·시전이 B(두 번째 화면)에게 전달되는지 본다."""
    a, b_ = pages
    a.wait_for_timeout(3500)  # 카운트다운이 끝나 라운드가 열릴 때까지 기다림
    a.focus("body")
    # 1) 위치 전달: A가 오른쪽으로 움직이면 B가 받는 A의 st.x 가 늘어난다
    n0 = len(received(b_, "st"))
    hold(a, "KeyD", 800)
    a.wait_for_timeout(300)
    xs = [m["x"] for m in received(b_, "st")[n0:]]
    span = (max(xs) - min(xs)) if xs else 0
    res.check("교환: A 이동이 B 화면의 A 위치에 반영 (st.x 변화 > 20)", len(xs) > 0 and span > 20,
              f"st 수신 {len(xs)}개, x 범위 {span:.0f}")

    # 2) 시전 전달: A가 백기(1221)를 쓰면 B가 cast(s=whiteFlag)를 받고, B 화면의 A 마나가 줄어든다
    mp_before = [m["mp"] for m in received(b_, "st")][-1:] or [None]
    cast(a, "1221")
    a.wait_for_timeout(600)
    casts = [m for m in received(b_, "cast") if m.get("s") == "whiteFlag"]
    res.check("교환: A 백기 시전이 B에게 cast 로 전달", len(casts) > 0, f"cast 수신 {len(casts)}개")
    # B 화면이 받은 A 의 마나(st.mp)는 시전 뒤 내려가야 하고, 지금 A 본인의 실제 마나와 맞아야 한다
    st_after = [m["mp"] for m in received(b_, "st")[-40:]]
    mp_low = min(st_after) if st_after else None
    a_mana = a.evaluate("() => window.Rune.scene().player.c.mana")
    mp_now = st_after[-1] if st_after else None
    ok_drop = mp_before[0] is not None and mp_low is not None and mp_low <= mp_before[0] - 4
    res.check("교환: B 화면의 A 마나 표시가 시전 후 내려감 (st.mp 최저 기준)", ok_drop,
              f"시전 전 {mp_before[0]}, 시전 후 최저 {mp_low}")
    res.check("교환: B 화면의 A 마나 표시가 A 본인 마나와 일치 (±4)",
              mp_now is not None and abs(mp_now - a_mana) <= 4, f"B가 본 값 {mp_now}, A 실제 {a_mana:.1f}")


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
                ctx.add_init_script(WS_RECORD_JS)
                pg = ctx.new_page()
                pg.goto(base, wait_until="load", timeout=60000)
                pg.wait_for_timeout(1500)
                if not pages:
                    cdp_a = ctx.new_cdp_session(pg)
                    # 첫 입력이 들어오면 오디오 잠금 해제용 window 리스너(unlock)가 스스로 떼어진다. 그 뒤에 기준값을 잡는다.
                    pg.keyboard.press("Control")
                    pg.wait_for_timeout(200)
                    base_win = game_listener_count(cdp_a, "window")
                pg.click('.sm-item[data-key="multi"]')
                pg.wait_for_selector(".duel-code", state="visible", timeout=10000)
                pg.evaluate("() => { window.__matchStart = 0; window.__onMatchStart = () => window.__matchStart++; window.addEventListener('rune:match-start', window.__onMatchStart); }")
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
                if both_scene:
                    exchange_tests(pages, res)
                    pages[0].evaluate("() => window.Rune.scene().hud.log('결투 기록 probe')")
                    res.check("기록: 결투에서는 상단 기록이 보이지 않음",
                              "결투 기록 probe" not in pages[0].evaluate("() => [...document.querySelectorAll('.hud-top .log .line')].map((e) => e.textContent)"))
                    # 결투를 나간 뒤 A 화면의 게임 window 리스너가 입장 전 수준으로 돌아오는지 (PvP 리스너 누수 검사)
                    exit_ok = exit_to_menu(pages[0])
                    pages[0].wait_for_timeout(500)
                    pages[0].evaluate("() => window.removeEventListener('rune:match-start', window.__onMatchStart)")
                    after_win = game_listener_count(cdp_a, "window")
                    res.check("멀티: 결투 나간 뒤 게임 window 리스너가 입장 전 수준으로 돌아옴",
                              exit_ok and after_win == base_win,
                              f"before={base_win} after={after_win} menu={exit_ok}")
                    # 같은 페이지에서 결투 재입장: 나간 뒤 입력칸이 열리고, 새 코드로 대기 상태까지 들어가야 함
                    pages[0].evaluate("() => document.querySelector('.sm-item[data-key=\"multi\"]').click()")
                    pages[0].wait_for_timeout(800)
                    reopen_ok = pages[0].evaluate("() => !document.querySelector('.duel-code').disabled && !document.querySelector('.duel-go').disabled")
                    res.check("멀티: 결투 나간 뒤 입력칸이 다시 열림", reopen_ok)
                    pages[0].evaluate(f"() => {{ document.querySelector('.duel-code').value = '{code}-again'; document.querySelector('.duel-go').click(); }}")
                    pages[0].wait_for_timeout(1500)
                    msg = pages[0].evaluate("() => document.querySelector('.duel-msg').textContent")
                    res.check("멀티: 나간 뒤 새 코드로 재입장 (상대 대기 상태)",
                              "기다리는 중" in msg and f"{code}-again" in msg, msg[:60])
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
