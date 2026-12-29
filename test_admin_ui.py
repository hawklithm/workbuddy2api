"""Small browser-free checks for the packaged admin page's inline UI logic."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest


ADMIN_HTML = Path(__file__).parent / "src" / "codebuddy_proxy" / "admin.html"


class _InlineScriptParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_script = False
        self.scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script":
            self._in_script = True
            self.scripts.append("")

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self.scripts[-1] += data


class _TranslationManifestParser(HTMLParser):
    """Collect real translated static nodes for the browser-free DOM harness."""

    def __init__(self) -> None:
        super().__init__()
        self.nodes: list[dict[str, object]] = []
        self._stack: list[tuple[str, dict[str, object] | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: value or "" for key, value in attrs}
        translated = any(key.startswith("data-i18n") for key in attributes)
        node: dict[str, object] | None = None
        if translated:
            node = {"tag": tag, "attributes": attributes, "text": ""}
            self.nodes.append(node)
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self._stack.append((tag, node))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                break

    def handle_data(self, data: str) -> None:
        for _, node in self._stack:
            if node is not None:
                node["text"] = str(node["text"]) + data


def _inline_script() -> str:
    parser = _InlineScriptParser()
    parser.feed(ADMIN_HTML.read_text(encoding="utf-8"))
    assert parser.scripts, "admin page must have its self-contained controller script"
    return parser.scripts[-1]


_DOM_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const translationManifest = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));

class Element {
  constructor(tag = 'div', id = '') {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.children = [];
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
    this.className = '';
    this.textContent = '';
    this.value = '';
    this.lang = '';
    this.hidden = false;
    this.open = false;
    this.disabled = false;
    this.href = '';
    this.style = {};
    this.classList = { add: (name) => {
      const classes = new Set(this.className.split(/\s+/).filter(Boolean));
      classes.add(name);
      this.className = [...classes].join(' ');
    }};
  }
  append(...nodes) { for(const node of nodes){if(node&&typeof node==='object'){node.remove?.();node.parentNode=this;}this.children.push(node);} }
  prepend(node) { if(node&&typeof node==='object'){node.remove?.();node.parentNode=this;}this.children.unshift(node); }
  get options() { return this.children; }
  focus() {}
  replaceChildren(...nodes) { for(const node of this.children)if(node&&typeof node==='object')node.parentNode=null;this.children=[];this.append(...nodes); }
  remove() { if(this.parentNode){this.parentNode.children=this.parentNode.children.filter(n=>n!==this);this.parentNode=null;} }
  showModal() { this.open = true; }
  close() { this.open = false; }
  addEventListener(name, fn) { (this.listeners[name] ||= []).push(fn); }
  async dispatch(name, event = {}) {
    for (const fn of this.listeners[name] || []) await fn({ target: this, preventDefault() {}, ...event });
  }
  getBoundingClientRect() { return {left:100,bottom:100,width:120,height:30}; }
  contains(node) { return walk(this).includes(node); }
  querySelector(selector) {
    return selector === 'span' ? this.children.find((child) => child.tagName === 'SPAN') || null : null;
  }
  querySelectorAll(selector) { return walk(this).slice(1).filter((node) => matchesSelector(node, selector)); }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
    if (name.startsWith('data-')) this.dataset[name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = String(value);
    if (name === 'lang') this.lang = String(value);
    if (name === 'id') this.id = String(value);
  }
  getAttribute(name) { return this.attributes[name] ?? null; }
  hasAttribute(name) { return Object.hasOwn(this.attributes, name); }
  removeAttribute(name) { delete this.attributes[name]; }
}

function makeTimers() {
  let nextId = 0;
  const timeouts = new Map();
  const intervals = new Map();
  return {
    timeouts,
    intervals,
    setTimeout(fn, delay) { const id = ++nextId; timeouts.set(id, { fn, delay }); return id; },
    clearTimeout(id) { timeouts.delete(id); },
    setInterval(fn, delay) { const id = ++nextId; intervals.set(id, { fn, delay }); return id; },
    clearInterval(id) { intervals.delete(id); },
  };
}

function makePageElements() {
  const ids = [
    'notice', 'account-list', 'refresh-button', 'associate-button', 'login-progress',
    'progress-title', 'progress-copy', 'progress-spinner', 'cancel-button',
    'retry-button', 'manual-auth-link', 'auto-switch-toggle', 'settings-status',
    'auto-checkin-toggle', 'checkin-settings-status', 'travel-auto', 'travel-message', 'sync-status', 'language-select',
    'trae-list', 'trae-message', 'trae-login-status', 'trae-login-link', 'trae-cancel',
    'trae-auto', 'trae-add', 'qoder-add', 'qoder-global-add', 'qoder-list', 'qoder-login-status', 'qoder-login-link', 'qoder-cancel', 'loomy-list', 'loomy-login', 'loomy-close', 'loomy-status', 'loomy-verification', 'loomy-phone', 'loomy-code', 'loomy-add', 'loomy-send', 'loomy-submit', 'loomy-reward-dialog', 'loomy-reward-close', 'loomy-reward-status', 'loomy-reward-frame', 'dumate-add', 'dumate-list', 'dumate-login', 'dumate-profile', 'dumate-status', 'dumate-submit', 'dumate-close',     'dumate-web-start', 'dumate-web-cancel', 'codearts-add', 'codearts-list', 'codearts-login', 'codearts-profile', 'codearts-station', 'codearts-status', 'codearts-submit', 'codearts-close', 'codearts-oauth-start', 'codearts-oauth-link', 'codearts-oauth-cancel', 'add-account-button', 'add-account-dialog', 'add-dialog-close', 'add-workbuddy-global',
    'accounts-tab', 'routing-tab', 'accounts-panel', 'routing-panel', 'routing-refresh', 'routing-status', 'routing-list', 'routing-default-account', 'routing-default-trae',
    'switch-order-popover', 'switch-order-title', 'switch-order-close', 'switch-order-list', 'switch-order-status', 'switch-order-save', 'switch-order-reset',
    'mapping-open', 'mapping-dialog', 'mapping-close', 'mapping-scope', 'mapping-upstream', 'mapping-name', 'mapping-save', 'mapping-status', 'mapping-list',
    'zero-balance-open', 'zero-balance-dialog', 'zero-balance-close', 'zero-balance-scope', 'zero-balance-upstream', 'zero-balance-save', 'zero-balance-status', 'zero-balance-list',
    'cooldown-dialog','cooldown-title','cooldown-close','cooldown-refresh','cooldown-status','cooldown-catalog','cooldown-list',
    'policy-open','policy-dialog','policy-close','policy-reload','policy-add','policy-delete','policy-defaults','policy-status','policy-select','policy-fields',
    'policy-id','policy-provider','policy-http','policy-code','policy-type','policy-kind','policy-enabled','policy-balance','policy-retry','policy-respect','policy-interval','policy-max-retries','policy-budget','policy-action','policy-save','policy-preview',
    'policy-test-provider','policy-test-http','policy-test-code','policy-test-type','policy-test-message','policy-test-after','policy-preview-result',
    'overview-tab', 'overview-panel', 'overview-status', 'overview-account-count', 'overview-request-count', 'overview-waiting-count', 'overview-input-count', 'overview-output-count', 'overview-excluded', 'overview-speed', 'overview-source',
    'overview-live-tab', 'overview-live-panel', 'overview-history-tab', 'overview-history-panel',
    'history-provider', 'history-source', 'history-start', 'history-end', 'history-refresh', 'history-status', 'history-coverage',
    'history-input', 'history-output', 'history-cache', 'history-total', 'history-empty', 'history-chart', 'history-records', 'history-accounts', 'history-models', 'history-sources','history-merge-note','history-cache-status',
    'overview-chart', 'overview-chart-grid', 'overview-chart-axis', 'overview-chart-path', 'overview-chart-input', 'overview-chart-max', 'overview-chart-input-max', 'overview-chart-input-zero', 'overview-chart-start', 'overview-chart-end', 'overview-accounts'
  ];
  const elements = Object.fromEntries(ids.map((id) => [id, new Element(
    id === 'associate-button' ? 'button' : id === 'language-select' ? 'select' : 'div', id
  )]));
  const label = new Element('span');
  label.textContent = '关联所选区域';
  elements['associate-button'].append(label);
  elements['add-account-dialog'].hidden = true;
  elements['loomy-login'].hidden = true;
  elements['dumate-login'].hidden = true;
  elements['codearts-login'].hidden = true;
  elements['switch-order-popover'].hidden = true;
  return elements;
}

function makeStaticNodes(elements = {}) {
  return translationManifest.map((row) => {
    const element = row.attributes && row.attributes.id && elements[row.attributes.id]
      ? elements[row.attributes.id]
      : new Element(row.tag);
    for (const [name, value] of Object.entries(row.attributes || {})) element.setAttribute(name, value);
    if (!row.attributes || !row.attributes.id || !elements[row.attributes.id]) element.textContent = row.text || '';
    return element;
  });
}

function matchesSelector(node, selector) {
  if (!node || typeof node.hasAttribute !== 'function') return false;
  return selector.split(',').some((part) => {
    const attributeChecks = [...part.matchAll(/\[([^\]=]+)(?:=["']([^"']*)["'])?\]/g)];
    if (!attributeChecks.length) return false;
    return attributeChecks.every((match) => {
      const name = match[1].trim();
      const expected = match[2];
      return node.hasAttribute(name) && (expected === undefined || node.getAttribute(name) === expected);
    });
  });
}

function makeDocument(elements, staticNodes = []) {
  const regions = ['domestic', 'global'].map((backend) => {
    const button = new Element('button');
    button.dataset.backend = backend;
    button.setAttribute('data-backend', backend);
    return button;
  });
  const listeners = {};
  const documentElement = new Element('html');
  documentElement.lang = 'zh-CN';
  const allElements = () => [...new Set([
    ...Object.values(elements).flatMap(walk),
    ...regions,
    ...staticNodes,
    documentElement,
  ])];
  return {
    regions,
    staticNodes,
    documentElement,
    title: 'CodeBuddy 账号管理',
    visibilityState: 'visible',
    getElementById: (id) => elements[id] || null,
    querySelectorAll: (selector) => allElements().filter((node) => matchesSelector(node, selector)),
    createElement: (tag) => new Element(tag),
    createElementNS: (_, tag) => new Element(tag),
    addEventListener(name, fn) { (listeners[name] ||= []).push(fn); },
    async dispatch(name, event = {}) { for (const fn of listeners[name] || []) await fn(event); },
  };
}

function makeStorage(initial = {}, { getThrows = false, setThrows = false } = {}) {
  const values = new Map(Object.entries(initial));
  return {
    values,
    getItem(key) {
      if (getThrows) throw new Error('storage read unavailable');
      return values.has(key) ? values.get(key) : null;
    },
    setItem(key, value) {
      if (setThrows) throw new Error('storage write unavailable');
      values.set(key, String(value));
    },
  };
}

function makeWindow(timers, now = () => Date.now(), options = {}) {
  const popup = {
    closed: false,
    opener: null,
    location: { href: '' },
    document: { title: '', body: { textContent: '', style: { cssText: '' } } },
    close() { this.closed = true; },
  };
  const localStorage = Object.hasOwn(options, 'localStorage') ? options.localStorage : makeStorage();
  const navigator = Object.hasOwn(options, 'navigator')
    ? options.navigator
    : { language: 'zh-CN', languages: ['zh-CN'] };
  return {
    popup,
    localStorage,
    navigator,
    window: {
      location: { href: 'http://127.0.0.1:8765/admin' },
      addEventListener() {},
      confirm: () => true,
      open: () => popup,
      setTimeout: timers.setTimeout,
      clearTimeout: timers.clearTimeout,
      setInterval: timers.setInterval,
      clearInterval: timers.clearInterval,
      localStorage,
      navigator,
    },
  };
}

function walk(node) {
  return [node, ...(node.children || []).flatMap(walk)];
}

const accountFixture = (overrides = {}) => ({
  id: 'existing', backend: 'domestic', endpoint: 'https://example.test', uid: 'u1', nickname: '旧账号',
  model_cooldowns: [],
  checkin: { date: null, status: 'unchecked', checked: false, last_checked_at: null, last_checkin_at: null, next_checkin_at: null, error: null },
  ...overrides,
});
const settingsFixture = (autoSwitch = false, autoCheckin = false) => ({
  auto_switch_on_429: autoSwitch, auto_checkin_enabled: autoCheckin, default_cooldown_seconds: 60
});
const snapshotFixture = (accounts = [accountFixture()], autoSwitch = false, serverTime = Math.floor(Date.now() / 1000), autoCheckin = false) => {
  const date = new Date(serverTime * 1000 + 8 * 60 * 60 * 1000).toISOString().slice(0, 10);
  return {
    accounts: accounts.map((account) => ({ ...account, checkin: { ...account.checkin, date: account.checkin.date || date } })),
    active_account_id: 'existing', settings: settingsFixture(autoSwitch, autoCheckin), server_time: serverTime,
  };
};

function startPage(document, window, fetch, clock = Date) {
  const script = fs.readFileSync(process.argv[2], 'utf8');
  const DateType = typeof clock === 'function' ? clock : class TestDate extends Date { static now() { return clock.now(); } };
  const adaptedFetch = (url, options) => url.includes('/travel')
    ? (fetch.travel ? fetch.travel(url, options || {}) : Promise.resolve(jsonResponse({enabled: false})))
    : url.includes('/loomy/') ? (fetch.loomy ? fetch.loomy(url, options || {}) : Promise.resolve(jsonResponse({accounts: []})))
    : url.includes('/dumate/') ? (fetch.dumate ? fetch.dumate(url, options || {}) : Promise.resolve(jsonResponse({accounts: []})))
    : url.includes('/codearts/') ? (fetch.codearts ? fetch.codearts(url, options || {}) : Promise.resolve(jsonResponse({accounts: []})))
    : (url.includes('/qoder/') || url.includes('/qoder-global/'))
    ? (fetch.qoder ? fetch.qoder(url, options || {}) : Promise.resolve(jsonResponse({accounts: []})))
    : url.includes('/trae/')
    ? (fetch.trae ? fetch.trae(url, options || {}) : Promise.resolve(jsonResponse({accounts: [], auto_checkin_enabled: false})))
    : fetch(url, options);
  vm.runInNewContext(script, {
    document, window, fetch: adaptedFetch, Headers, URL, AbortController, Promise, Date: DateType, Error,
    localStorage: window.localStorage,
    navigator: window.navigator,
  });
}

async function flush() { await new Promise((resolve) => setImmediate(resolve)); }

async function verifyQoderProviderLabels() {
  const elements=makePageElements(),document=makeDocument(elements),{window}=makeWindow(makeTimers());
  const providers=['qoder-cn','qoder-global','loomy','trae','workbuddy-global','future-provider'];
  const rows=providers.map((provider,i)=>({provider,account_id:`id-${i}`,label:`account-${i}`,
    upstream_model:'m',status:'ready',can_attempt:true,cooling:false,probing:false,excluded:false,sources:[],
    requests:1,models:{m:1},started_at:100,last_output_at:100,usage_source:'upstream'}));
  async function fetch(url) {
    if(url.includes('/model-routing/cooldowns?'))return jsonResponse({model:'m',server_time:110,catalog_at:100,accounts:rows});
    if(url.endsWith('/model-routing'))return jsonResponse({models:{m:[]},routes:{}});
    if(url.endsWith('/overview'))return jsonResponse({pid:1,server_time:110,active_requests:6,active_accounts:6,excluded_nontext_parts:0,
      tokens:{input_tokens:0,output_tokens:0},usage_sources:{upstream:0,estimated:0,mixed:0},average_output_tps:null,series:[],accounts:rows});
    if(url.endsWith('/accounts'))return jsonResponse(snapshotFixture([]));
    if(url.endsWith('/settings'))return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  startPage(document,window,fetch);await flushMany();
  await elements['routing-tab'].dispatch('click');await flushMany();
  const button=walk(elements['routing-list']).find(n=>n.getAttribute('aria-label')==='m 账号冷却详情');
  await button.dispatch('click');await flushMany();
  const cooldown=walk(elements['cooldown-list']).map(n=>n.textContent);
  for(const label of ['Qoder CN · account-0','Qoder Global · account-1','Loomy · account-2','Trae CN · account-3',
    'WorkBuddy Global · account-4','future-provider · account-5']) assert.ok(cooldown.includes(label),label);
  await elements['cooldown-close'].dispatch('click');
  await elements['overview-tab'].dispatch('click');await flushMany();
  const overview=walk(elements['overview-accounts']).map(n=>n.textContent);
  for(const label of ['Qoder CN · id-0','Qoder Global · id-1','Loomy · id-2','Trae CN · id-3',
    'WorkBuddy Global · id-4','future-provider · id-5']) assert.ok(overview.includes(label),label);
}

async function verifyCooldownDetails() {
  const elements=makePageElements(),document=makeDocument(elements),timers=makeTimers(),{window}=makeWindow(timers);
  let fail=false,pending=null,late=false,calls=0,ready=false,cleared=null,quotaEmpty=false;
  const snapshot=model=>({model,server_time:1000,catalog_at:999,catalog_failed:0,accounts:[{
    provider:'loomy',account_id:'lm',label:'<img src=x onerror=alert(1)>',backend:'loomy',upstream_model:'vendor',status:quotaEmpty?'quota_exhausted':ready?'ready':'excluded',
    registered:true,can_attempt:ready&&!quotaEmpty,cooling:!ready,probing:false,excluded:!ready,exclusion_active:!ready,
    sources:[{source:'session',enabled:true,active:!ready,blocked_until:ready?999:1060,remaining_seconds:ready?0:60,failures:5,reason:'quota'}]
  }]});
  async function fetch(url,opts={}) {
    if(url.endsWith('/model-routing/cooldowns/clear-quota')) {
      cleared={body:JSON.parse(opts.body),marker:opts.headers.get('X-Account-Manager')}; ready=true;
      return jsonResponse({cleared:true});
    }
    if(url.includes('/model-routing/cooldowns?')) {
      calls++; assert.equal(opts.method,'GET');assert.equal(opts.headers.get('X-Account-Manager'),null);
      if(late){late=false;return new Promise(resolve=>pending=resolve);}
      if(fail)return jsonResponse({detail:'local state unavailable'},false,500);
      return jsonResponse(snapshot(url.includes('model=n')?'n':'m'));
    }
    if(url.endsWith('/model-routing'))return jsonResponse({models:{m:[],n:[]},routes:{}});
    if(url.endsWith('/accounts'))return jsonResponse(snapshotFixture([]));
    if(url.endsWith('/settings'))return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  startPage(document,window,fetch);await flushMany();await elements['routing-tab'].dispatch('click');await flushMany();
  const button=model=>walk(elements['routing-list']).find(n=>n.getAttribute('aria-label')===`${model} 账号冷却详情`);
  const polling=()=>[...timers.timeouts.entries()].filter(([,row])=>row.fn.name==='loadCooldowns');
  await button('m').dispatch('click');await flushMany();
  assert.equal(elements['cooldown-dialog'].open,true);assert.equal(calls,1);
  assert.match(walk(elements['cooldown-list']).map(n=>n.textContent).join(' '),/已排除/);
  assert.ok(walk(elements['cooldown-list']).some(n=>n.textContent.includes('<img src=x')),'account label must stay plain text');
  assert.equal(walk(elements['cooldown-list']).some(n=>n.tagName==='IMG'),false);
  await walk(elements['cooldown-list']).find(n=>n.textContent==='额度已补充，解除额度冷却').dispatch('click');await flushMany();
  assert.deepEqual(cleared,{body:{model:'m',provider:'loomy',account_id:'lm'},marker:'1'});
  assert.match(walk(elements['cooldown-list']).map(n=>n.textContent).join(' '),/历史记录（当前不生效）/);
  const history=walk(elements['cooldown-list']).find(n=>n.tagName==='DETAILS');
  assert.ok(history); assert.equal(history.open,false,'inactive cooldown history starts collapsed');
  assert.ok(walk(history).some(n=>n.textContent.includes('额度耗尽')),'historical reason remains available');
  history.open=true; await history.dispatch('toggle');
  ready=true;const [id,row]=polling()[0];timers.timeouts.delete(id);await row.fn();
  assert.match(walk(elements['cooldown-list']).map(n=>n.textContent).join(' '),/可尝试/);
  assert.equal(walk(elements['cooldown-list']).find(n=>n.tagName==='DETAILS').open,true,'refresh keeps history expanded');
  quotaEmpty=true; await elements['cooldown-refresh'].dispatch('click'); await flushMany();
  assert.ok(walk(elements['cooldown-list']).some(n=>n.textContent==='额度耗尽'));
  assert.ok(!walk(elements['cooldown-list']).some(n=>n.textContent==='可尝试'));
  assert.match(elements['cooldown-status'].textContent,/0 个可尝试/);
  quotaEmpty=false;
  fail=true;await elements['cooldown-refresh'].dispatch('click');
  assert.match(elements['cooldown-status'].textContent,/上次状态/);assert.equal(elements['cooldown-list'].children.length,1);
  fail=false;document.hidden=true;await document.dispatch('visibilitychange');assert.equal(polling().length,0);
  document.hidden=false;await document.dispatch('visibilitychange');await flushMany();assert.equal(polling().length,1);
  late=true;const oldRequest=elements['cooldown-refresh'].dispatch('click');await flushMany();
  await elements['cooldown-close'].dispatch('click');assert.equal(polling().length,0);
  await button('n').dispatch('click');await flushMany();pending(jsonResponse(snapshot('m')));await oldRequest;
  assert.match(elements['cooldown-title'].textContent,/^n ·/,'late response cannot replace a different model');
  elements['language-select'].value='en';await elements['language-select'].dispatch('change');
  assert.match(elements['cooldown-title'].textContent,/Account cooldowns/);
  await elements['cooldown-dialog'].dispatch('cancel');assert.equal(elements['cooldown-dialog'].open,false);assert.equal(polling().length,0);
}

async function verifyProviderPolicies() {
  const elements=makePageElements(), document=makeDocument(elements), {window}=makeWindow(makeTimers());
  const rule={id:'loomy-429',enabled:true,provider:'loomy',match:{http_status:429},kind:'rate_limit',check_balance:true,retry:{enabled:true,interval_seconds:1,max_retries:3,max_wait_seconds:10,respect_retry_after:true},on_exhausted:'return_error'};
  let stored={rules:[rule],revision:0}, conflict=false; const calls=[];
  async function fetch(url,options={}) {
    if(url.includes('/provider-error-policies')) {
      calls.push({url,options}); const body=options.body&&JSON.parse(options.body);
      if(options.method && options.method !== 'GET') assert.equal(options.headers.get('X-Account-Manager'),'1');
      if(url.endsWith('/preview')) return jsonResponse({rule_id:body.rules[0]?.id,business_kind:'rate_limit',basis:'custom_rule',normalized_status:429,transport_status:429,check_balance:true,retry:body.rules[0]?.retry,on_exhausted:'return_error',retry_after_seconds:2});
      if(options.method==='PUT') {
        if(conflict) return jsonResponse({detail:'策略已被其他操作修改'},false,409);
        stored={rules:body.rules,revision:body.revision+1}; return jsonResponse(JSON.parse(JSON.stringify(stored)));
      }
      return jsonResponse(JSON.parse(JSON.stringify({...stored,default_rules:[rule]})));
    }
    if(url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if(url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  startPage(document,window,fetch); await flush();
  await elements['policy-open'].dispatch('click'); await flush();
  assert.equal(elements['policy-dialog'].open,true); assert.equal(elements['policy-interval'].value,'1');
  assert.equal(elements['policy-balance'].checked,true);
  elements['policy-interval'].value='2'; await elements['policy-interval'].dispatch('input');
  elements['policy-test-http'].value='429'; elements['policy-test-provider'].value='loomy';
  await elements['policy-preview'].dispatch('click');
  assert.match(elements['policy-preview-result'].textContent,/每 2 秒/);
  assert.equal(stored.revision,0);
  await elements['policy-save'].dispatch('click');
  assert.equal(stored.rules[0].retry.interval_seconds,2); assert.equal(stored.revision,1);
  await elements['policy-add'].dispatch('click'); assert.equal(elements['policy-id'].value,'rule-1');
  await elements['policy-delete'].dispatch('click'); assert.equal(elements['policy-id'].value,'loomy-429');
  elements['policy-interval'].value='0'; await elements['policy-save'].dispatch('click');
  assert.match(elements['policy-status'].textContent,/数字范围/); assert.equal(stored.revision,1);
  elements['policy-interval'].value='3'; conflict=true; await elements['policy-save'].dispatch('click');
  assert.match(elements['policy-status'].textContent,/其他操作/); assert.equal(elements['policy-interval'].value,'3');
  await elements['policy-reload'].dispatch('click'); assert.equal(elements['policy-interval'].value,'2');
  await elements['policy-defaults'].dispatch('click'); assert.equal(elements['policy-interval'].value,'1');
  await elements['policy-delete'].dispatch('click'); conflict=false; await elements['policy-save'].dispatch('click');
  assert.deepEqual(stored.rules,[]); assert.equal(elements['policy-fields'].disabled,true);
  await elements['policy-close'].dispatch('click'); assert.equal(elements['policy-dialog'].open,false);
  assert.equal(calls.filter(c=>c.url.endsWith('/preview')).length,1);
}

async function verifyModelRoutingTab() {
  const elements = makePageElements(), document = makeDocument(elements), {window} = makeWindow(makeTimers());
  const writes = [];
  async function fetch(url, options = {}) {
    if (url.endsWith('/model-routing/assignment-account') && options.method === 'PUT') {
      writes.push(JSON.parse(options.body));
      assert.equal(options.headers.get('X-Account-Manager'), '1');
      return jsonResponse({assignment_exclusions:{shared:[{provider:'workbuddy',account_id:'wb'}]}});
    }
    if (url.endsWith('/model-routing/auto-assign') && options.method === 'PUT') {
      writes.push(JSON.parse(options.body));
      assert.equal(options.headers.get('X-Account-Manager'), '1');
      return jsonResponse({auto_assign:{shared:true}});
    }
    if (url.endsWith('/model-routing/auto-switch') && options.method === 'PUT') {
      writes.push(JSON.parse(options.body));
      assert.equal(options.headers.get('X-Account-Manager'), '1');
      return jsonResponse({auto_switch:{shared:true}});
    }
    if (url.endsWith('/model-routing') && options.method === 'PUT') {
      writes.push(JSON.parse(options.body));
      assert.equal(options.headers.get('X-Account-Manager'), '1');
      return jsonResponse({routes:{shared:writes[0].target}});
    }
    if (url.includes('/model-routing')) return jsonResponse({models:{shared:[
      {provider:'workbuddy',account_id:'wb',label:'WB user',backend:'domestic'},
      {provider:'trae',account_id:'tr',label:'Trae user',backend:'trae-cn'}]},routes:{},unavailable_sources:0});
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  let activeTrae = 'tr';
  fetch.trae = async (url, options = {}) => {
    if (url.endsWith('/accounts/tr2/activate')) {
      assert.equal(options.headers.get('X-Account-Manager'), '1');
      activeTrae = 'tr2'; return jsonResponse({active_account_id:'tr2'});
    }
    return jsonResponse({accounts:[{id:'tr',uid:'u1'}, {id:'tr2',uid:'u2'}],active_account_id:activeTrae,auto_checkin_enabled:false});
  };
  startPage(document, window, fetch);
  await flush(); await flush();
  await elements['routing-tab'].dispatch('click');
  await flush(); await flush();
  assert.equal(elements['accounts-panel'].hidden, true);
  assert.equal(elements['routing-panel'].hidden, false);
  assert.equal(elements['routing-default-trae'].value, 'tr');
  elements['routing-default-trae'].value = 'tr2';
  await elements['routing-default-trae'].dispatch('change');
  assert.equal(activeTrae, 'tr2');
  const select = walk(elements['routing-list']).find(node => node.tagName === 'SELECT');
  assert.ok(select);
  assert.equal(select.children.length, 3);
  select.value = JSON.stringify(['trae','tr']);
  await select.dispatch('change');
  assert.deepEqual(writes, [{model:'shared',target:{provider:'trae',account_id:'tr'}}]);
  const autoSwitch = walk(elements['routing-list']).find(node => node.tagName === 'INPUT' && node.type === 'checkbox');
  assert.ok(autoSwitch);
  assert.equal(autoSwitch.checked, false);
  autoSwitch.checked = true;
  await autoSwitch.dispatch('change');
  assert.deepEqual(writes[1], {model:'shared',enabled:true});
  assert.equal(walk(elements['routing-list']).find(node => node.tagName === 'INPUT' && node.type === 'checkbox').checked, true);
  const assign = walk(elements['routing-list']).filter(node => node.tagName === 'INPUT' && node.type === 'checkbox')[1];
  assert.equal(assign.checked, false);
  assign.checked = true;
  await assign.dispatch('change');
  assert.deepEqual(writes[2], {model:'shared',enabled:true});
  assert.equal(walk(elements['routing-list']).find(node => node.tagName === 'SELECT').disabled, true);
  const choose = walk(elements['routing-list']).find(node => node.textContent === '选择分配账号');
  assert.ok(choose);
  await choose.dispatch('click');
  let accountChecks = walk(elements['routing-list']).filter(node => node.tagName === 'INPUT' && node.type === 'checkbox').slice(2);
  assert.equal(accountChecks.length, 2);
  assert.ok(accountChecks.every(node => node.checked));
  assert.ok(!walk(elements['routing-list']).some(node => node.textContent.includes('Trae CN · u2')));
  accountChecks[0].checked = false;
  await accountChecks[0].dispatch('change');
  assert.deepEqual(writes[3], {model:'shared',provider:'workbuddy',account_id:'wb',enabled:false});
  accountChecks = walk(elements['routing-list']).filter(node => node.tagName === 'INPUT' && node.type === 'checkbox').slice(2);
  assert.equal(accountChecks[0].checked, false);
  assert.equal(accountChecks[1].checked, true);
}

async function verifyUnifiedAddDialog() {
  for (const [choice, expected] of [['associate-button', 'domestic'], ['add-workbuddy-global', 'global'], ['trae-add', 'trae']]) {
    const elements = makePageElements();
    const document = makeDocument(elements);
    const { window, popup } = makeWindow(makeTimers());
    const opened = [], writes = [];
    window.open = (...args) => { opened.push(args); return popup; };
    async function fetch(url, options = {}) {
      if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
      if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
      if (url.endsWith('/logins') && options.method === 'POST') {
        writes.push(JSON.parse(options.body));
        return jsonResponse({id:'job', status:'cancelled'});
      }
      return jsonResponse({});
    }
    fetch.trae = async (url, options) => {
      if (url.endsWith('/logins') && options.method === 'POST') {
        writes.push({provider:'trae'});
        return jsonResponse({id:'trae-job', status:'cancelled'});
      }
      if (url.endsWith('/logins/trae-job')) return jsonResponse({id:'trae-job', status:'cancelled'});
      return jsonResponse({accounts:[], auto_checkin_enabled:false});
    };
    startPage(document, window, fetch);
    await flush(); await flush();
    await elements['add-account-button'].dispatch('click');
    assert.equal(elements['add-account-dialog'].hidden, false);
    assert.equal(opened.length, 0, 'opening the chooser must not open a sign-in window');
    await elements[choice].dispatch('click');
    await flush(); await flush();
    assert.equal(elements['add-account-dialog'].hidden, true);
    assert.equal(opened.length, 1);
    assert.equal(expected === 'trae' ? writes[0].provider : writes[0].backend, expected);
  }
}

async function verifyTraeLoginFailureKeepsPopupVisible() {
  const elements = makePageElements(), document = makeDocument(elements);
  const { window, popup } = makeWindow(makeTimers());
  async function fetch(url) {
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  fetch.trae = async (url, options = {}) => {
    if (url.endsWith('/logins') && options.method === 'POST') return jsonResponse({id:'trae-job', status:'pending'});
    if (url.endsWith('/logins/trae-job')) return jsonResponse({id:'trae-job', status:'failed', error:'Trae 设备激活未确认'});
    return jsonResponse({accounts:[], auto_checkin_enabled:false});
  };
  startPage(document, window, fetch);
  await flush(); await flush();
  await elements['trae-add'].dispatch('click');
  await flush(); await flush();
  assert.equal(popup.closed, false);
  assert.match(popup.document.body.textContent, /登录未完成/);
  assert.match(elements['trae-login-status'].textContent, /设备激活未确认/);
}

async function verifyProviderModelLists() {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const { window } = makeWindow(makeTimers());
  const requests = [];
  let traeCreditUnknown = false;
  async function fetch(url) {
    if (url.endsWith('/accounts/existing/credits')) return jsonResponse({remaining:12, packages:[{name:'monthly', remaining:12, total:20}, {name:'wb-used',remaining:0}, {name:'wb-expired',remaining:4,expired:true}]});
    if (url.includes('/accounts/existing/models')) {
      requests.push(url);
      return jsonResponse({models:[{id:'wb-model', display_name:'WB Model'}], catalog:{source:'cached', stale:true}});
    }
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture());
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  fetch.trae = async (url, options) => {
    if (url.endsWith('/accounts/trae-1/credits')) return traeCreditUnknown ? jsonResponse({error:'unknown_balance'}, false, 502) : jsonResponse({remaining:8, packages:[{name:'daily', remaining:8, total:10}, {name:'trae-used',remaining:0}, {name:'trae-expired',remaining:3,expire_at:1}]});
    if (url.startsWith('/trae/v1/models')) {
      requests.push(url);
      assert.equal(options.headers.get('X-Trae-Account-Id'), 'trae-1');
      return jsonResponse({data:[{id:'trae-model'}], source:'upstream', stale:false});
    }
    return jsonResponse({accounts:[{id:'trae-1', uid:'tu', nickname:'Trae'}], auto_checkin_enabled:false});
  };
  startPage(document, window, fetch);
  await flush(); await flush();
  assert.equal(requests.length, 0, 'model lists load on demand');
  const workbuddy = findAccountCard(elements, 'existing');
  await walk(workbuddy).find((node) => node.textContent === '查询积分').dispatch('click');
  await flush(); await flush();
  assert.ok(walk(findAccountCard(elements, 'existing')).some((node) => node.textContent === '剩余积分：12'));
  assert.ok(walk(findAccountCard(elements, 'existing')).some((node) => node.textContent.includes('monthly: 12')));
  assert.ok(!walk(findAccountCard(elements, 'existing')).some((node) => /wb-used|wb-expired/.test(node.textContent)));
  await walk(workbuddy).find((node) => node.textContent === '查看模型').dispatch('click');
  await flush(); await flush();
  assert.ok(walk(findAccountCard(elements, 'existing')).some((node) => node.textContent === 'WB Model (wb-model)'));
  assert.ok(walk(findAccountCard(elements, 'existing')).some((node) => node.textContent.includes('可能已过期')));
  await walk(elements['trae-list']).find((node) => node.textContent === '查看模型').dispatch('click');
  await flush(); await flush();
  assert.ok(walk(elements['trae-list']).some((node) => node.textContent === 'trae-model'));
  await walk(elements['trae-list']).find((node) => node.textContent === '查询积分').dispatch('click');
  await flush(); await flush();
  assert.ok(walk(elements['trae-list']).some((node) => node.textContent === '剩余积分：8'));
  assert.ok(walk(elements['trae-list']).some((node) => node.textContent.includes('daily: 8')));
  assert.ok(!walk(elements['trae-list']).some((node) => /trae-used|trae-expired/.test(node.textContent)));
  traeCreditUnknown = true;
  await walk(elements['trae-list']).find((node) => node.textContent === '刷新积分').dispatch('click');
  await flush(); await flush();
  assert.ok(walk(elements['trae-list']).some((node) => node.textContent.includes('未提供可解析')));
  assert.ok(!walk(elements['trae-list']).some((node) => node.textContent === '剩余积分：0'));
  await walk(elements['trae-list']).find((node) => node.textContent === '刷新模型').dispatch('click');
  await flush();
  assert.ok(requests.some((url) => url === '/trae/v1/models?refresh=true'));
  elements['language-select'].value = 'en';
  await elements['language-select'].dispatch('change');
  assert.ok(walk(elements['trae-list']).some((node) => node.textContent.includes('Live upstream')));
}

async function verifyTraeControlsInitialize() {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const timers = makeTimers();
  const { window } = makeWindow(timers);
  const writes = [];
  let traeReads = 0;
  let currentTrae = null;
  async function fetch(url) {
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  fetch.trae = async (url, options) => {
    if (url.endsWith('/settings')) { writes.push(JSON.parse(options.body)); return jsonResponse({auto_checkin_enabled:true}); }
    if (url.endsWith('/accounts/account-1/activate')) { assert.equal(options.headers.get('X-Account-Manager'), '1'); currentTrae = 'account-1'; return jsonResponse({active_account_id:currentTrae}); }
    traeReads += 1;
    return jsonResponse({accounts:[{id:'account-1', uid:'uid-1', nickname:'Trae user', checkin:{status:'device_checked'}}], active_account_id:currentTrae, auto_checkin_enabled:false});
  };
  startPage(document, window, fetch);
  await flush(); await flush();
  assert.ok(walk(elements['trae-list']).some((node) => node.textContent === 'Trae user'));
  assert.ok(walk(elements['trae-list']).some((node) => node.textContent.includes('设备已签到')));
  elements['trae-auto'].checked = true;
  await elements['trae-auto'].dispatch('change');
  assert.deepEqual(writes, [{auto_checkin_enabled:true}]);
  assert.equal(elements['trae-add'].listeners.click.length, 1);
  document.regions[1].listeners.click[0]();
  assert.equal(elements['trae-add'].listeners.click.length, 1, 'changing WorkBuddy region must not duplicate Trae listeners');
  const readsBeforeLanguageChange = traeReads;
  elements['language-select'].value = 'en';
  await elements['language-select'].dispatch('change');
  assert.ok(walk(elements['trae-list']).some((node) => node.textContent.includes('Device already checked in')));
  assert.ok(walk(elements['trae-list']).some((node) => node.textContent === 'Check status'));
  assert.equal(traeReads, readsBeforeLanguageChange, 'language switching must not refetch Trae accounts');
}

async function verifyReloginButtons() {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const timers = makeTimers();
  const { window } = makeWindow(timers);
  const accounts = [accountFixture(), accountFixture({ id: 'global-account', backend: 'global', uid: 'u2' })];
  const writes = [];
  async function fetch(url, options = {}) {
    const method = options.method || 'GET';
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture(accounts));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    if (url.endsWith('/logins') && method === 'POST') {
      const body = JSON.parse(options.body);
      writes.push(body);
      return jsonResponse({ id: 'job', status: 'succeeded', account_id: body.account_id });
    }
    throw new Error(`Unexpected API request: ${method} ${url}`);
  }
  startPage(document, window, fetch);
  await flushMany();
  for (const account of accounts) {
    const card = walk(elements['account-list']).find((node) => node.dataset.accountId === account.id);
    const button = walk(card).find((node) => node.tagName === 'BUTTON' && node.textContent === '重新登录');
    assert.ok(button, `relogin button missing for ${account.id}`);
    await button.dispatch('click');
  }
  assert.deepEqual(writes, accounts.map(({ backend, id }) => ({ backend, account_id: id })));
}

async function verifyTerminalState(status) {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const timers = makeTimers();
  const { window, popup } = makeWindow(timers);
  const writes = [];
  async function fetch(url, options = {}) {
    const method = options.method || 'GET';
    if (method !== 'GET') writes.push({ url, headers: options.headers });
    let payload;
    if (url.endsWith('/accounts')) {
      payload = snapshotFixture();
    } else if (url.endsWith('/settings') && method === 'GET') {
      payload = settingsFixture();
    } else if (url.endsWith('/logins') && method === 'POST') {
      payload = { id: 'job-1', status, account_id: status === 'succeeded' ? 'new' : null, error: status === 'failed' ? '模拟登录失败' : null };
    } else {
      throw new Error(`Unexpected API request: ${method} ${url}`);
    }
    return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => payload };
  }
  startPage(document, window, fetch);
  await flush();
  await elements['associate-button'].dispatch('click');
  assert.equal(elements['cancel-button'].hidden, true, `${status}: cancel must be hidden after terminal result`);
  assert.equal(elements['cancel-button'].disabled, true, `${status}: cancel must be disabled after terminal result`);
  assert.equal(elements['retry-button'].hidden, status === 'succeeded', `${status}: retry visibility must match terminal result`);
  assert.equal(writes.length, 1);
  assert.equal(writes[0].headers.get('X-Account-Manager'), '1');
  assert.equal(popup.opener, null, 'auth popup must not retain access to the admin window');
}

async function verifyCancelFailureRecovery() {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const timers = makeTimers();
  const { window, popup } = makeWindow(timers);
  const writes = [];
  let deleteCount = 0;
  let loginReads = 0;
  async function fetch(url, options = {}) {
    const method = options.method || 'GET';
    if (method !== 'GET') writes.push({ url, headers: options.headers });
    let response = { ok: true, status: 200, payload: null };
    if (url.endsWith('/accounts')) {
      response.payload = snapshotFixture();
    } else if (url.endsWith('/settings') && method === 'GET') {
      response.payload = settingsFixture();
    } else if (url.endsWith('/logins') && method === 'POST') {
      response.payload = { id: 'job-cancel', status: 'pending' };
    } else if (url.endsWith('/logins/job-cancel') && method === 'GET') {
      loginReads += 1;
      response.payload = { id: 'job-cancel', status: 'pending' };
    } else if (url.endsWith('/logins/job-cancel') && method === 'DELETE') {
      deleteCount += 1;
      if (deleteCount === 1) response = { ok: false, status: 503, payload: { detail: '模拟取消失败' } };
      else response.payload = { id: 'job-cancel', status: 'cancelled' };
    } else {
      throw new Error(`Unexpected API request: ${method} ${url}`);
    }
    return { ok: response.ok, status: response.status, headers: { get: () => 'application/json' }, json: async () => response.payload };
  }
  startPage(document, window, fetch);
  await flush();
  await elements['associate-button'].dispatch('click');
  assert.equal(elements['cancel-button'].hidden, false, 'pending login must expose cancel');
  await elements['cancel-button'].dispatch('click');
  assert.equal(deleteCount, 1);
  assert.equal(elements['cancel-button'].hidden, false, 'failed cancellation must leave cancel available');
  assert.equal(elements['cancel-button'].disabled, false, 'failed cancellation must re-enable cancel');
  assert.match(elements.notice.textContent, /模拟取消失败/);
  assert.ok(loginReads >= 1, 'pending job remains tracked after cancel failure');
  await elements['cancel-button'].dispatch('click');
  assert.equal(deleteCount, 2, 'user can retry cancellation');
  assert.equal(elements['cancel-button'].hidden, true, 'confirmed cancellation hides cancel');
  assert.equal(elements['retry-button'].hidden, false, 'confirmed cancellation exposes retry');
  assert.ok(writes.every((write) => write.headers.get('X-Account-Manager') === '1'));
}

async function verifyAutoSwitchSettings() {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const timers = makeTimers();
  const { window } = makeWindow(timers);
  let remoteSetting = true;
  let patchCount = 0;
  let settingsReads = 0;
  const writes = [];
  async function fetch(url, options = {}) {
    const method = options.method || 'GET';
    if (method !== 'GET') writes.push({ url, headers: options.headers, body: options.body });
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([accountFixture()], remoteSetting));
    if (url.endsWith('/settings') && method === 'GET') {
      settingsReads += 1;
      return jsonResponse(settingsFixture(remoteSetting));
    }
    if (url.endsWith('/settings') && method === 'PATCH') {
      patchCount += 1;
      const desired = JSON.parse(options.body).auto_switch_on_429;
      if (patchCount === 3) return jsonResponse({ detail: '模拟保存失败' }, false, 503);
      remoteSetting = desired;
      return jsonResponse(settingsFixture(remoteSetting));
    }
    throw new Error(`Unexpected API request: ${method} ${url}`);
  }
  startPage(document, window, fetch);
  await flush();
  assert.equal(elements['auto-switch-toggle'].checked, true, 'initial setting must be restored from the server');

  elements['auto-switch-toggle'].checked = false;
  await elements['auto-switch-toggle'].dispatch('change');
  assert.equal(remoteSetting, false, 'turning the switch off must persist');
  assert.equal(elements['auto-switch-toggle'].checked, false);

  elements['auto-switch-toggle'].checked = true;
  await elements['auto-switch-toggle'].dispatch('change');
  assert.equal(remoteSetting, true, 'turning the switch on must persist');
  assert.equal(elements['auto-switch-toggle'].checked, true);

  elements['auto-switch-toggle'].checked = false;
  await elements['auto-switch-toggle'].dispatch('change');
  assert.equal(elements['auto-switch-toggle'].checked, true, 'failed save must restore the last server value');
  assert.equal(elements['auto-switch-toggle'].disabled, false, 'failed save must re-enable the setting');
  assert.match(elements.notice.textContent, /保存结果未确认/);
  assert.match(elements.notice.textContent, /模拟保存失败/);
  assert.ok(settingsReads >= 2, 'an unclear save response must trigger a settings resync');
  assert.ok(writes.every((write) => write.headers.get('X-Account-Manager') === '1'));
  assert.deepEqual(writes.map((write) => JSON.parse(write.body).auto_switch_on_429), [false, true, false]);
}

function jsonResponse(payload, ok = true, status = 200) {
  return { ok, status, headers: { get: () => 'application/json' }, json: async () => payload };
}

async function verifyCooldownPollingAndLocalExpiry() {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const timers = makeTimers();
  const { window } = makeWindow(timers);
  let nowMs = 1900000000000;
  let accountReads = 0;
  const unsafeModel = 'model-<img src=x onerror=alert(1)>';
  const initialModelCooldowns = [
    { model: 'model-a', rate_limited: true, cooldown_until: 1700000003, cooldown_remaining_seconds: 3, last_rate_limited_at: 1699999997, cooldown_source: 'default' },
    { model: unsafeModel, rate_limited: true, cooldown_until: 1700000008, cooldown_remaining_seconds: 8, last_rate_limited_at: 1699999990, cooldown_source: 'retry_after' },
  ];
  const refreshedModelCooldowns = [
    { model: 'model-a', rate_limited: true, cooldown_until: 1700000010, cooldown_remaining_seconds: 7, last_rate_limited_at: 1699999997, cooldown_source: 'default' },
    { model: unsafeModel, rate_limited: false, cooldown_until: null, cooldown_remaining_seconds: 0, last_rate_limited_at: 1699999990, cooldown_source: 'retry_after' },
  ];
  async function fetch(url, options = {}) {
    const method = options.method || 'GET';
    if (url.endsWith('/accounts')) {
      accountReads += 1;
      if (accountReads === 1) return jsonResponse(snapshotFixture([accountFixture()], false, 1700000000));
      if (accountReads === 2) {
        return jsonResponse(snapshotFixture([accountFixture({ model_cooldowns: initialModelCooldowns })], true, 1700000000));
      }
      return jsonResponse(snapshotFixture([accountFixture({ model_cooldowns: refreshedModelCooldowns })], true, 1700000003));
    }
    if (url.endsWith('/settings') && method === 'GET') return jsonResponse(settingsFixture(false));
    throw new Error(`Unexpected API request: ${method} ${url}`);
  }
  startPage(document, window, fetch, { now: () => nowMs });
  await flush();
  assert.equal(elements['auto-switch-toggle'].checked, false);

  document.visibilityState = 'hidden';
  await document.dispatch('visibilitychange');
  assert.equal(accountReads, 1, 'hiding the page must not trigger an immediate poll');
  assert.ok([...timers.timeouts.values()].some((timer) => timer.delay === 60000), 'hidden page must use a slower refresh interval');

  document.visibilityState = 'visible';
  await document.dispatch('visibilitychange');
  await flush();
  await flush();
  assert.equal(accountReads, 2, 'returning to the page must refresh immediately');
  assert.equal(elements['auto-switch-toggle'].checked, true, 'poll must pick up settings changed in another page');
  let badges = walk(elements['account-list']).filter((node) => node.className.split(/\s+/).includes('model-cooldown'));
  assert.equal(badges.length, 2);
  const modelABadge = badges.find((badge) => badge.textContent.includes('model-a'));
  const unsafeModelBadge = badges.find((badge) => badge.textContent.includes(unsafeModel));
  assert.ok(modelABadge && unsafeModelBadge);
  assert.equal(modelABadge.hidden, false);
  assert.match(modelABadge.textContent, /冷却 00:03.*默认估算/);
  assert.match(unsafeModelBadge.textContent, /冷却 00:08.*上游指定/);
  assert.equal(walk(elements['account-list']).some((node) => node.tagName === 'IMG'), false, 'model names are rendered as text, never markup');

  const requestsBeforeTick = accountReads;
  nowMs += 1000;
  for (const timer of timers.intervals.values()) timer.fn();
  assert.match(modelABadge.textContent, /冷却 00:02/);
  assert.match(unsafeModelBadge.textContent, /冷却 00:07/);
  nowMs += 3000;
  for (const timer of timers.intervals.values()) timer.fn();
  assert.equal(modelABadge.hidden, true, 'one model badge expires independently');
  assert.equal(unsafeModelBadge.hidden, false, 'a later model cooldown remains visible');
  assert.equal(accountReads, requestsBeforeTick, 'countdown ticks must not send network requests');

  await document.dispatch('visibilitychange');
  await flush();
  badges = walk(elements['account-list']).filter((node) => node.className.split(/\s+/).includes('model-cooldown'));
  assert.equal(accountReads, 3, 'a regular snapshot refresh updates cooldowns without extra requests');
  assert.equal(badges.length, 2);
  assert.match(badges[0].textContent, /model-a.*冷却 00:07/);
  assert.equal(badges[1].hidden, true, 'a refreshed non-limited model is hidden');
  const requestsAfterRefresh = accountReads;
  for (const timer of timers.intervals.values()) timer.fn();
  assert.equal(accountReads, requestsAfterRefresh, 'refreshed one-second countdown also remains local');
}

async function verifyOlderSnapshotCannotResetNewSetting() {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const timers = makeTimers();
  const { window } = makeWindow(timers);
  let accountReads = 0;
  let releaseStaleSnapshot;
  async function fetch(url, options = {}) {
    const method = options.method || 'GET';
    if (url.endsWith('/accounts')) {
      accountReads += 1;
      if (accountReads === 1) return jsonResponse(snapshotFixture([accountFixture()], false));
      if (accountReads === 2) return new Promise((resolve) => { releaseStaleSnapshot = () => resolve(jsonResponse(snapshotFixture([accountFixture()], false))); });
      return jsonResponse(snapshotFixture([accountFixture()], false));
    }
    if (url.endsWith('/settings') && method === 'GET') return jsonResponse(settingsFixture(false));
    if (url.endsWith('/settings') && method === 'PATCH') return jsonResponse(settingsFixture(true));
    throw new Error(`Unexpected API request: ${method} ${url}`);
  }
  startPage(document, window, fetch);
  await flush();
  const olderRefresh = elements['refresh-button'].dispatch('click');
  await flush();
  assert.equal(typeof releaseStaleSnapshot, 'function');
  elements['auto-switch-toggle'].checked = true;
  await elements['auto-switch-toggle'].dispatch('change');
  releaseStaleSnapshot();
  await olderRefresh;
  assert.equal(elements['auto-switch-toggle'].checked, true, 'an older in-flight account snapshot must not undo a newer saved setting');
}

async function verifyForegroundRefreshOwnsBusyState() {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const timers = makeTimers();
  const { window } = makeWindow(timers);
  let accountReads = 0;
  let releaseForegroundSnapshot;
  async function fetch(url, options = {}) {
    const method = options.method || 'GET';
    if (url.endsWith('/accounts')) {
      accountReads += 1;
      if (accountReads === 1) return jsonResponse(snapshotFixture());
      if (accountReads === 2) {
        return new Promise((resolve) => {
          releaseForegroundSnapshot = () => resolve(jsonResponse(snapshotFixture()));
        });
      }
      return jsonResponse(snapshotFixture([accountFixture({ nickname: '后台同步账号' })]));
    }
    if (url.endsWith('/settings') && method === 'GET') return jsonResponse(settingsFixture(false));
    throw new Error(`Unexpected API request: ${method} ${url}`);
  }
  startPage(document, window, fetch);
  await flush();

  const foregroundRefresh = elements['refresh-button'].dispatch('click');
  await flush();
  assert.equal(typeof releaseForegroundSnapshot, 'function');
  assert.equal(elements['refresh-button'].disabled, true, 'manual refresh must mark the button busy');

  document.visibilityState = 'visible';
  await document.dispatch('visibilitychange');
  await flush();
  await flush();
  assert.equal(accountReads, 3, 'visibility sync must run while a manual refresh is pending');
  assert.equal(elements['refresh-button'].disabled, true, 'background sync must not clear foreground busy state');

  releaseForegroundSnapshot();
  await foregroundRefresh;
  assert.equal(elements['refresh-button'].disabled, false, 'foreground completion must clear busy state after a newer background read');
}

function findAccountCard(elements, id) {
  return walk(elements['account-list']).find((node) => node.tagName === 'ARTICLE' && node.dataset.accountId === id);
}

function checkinButtons(card) {
  const buttons = walk(card).filter((node) => node.tagName === 'BUTTON');
  return {
    query: buttons.find((node) => node.textContent === '查询签到'),
    sign: buttons.find((node) => node.textContent === '签到'),
  };
}

async function flushMany(count = 8) { for (let i = 0; i < count; i += 1) await flush(); }

function makeLanguagePage(config = {}) {
  const elements = makePageElements();
  const document = makeDocument(elements, makeStaticNodes(elements));
  const timers = makeTimers();
  const windowOptions = {};
  if (Object.hasOwn(config, 'localStorage')) windowOptions.localStorage = config.localStorage;
  if (Object.hasOwn(config, 'navigator')) windowOptions.navigator = config.navigator;
  const { window } = makeWindow(timers, () => Date.now(), windowOptions);
  const fetches = [];
  const accounts = config.accounts || [accountFixture()];
  const serverTime = Math.floor(Date.now() / 1000);
  async function fetch(url, options = {}) {
    fetches.push({ url, method: options.method || 'GET' });
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture(accounts, false, serverTime));
    if (url.endsWith('/settings') && (options.method || 'GET') === 'GET') return jsonResponse(settingsFixture(false));
    if (url.endsWith('/checkin-status')) return jsonResponse(config.checkinStatus || { status: 'unchecked', checked: false });
    throw new Error(`Unexpected API request: ${options.method || 'GET'} ${url}`);
  }
  startPage(document, window, fetch);
  return { elements, document, window, fetches, localStorage: window.localStorage };
}

function staticTranslation(document, key) {
  return document.staticNodes.find((node) => node.getAttribute('data-i18n') === key);
}

function assertEnglishShell(page) {
  const { elements, document } = page;
  assert.equal(elements['language-select'].value, 'en');
  assert.equal(document.documentElement.lang, 'en');
  assert.match(document.title, /CodeBuddy.*account/i);
  assert.match(elements['language-select'].getAttribute('aria-label'), /language/i);
  assert.equal(staticTranslation(document, 'hero.title').textContent, 'Account manager');
  assert.equal(staticTranslation(document, 'button.refresh').textContent, 'Refresh list');
  assert.equal(staticTranslation(document, 'button.refresh').getAttribute('aria-label'), 'Refresh account list');
}

function assertChineseShell(page) {
  const { elements, document } = page;
  assert.equal(elements['language-select'].value, 'zh-CN');
  assert.equal(document.documentElement.lang, 'zh-CN');
  assert.equal(document.title, 'CodeBuddy 账号管理');
  assert.equal(elements['language-select'].getAttribute('aria-label'), '页面语言');
  assert.equal(staticTranslation(document, 'hero.title').textContent, '账号管理');
  assert.equal(staticTranslation(document, 'button.refresh').textContent, '刷新列表');
  assert.equal(staticTranslation(document, 'button.refresh').getAttribute('aria-label'), '刷新账号列表');
}

async function verifyLanguagePreferenceAndDynamicTranslations() {
  const key = 'codebuddy.admin.language';
  const storage = makeStorage({ [key]: 'en' });
  const serverTime = Math.floor(Date.now() / 1000);
  const accounts = [
    accountFixture({
      id: 'existing', nickname: '账号甲', uid: 'uid-alpha',
      model_cooldowns: [
        { model: 'model-alpha', rate_limited: true, cooldown_until: serverTime + 120, cooldown_remaining_seconds: 120, last_rate_limited_at: serverTime - 1, cooldown_source: 'retry_after' },
        { model: 'embedding-v2', rate_limited: true, cooldown_until: serverTime + 240, cooldown_remaining_seconds: 240, last_rate_limited_at: serverTime - 1, cooldown_source: 'default' },
      ],
      checkin: { date: null, status: 'unchecked', checked: false, error: null },
    }),
    accountFixture({
      id: 'closed', nickname: '签到活动账号', uid: 'uid-closed',
      checkin: { date: null, status: 'error', checked: null, error: '签到活动未开放' },
    }),
    accountFixture({
      id: 'unknown-error', nickname: '未知错误账号', uid: 'uid-unknown',
      checkin: { date: null, status: 'error', checked: null, error: '__proto__' },
    }),
  ];
  const page = makeLanguagePage({
    localStorage: storage,
    navigator: { language: 'zh-CN', languages: ['zh-CN'] },
    accounts,
  });
  await flushMany(12);
  assertEnglishShell(page);
  assert.equal(storage.getItem(key), 'en', 'saved language takes priority over browser preference');

  const accountText = (id) => walk(findAccountCard(page.elements, id)).map((node) => node.textContent).join(' ');
  const englishChecked = accountText('existing');
  assert.match(englishChecked, /Today's check-in: Not checked in/);
  assert.match(englishChecked, /Model model-alpha .*cooling down .*upstream specified/);
  assert.match(englishChecked, /Model embedding-v2 .*estimated default/);
  assert.match(englishChecked, /账号甲/, 'account names remain user data and are not translated');
  assert.match(englishChecked, /uid-alpha/);
  const englishClosed = accountText('closed');
  assert.match(englishClosed, /Check-in is not available yet/);
  assert.match(accountText('unknown-error'), /__proto__/);
  assert.doesNotMatch(accountText('unknown-error'), /\[object Object\]|undefined/);

  const requestCount = page.fetches.length;
  const originalUrl = page.window.location.href;
  page.elements['language-select'].value = 'zh-CN';
  await page.elements['language-select'].dispatch('change');
  await flushMany();
  assertChineseShell(page);
  assert.equal(storage.getItem(key), 'zh-CN', 'language selection is persisted');
  assert.equal(page.fetches.length, requestCount, 'switching language must not issue API requests');
  assert.equal(page.window.location.href, originalUrl, 'switching language must not reload or navigate');
  const chineseChecked = accountText('existing');
  assert.match(chineseChecked, /今日签到：未签到/);
  assert.match(chineseChecked, /模型 model-alpha · 冷却/);
  assert.match(chineseChecked, /模型 embedding-v2 · 冷却/);
  assert.match(accountText('closed'), /签到活动未开放/);

  const reloaded = makeLanguagePage({
    localStorage: storage,
    navigator: { language: 'en-US', languages: ['en-US'] },
    accounts,
  });
  await flushMany(12);
  assertChineseShell(reloaded);
}

async function verifyCheckinQueryNoticeRelocalizes() {
  const account = accountFixture({
    id: 'notice-account',
    nickname: '签到显示账号',
    uid: 'uid-notice',
    checkin: { date: null, status: 'unchecked', checked: false },
  });
  const page = makeLanguagePage({
    navigator: { language: 'zh-CN', languages: ['zh-CN'] },
    accounts: [account],
    checkinStatus: { status: 'unchecked', checked: false },
  });
  await flushMany(12);
  const card = findAccountCard(page.elements, 'notice-account');
  assert.ok(card, 'account card should render before querying its check-in state');
  const queryButton = checkinButtons(card).query;
  assert.ok(queryButton, 'account card should expose a manual check-in query');
  await queryButton.dispatch('click');
  assert.match(page.elements.notice.textContent, /签到显示账号.*今日签到状态：未签到/);

  page.elements['language-select'].value = 'en';
  await page.elements['language-select'].dispatch('change');
  assert.match(page.elements.notice.textContent, /签到显示账号.*today's check-in status is Not checked in/i);

  page.elements['language-select'].value = 'zh-CN';
  await page.elements['language-select'].dispatch('change');
  assert.match(page.elements.notice.textContent, /签到显示账号.*今日签到状态：未签到/);
}

async function verifyHttpErrorNoticeRelocalizes() {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const timers = makeTimers();
  const { window } = makeWindow(timers);
  window.localStorage.setItem('codebuddy.admin.language', 'en');
  const requests = [];
  async function fetch(url) {
    requests.push(url);
    if (url.endsWith('/accounts')) return jsonResponse(null, false, 503);
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    throw new Error(`Unexpected API request: ${url}`);
  }
  startPage(document, window, fetch);
  await flush();
  assert.match(elements.notice.textContent, /Request failed.*503/);
  const requestCount = requests.length;
  elements['language-select'].value = 'zh-CN';
  await elements['language-select'].dispatch('change');
  assert.match(elements.notice.textContent, /请求失败.*503/);
  elements['language-select'].value = 'en';
  await elements['language-select'].dispatch('change');
  assert.match(elements.notice.textContent, /Request failed.*503/);
  assert.equal(requests.length, requestCount, 'language changes must not retry failed requests');
}

async function verifyLanguageFallbackAndUnavailableStorage() {
  const key = 'codebuddy.admin.language';
  const cases = [
    { saved: '__proto__', navigator: { language: 'zh-TW', languages: ['zh-TW'] }, expected: 'zh-CN' },
    { saved: 'fr', navigator: { language: 'en-US', languages: ['en-US'] }, expected: 'en' },
    { saved: 'invalid-language', navigator: { languages: ['zh-Hans-CN'] }, expected: 'zh-CN' },
    { saved: null, navigator: { language: 'de-DE' }, expected: 'en' },
    { saved: null, navigator: undefined, expected: 'zh-CN' },
  ];
  for (const scenario of cases) {
    const storage = scenario.saved === null ? makeStorage() : makeStorage({ [key]: scenario.saved });
    const page = makeLanguagePage({ localStorage: storage, navigator: scenario.navigator });
    await flushMany(10);
    assert.equal(page.elements['language-select'].value, scenario.expected, `preference ${scenario.saved} should fall back correctly`);
    assert.equal(page.document.documentElement.lang, scenario.expected);
  }

  const failedReadStorage = makeStorage({}, { getThrows: true });
  const readFailurePage = makeLanguagePage({
    localStorage: failedReadStorage,
    navigator: { language: 'en-US', languages: ['en-US'] },
  });
  await flushMany(10);
  assertEnglishShell(readFailurePage);
  readFailurePage.elements['language-select'].value = 'zh-CN';
  await readFailurePage.elements['language-select'].dispatch('change');
  assertChineseShell(readFailurePage);
  assert.equal(failedReadStorage.values.get(key), 'zh-CN', 'a read failure must not disable later writes or switching');

  const failedWriteStorage = makeStorage({}, { setThrows: true });
  const writeFailurePage = makeLanguagePage({
    localStorage: failedWriteStorage,
    navigator: { language: 'zh-CN', languages: ['zh-CN'] },
  });
  await flushMany(10);
  assertChineseShell(writeFailurePage);
  writeFailurePage.elements['language-select'].value = 'en';
  await writeFailurePage.elements['language-select'].dispatch('change');
  assertEnglishShell(writeFailurePage);

  const absentStoragePage = makeLanguagePage({
    localStorage: null,
    navigator: { language: 'zh-CN', languages: ['zh-CN'] },
  });
  await flushMany(10);
  absentStoragePage.elements['language-select'].value = 'en';
  await absentStoragePage.elements['language-select'].dispatch('change');
  assertEnglishShell(absentStoragePage);
}

async function verifyLanguageSwitchDuringPendingOperations() {
  const elements = makePageElements();
  const document = makeDocument(elements, makeStaticNodes(elements));
  const timers = makeTimers();
  const storage = makeStorage();
  const { window, popup } = makeWindow(timers, () => Date.now(), {
    localStorage: storage,
    navigator: { language: 'zh-CN', languages: ['zh-CN'] },
  });
  const fetches = [];
  let releaseLoginRead;
  let releaseSettingsSave;
  async function fetch(url, options = {}) {
    const method = options.method || 'GET';
    fetches.push({ url, method });
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([accountFixture()], false));
    if (url.endsWith('/settings') && method === 'GET') return jsonResponse(settingsFixture(false));
    if (url.endsWith('/settings') && method === 'PATCH') {
      return new Promise((resolve) => { releaseSettingsSave = () => resolve(jsonResponse(settingsFixture(true))); });
    }
    if (url.endsWith('/logins') && method === 'POST') return jsonResponse({ id: 'pending-language', status: 'pending' });
    if (url.endsWith('/logins/pending-language') && method === 'GET') {
      return new Promise((resolve) => {
        releaseLoginRead = () => resolve(jsonResponse({ id: 'pending-language', status: 'failed', error: '模拟登录失败' }));
      });
    }
    throw new Error(`Unexpected API request: ${method} ${url}`);
  }
  startPage(document, window, fetch);
  await flushMany(12);
  assertChineseShell({ elements, document });

  const loginStart = elements['associate-button'].dispatch('click');
  await flushMany(12);
  await loginStart;
  assert.equal(typeof releaseLoginRead, 'function', 'pending login polling must stay active');
  assert.equal(elements['associate-button'].disabled, true);
  assert.equal(popup.closed, false);

  elements['auto-switch-toggle'].checked = true;
  const settingsSave = elements['auto-switch-toggle'].dispatch('change');
  await flushMany(8);
  assert.equal(typeof releaseSettingsSave, 'function', 'settings write must be pending');
  assert.equal(elements['auto-switch-toggle'].disabled, true);
  assert.match(elements['settings-status'].textContent, /正在保存设置/);

  const requestCount = fetches.length;
  elements['language-select'].value = 'en';
  await elements['language-select'].dispatch('change');
  await flushMany();
  assertEnglishShell({ elements, document });
  assert.equal(fetches.length, requestCount, 'a pending operation is not restarted by translation');
  assert.equal(window.location.href, 'http://127.0.0.1:8765/admin');
  assert.equal(elements['associate-button'].disabled, true, 'login remains busy after switching language');
  assert.equal(elements['auto-switch-toggle'].disabled, true, 'setting remains busy after switching language');
  assert.match(elements['progress-title'].textContent, /sign-in/i);
  assert.match(elements['progress-copy'].textContent, /proxy|address/i);
  assert.match(elements['settings-status'].textContent, /Saving setting/i);

  releaseLoginRead();
  await flushMany(12);
  assert.equal(elements['associate-button'].disabled, false);
  assert.equal(popup.closed, true, 'the terminal login result closes its popup normally');
  assert.match(elements['progress-title'].textContent, /Linking failed/);
  assert.match(elements['progress-copy'].textContent, /模拟登录失败/);

  releaseSettingsSave();
  await settingsSave;
  assert.equal(elements['auto-switch-toggle'].checked, true);
  assert.equal(elements['auto-switch-toggle'].disabled, false);
  assert.match(elements['settings-status'].textContent, /Setting loaded/i);
  assert.match(elements.notice.textContent, /Automatic account switching on 429 is enabled/);

  elements['language-select'].value = 'zh-CN';
  await elements['language-select'].dispatch('change');
  assertChineseShell({ elements, document });
  assert.match(elements['progress-title'].textContent, /关联失败/);
  assert.match(elements['notice'].textContent, /已开启遇到 429 时自动切换账号/);
}

async function verifyIndependentSettingsWrites() {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const timers = makeTimers();
  const { window } = makeWindow(timers);
  const remote = { autoSwitch: true, autoCheckin: false };
  const writes = [];
  let releaseStaleSwitch;
  let checkinPatchCount = 0;
  async function fetch(url, options = {}) {
    const method = options.method || 'GET';
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([accountFixture()], remote.autoSwitch, undefined, remote.autoCheckin));
    if (url.endsWith('/settings') && method === 'GET') return jsonResponse(settingsFixture(remote.autoSwitch, remote.autoCheckin));
    if (url.endsWith('/settings') && method === 'PATCH') {
      const body = JSON.parse(options.body);
      writes.push({ body, headers: options.headers });
      if (Object.hasOwn(body, 'auto_switch_on_429')) {
        remote.autoSwitch = body.auto_switch_on_429;
        const delayedResponse = settingsFixture(remote.autoSwitch, remote.autoCheckin);
        return new Promise((resolve) => { releaseStaleSwitch = () => resolve(jsonResponse(delayedResponse)); });
      }
      if (Object.hasOwn(body, 'auto_checkin_enabled')) {
        checkinPatchCount += 1;
        if (checkinPatchCount === 1) remote.autoCheckin = body.auto_checkin_enabled;
        if (checkinPatchCount === 2) return jsonResponse({ detail: '模拟自动签到保存失败' }, false, 503);
        return jsonResponse(settingsFixture(remote.autoSwitch, remote.autoCheckin));
      }
    }
    throw new Error(`Unexpected API request: ${method} ${url}`);
  }
  startPage(document, window, fetch);
  await flushMany();
  assert.equal(elements['auto-switch-toggle'].checked, true);
  assert.equal(elements['auto-checkin-toggle'].checked, false);

  elements['auto-switch-toggle'].checked = false;
  const switchSave = elements['auto-switch-toggle'].dispatch('change');
  await flush();
  assert.equal(elements['auto-switch-toggle'].disabled, true);
  assert.equal(elements['auto-checkin-toggle'].disabled, false, 'one setting must not lock the other control');

  elements['auto-checkin-toggle'].checked = true;
  await elements['auto-checkin-toggle'].dispatch('change');
  assert.equal(remote.autoCheckin, true);
  assert.equal(typeof releaseStaleSwitch, 'function');
  releaseStaleSwitch();
  await switchSave;
  assert.equal(elements['auto-switch-toggle'].checked, false);
  assert.equal(elements['auto-checkin-toggle'].checked, true, 'a stale switch response must not overwrite the independent check-in setting');

  elements['auto-checkin-toggle'].checked = false;
  await elements['auto-checkin-toggle'].dispatch('change');
  assert.equal(elements['auto-checkin-toggle'].checked, true, 'failed setting save must restore the value confirmed by GET');
  assert.equal(elements['auto-switch-toggle'].checked, false, 'check-in save failure must preserve the 429 setting');
  assert.match(elements.notice.textContent, /模拟自动签到保存失败/);
  assert.ok(writes.every((write) => write.headers.get('X-Account-Manager') === '1'));
  assert.deepEqual(writes.map((write) => Object.keys(write.body)), [['auto_switch_on_429'], ['auto_checkin_enabled'], ['auto_checkin_enabled']]);
}

async function verifyCheckinDiscoveryAndActions() {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const timers = makeTimers();
  const { window } = makeWindow(timers);
  const serverTime = Math.floor(Date.now() / 1000);
  const today = new Date(serverTime * 1000 + 8 * 60 * 60 * 1000).toISOString().slice(0, 10);
  const accounts = [
    accountFixture({ id: 'existing', nickname: '当前账号', checkin: { date: null, status: 'unknown', checked: null } }),
    accountFixture({ id: 'second', nickname: '第二账号', checkin: { date: null, status: 'unknown', checked: null } }),
    accountFixture({ id: 'third', nickname: '第三账号', checkin: { date: null, status: 'unknown', checked: null } }),
  ];
  const serverCheckins = {
    existing: { date: today, status: 'unchecked', checked: false },
    second: { date: today, status: 'checked', checked: true, last_checkin_at: serverTime, next_checkin_at: serverTime + 86400 },
    third: { date: today, status: 'error', checked: null, error: '<img src=x onerror=alert(1)>' },
  };
  const statusReads = [];
  const writes = [];
  let concurrentReads = 0;
  let maxConcurrentReads = 0;
  let activations = 0;
  let snapshotHasFreshCheckins = false;
  async function fetch(url, options = {}) {
    const method = options.method || 'GET';
    if (method !== 'GET') writes.push({ url, method, headers: options.headers });
    if (url.endsWith('/accounts') && method === 'GET') {
      const rows = snapshotHasFreshCheckins ? accounts.map((account) => ({ ...account, checkin: serverCheckins[account.id] })) : accounts;
      snapshotHasFreshCheckins = true;
      return jsonResponse(snapshotFixture(rows, false, serverTime));
    }
    if (url.endsWith('/settings') && method === 'GET') return jsonResponse(settingsFixture(false));
    const match = url.match(/\/accounts\/([^/]+)\/checkin-status$/);
    if (match && method === 'GET') {
      const id = decodeURIComponent(match[1]);
      statusReads.push(id);
      concurrentReads += 1;
      maxConcurrentReads = Math.max(maxConcurrentReads, concurrentReads);
      await new Promise((resolve) => setImmediate(resolve));
      concurrentReads -= 1;
      return jsonResponse(serverCheckins[id]);
    }
    const signMatch = url.match(/\/accounts\/([^/]+)\/checkin$/);
    if (signMatch && method === 'POST') {
      const id = decodeURIComponent(signMatch[1]);
      serverCheckins[id] = { date: today, status: 'checked', checked: true, last_checkin_at: serverTime };
      return jsonResponse(serverCheckins[id]);
    }
    if (url.endsWith('/activate')) activations += 1;
    throw new Error(`Unexpected API request: ${method} ${url}`);
  }
  startPage(document, window, fetch);
  await flushMany(12);
  assert.deepEqual([...statusReads].sort(), ['existing', 'second', 'third']);
  assert.ok(maxConcurrentReads <= 2, 'initial account checks must use at most two concurrent requests');
  assert.equal(writes.filter((write) => write.method === 'POST' && write.url.endsWith('/checkin')).length, 0,
    'initial discovery and snapshot synchronization must never auto-sign');

  const activeCard = findAccountCard(elements, 'existing');
  const secondCard = findAccountCard(elements, 'second');
  const thirdCard = findAccountCard(elements, 'third');
  assert.ok(activeCard && secondCard && thirdCard);
  assert.ok(checkinButtons(activeCard).query && checkinButtons(activeCard).sign, 'the active account also has check-in controls');
  assert.equal(checkinButtons(activeCard).sign.disabled, false, 'a confirmed unchecked account can be signed');
  assert.equal(checkinButtons(secondCard).sign.disabled, true, 'a checked account cannot be signed again');
  assert.match(walk(secondCard).map((node) => node.textContent).join(' '), /下次计划/);
  assert.ok(walk(thirdCard).some((node) => typeof node.textContent === 'string' && node.textContent.includes('<img src=x onerror=alert(1)>')), 'upstream error text must be rendered as text');
  assert.equal(checkinButtons(thirdCard).sign.disabled, false, 'an error state remains actionable so the server can check first');

  await checkinButtons(activeCard).sign.dispatch('click');
  assert.equal(serverCheckins.existing.status, 'checked');
  assert.equal(checkinButtons(findAccountCard(elements, 'existing')).sign.disabled, true);
  await checkinButtons(findAccountCard(elements, 'existing')).query.dispatch('click');
  assert.equal(statusReads.filter((id) => id === 'existing').length, 2, 'manual query calls the live status endpoint');
  document.visibilityState = 'visible';
  await document.dispatch('visibilitychange');
  await flushMany();
  assert.match(walk(findAccountCard(elements, 'existing')).map((node) => node.textContent).join(' '), /今日签到：已签到/,
    'a later account snapshot must reflect server-side status changes');
  assert.equal(activations, 0, 'check-in actions never switch the current account');
  assert.ok(writes.some((write) => write.method === 'POST' && write.url.endsWith('/checkin')));
  assert.ok(writes.every((write) => write.headers.get('X-Account-Manager') === '1'));

  const readsBeforePoll = statusReads.length;
  await document.dispatch('visibilitychange');
  await flushMany();
  assert.equal(statusReads.length, readsBeforePoll, '15-second account snapshots must not re-query known check-in states');
}

async function verifyCheckinRechecksAfterBeijingMidnight() {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const timers = makeTimers();
  const { window } = makeWindow(timers);
  let nowMs = Date.UTC(2026, 9, 23, 15, 59, 50);
  let accountReads = 0;
  let statusReads = 0;
  let serverCheckin = { date: '2026-10-23', status: 'unknown', checked: null };
  async function fetch(url, options = {}) {
    const method = options.method || 'GET';
    if (url.endsWith('/accounts') && method === 'GET') {
      accountReads += 1;
      return jsonResponse(snapshotFixture([accountFixture({ checkin: serverCheckin })], false, Math.floor(nowMs / 1000)));
    }
    if (url.endsWith('/settings') && method === 'GET') return jsonResponse(settingsFixture(false));
    if (url.endsWith('/accounts/existing/checkin-status') && method === 'GET') {
      statusReads += 1;
      const date = statusReads === 1 ? '2026-10-23' : '2026-10-24';
      serverCheckin = { date, status: 'unchecked', checked: false };
      return jsonResponse(serverCheckin);
    }
    throw new Error(`Unexpected API request: ${method} ${url}`);
  }
  startPage(document, window, fetch, { now: () => nowMs });
  await flushMany();
  assert.equal(statusReads, 1);
  nowMs += 20000;
  document.visibilityState = 'visible';
  await document.dispatch('visibilitychange');
  await flushMany();
  assert.ok(accountReads >= 2);
  assert.equal(statusReads, 2, 'Beijing date change must trigger one fresh underlying status check');
  await document.dispatch('visibilitychange');
  await flushMany();
  assert.equal(statusReads, 2, 'same-day account polling must not repeat underlying status checks');
  assert.match(walk(elements['account-list']).map((node) => node.textContent).join(' '), /未签到/);
}

async function verifyAutoCheckinIsBackendOwned() {
  const elements = makePageElements();
  const document = makeDocument(elements);
  const timers = makeTimers();
  const { window } = makeWindow(timers);
  let nowMs = Date.UTC(2026, 9, 23, 15, 59, 50);
  let setting = false;
  const statusReads = [];
  const signWrites = [];
  const serverCheckins = {
    existing: { date: null, status: 'unknown', checked: null },
    second: { date: null, status: 'unknown', checked: null },
  };
  const accounts = [
    accountFixture({ id: 'existing', checkin: serverCheckins.existing }),
    accountFixture({ id: 'second', nickname: '第二账号', checkin: serverCheckins.second }),
  ];
  const currentBeijingDate = () => new Date(nowMs + 8 * 60 * 60 * 1000).toISOString().slice(0, 10);
  async function fetch(url, options = {}) {
    const method = options.method || 'GET';
    if (url.endsWith('/accounts') && method === 'GET') {
      return jsonResponse(snapshotFixture(accounts.map((account) => ({ ...account, checkin: serverCheckins[account.id] })), false, Math.floor(nowMs / 1000), setting));
    }
    if (url.endsWith('/settings') && method === 'GET') return jsonResponse(settingsFixture(false, setting));
    if (url.endsWith('/settings') && method === 'PATCH') {
      const body = JSON.parse(options.body);
      assert.deepEqual(Object.keys(body), ['auto_checkin_enabled']);
      setting = body.auto_checkin_enabled;
      return jsonResponse(settingsFixture(false, setting));
    }
    const statusMatch = url.match(/\/accounts\/([^/]+)\/checkin-status$/);
    if (statusMatch && method === 'GET') {
      const id = decodeURIComponent(statusMatch[1]);
      statusReads.push(id);
      const result = id === 'existing'
        ? { date: currentBeijingDate(), status: 'unchecked', checked: false }
        : { date: currentBeijingDate(), status: 'checked', checked: true };
      serverCheckins[id] = result;
      return jsonResponse(result);
    }
    const signMatch = url.match(/\/accounts\/([^/]+)\/checkin$/);
    if (signMatch && method === 'POST') {
      const id = decodeURIComponent(signMatch[1]);
      signWrites.push(id);
      serverCheckins[id] = { date: currentBeijingDate(), status: 'checked', checked: true };
      return jsonResponse(serverCheckins[id]);
    }
    throw new Error(`Unexpected API request: ${method} ${url}`);
  }
  startPage(document, window, fetch, { now: () => nowMs });
  await flushMany();
  assert.equal(elements['auto-checkin-toggle'].checked, false, 'global auto check-in defaults to off');
  assert.deepEqual([...statusReads].sort(), ['existing', 'second'], 'initial unknown states are queried once per account');
  assert.deepEqual(signWrites, [], 'initial status discovery only reads; it does not sign');

  elements['auto-checkin-toggle'].checked = true;
  await elements['auto-checkin-toggle'].dispatch('change');
  assert.equal(setting, true);
  assert.match(elements.notice.textContent, /代理正在检查全部关联账号/);
  assert.deepEqual(signWrites, [], 'enabling the setting only saves it; the proxy owns automatic check-ins');
  assert.equal(elements['auto-checkin-toggle'].checked, true);

  // Simulate an automatic check-in performed by the backend, then let the page synchronize its snapshot.
  serverCheckins.existing = { date: currentBeijingDate(), status: 'checked', checked: true };
  document.visibilityState = 'visible';
  await document.dispatch('visibilitychange');
  await flushMany();
  assert.match(walk(findAccountCard(elements, 'existing')).map((node) => node.textContent).join(' '), /今日签到：已签到/);
  assert.deepEqual(signWrites, [], 'background snapshot synchronization never sends a check-in write');

  // A Beijing date change performs one status GET per newly unknown account, but no automatic POST.
  nowMs += 20000;
  serverCheckins.existing = { date: currentBeijingDate() === '2026-10-24' ? '2026-10-23' : currentBeijingDate(), status: 'checked', checked: true };
  document.visibilityState = 'visible';
  await document.dispatch('visibilitychange');
  await flushMany();
  assert.equal(statusReads.filter((id) => id === 'existing').length, 2, 'a new Beijing day performs one status check');
  assert.deepEqual(signWrites, [], 'cross-day rediscovery only reads; automatic writes remain backend-owned');

  // Manual per-account action still uses the write endpoint.
  serverCheckins.existing = { date: currentBeijingDate(), status: 'unchecked', checked: false };
  await checkinButtons(findAccountCard(elements, 'existing')).sign.dispatch('click');
  assert.deepEqual(signWrites, ['existing']);
}

async function verifyModelMappingControls() {
  const elements = makePageElements(), document = makeDocument(elements), {window} = makeWindow(makeTimers());
  let saved = {}, zeroModels = {};
  async function fetch(url, options = {}) {
    if (url.endsWith('/zero-balance-models')) {
      assert.equal(options.headers.get('X-Account-Manager'), '1');
      const body = JSON.parse(options.body);
      zeroModels = body.enabled ? {[body.scope]: [body.upstream]} : {};
      return jsonResponse({zero_balance_models:zeroModels});
    }
    if (url.endsWith('/model-mappings')) {
      assert.equal(options.headers.get('X-Account-Manager'), '1');
      const body = JSON.parse(options.body);
      if (body.name === null) saved = {}; else saved = {[body.scope]: {[body.upstream]: body.name}};
      return jsonResponse({mappings:saved});
    }
    if (url.includes('/model-routing')) return jsonResponse({models:{},routes:{},mappings:saved,zero_balance_models:zeroModels});
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  startPage(document, window, fetch); await flushMany();
  await elements['routing-tab'].dispatch('click'); await flushMany();
  assert.equal(elements['mapping-dialog'].open, false);
  await elements['mapping-open'].dispatch('click');
  assert.equal(elements['mapping-dialog'].open, true);
  assert.ok(walk(elements['mapping-list']).some(node => node.textContent === '暂无模型名称映射。'));
  elements['mapping-scope'].value='loomy'; elements['mapping-upstream'].value='fake'; elements['mapping-name'].value='separate';
  await elements['mapping-save'].dispatch('click'); await flushMany();
  assert.equal(elements['mapping-status'].textContent, '模型映射已保存');
  assert.equal(elements['mapping-dialog'].open, true, 'saving keeps the mapping dialog open');
  assert.ok(walk(elements['mapping-list']).some(node => node.textContent === 'loomy · fake → separate'));
  await elements['mapping-close'].dispatch('click');
  await elements['zero-balance-open'].dispatch('click');
  assert.equal(elements['zero-balance-dialog'].open, true);
  elements['zero-balance-scope'].value='loomy'; elements['zero-balance-upstream'].value='fake';
  await elements['zero-balance-save'].dispatch('click'); await flushMany();
  assert.deepEqual(zeroModels, {loomy:['fake']});
  assert.ok(walk(elements['zero-balance-list']).some(node => node.textContent === 'loomy · fake'));
  await walk(elements['zero-balance-list']).find(node => node.textContent === '移除').dispatch('click'); await flushMany();
  assert.deepEqual(zeroModels, {});
  await elements['zero-balance-close'].dispatch('click');
  assert.equal(elements['zero-balance-dialog'].open, false);
  assert.equal(elements['mapping-dialog'].open, false);
  await elements['mapping-open'].dispatch('click');
  assert.ok(walk(elements['mapping-list']).some(node => node.textContent === 'loomy · fake → separate'));
  await walk(elements['mapping-list']).find(node => node.textContent === '删除映射').dispatch('click'); await flushMany();
  assert.deepEqual(saved, {});
  await elements['mapping-dialog'].dispatch('click');
  assert.equal(elements['mapping-dialog'].open, false);
}

async function verifyRecentOverviewRows() {
  const elements=makePageElements(),document=makeDocument(elements),timers=makeTimers(),{window}=makeWindow(timers);
  let rows=[{provider:'trae',account_id:'one',requests:1,models:{m:1},recent_models:['m'],started_at:100,last_token_at:100,last_output_at:100,active_last_output_at:100,usage_source:'upstream'}];
  async function fetch(url) {
    if(url.endsWith('/overview'))return jsonResponse({pid:42,server_time:110,active_requests:rows.reduce((n,r)=>n+r.requests,0),waiting_requests:rows.reduce((n,r)=>n+(r.waiting_requests||0),0),active_accounts:rows.filter(r=>r.requests>0).length,excluded_nontext_parts:0,tokens:{input_tokens:3,output_tokens:1},usage_sources:{upstream:1,estimated:0,mixed:0},average_output_tps:null,series:[],accounts:rows});
    if(url.endsWith('/accounts'))return jsonResponse(snapshotFixture([]));
    if(url.endsWith('/settings'))return jsonResponse(settingsFixture());return jsonResponse({});
  }
  startPage(document,window,fetch);await flushMany();await elements['overview-tab'].dispatch('click');await flushMany();
  const original=elements['overview-accounts'].children[0];
  const poll=async()=>{const timer=[...timers.timeouts.values()].filter(t=>t.delay===1000).at(-1);await timer.fn();await flushMany();};
  rows=[{...rows[0],requests:0,models:{},recent_models:['m','constructor'],started_at:null,active_last_output_at:null}];await poll();
  assert.equal(elements['overview-accounts'].children[0],original,'idle account must retain the same DOM row');
  assert.equal(elements['overview-account-count'].textContent,0);
  assert.ok(walk(original).some(n=>n.textContent==='暂无进行中请求'));
  assert.ok(walk(original).some(n=>n.textContent==='近期有用量'));
  assert.ok(walk(original).some(n=>n.textContent==='m · constructor'));
  rows=[{...rows[0],waiting_requests:2,usage_source:null}];await poll();
  assert.equal(elements['overview-waiting-count'].textContent,'2 个请求重试等待中');
  assert.ok(walk(original).some(n=>n.textContent==='重试等待'));
  assert.ok(walk(original).some(n=>n.textContent.includes('2 个请求重试等待中')));
  rows=[{...rows[0],waiting_requests:0,usage_source:'upstream'}];
  rows=[{...rows[0],requests:1,models:{m:1},started_at:110,active_last_output_at:null}];await poll();
  assert.equal(elements['overview-accounts'].children[0],original);
  assert.ok(walk(original).some(n=>n.textContent==='等待输出'),'past output must not mark a new request as receiving');
  rows=[];await poll();await poll();
  assert.equal(elements['overview-accounts'].children.length,1,'empty placeholder must not accumulate on every refresh');
}

async function verifyOverviewPolling() {
  const elements = makePageElements(), document = makeDocument(elements), timers = makeTimers(), {window} = makeWindow(timers);
  let reads = 0, pending = null;
  const snapshot = {server_time:200, active_requests:2, excluded_nontext_parts:1,
    tokens:{input_tokens:100,output_tokens:1234,total_tokens:1334}, usage_sources:{upstream:1,estimated:0,mixed:1}, average_output_tps:20,
    series:[{timestamp:198,input_tokens:0,output_tokens:0},{timestamp:199,input_tokens:100,output_tokens:1234}],
    accounts:[{provider:'trae',account_id:'account-one',requests:2,models:{'model-one':2},started_at:190,last_output_at:199,usage_source:'mixed'}]};
  async function fetch(url) {
    if (url.endsWith('/overview')) { reads++; if (pending) return await pending; return jsonResponse(snapshot); }
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  startPage(document, window, fetch); await flushMany();
  assert.equal(reads, 0, 'other tabs do not poll traffic');
  await elements['overview-tab'].dispatch('click'); await flushMany();
  assert.equal(elements['overview-panel'].hidden, false);
  assert.equal(elements['accounts-panel'].hidden, true);
  assert.equal(elements['overview-request-count'].textContent, 2);
  assert.ok(walk(elements['overview-accounts']).some(node => node.textContent === 'model-one × 2'));
  assert.match(elements['overview-chart-path'].getAttribute('d'), /^M52.0,166.0 L740.0,22.0$/);
  assert.match(elements['overview-chart-input'].getAttribute('d'), /^M52.0,166.0 L740.0,22.0$/);
  assert.equal(elements['overview-excluded'].hidden, false);
  assert.match(elements['overview-speed'].textContent, /20 token\/s/);
  assert.match(elements['overview-source'].textContent, /1 个请求采用上游/);
  const poll = [...timers.timeouts.values()].find(timer => timer.delay === 1000);
  assert.ok(poll); await poll.fn();
  assert.equal(reads, 2);
  document.visibilityState='hidden'; await document.dispatch('visibilitychange');
  await poll.fn(); assert.equal(reads, 2, 'hidden page stops polling');
  document.visibilityState='visible'; await document.dispatch('visibilitychange'); await flushMany();
  assert.equal(reads, 3, 'returning to the page refreshes immediately');
  let resolve;
  pending = new Promise(done => {resolve=done;});
  const next = [...timers.timeouts.values()].filter(timer => timer.delay === 1000).at(-1).fn();
  await flushMany();
  await elements['accounts-tab'].dispatch('click');
  resolve(jsonResponse({...snapshot,active_requests:99})); await next;
  assert.equal(elements['overview-request-count'].textContent, 2, 'late response cannot repaint a hidden tab');
  assert.equal(elements['overview-panel'].hidden, true);
}

async function verifySwitchOrderPopover() {
  const elements=makePageElements(),document=makeDocument(elements),timers=makeTimers(),{window}=makeWindow(timers);
  let orders={}, writes=[], fail=false;
  const options=[{provider:'workbuddy',account_id:'a',label:'Alpha'},{provider:'workbuddy',account_id:'b',label:'Beta'},{provider:'loomy',account_id:'lm',label:'Loomy account'}];
  async function fetch(url,opts={}) {
    if(url.endsWith('/model-routing/switch-order')){
      const body=JSON.parse(opts.body);writes.push(body);
      if(fail)return jsonResponse({detail:'保存失败'},false,500);
      orders=body.order.length?{m:body.order}:{};return jsonResponse({switch_order:orders});
    }
    if(url.endsWith('/model-routing'))return jsonResponse({models:{m:options,off:options},routes:{m:{provider:'loomy',account_id:'lm'}},auto_switch:{m:true},switch_order:orders});
    if(url.endsWith('/accounts'))return jsonResponse(snapshotFixture([]));
    if(url.endsWith('/settings'))return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  startPage(document,window,fetch);await flushMany();await elements['routing-tab'].dispatch('click');await flushMany();
  const toggle=walk(elements['routing-list']).find(n=>n.getAttribute('aria-label')==='m 自动切换账号');
  const label=walk(elements['routing-list']).find(n=>n.tagName==='LABEL'&&n.children.includes(toggle));
  const off=walk(elements['routing-list']).find(n=>n.getAttribute('aria-label')==='off 自动切换账号');
  const offLabel=walk(elements['routing-list']).find(n=>n.tagName==='LABEL'&&n.children.includes(off));
  await offLabel.dispatch('mouseenter');assert.equal(elements['switch-order-popover'].hidden,true);
  await label.dispatch('mouseenter');assert.equal(elements['switch-order-popover'].hidden,false);
  const keys=()=>elements['switch-order-list'].children.map(n=>JSON.parse(n.dataset.accountKey)[1]);
  assert.deepEqual(keys(),['lm','a','b']);
  const rows=elements['switch-order-list'].children;
  await rows[2].dispatch('dragstart');await rows[0].dispatch('drop');
  assert.deepEqual(keys(),['b','lm','a']);
  await elements['switch-order-save'].dispatch('click');await flushMany();
  assert.deepEqual(writes[0],{model:'m',order:[{provider:'workbuddy',account_id:'b'},{provider:'loomy',account_id:'lm'},{provider:'workbuddy',account_id:'a'}]});
  assert.equal(elements['switch-order-status'].textContent,'切换顺序已保存');
  await document.dispatch('keydown',{key:'Escape'});assert.equal(elements['switch-order-popover'].hidden,true);
  await label.dispatch('mouseenter');assert.deepEqual(keys(),['b','lm','a']);
  await elements['switch-order-list'].children[0].children.at(-1).dispatch('click');
  assert.deepEqual(keys(),['lm','b','a']);
  fail=true;await elements['switch-order-save'].dispatch('click');await flushMany();
  assert.equal(elements['switch-order-status'].textContent,'保存失败');
  await elements['switch-order-close'].dispatch('click');await label.dispatch('mouseenter');assert.deepEqual(keys(),['b','lm','a']);
  fail=false;await elements['switch-order-reset'].dispatch('click');assert.deepEqual(keys(),['lm','a','b']);
  await elements['switch-order-save'].dispatch('click');await flushMany();assert.deepEqual(writes.at(-1).order,[]);
  await elements['accounts-tab'].dispatch('click');assert.equal(elements['switch-order-popover'].hidden,true);
}

async function verifyAllHistorySources() {
  const elements=makePageElements(),document=makeDocument(elements),timers=makeTimers(),{window}=makeWindow(timers);const urls=[];
  const totals=n=>({input_tokens:n,output_tokens:0,cache_write_tokens:0,total_tokens:n,records:1,estimated_records:0,incomplete_records:0});
  const sources=[{id:'proxy-trae',provider:'trae',kind:'proxy',status:'ok',coverage_start:'2026-11-20',coverage_end:'2026-11-20',range_tokens:200},
    {id:'.workbuddy',provider:'workbuddy',kind:'client',status:'ok',coverage_start:'2026-11-19',coverage_end:'2026-11-20',range_tokens:100}];
  async function fetch(url) {
    if(url.includes('/overview/history?')){
      urls.push(url);const q=new URL(url,'http://localhost').searchParams,source=q.get('source')||'all',provider=q.get('provider');
      const all=source==='all',amount=provider||!all?200:300;
      return jsonResponse({start:'2026-11-19',end:'2026-11-20',source,sources,included_sources:provider?['proxy-trae']:sources.map(s=>s.id),potential_overlap:all&&!provider,cache_hit:true,cache_ttl_seconds:30,cache_expires_at:9999,totals:totals(amount),series:[],models:[],accounts:[{provider:'trae',account_id:'unknown',...totals(amount)}]});
    }
    if(url.endsWith('/accounts'))return jsonResponse(snapshotFixture([]));if(url.endsWith('/settings'))return jsonResponse(settingsFixture());return jsonResponse({});
  }
  startPage(document,window,fetch);await flushMany();await elements['overview-tab'].dispatch('click');await elements['overview-history-tab'].dispatch('click');await flushMany();
  assert.equal(elements['history-source'].children[0].value,'all');assert.equal(elements['history-source'].value,'all');
  assert.equal(elements['history-total'].textContent,'300');assert.equal(elements['history-merge-note'].hidden,false);
  assert.match(elements['history-coverage'].textContent,/合并 2/);assert.match(elements['history-cache-status'].textContent,/30 秒/);
  await elements['history-refresh'].dispatch('click');await flushMany();assert.ok(urls.at(-1).includes('refresh=true'));
  elements['history-provider'].value='trae';await elements['history-provider'].dispatch('change');await flushMany();
  assert.equal(elements['history-total'].textContent,'200');assert.equal(elements['history-source'].value,'all');assert.equal(elements['history-source'].children.length,2);
  elements['history-source'].value='proxy-trae';await elements['history-source'].dispatch('change');await flushMany();
  assert.equal(elements['history-merge-note'].hidden,true);assert.ok(urls.at(-1).includes('source=proxy-trae'));
  elements['language-select'].value='en';await elements['language-select'].dispatch('change');
  assert.equal(elements['history-source'].children[0].textContent,'All sources');assert.match(elements['history-status'].textContent,/Updated/);
}

async function verifyHistoryOverview() {
  const elements = makePageElements(), document = makeDocument(elements), timers = makeTimers(), {window} = makeWindow(timers);
  let reads = 0, live = 0, pending = null;
  const totals = {input_tokens:100, output_tokens:20, cache_write_tokens:5, total_tokens:125, records:2,estimated_records:1,incomplete_records:0};
  const sources = [
    {id:'.workbuddy',provider:'workbuddy',kind:'client',status:'ok',coverage_start:'2026-11-20',coverage_end:'2026-11-20',range_tokens:125},
    {id:'trae-client',provider:'trae',kind:'client',status:'unavailable',reason:'trae_plaintext_required',coverage_start:null,coverage_end:null,range_tokens:0}];
  const snapshot = {start:'2026-11-20',end:'2026-11-20',source:'.workbuddy',sources,totals,series:[{day:'2026-11-20',...totals}],
    accounts:[{account_id:'unknown',...totals}],models:[{model:'<unsafe-model>',...totals}]};
  async function fetch(url) {
    if (url.includes('/overview/history?')) { reads++; if (pending) return await pending; return jsonResponse(snapshot); }
    if (url.endsWith('/overview')) { live++; return jsonResponse({}); }
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  startPage(document, window, fetch); await flushMany();
  assert.equal(reads, 0);
  await elements['overview-tab'].dispatch('click'); await flushMany();
  await elements['overview-history-tab'].dispatch('click'); await flushMany();
  assert.equal(elements['overview-live-panel'].hidden, true);
  assert.equal(elements['overview-history-panel'].hidden, false);
  assert.equal(reads, 1);
  assert.equal(elements['history-total'].textContent, '125');
  assert.equal(elements['history-chart'].children.filter(n => n.tagName === 'RECT').length, 3);
  assert.ok(walk(elements['history-models']).some(n => n.textContent === '<unsafe-model>'));
  assert.ok(walk(elements['history-sources']).some(n => n.textContent.includes('明文会话库')));
  assert.equal([...timers.timeouts.values()].filter(t => t.delay === 1000).length, 0, 'live polling stops in history view');
  const poll = [...timers.timeouts.values()].find(t => t.delay === 60000);
  assert.ok(poll); await poll.fn(); await flushMany(); assert.equal(reads, 2);
  elements['history-start'].value='2026-11-25'; elements['history-end'].value='2026-11-01';
  await elements['history-refresh'].dispatch('click'); await flushMany();
  assert.equal(reads, 2, 'invalid dates do not query');
  assert.match(elements['history-status'].textContent, /366/);
  elements['history-start'].value='2026-11-01'; elements['history-end'].value='2026-11-28';
  let resolve; pending = new Promise(done => {resolve=done;});
  await elements['history-refresh'].dispatch('click'); await flushMany();
  await elements['accounts-tab'].dispatch('click');
  resolve(jsonResponse({...snapshot,totals:{...totals,total_tokens:999}})); await flushMany();
  assert.equal(elements['history-total'].textContent, '125', 'late response cannot paint another view');
  const previous = reads; document.visibilityState='hidden'; await document.dispatch('visibilitychange');
  await poll.fn(); assert.equal(reads, previous);
}

async function verifyLoomyLoginDialog() {
  const elements = makePageElements(), document = makeDocument(elements), timers = makeTimers(), {window} = makeWindow(timers);
  const requests = [];
  let resolveSms, verifyCount = 0;
  async function fetch(url) {
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  fetch.loomy = async (url, options = {}) => {
    if (url.endsWith('/loomy/accounts')) return jsonResponse({accounts:[{id:'linked',uid:'u1',phone:'138****0000'}]});
    requests.push({url, body: options.body ? JSON.parse(options.body) : null});
    if (options.method === 'DELETE') return jsonResponse({ok:true});
    if (url.endsWith('/sms')) return await new Promise(resolve => { resolveSms = resolve; });
    if (url.endsWith('/sms/verify')) return jsonResponse({status:++verifyCount === 1 ? 'pending' : 'sent'});
    if (url.endsWith('/login')) return jsonResponse({initialized:true});
    throw new Error('unexpected request');
  };
  startPage(document, window, fetch); await flushMany();
  await elements['add-account-button'].dispatch('click');
  await elements['loomy-add'].dispatch('click');
  assert.equal(elements['add-account-dialog'].hidden, true);
  assert.equal(elements['loomy-login'].hidden, false);
  elements['loomy-phone'].value = '13800138000';
  const sending = elements['loomy-send'].dispatch('click');
  await flush();
  assert.equal(elements['loomy-send'].disabled, true);
  assert.equal(elements['loomy-send'].textContent, '发送中…');
  resolveSms(jsonResponse({job_id:'job-1',verification_url:'https://loomy.xunfei.cn/api/workspace/auth/sms-verification#challengeId=c&pageToken=p'})); await sending;
  assert.equal(elements['loomy-verification'].hidden, false);
  assert.equal(elements['loomy-send'].disabled, true);
  assert.ok(elements['loomy-status'].textContent.includes('自动发送短信'));
  const poll = [...timers.timeouts.values()].find(item => item.delay === 750);
  assert.ok(poll); await poll.fn();
  assert.equal(elements['loomy-status'].textContent, '验证码已发送，请查收短信。');
  elements['loomy-code'].value = '123456';
  await elements['loomy-submit'].dispatch('click');
  assert.equal(elements['loomy-login'].hidden, true);
  assert.equal(elements['loomy-code'].value, '');
  assert.equal(elements.notice.textContent, 'Loomy 账号关联成功。');
  assert.equal(requests.find(item => item.url.endsWith('/login')).body.job_id, 'job-1');
  const relogin = walk(elements['loomy-list']).find(node => node.textContent === '重新登录');
  await relogin.dispatch('click');
  assert.equal(elements['loomy-login'].hidden, false);
  elements['loomy-phone'].value = '13800138000';
  const stale = elements['loomy-send'].dispatch('click'); await flush();
  assert.equal(requests.filter(item => item.url.endsWith('/sms')).at(-1).body.account_id, 'linked');
  await elements['loomy-close'].dispatch('click');
  assert.equal(elements['loomy-login'].hidden, true);
  await elements['loomy-add'].dispatch('click');
  resolveSms(jsonResponse({job_id:'stale'})); await stale;
  assert.ok(requests.some(item => item.url.endsWith('/sms/stale')));
  await elements['loomy-submit'].dispatch('click');
  assert.equal(elements['loomy-status'].textContent, '请先获取验证码。');
  await document.dispatch('keydown', {key:'Escape'});
  assert.equal(elements['loomy-login'].hidden, true);
  verifyCount = 0;
  await elements['loomy-add'].dispatch('click');
  elements['loomy-phone'].value = '13800138000';
  const cancelPending = elements['loomy-send'].dispatch('click'); await flush();
  resolveSms(jsonResponse({job_id:'cancel-me',verification_url:'https://loomy.xunfei.cn/api/workspace/auth/sms-verification#challengeId=c&pageToken=p'})); await cancelPending;
  assert.ok([...timers.timeouts.values()].some(item => item.delay === 750));
  await elements['loomy-close'].dispatch('click'); await flush();
  assert.ok(requests.some(item => item.url.endsWith('/sms/cancel-me')));
  assert.equal([...timers.timeouts.values()].filter(item => item.delay === 750).length, 0);
}

async function verifyDumateDesktopImport() {
  const elements = makePageElements(), document = makeDocument(elements), {window} = makeWindow(makeTimers());
  const writes = [];
  let autoEnabled = false, unknownCredits = false, webStatus = 'pending';
  async function fetch(url) {
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  fetch.dumate = async (url, options = {}) => {
    if (url.endsWith('/desktop-profiles')) return jsonResponse({profiles:[{profile_id:'p1',nickname:'桌面账号',station:'mainland',usable:true,linked:false}]});
    if (url.endsWith('/dumate/accounts')) return jsonResponse({accounts:[{id:'a1',nickname:'已有账号',profile_id:'p1', checkin:{status:'unknown'}}],settings:{auto_checkin_enabled:autoEnabled},active_account_id:null});
    if (url.endsWith('/dumate/accounts/a1/credits')) return jsonResponse({remaining:unknownCredits ? null : 12,total:20,used:8,packages:[],partial:true,unknown_count:1});
    if (url.endsWith('/dumate/accounts/a1/checkin-status')) return jsonResponse({status:'unknown',message:'状态未确认'});
    if (url.endsWith('/dumate/accounts/a1/active')) { writes.push({action:'active',marked:options.headers.get('X-Account-Manager')}); return jsonResponse({ok:true}); }
    if (url.endsWith('/dumate/settings')) { autoEnabled = JSON.parse(options.body).auto_checkin_enabled; return jsonResponse({auto_checkin_enabled:autoEnabled}); }
    if (url.endsWith('/dumate/logins')) { writes.push({action:'web-start',body:JSON.parse(options.body),marked:options.headers.get('X-Account-Manager')}); return jsonResponse({job_id:'job1'}); }
    if (url.endsWith('/dumate/logins/job1/poll')) return jsonResponse({status:webStatus,account_id:'a1'});
    if (url.endsWith('/dumate/logins/job1')) { writes.push({action:'web-cancel',marked:options.headers.get('X-Account-Manager')}); return jsonResponse({status:'cancelled'}); }
    if (url.endsWith('/import-desktop')) {
      writes.push({body:JSON.parse(options.body), marked:options.headers.get('X-Account-Manager')});
      return jsonResponse({account_id:'a1'});
    }
    return jsonResponse({ok:true});
  };
  startPage(document, window, fetch); await flushMany();
  await elements['dumate-add'].dispatch('click'); await flushMany();
  assert.equal(elements['dumate-login'].hidden, false);
  assert.equal(elements['dumate-profile'].options.length, 1);
  elements['dumate-profile'].value = 'p1';
  await elements['dumate-submit'].dispatch('click'); await flushMany();
  assert.deepEqual(writes[0], {body:{profile_id:'p1'}, marked:'1'});
  assert.equal(elements['dumate-login'].hidden, true);
  const relogin = walk(elements['dumate-list']).find(node => node.textContent === '重新登录');
  assert.ok(relogin); await relogin.dispatch('click'); await flushMany();
  elements['dumate-profile'].value = 'p1';
  await elements['dumate-submit'].dispatch('click'); await flushMany();
  assert.deepEqual(writes[1], {body:{profile_id:'p1',account_id:'a1'}, marked:'1'});
  const nodes = () => walk(elements['dumate-list']);
  const checkbox = nodes().find(node => node.type === 'checkbox');
  assert.equal(checkbox.checked, false);
  checkbox.checked = true; await checkbox.dispatch('change'); await flushMany();
  assert.equal(autoEnabled, true);
  await nodes().find(node => node.textContent === '查询积分').dispatch('click'); await flushMany();
  assert.ok(nodes().some(node => node.textContent.includes('剩余积分：12') && node.textContent.includes('不完整')));
  unknownCredits = true;
  await nodes().find(node => node.textContent === '刷新积分').dispatch('click'); await flushMany();
  assert.ok(nodes().some(node => node.textContent.includes('上游未提供可解析的积分额度')));
  await nodes().find(node => node.textContent === '查询签到').dispatch('click'); await flushMany();
  assert.ok(nodes().some(node => node.textContent === '状态未确认'));
  await nodes().find(node => node.textContent === '设为默认').dispatch('click'); await flushMany();
  assert.deepEqual(writes[2], {action:'active',marked:'1'});
  await elements['dumate-add'].dispatch('click'); await flushMany();
  await elements['dumate-web-start'].dispatch('click'); await flushMany();
  assert.deepEqual(writes[3], {action:'web-start',body:{},marked:'1'});
  assert.equal(elements['dumate-web-cancel'].hidden, false);
  await elements['dumate-web-cancel'].dispatch('click'); await flushMany();
  assert.deepEqual(writes[4], {action:'web-cancel',marked:'1'});
  assert.equal(elements['dumate-web-cancel'].hidden, true);
  await elements['dumate-close'].dispatch('click');
  const webRelogin = walk(elements['dumate-list']).find(node => node.textContent === '重新登录');
  await webRelogin.dispatch('click'); await flushMany();
  webStatus = 'success';
  await elements['dumate-web-start'].dispatch('click'); await flushMany();
  assert.deepEqual(writes[5], {action:'web-start',body:{account_id:'a1'},marked:'1'});
  assert.equal(elements['dumate-login'].hidden, true);
}

async function verifyCodeArtsLinkedProfileAndRefresh() {
  const elements=makePageElements(), document=makeDocument(elements), {window}=makeWindow(makeTimers());
  let status='expired';
  async function fetch(url) {
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  fetch.codearts = async url => {
    if (url.endsWith('/desktop-profiles')) return jsonResponse({profiles:[{profile_id:'p1',nickname:'hawky',usable:true,linked:true,linked_account_id:'a1'}]});
    if (url.endsWith('/codearts/accounts')) return jsonResponse({accounts:[{id:'a1',nickname:'hawky',auth:{source:'desktop',status,expires_at:'2026-12-06T04:04:20Z'}}],settings:{auto_checkin_enabled:false}});
    return jsonResponse({});
  };
  startPage(document,window,fetch); await flushMany();
  let nodes=()=>walk(elements['codearts-list']);
  assert.ok(nodes().some(node=>node.textContent.includes('已过期')));
  status='valid'; await document.dispatch('visibilitychange'); await flushMany();
  assert.ok(nodes().some(node=>node.textContent.includes('有效')));
  await elements['codearts-add'].dispatch('click'); await flushMany();
  assert.equal(elements['codearts-profile'].options.length,1);
  assert.equal(elements['codearts-profile'].options[0].disabled,true);
  assert.ok(elements['codearts-status'].textContent.includes('已关联'));
  await elements['codearts-close'].dispatch('click');
  await nodes().find(node=>node.tagName==='BUTTON' && node.textContent==='重新登录').dispatch('click');
  await flushMany();
  assert.equal(elements['codearts-profile'].options.length,1);
  assert.equal(elements['codearts-profile'].options[0].disabled,false);
  assert.ok(elements['codearts-profile'].options[0].textContent.includes('hawky'));
}

async function verifyCodeArtsDesktopImport() {
  const elements = makePageElements(), document = makeDocument(elements), {window} = makeWindow(makeTimers());
  let active = false, autoEnabled = false; const writes = [];
  async function fetch(url) {
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  fetch.codearts = async (url, options = {}) => {
    if (url.endsWith('/desktop-profiles')) return jsonResponse({profiles:[{profile_id:'p1',nickname:'桌面账号',usable:true,linked:false}]});
    if (url.endsWith('/codearts/accounts')) return jsonResponse({accounts:[{id:'a1',nickname:'账号',checkin:{status:'unknown'}}],settings:{auto_checkin_enabled:autoEnabled},active_account_id:active?'a1':null});
    if (url.endsWith('/codearts/accounts/a1/credits')) return jsonResponse({remaining:null,partial:true,packages:[]});
    if (url.endsWith('/codearts/accounts/a1/models')) return jsonResponse({data:[{id:'test-model'}],source:'live'});
    if (url.endsWith('/codearts/accounts/a1/checkin-status')) return jsonResponse({status:'unchecked',claimable:true});
    if (url.endsWith('/codearts/accounts/a1/checkin')) { writes.push({kind:'claim',marker:options.headers.get('X-Account-Manager')}); return jsonResponse({status:'unknown',message:'未确认'}); }
    if (url.endsWith('/codearts/accounts/a1/active')) { active=true; writes.push({kind:'active',marker:options.headers.get('X-Account-Manager')}); return jsonResponse({ok:true}); }
    if (url.endsWith('/codearts/settings')) { autoEnabled=JSON.parse(options.body).auto_checkin_enabled; return jsonResponse({auto_checkin_enabled:autoEnabled}); }
    if (url.endsWith('/import-desktop')) { writes.push({kind:'import',body:JSON.parse(options.body),marker:options.headers.get('X-Account-Manager')}); return jsonResponse({account_id:'a1'}); }
    return jsonResponse({ok:true});
  };
  startPage(document,window,fetch); await flushMany();
  await elements['codearts-add'].dispatch('click'); await flushMany();
  assert.equal(elements['codearts-login'].hidden,false);
  elements['codearts-station'].value='international';
  elements['codearts-profile'].value='p1'; await elements['codearts-submit'].dispatch('click'); await flushMany();
  assert.deepEqual(writes[0],{kind:'import',body:{profile_id:'p1'},marker:'1'});
  const nodes=()=>walk(elements['codearts-list']);
  assert.ok(nodes().find(n=>n.textContent==='签到').disabled,'unknown status cannot be claimed');
  await nodes().find(n=>n.textContent==='查询签到').dispatch('click'); await flushMany();
  assert.equal(nodes().find(n=>n.textContent==='签到').disabled,false);
  await nodes().find(n=>n.textContent==='签到').dispatch('click'); await flushMany();
  assert.equal(writes.find(x=>x.kind==='claim').marker,'1');
  await nodes().find(n=>n.textContent==='查询积分').dispatch('click'); await flushMany();
  assert.ok(nodes().some(n=>n.textContent.includes('上游未提供可解析的积分额度')));
  await nodes().find(n=>n.textContent==='查看模型').dispatch('click'); await flushMany();
  assert.ok(nodes().some(n=>n.textContent==='test-model'));
  await nodes().find(n=>n.textContent==='设为默认').dispatch('click'); await flushMany();
  assert.equal(writes.find(x=>x.kind==='active').marker,'1');
  const checkbox=nodes().find(n=>n.type==='checkbox'); checkbox.checked=true; await checkbox.dispatch('change'); await flushMany();
  assert.equal(autoEnabled,true);
}

async function verifyCodeArtsStationAndTokenQuota() {
  const elements = makePageElements(), document = makeDocument(elements, makeStaticNodes(elements)), {window} = makeWindow(makeTimers());
  const logins = [], deletes = [];
  async function fetch(url) {
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  fetch.codearts = async (url, options = {}) => {
    if (url.endsWith('/desktop-profiles')) return jsonResponse({profiles:[]});
    if (url.endsWith('/codearts/accounts')) return jsonResponse({accounts:[
      {id:'cn', nickname:'大陆号', station:'mainland', checkin:{status:'unchecked', claimable:true}},
      {id:'intl', nickname:'国际号', station:'international', checkin:{status:'unsupported', claimable:false, message:'HDN.1000'}},
    ], settings:{auto_checkin_enabled:false}, active_account_id:null});
    if (url.endsWith('/codearts/accounts/intl/credits')) return jsonResponse({
      remaining:987654321, total:1000000000, used:12345679, unit:'tokens', plan:'Free <img src=x onerror=1>',
      start_date:'2026-12-01', end_date:'2026-12-31', partial:false, status:'ok',
      packages:[{name:'Free <b>tokens</b>', remaining:987654321, total:1000000000, unit:'tokens', expires_at:'2026-12-31'}],
    });
    if (url.endsWith('/codearts/accounts/intl/models') || url.endsWith('/codearts/accounts/cn/models')) return jsonResponse({data:[], source:'live'});
    if (url.endsWith('/codearts/accounts/cn/credits')) return jsonResponse({remaining:5, total:10, packages:[]});
    if (url.endsWith('/codearts/logins') && options.method === 'POST') {
      const body = JSON.parse(options.body);
      logins.push(body);
      const selectedStation = body.station || (body.account_id === 'intl' ? 'international' : 'mainland');
      const authorization_url = selectedStation === 'international'
        ? 'https://auth.huaweicloud.com/authui/login?site=intl&locale=en-us&service=' + encodeURIComponent('https://codearts.ap-southeast-1.huaweicloud.com/portal/authorize?x=1')
        : 'https://codearts.huaweicloud.com/portal/authorize?x=1';
      return jsonResponse({job_id:'job-' + logins.length, authorization_url, expires_in:600});
    }
    if (url.includes('/codearts/logins/') && url.endsWith('/poll')) return jsonResponse({status:'pending'});
    if (url.includes('/codearts/logins/') && options.method === 'DELETE') { deletes.push(url); return jsonResponse({ok:true}); }
    return jsonResponse({ok:true});
  };
  startPage(document, window, fetch); await flushMany();
  const cards = () => elements['codearts-list'].children.filter(node => node.className === 'account-card');
  const cardFor = (name) => cards().find(card => walk(card).some(node => node.textContent.includes(name)));
  const intlCard = cardFor('国际号');
  assert.ok(walk(intlCard).some(node => node.textContent.includes('国际站（ap-southeast-1）')));
  assert.ok(walk(intlCard).some(node => node.textContent.includes('该站点不支持签到')));
  assert.ok(!walk(intlCard).some(node => node.tagName === 'BUTTON' && node.textContent === '签到'));
  assert.ok(walk(cardFor('大陆号')).some(node => node.textContent.includes('中国大陆')));

  await walk(intlCard).find(node => node.tagName === 'BUTTON' && node.textContent === '查询积分').dispatch('click'); await flushMany();
  const refreshed = walk(cardFor('国际号'));
  const text = refreshed.map(node => node.textContent).join(' | ');
  assert.ok(text.includes('Token 额度：987654321 / 1000000000'));
  assert.ok(text.includes('Free <img src=x onerror=1>'));
  assert.ok(text.includes('有效期 2026-12-01 至 2026-12-31'));
  assert.ok(text.includes('Free <b>tokens</b>: 987654321 / 1000000000 tokens · 2026-12-31'));
  assert.ok(!refreshed.some(node => node.tagName === 'IMG'));

  await elements['codearts-add'].dispatch('click'); await flushMany();
  assert.equal(elements['codearts-station'].value, 'mainland');
  assert.equal(elements['codearts-station'].disabled, false);
  elements['codearts-station'].value = 'international';
  await elements['codearts-oauth-start'].dispatch('click'); await flushMany();
  assert.deepEqual(logins[0], {station:'international'});
  assert.equal(elements['codearts-station'].disabled, true);
  assert.equal(elements['codearts-oauth-start'].disabled, true);
  assert.ok(elements['codearts-oauth-link'].href.startsWith('https://auth.huaweicloud.com/authui/login?site=intl'));
  await elements['codearts-oauth-cancel'].dispatch('click'); await flushMany();
  assert.equal(deletes.length, 1);
  assert.equal(elements['codearts-station'].disabled, false);
  assert.equal(elements['codearts-oauth-cancel'].hidden, true);
  await elements['codearts-close'].dispatch('click'); await flushMany();
  assert.equal(elements['codearts-station'].value, 'mainland');

  await walk(cardFor('国际号')).find(node => node.tagName === 'BUTTON' && node.textContent === '重新登录').dispatch('click'); await flushMany();
  assert.equal(elements['codearts-station'].value, 'international');
  assert.equal(elements['codearts-station'].disabled, true);
  await elements['codearts-oauth-start'].dispatch('click'); await flushMany();
  assert.deepEqual(logins[1], {account_id:'intl'});
  assert.equal(elements['codearts-station'].disabled, true);
  await elements['codearts-oauth-cancel'].dispatch('click'); await flushMany();
  assert.equal(elements['codearts-station'].disabled, true);
  await elements['codearts-oauth-start'].dispatch('click'); await flushMany();
  assert.deepEqual(logins[2], {account_id:'intl'});
  await elements['codearts-oauth-cancel'].dispatch('click'); await flushMany();
  await elements['codearts-close'].dispatch('click'); await flushMany();

  await walk(cardFor('大陆号')).find(node => node.tagName === 'BUTTON' && node.textContent === '重新登录').dispatch('click'); await flushMany();
  assert.equal(elements['codearts-station'].value, 'mainland');
  await elements['codearts-close'].dispatch('click'); await flushMany();

  elements['language-select'].value = 'en';
  await elements['language-select'].dispatch('change'); await flushMany();
  assert.ok(walk(cardFor('国际号')).some(node => node.textContent.includes('International (ap-southeast-1)')));
  assert.ok(walk(cardFor('国际号')).some(node => node.textContent.includes('Check-in is not supported on this site.')));
  const translated = document.querySelectorAll('[data-i18n]');
  assert.ok(translated.some(node => node.getAttribute('data-i18n') === 'codearts.station' && node.textContent === 'Browser sign-in site'));
  assert.ok(translated.some(node => node.getAttribute('data-i18n') === 'codearts.stationHint' && node.textContent.includes('Desktop links use the site saved in the desktop profile')));
  assert.ok(translated.some(node => node.getAttribute('data-i18n') === 'codearts.stationMainland' && node.textContent === 'Mainland China'));
  assert.ok(translated.some(node => node.getAttribute('data-i18n') === 'codearts.stationInternational' && node.textContent === 'International (ap-southeast-1)'));
  elements['language-select'].value = 'zh-CN';
  await elements['language-select'].dispatch('change'); await flushMany();
  assert.ok(document.querySelectorAll('[data-i18n]').some(node => node.getAttribute('data-i18n') === 'codearts.station' && node.textContent === '浏览器登录站点'));
}

async function verifyLoomyStatusFeedback() {
  const elements = makePageElements(), document = makeDocument(elements), {window} = makeWindow(makeTimers());
  elements['loomy-login'].hidden = true;
  async function fetch(url) {
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  let resolveQuery;
  let fail = false;
  let loomyAuto = false;
  const modelCalls = [];
  fetch.loomy = async (url, options = {}) => {
    if (url.endsWith('/loomy/accounts')) return jsonResponse({settings:{auto_checkin_enabled:loomyAuto},accounts:[{id:'one',uid:'u1',phone:'138****0000'}, {id:'two',uid:'u2',phone:'139****0000'}]});
    if (url.endsWith('/loomy/settings')) { assert.equal(options.headers.get('X-Account-Manager'), '1'); loomyAuto = JSON.parse(options.body).auto_checkin_enabled; return jsonResponse({auto_checkin_enabled:loomyAuto}); }
    if (url.endsWith('/one/device-evidence')) return jsonResponse({status:'pending',open_url:'https://loomy.xunfei.cn/auth/desktop/device-evidence?request_id=test#launch_ticket=test'});
    if (url.endsWith('/one/device-evidence/poll')) return jsonResponse({status:'ready'});
    if (url.endsWith('/loomy/v1/models')) {
      const accountId = options.headers.get('X-Loomy-Account-Id');
      modelCalls.push(accountId);
      return jsonResponse({data: [{id: accountId + '-model', name: '模型 ' + accountId}]});
    }
    if (url.endsWith('/credits')) return jsonResponse({remaining:18804,packages:[{name:'长期积分',remaining:14000},{name:'每日赠送积分',remaining:4804}]});
    if (url.endsWith('/checkin')) { assert.equal(options.headers.get('X-Account-Manager'), '1'); return jsonResponse({status:'unknown',message:'服务端每日积分周期已返回，签到结果尚未确认'}); }
    if (fail) return jsonResponse({detail:'积分查询失败'}, false, 502);
    return await new Promise(resolve => { resolveQuery = resolve; });
  };
  startPage(document, window, fetch);
  await flushMany();
  const autoToggle = walk(elements['loomy-list'].children[0]).find(node => node.type === 'checkbox');
  assert.equal(autoToggle.checked, false);
  autoToggle.checked = true; await autoToggle.dispatch('change');
  assert.equal(loomyAuto, true);
  const first = () => walk(elements['loomy-list'].children[1]);
  const second = () => walk(elements['loomy-list'].children[2]);
  await first().find(node => node.textContent === '更新设备资料').dispatch('click'); await flushMany();
  assert.ok(first().some(node => node.textContent === '设备资料已获取'));
  const button = first().find(node => node.textContent === '查询每日积分状态');
  assert.ok(button && first().some(node => node.textContent === '每日积分状态尚未查询'));
  const pending = button.dispatch('click');
  await flush();
  assert.ok(first().some(node => node.textContent === '正在查询积分记录…'));
  assert.equal(first().find(node => node.textContent === '查询每日积分状态').disabled, true);
  assert.equal(elements['loomy-login'].hidden, true);
  resolveQuery(jsonResponse({status:'unknown',message:'积分查询成功；每日刷新状态尚无法确认'}));
  await pending;
  assert.equal(first().find(node => node.textContent === '查询每日积分状态').disabled, false);
  assert.ok(first().some(node => node.textContent === '积分查询成功；每日刷新状态尚无法确认'));
  assert.ok(second().some(node => node.textContent === '每日积分状态尚未查询'));
  await first().find(node => node.textContent === '查询积分').dispatch('click');
  assert.ok(first().some(node => node.textContent === '剩余积分：18804'));
  assert.ok(first().some(node => node.textContent === '每日赠送积分: 4804'));
  await first().find(node => node.textContent === '签到').dispatch('click');
  assert.ok(first().some(node => node.textContent.includes('签到结果尚未确认')));
  await first().find(node => node.textContent === '查看模型').dispatch('click');
  await flushMany();
  assert.deepEqual(modelCalls, ['one']);
  assert.ok(first().some(node => node.textContent === '模型 one (one-model)'));
  assert.ok(!second().some(node => node.textContent === '模型 one (one-model)'));
  await second().find(node => node.textContent === '查看模型').dispatch('click');
  await flushMany();
  assert.deepEqual(modelCalls, ['one', 'two']);
  assert.ok(second().some(node => node.textContent === '模型 two (two-model)'));
  await first().find(node => node.textContent === '刷新模型').dispatch('click');
  await flushMany();
  assert.deepEqual(modelCalls, ['one', 'two', 'one']);
  fail = true;
  await first().find(node => node.textContent === '查询每日积分状态').dispatch('click');
  assert.ok(first().some(node => node.textContent === '积分查询失败'));
  assert.equal(first().find(node => node.textContent === '查询每日积分状态').disabled, false);
}

async function verifyQoderProviderControls() {
  const elements = makePageElements(), document = makeDocument(elements), {window} = makeWindow(makeTimers());
  document.body = new Element('body');
  let credits = null, checkin = null, active = null;
  const settings = {auto_checkin_enabled:false, keepalive_enabled:true}, calls = [];
  async function fetch(url) {
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  fetch.qoder = async (url, options = {}) => {
    calls.push({url, method:options.method || 'GET'});
    if (url.endsWith('/qoder/accounts')) return jsonResponse({accounts:[],settings});
    if (url.endsWith('/qoder-global/accounts')) return jsonResponse({accounts:[{id:'qg',uid:'u',nickname:'Qoder provider',credits,checkin}],settings,active_account_id:active,logs:[{timestamp:1,operation:'checkin',status:'unavailable',message:'当前无每日活动'}]});
    if (url.endsWith('/credits')) {
      credits = {status:'ok',remaining:100,total:700,used:600,checked_at:Date.now()/1000,buckets:[{kind:'addOnQuota',remaining:100,total:700}]};
      return jsonResponse(credits);
    }
    if (url.endsWith('/checkin-status')) {
      checkin = {status:'unavailable',message:'当前无每日活动',checked_at:Date.now()/1000,next_available_at:Date.now()/1000+3600};
      return jsonResponse(checkin);
    }
    if (url.endsWith('/models')) return jsonResponse({data:[{id:'qfmodel',display_name:'Qoder model'}],source:'live'});
    assert.equal(options.headers.get('X-Account-Manager'),'1');
    if (url.endsWith('/settings')) Object.assign(settings,JSON.parse(options.body));
    if (url.endsWith('/active')) active='qg';
    return jsonResponse({ok:true});
  };
  startPage(document,window,fetch); await flushMany(15);
  const nodes = () => walk(elements['qoder-list']);
  assert.ok(nodes().some(n=>n.textContent.includes('剩余 100 / 总计 700')));
  assert.ok(nodes().some(n=>n.textContent==='当前无每日活动'));
  const automatic = nodes().find(n=>n.tagName==='LABEL' && walk(n).some(c=>c.textContent.includes('自动签到')));
  const checkbox = walk(automatic).find(n=>n.tagName==='INPUT');
  checkbox.checked=true; await checkbox.dispatch('change'); assert.equal(settings.auto_checkin_enabled,true);
  await nodes().find(n=>n.textContent==='设为默认').dispatch('click'); await flushMany();
  assert.equal(active,'qg');
  await nodes().find(n=>n.textContent==='查看模型').dispatch('click'); await flushMany();
  assert.ok(nodes().some(n=>n.textContent==='Qoder model (qfmodel)'));
  await nodes().filter(n=>n.textContent==='运行记录')[1].dispatch('click');
  assert.ok(walk(document.body).some(n=>n.tagName==='DIALOG' && n.open));
  assert.ok(walk(document.body).some(n=>n.textContent.includes('当前无每日活动')));
  assert.ok(!calls.some(c=>c.method==='POST' && c.url.endsWith('/checkin')));
}

async function verifyQoderGlobalControls() {
  const elements = makePageElements(), document = makeDocument(elements), {window, popup} = makeWindow(makeTimers());
  const calls = [];
  async function fetch(url) {
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  fetch.qoder = async (url, options = {}) => {
    calls.push({url, method: options.method || 'GET'});
    if (url.endsWith('/qoder-global/accounts')) return jsonResponse({accounts:[{id:'global-id', uid:'123', nickname:'Global user'}]});
    if (url.endsWith('/qoder/accounts')) return jsonResponse({accounts:[]});
    assert.equal(options.headers.get('X-Account-Manager'), '1');
    if (url.endsWith('/logins')) return jsonResponse({id:'global-job', auth_url:'https://qoder.com/device/selectAccounts'});
    if (url.endsWith('/poll')) return jsonResponse({status:'pending'});
    if (url.endsWith('/checkin')) return jsonResponse({status:'checked', message:'ok'});
    return jsonResponse({status:'cancelled'});
  };
  startPage(document, window, fetch);
  await flushMany();
  assert.ok(walk(elements['qoder-list']).some(node => node.textContent === 'Global user'));
  const checkin = walk(elements['qoder-list']).find(node => node.textContent === '签到');
  assert.ok(checkin); await checkin.dispatch('click');
  assert.ok(calls.some(call => call.url.endsWith('/qoder-global/accounts/global-id/checkin') && call.method === 'POST'));
  await elements['qoder-global-add'].dispatch('click');
  await flushMany();
  assert.equal(popup.location.href, 'https://qoder.com/device/selectAccounts');
  assert.ok(calls.some(call => call.url.endsWith('/qoder-global/logins/global-job/poll')));
  await elements['qoder-cancel'].dispatch('click');
  assert.ok(calls.some(call => call.url.endsWith('/qoder-global/logins/global-job') && call.method === 'DELETE'));
}

async function verifyCatTravelControls() {
  const elements = makePageElements(), document = makeDocument(elements), {window} = makeWindow(makeTimers());
  let enabled = false;
  const writes = [];
  async function fetch(url) {
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture([accountFixture(), accountFixture({id:'global', backend:'global'})]));
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    return jsonResponse({});
  }
  fetch.travel = async (url, options = {}) => {
    if (url.endsWith('/travel/settings')) {
      if (options.method === 'PATCH') {
        assert.equal(options.headers.get('X-Account-Manager'), '1');
        enabled = JSON.parse(options.body).enabled;
      }
      return jsonResponse({enabled});
    }
    if (options.method === 'POST') {
      assert.equal(options.headers.get('X-Account-Manager'), '1');
      writes.push(url);
      return jsonResponse({ok:true, action:'departed'});
    }
    return jsonResponse({ok:true, state:'idle'});
  };
  startPage(document, window, fetch);
  await flush(); await flush(); await flush();
  assert.equal(elements['travel-auto'].checked, false);
  elements['travel-auto'].checked = true;
  await elements['travel-auto'].dispatch('change');
  assert.equal(enabled, true);
  const domestic = findAccountCard(elements, 'existing');
  const global = findAccountCard(elements, 'global');
  assert.equal(walk(global).filter(node => node.textContent === '派出 / 领奖').length, 0);
  const button = walk(domestic).find(node => node.textContent === '派出 / 领奖');
  assert.ok(button);
  await button.dispatch('click');
  assert.equal(writes.length, 1);
  assert.match(walk(findAccountCard(elements, 'existing')).map(node => node.textContent).join(' '), /已派出/);
}

async function verifyAccountNotes() {
  const elements = makePageElements(), document = makeDocument(elements), {window} = makeWindow(makeTimers());
  const saves = [];
  window.prompt = () => '<operator note>';
  async function fetch(url, options = {}) {
    if (url.endsWith('/account-notes')) {
      if (options.method === 'PUT') {
        const body = JSON.parse(options.body); saves.push(body);
        assert.equal(options.headers.get('X-Account-Manager'), '1');
        return jsonResponse(body);
      }
      return jsonResponse({notes:[{provider:'workbuddy',account_id:'existing',note:'previous'}]});
    }
    if (url.endsWith('/accounts')) return jsonResponse(snapshotFixture());
    if (url.endsWith('/settings')) return jsonResponse(settingsFixture());
    if (url.endsWith('/model-routing')) return jsonResponse({models:{},routes:{}});
    return jsonResponse({});
  }
  startPage(document, window, fetch);
  await flush(); await flush(); await flush();
  const nodes = walk(elements['account-list']);
  const value = nodes.find(node => node.className === 'account-note-value');
  const edit = nodes.find(node => node.tagName === 'BUTTON' && node.textContent === '编辑备注');
  assert.ok(value && edit);
  assert.ok(value.textContent.includes('previous'));
  await edit.dispatch('click');
  assert.deepEqual(saves[0], {provider:'workbuddy',account_id:'existing',note:'<operator note>'});
  assert.ok(value.textContent.includes('<operator note>'));
}

(async () => {
  await verifyAccountNotes();
  await verifyOverviewPolling();
  await verifyRecentOverviewRows();
  await verifyAllHistorySources();
  await verifySwitchOrderPopover();
  await verifyProviderPolicies();
  await verifyCooldownDetails();
  await verifyQoderProviderLabels();
  await verifyHistoryOverview();
  await verifyModelMappingControls();
  await verifyLoomyLoginDialog();
  await verifyDumateDesktopImport();
  await verifyCodeArtsDesktopImport();
  await verifyCodeArtsStationAndTokenQuota();
  await verifyCodeArtsLinkedProfileAndRefresh();
  await verifyLoomyStatusFeedback();
  await verifyQoderGlobalControls();
  await verifyQoderProviderControls();
  await verifyCatTravelControls();
  await verifyModelRoutingTab();
  await verifyUnifiedAddDialog();
  await verifyTraeLoginFailureKeepsPopupVisible();
  await verifyProviderModelLists();
  await verifyTraeControlsInitialize();
  await verifyReloginButtons();
  for (const status of ['succeeded', 'cancelled', 'failed']) await verifyTerminalState(status);
  await verifyCancelFailureRecovery();
  await verifyAutoSwitchSettings();
  await verifyLanguagePreferenceAndDynamicTranslations();
  await verifyHttpErrorNoticeRelocalizes();
  await verifyCheckinQueryNoticeRelocalizes();
  await verifyLanguageFallbackAndUnavailableStorage();
  await verifyLanguageSwitchDuringPendingOperations();
  await verifyCooldownPollingAndLocalExpiry();
  await verifyOlderSnapshotCannotResetNewSetting();
  await verifyForegroundRefreshOwnsBusyState();
  await verifyIndependentSettingsWrites();
  await verifyCheckinDiscoveryAndActions();
  await verifyCheckinRechecksAfterBeijingMidnight();
  await verifyAutoCheckinIsBackendOwned();
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""


def test_admin_inline_script_syntax_and_terminal_controls(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed to execute the admin page's browser-free mock")

    html = ADMIN_HTML.read_text(encoding="utf-8")
    assert re.search(r"(?m)^\s*\[hidden\]\s*\{\s*display:\s*none\s*!important;\s*\}", html)
    script_path = tmp_path / "admin-page.js"
    script_path.write_text(_inline_script(), encoding="utf-8")
    translation_parser = _TranslationManifestParser()
    translation_parser.feed(html)
    translations_path = tmp_path / "admin-translations.json"
    translations_path.write_text(json.dumps(translation_parser.nodes), encoding="utf-8")

    subprocess.run([node, "--check", str(script_path)], check=True, capture_output=True, text=True, encoding="utf-8")
    harness_path = tmp_path / "admin-page-mock.cjs"
    harness_path.write_text(_DOM_HARNESS, encoding="utf-8")
    subprocess.run(
        [node, str(harness_path), str(script_path), str(translations_path)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_unified_account_list_and_provider_dialog():
    class PanelParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.sections = []
            self.controls = {}
            self.dialogs = []
            self.dialog_controls = {}
            self.void_tags = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "section":
                self.sections.append(attrs.get("aria-labelledby"))
            if tag == "dialog":
                self.dialogs.append(attrs.get("id"))
            if attrs.get("id") and self.dialogs:
                self.dialog_controls[attrs["id"]] = self.dialogs[-1]
            if attrs.get("id") and self.sections:
                self.controls[attrs["id"]] = self.sections[-1]

        def handle_endtag(self, tag):
            if tag == "section":
                self.sections.pop()
            if tag == "dialog":
                self.dialogs.pop()

    parser = PanelParser()
    parser.feed(ADMIN_HTML.read_text(encoding="utf-8"))
    for control in ("add-account-button", "login-progress", "account-list", "trae-list", "auto-switch-toggle", "auto-checkin-toggle", "trae-auto"):
        assert parser.controls[control] == "accounts-heading"
    assert parser.controls["mapping-open"] == "routing-heading"
    assert parser.controls["zero-balance-open"] == "routing-heading"
    for control in ("mapping-scope", "mapping-upstream", "mapping-name", "mapping-save", "mapping-list"):
        assert parser.dialog_controls[control] == "mapping-dialog"
        assert control not in parser.controls
    for control in ("zero-balance-scope", "zero-balance-upstream", "zero-balance-save", "zero-balance-list"):
        assert parser.dialog_controls[control] == "zero-balance-dialog"
    text = ADMIN_HTML.read_text(encoding="utf-8")
    assert 'id="add-account-dialog"' in text
    assert 'role="dialog"' in text
    for control in ("associate-button", "add-workbuddy-global", "trae-add"):
        assert f'id="{control}"' in text
