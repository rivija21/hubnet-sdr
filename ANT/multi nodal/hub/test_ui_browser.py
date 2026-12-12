#!/usr/bin/env python3
"""r7.1/r7.2 browser test: three live nodes (offline demo), three Chromium pages.

    python3 test_ui_browser.py [--shots DIR]

Needs Python Playwright and Chromium (skipped otherwise). Drives the real
UI: modulation shown per link (r7.2), group chat, reply, reaction, typing,
seen receipts, image downscaling,
a voice note through a fake microphone, and a whole game of Snakes &
Ladders, then checks the layout at phone width. Screenshots go to --shots.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FAILURES = []
BASE = 8711


def check(label, cond, detail=''):
    print('  [%s] %s%s' % ('PASS' if cond else 'FAIL', label,
                           (' - ' + detail) if detail else ''), flush=True)
    if not cond:
        FAILURES.append(label)


def png(path, w=2400, h=1600):
    """A big noisy PNG (incompressible) written with the standard library."""
    import struct
    import zlib
    rows = []
    rnd = os.urandom(w * 3 * 64)
    for y in range(h):
        off = (y * 7919) % (len(rnd) - w * 3)
        rows.append(b'\x00' + rnd[off:off + w * 3])
    raw = zlib.compress(b''.join(rows), 6)

    def chunk(t, d):
        return (struct.pack('!I', len(d)) + t + d
                + struct.pack('!I', zlib.crc32(t + d) & 0xFFFFFFFF))
    with open(path, 'wb') as fh:
        fh.write(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack(
            '!IIBBBBB', w, h, 8, 2, 0, 0, 0)) + chunk(b'IDAT', raw)
            + chunk(b'IEND', b''))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--shots', default=os.path.join(HERE, 'ui_shots'))
    args = ap.parse_args()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print('Python Playwright is not installed - skipped')
        return 0
    os.makedirs(args.shots, exist_ok=True)
    root = tempfile.mkdtemp(prefix='r71ui_')
    demo = subprocess.Popen(
        [sys.executable, '-u', os.path.join(HERE, 'bpsk_offline_demo.py'),
         '--nodes', '3', '--loss', '0.0', '--port', str(BASE),
         '--store', os.path.join(root, 'store')],
        stdout=open(os.path.join(root, 'demo.log'), 'w'),
        stderr=subprocess.STDOUT, cwd=root)
    errors = []
    t_start = time.time()
    try:
        with sync_playwright() as pw:
            exe = '/opt/pw-browsers/chromium'
            kw = {'executable_path': exe} if os.path.exists(exe) else {}
            browser = pw.chromium.launch(args=[
                '--use-fake-device-for-media-stream',
                '--use-fake-ui-for-media-stream',
                '--autoplay-policy=no-user-gesture-required'], **kw)
            pages = []
            for i in range(3):
                ctx = browser.new_context(viewport={'width': 1440, 'height': 900},
                                          permissions=['microphone'])
                pg = ctx.new_page()
                pg.on('console', lambda m, i=i: errors.append(
                    (i + 1, m.text)) if m.type == 'error' else None)
                pg.on('pageerror', lambda e, i=i: errors.append((i + 1, str(e))))
                pages.append(pg)
            time.sleep(1.5)
            for i, pg in enumerate(pages):
                pg.goto('http://127.0.0.1:%d/' % (BASE + i))
            p1, p2, p3 = pages
            print('\n--- three nodes up, group keys')
            for i, pg in enumerate(pages):
                pg.wait_for_function(
                    "() => { const r = document.querySelector('.prow.grp');"
                    " return r && /keyed 2\\/2/.test(r.textContent); }",
                    timeout=60000)
            check('every page shows Everyone, keyed 2/2 (%.0f s)'
                  % (time.time() - t_start), True)

            print('\n--- r7.2 modulation in the MAC panel')
            for pg in pages:
                pg.wait_for_function(
                    "() => { const e = document.getElementById('mLink');"
                    " return e && /QPSK/.test(e.textContent); }",
                    timeout=30000)
            txt = [pg.evaluate("() => document.getElementById('mLink')"
                               ".textContent") for pg in pages]
            check('every page shows pi/4-DQPSK (%s)' % txt,
                  all('QPSK' in t and 'BPSK' not in t for t in txt))
            badges = max(pg.evaluate("() => document.querySelectorAll("
                                     "'#mMembers .mod.q').length")
                         for pg in pages)
            check('the hub lists both members Q up and Q down (%d badges)'
                  % badges, badges == 4)

            print('\n--- group chat, reply, reaction, typing, seen')
            p1.click('.prow.grp')
            p1.fill('#input', 'hello everyone from the bench')
            p1.keyboard.press('Enter')
            for pg in (p2, p3):
                pg.wait_for_selector("text=hello everyone from the bench",
                                     timeout=15000)
            check('a group message reaches both other pages', True)
            row = p2.locator('.row.in', has_text='hello everyone from the bench').first
            row.hover()
            row.locator('.act[data-act=reply]').click()
            check('reply bar opens', p2.is_visible('#replyBar.show'))
            p2.fill('#input', 'replying to that')
            p2.keyboard.press('Enter')
            p1.wait_for_selector('.row.in .quote', timeout=15000)
            q = p1.locator('.row.in .quote').first.text_content()
            check('the reply shows a quote of the original on page 1',
                  'hello everyone' in q, q)
            row3 = p3.locator('.row.in', has_text='hello everyone from the bench').first
            row3.hover()
            row3.locator('.act[data-act=react]').click()
            p3.click('.picker.show button >> nth=0')
            p1.wait_for_selector('.row.out .rxn', timeout=15000)
            chip = p1.locator('.row.out .rxn').first.text_content()
            check('a reaction from page 3 shows on page 1', '1' in chip, chip)
            p1.locator('.row.out .rxn').first.click()
            p1.wait_for_function(
                "() => { const c = document.querySelector('.row.out .rxn');"
                " return c && c.classList.contains('mine') && /2/.test(c.textContent); }",
                timeout=15000)
            check('adding my own reaction makes it 2, highlighted', True)
            # Typing is best effort (one unreliable frame every 3 s while
            # typing, no retransmission), so type like a person: for a while.
            p2.bring_to_front()
            p2.click('#input')
            seen_typing = False
            for word in ('typing ', 'something ', 'longer ', 'than one ', 'frame'):
                p2.keyboard.type(word, delay=60)
                if p1.is_visible('#typingLine.show'):
                    seen_typing = True
                    break
                time.sleep(2.2)
            p1.bring_to_front()
            if not seen_typing:
                p1.wait_for_selector('#typingLine.show', timeout=8000)
            check('page 1 sees "is typing"',
                  'typing' in p1.text_content('#typingLine'),
                  p1.text_content('#typingLine'))
            p2.fill('#input', '')
            for pg in (p2, p3):
                pg.bring_to_front()
                pg.click('.prow.grp')
                time.sleep(1.2)
            p1.bring_to_front()
            p1.wait_for_function(
                "() => [...document.querySelectorAll('.row.out .rcpt')]"
                ".some(e => /2\\/2 seen/.test(e.textContent))", timeout=20000)
            check('page 1 shows its message delivered and seen 2/2', True)
            p1.screenshot(path=os.path.join(args.shots, 'chat_group.png'))

            print('\n--- image downscaling and a voice note')
            big = os.path.join(root, 'big_photo.png')
            png(big)
            size = os.path.getsize(big)
            p1.set_input_files('#file', big)
            p2.wait_for_selector('.row.in .shot img', timeout=60000)
            name = p2.locator('.row.in .shot .fn').last.text_content()
            got = p2.locator('.row.in .shot .fs').last.text_content()
            check('a %.1f MB PNG arrives downscaled as %s (%s)'
                  % (size / 1e6, name, got), name.endswith(('.webp', '.jpg'))
                  and 'MB' not in got)
            p1.click('#mic')
            p1.wait_for_selector('#rec.show', timeout=5000)
            time.sleep(2.6)
            p1.click('#mic')
            p3.wait_for_selector('.row.in .voice audio', timeout=60000)
            meta = p3.locator('.row.in .voice .vmeta').last.text_content()
            check('a voice note recorded on page 1 plays on page 3', 'voice note'
                  in meta, meta)
            dur = p3.evaluate(
                "() => new Promise(r => { const a = [...document.querySelectorAll('.row.in .voice audio')].pop();"
                " a.addEventListener('loadedmetadata', () => r(a.duration), {once:true});"
                " a.load(); setTimeout(() => r(-1), 5000); })")
            # MediaRecorder WebM often has no duration in its header
            # (Infinity): loading the metadata at all is the check.
            check('the audio element loads it (duration %s)' % dur,
                  dur is not None and dur != -1)
            p3.screenshot(path=os.path.join(args.shots, 'chat_media.png'))

            print('\n--- Snakes & Ladders, a whole game')
            p1.click('#gameBtn')
            p1.wait_for_selector('.gameov.show', timeout=5000)
            p1.click('[data-act=new]')
            for pg in (p2, p3):
                pg.wait_for_function("() => { const g = window.BPSKGame.state().snap;"
                                     " return g && g.phase === 'lobby'; }",
                                     timeout=20000)
                pg.click('#gameBtn')
                pg.click('[data-act=join]')
            p1.wait_for_selector("text=Start with 3 players", timeout=20000)
            p1.screenshot(path=os.path.join(args.shots, 'game_lobby.png'))
            p1.click('[data-act=start]')
            p1.wait_for_function("() => { const g = window.BPSKGame.state().snap;"
                                 " return g && g.phase === 'play'; }",
                                 timeout=60000)
            check('the game started on page 1', True)
            for pg in (p2, p3):
                pg.click('#gClose')        # faster: no animation when closed
            shot_mid = False
            t0 = time.time()
            while time.time() - t0 < 600:
                st = p1.evaluate('window.BPSKGame.state()')
                snap = st['snap']
                if snap['phase'] == 'over':
                    break
                if not shot_mid and snap['t'] >= 14 and not st['busy']:
                    p1.screenshot(path=os.path.join(args.shots, 'game_play.png'))
                    shot_mid = True
                if snap['can_roll'] and not st['busy']:
                    btn = p1.locator('#gRoll')
                    if btn.is_enabled():
                        btn.click()
                for pg in (p2, p3):
                    s2 = pg.evaluate('window.BPSKGame.state().snap')
                    if s2 and s2['can_roll']:
                        pg.evaluate("fetch('/api/game', {method:'POST',"
                                    " headers:{'Content-Type':'application/json'},"
                                    " body: JSON.stringify({action:'roll'})})")
                time.sleep(0.35)
            p1.wait_for_function("() => !window.BPSKGame.state().busy", timeout=30000)
            time.sleep(1.0)
            finals = [pg.evaluate('window.BPSKGame.state().snap') for pg in pages]
            sig = [(f['phase'], f['t'], f['winner'],
                    tuple((p['addr'], p['pos']) for p in f['players']))
                   for f in finals]
            check('the game ended (%s won after %d rolls, %.0f s)'
                  % (finals[0]['winner_name'], finals[0]['t'], time.time() - t0),
                  finals[0]['phase'] == 'over')
            check('all three pages show the same final board', len(set(sig)) == 1,
                  str(sig))
            won = p1.text_content('.gstatus b')
            check('the winner banner is shown', 'won' in won, won)
            p1.screenshot(path=os.path.join(args.shots, 'game_over.png'))
            disp = p1.evaluate('window.BPSKGame.state().disp')
            pos = {str(p['addr']): p['pos'] for p in finals[0]['players']}
            check('the tokens on the board stand where the state says',
                  all(disp.get(k) == v for k, v in pos.items()), str(disp))

            print('\n--- phone width')
            p1.set_viewport_size({'width': 390, 'height': 844})
            time.sleep(0.6)
            wide = p1.evaluate('document.documentElement.scrollWidth')
            p1.screenshot(path=os.path.join(args.shots, 'game_phone.png'))
            check('game at 390 px: no horizontal scrolling (%d px)' % wide,
                  wide <= 390)
            p1.click('#gClose')
            time.sleep(0.3)
            wide = p1.evaluate('document.documentElement.scrollWidth')
            p1.screenshot(path=os.path.join(args.shots, 'chat_phone.png'))
            check('chat at 390 px: no horizontal scrolling (%d px)' % wide,
                  wide <= 390)
            browser.close()
    finally:
        demo.terminate()
        try:
            demo.wait(timeout=10)
        except subprocess.TimeoutExpired:
            demo.kill()
        shutil.rmtree(root, ignore_errors=True)
    real = [e for e in errors if 'favicon' not in e[1]]
    check('no JavaScript errors on any page', not real, str(real[:5]))
    print('\n%s' % ('all browser checks passed' if not FAILURES
                    else 'FAILED: %d check(s)' % len(FAILURES)))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
