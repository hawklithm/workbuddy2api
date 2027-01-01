"""Offline browser regression for the real admin page and sandboxed reward iframe."""
from pathlib import Path
import time

import pytest


def test_reward_dialog_in_chrome():
    sync = pytest.importorskip('playwright.sync_api')
    html = (Path(__file__).parent / 'src/codebuddy_proxy/admin.html').read_text('utf8')
    origin = 'http://127.0.0.1:8787'
    calls = []
    errors = []
    mode = 'error'

    def serve(route):
        req = route.request
        if req.url == origin + '/admin':
            return route.fulfill(content_type='text/html', body=html)
        if req.url == 'https://static.geetest.com/v4/gt4.js':
            script = """
                window.initGeetest4 = (config, init) => {
                    const widget = {
                        onError(fn) {}, onClose(fn) {},
                        onSuccess(fn) {this.success=fn},
                        onReady(fn) {fn()},
                        showCaptcha() {
                            const btn=document.createElement('button');
                            btn.textContent='manual test';
                            btn.onclick=()=>{this.success();this.success()};
                            document.body.append(btn);
                        },
                        getValidate() {return {lot_number:'l',captcha_output:'c',pass_token:'p',gen_time:1}}
                    };
                    init(widget);
                };
            """
            if mode == 'error':
                script = 'window.initGeetest4 = () => {throw new Error("test failure")};'
            if mode == 'timeout':
                script = 'window.initGeetest4 = () => {};'
            return route.fulfill(content_type='application/javascript', body=script)
        if req.url == 'https://static.geevisit.com/v4/test.js':
            return route.fulfill(content_type='application/javascript', body="document.body.dataset.loaded='ok'")
        if not req.url.startswith(origin + '/admin/api/'):
            return route.abort()
        if req.url.endswith('/loomy/accounts'):
            return route.fulfill(json={'accounts':[{'id':'a','uid':'u','phone':'masked'}]})
        if req.url.endswith('/a/checkin'):
            return route.fulfill(json={'status':'verification_required'})
        if req.url.endswith('/a/reward-verification'):
            calls.append(req.method)
            if req.method == 'POST':
                assert req.headers['x-account-manager'] == '1'
                assert req.post_data_json['gen_time'] == '1'
                return route.fulfill(json={'status':'claimed','message':'签到成功'})
            if mode == 'empty':
                return route.fulfill(json={'status':'empty'})
            return route.fulfill(json={'status':'pending','captcha_id':'test','expires_at':int(time.time()*1000)+120000})
        return route.fulfill(json={'accounts':[]})

    with sync.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(channel='chrome', headless=True)
        except sync.Error as exc:
            if 'not found' in str(exc):
                pytest.skip('Chrome is not installed')
            raise
        page = browser.new_page()
        page.set_default_timeout(5000)
        page.route('**/*', serve)
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.add_init_script('const delay=window.setTimeout;window.setTimeout=(fn,ms,...a)=>delay(fn,ms===15000?650:ms,...a)')
        page.goto(origin + '/admin')
        cards = page.locator('#loomy-list')
        checkin = cards.get_by_text('签到', exact=True)
        resume = cards.get_by_text('完成安全验证', exact=True)
        retry = page.locator('#loomy-reward-retry')
        close = page.locator('#loomy-reward-close')
        checkin.click()
        page.get_by_text('验证组件加载失败', exact=False).first.wait_for()
        close.click()
        mode = 'timeout'
        resume.click()
        page.locator('#loomy-reward-status').get_by_text('验证加载超时', exact=False).wait_for()
        mode = 'empty'
        retry.click()
        resume.wait_for(state='detached')
        cards.get_by_text('验证已失效', exact=False).wait_for()
        mode = 'ready'
        checkin.click()
        frame = page.frame_locator('#loomy-reward-frame')
        frame.get_by_text('manual test').wait_for()
        frame.locator('body').evaluate('''body => {
            const script=document.createElement('script');
            script.src='https://static.geevisit.com/v4/test.js';
            document.head.append(script);
        }''')
        frame.locator('body[data-loaded="ok"]').wait_for()
        page.evaluate("window.postMessage({type:'success',nonce:'wrong'},'*')")
        close.click()
        resume.click()
        frame.get_by_text('manual test').click()
        cards.get_by_text('签到成功', exact=True).wait_for()
        assert calls == ['GET'] * 5 + ['POST']
        assert not errors, errors
        browser.close()
