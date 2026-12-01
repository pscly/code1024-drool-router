# SPDX-License-Identifier: LGPL-3.0-or-later

"""Same-origin administrator viewer for SVG inspection reports."""
import html
import json
import re
import threading
import secrets
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from history_archive import RUN_PATTERN, valid_run_id
from render import artwork
from settings import cfg

PREFIX = cfg.prefix
NATIVE_PAGE = "/api/v1/pages/" + cfg.slug
ERROR_MESSAGES = {
    'ACCOUNT_INACTIVE': '账号已停用或不可调度', 'ACCOUNT_EXPIRED': '账号已过期',
    'ACCOUNT_UNAVAILABLE': '账号暂时不可用', 'PROXY_UNAVAILABLE': '绑定代理不可用',
    'PROXY_EXPIRED': '绑定代理已过期', 'PROXY_MISSING': '缺少绑定代理',
    'PROXY_ID_MISMATCH': '代理与账号绑定不一致', 'PROXY_INACTIVE': '绑定代理已停用',
    'PROXY_INVALID': '代理配置无效', 'PROXY_CONNECTION_FAILED': '代理连接失败',
    'MODEL_MAPPING_MISMATCH': '账号模型映射与巡检模型不一致',
    'TIMEOUT_GUARD_UNAVAILABLE': '请求时限保护不可用', 'REQUEST_DEADLINE': '已达请求时限',
    'NETWORK_ERROR': '网络请求失败', 'UPSTREAM_TIMEOUT': '上游请求超时',
    'INVALID_STREAM': '响应流格式异常', 'STREAM_TOO_LARGE': '响应流超过大小限制',
    'EVENT_TOO_LARGE': '响应事件过大', 'OUTPUT_TOO_LARGE': '输出超过大小限制',
    'UPSTREAM_INCOMPLETE': '上游未完整返回', 'EMPTY_RESPONSE': '模型返回空内容',
    'STREAM_INTERRUPTED': '响应流中断', 'UNSUPPORTED_ACCOUNT': '账号类型不支持',
    'MISSING_OAUTH_TOKEN': '账号缺少可用的登录凭据', 'INVALID_RESPONSE_TYPE': '响应类型不匹配',
    'INVALID_RESPONSE': '无法读取模型响应', 'INVALID_PROBE_DATA': '巡检返回数据异常',
    'DATABASE_READ_FAILED': '读取账号清单失败', 'MISSED_WINDOW': '已错过当日执行时间',
    'LEFT_GROUP': '账号已移出检测分组', 'PREVIOUS_RUN_INTERRUPTED': '上一次执行中断',
    'SVG_MISSING': '响应缺少完整 SVG 标签', 'NO_GROUP_ACCOUNTS': '分组当前没有符合条件的账号',
    'PROBE_ERROR': '巡检执行失败',
}


def reason(code):
    if not isinstance(code, str) or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,47}', code):
        return None
    if re.fullmatch(r'UPSTREAM_HTTP_[1-5][0-9]{2}', code):
        return '上游返回 HTTP ' + code[-3:] + '（' + code + '）'
    return ERROR_MESSAGES.get(code, '巡检执行异常') + '（' + code + '）'

REPORT = cfg.data_dir / "report.json"
SHANGHAI = timezone(timedelta(hours=8))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def admin_status(bearer, url):
    if not bearer or len(bearer) > 8192 or not re.fullmatch(r'Bearer [A-Za-z0-9._~-]+', bearer):
        return 401
    request = Request(url, headers={'Authorization': bearer, 'Accept': 'application/json'})
    try:
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=5) as response:
            data = json.loads(response.read(131073))
        user = data.get('data', {})
        if data.get('code') != 0 or not isinstance(user, dict) or user.get('status') != 'active':
            return 401
        return 200 if user.get('role') == 'admin' else 403
    except HTTPError as error:
        return error.code if error.code in (401, 403) else 503
    except (URLError, OSError, ValueError, AttributeError):
        return 503


_report_lock = threading.Lock()
_report_cache = {}


def read_report(path):
    """Reuse the immutable, atomically published snapshot across iframe requests."""
    with _report_lock:
        try:
            stat = path.stat()
        except FileNotFoundError:
            return {'days': {}, 'model': ''}
        key = (str(path), stat.st_ino, stat.st_mtime_ns, stat.st_size, datetime.now(SHANGHAI).date())
        if key in _report_cache:
            return _report_cache[key]
        with path.open('rb') as f:
            value = json.load(f)
        if value.get('version') != 1 or value.get('group_id') != cfg.group_id:
            raise ValueError('Unexpected report')
        days = {}
        for batch in sorted(value['days'], key=lambda b: b.get('started_at') or b['date'], reverse=True):
            run_id = batch.get('run_id') or 'timer-' + batch['date']
            if not valid_run_id(run_id, batch['date']) or run_id in days:
                raise ValueError('Invalid run identifier')
            days[run_id] = batch
        result = {'days': days, 'model': str(value.get('model', ''))}
        _report_cache.clear()
        _report_cache[key] = result
        return result


def batch_meta(run_id, batch):
    source = 'manual' if batch.get('source') == 'manual' else 'timer'
    moment = batch.get('started_at')
    when = (datetime.fromisoformat(moment).astimezone(SHANGHAI).strftime('%Y-%m-%d %H:%M:%S')
            if moment else batch['date'])
    return {'run_id': run_id, 'date': batch['date'], 'source': source,
            'label': when + (' · 手动检测' if source == 'manual' else ' · 自动检测'),
            'status': batch['status'], 'started_at': moment, 'finished_at': batch.get('finished_at'),
            'reason': reason(batch.get('code'))}


def run_profile(batch):
    return {key: batch.get(key) if isinstance(batch.get(key), str) else None
            for key in ('model', 'prompt', 'effort')}


def published(path, only=None, metadata=False):
    report = read_report(path)
    from history_archive import archived_index, archived_run
    recent = report['days']
    if only is not None:
        batch = recent.get(only) or archived_run(path, only)
        if batch is None:
            raise KeyError(only)
        items = [(only, batch)]
    elif metadata:
        combined = {b['run_id']: b for b in archived_index(path)}
        combined.update(recent)
        items = sorted(combined.items(), key=lambda pair: (pair[1].get('started_at') or pair[1]['date'], pair[0]), reverse=True)
    else:
        # Keep the legacy aggregate bounded. Older works are served by run ID.
        items = recent.items()
    days = []
    today = datetime.now(SHANGHAI).date()
    for run_id, batch in items:
        item = batch_meta(run_id, batch)
        if not metadata:
            item.update(run_profile(batch))
            item['instructions'] = batch.get('instructions') if isinstance(batch.get('instructions'), str) else None
            item['comparison_sample'] = batch.get('comparison_sample') is True
            rows = []
            for row in batch['rows']:
                name = row.get('account_name')
                public = {k: row.get(k) for k in ('status', 'duration_ms', 'input_tokens', 'output_tokens')}
                account_key = row.get('account')
                attempts = row.get('attempts')
                public['attempts'] = attempts if type(attempts) is int and attempts > 0 else None
                if (run_id in recent and row.get('status') in {'error', 'interrupted'}
                        and isinstance(batch.get('instructions'), str)
                        and isinstance(account_key, str)
                        and re.fullmatch(r'[A-Za-z]+-[1-9][0-9]{0,18}', account_key)
                        and today - timedelta(days=6) <= datetime.fromisoformat(batch['date']).date() <= today):
                    public['retry_key'] = account_key
                pid = row.get('proxy_id')
                public['proxy_id'] = pid if type(pid) is int and pid > 0 else None
                public['reason'] = reason(row.get('code'))
                public['account'] = name if isinstance(name, str) and name.strip() else '未命名账号'
                public['preview'] = artwork(row.get('html')) if row.get('status') == 'ok' else None
                public['script_omitted'] = bool(public['preview'] and re.search(
                    r'<script\b', row.get('html') or '', re.IGNORECASE))
                rows.append(public)
            item['rows'] = rows
        days.append(item)
    if metadata:
        counts = Counter(item['label'] for item in days)
        order = Counter()
        for item in days:
            label = item['label']
            if counts[label] > 1:
                order[label] += 1
                item['label'] = f"{label}（{order[label]}/{counts[label]}）"
    return {'days': days, 'group': cfg.group_label, 'model': report['model']}


def markdown(report):
    prefix = html.escape(PREFIX, quote=True)
    lines = [f'<iframe title="巡检操作" src="{prefix}" width="100%" height="120" '
             'style="width:100%;border:0"></iframe>']
    for batch in report['days']:
        lines.extend(['', '## ' + batch['label'], '',
                      f'<iframe title="本轮巡检作品" loading="lazy" src="{prefix}view/' +
                      batch['run_id'] + '" width="100%" height="220" style="width:100%;border:0"></iframe>'])
    return ('\n'.join(lines) + '\n').encode()


PAGE = """<!doctype html><html lang="zh-CN" data-prefix="__PREFIX__" data-menu="__MENU__" data-origin="__ORIGIN__"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__GROUP__ SVG 巡检</title>
<style>
:root {
  color-scheme: light; --ink:#192f31; --muted:#526967; --rule:#d4dfdc; --paper:#fff;
  --mat:#f1f5f2; --wash:#f4f8f6; --accent:#126958; --accent-text:#fff; --warning:#963f29;
  font:14px/1.5 "Source Sans 3","PingFang SC","Microsoft YaHei",sans-serif; color:var(--ink);
}
:root[data-theme=dark] {
  color-scheme:dark; --ink:#e0ece9; --muted:#a8bfba; --rule:#344d48; --paper:#152421;
  --mat:#e6eae5; --wash:#20332e; --accent:#8cd4bd; --accent-text:#102520; --warning:#f4a693;
}
* {box-sizing:border-box}
body {margin:0;background:transparent}
main {padding:5px 2px 12px;min-width:0}
button,select,summary {font:inherit}
button,select {color:var(--ink);border:1px solid var(--rule);background:var(--paper);border-radius:9px;padding:7px 12px;cursor:pointer}
button:focus-visible,select:focus-visible,summary:focus-visible {outline:2px solid var(--accent);outline-offset:2px}
button:hover,select:hover {border-color:var(--accent)}
button:disabled {cursor:wait;opacity:.65}
#state {margin:0;color:var(--muted)}
#state:empty,[hidden] {display:none!important}
main.controls {display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px 16px;background:var(--wash);border:1px solid var(--rule);border-radius:12px;padding:12px 16px}
.controls button {font-weight:650;color:var(--accent-text);background:var(--accent);border-color:var(--accent);padding:8px 18px}
.run-tools {display:flex;align-items:center;justify-content:flex-end;gap:8px;margin-bottom:7px;min-height:30px}
.run-tools button,.run-tools label {color:var(--muted);font-size:12px}
.run-tools select {max-width:min(100%,260px);padding:5px 8px}
.compare {display:grid;grid-template-columns:minmax(0,1fr);gap:16px}
.compare.paired {grid-template-columns:repeat(2,minmax(0,1fr))}
.batch {min-width:0;container:batch / inline-size}
.batch-info {display:flex;align-items:center;gap:7px 13px;flex-wrap:wrap;margin:0 0 6px;font-variant-numeric:tabular-nums}
.batch-count {font-size:16px;font-weight:700}
.batch-meta,.settings,.caption,.batch-note {font-size:12px;color:var(--muted)}
.batch-meta {overflow-wrap:anywhere}
.caption {font-weight:650;margin:0 0 5px}
.batch-note {margin:5px 0}
.settings {margin:0 0 11px}
.settings summary {cursor:pointer;width:fit-content}
.settings p {margin:5px 0;white-space:pre-wrap;color:var(--ink)}
.cards {display:grid;grid-template-columns:minmax(0,1fr);gap:14px;align-items:start}
@container batch (min-width:540px) {
  .cards {grid-template-columns:repeat(2,minmax(0,1fr))}
  .cards:has(>.account-tile:nth-child(2):last-child) {grid-template-columns:repeat(2,minmax(0,400px))}
}
@container batch (min-width:840px) {
  .cards {grid-template-columns:repeat(3,minmax(0,1fr))}
}
.cards:has(>.account-tile:only-child) {grid-template-columns:min(100%,400px)}
.account-tile {margin:0;min-width:0;aspect-ratio:1;display:grid;grid-template-rows:minmax(0,1fr) auto;overflow:hidden;border:1px solid var(--rule);border-radius:14px;background:var(--paper);box-shadow:0 2px 6px rgba(21,53,41,.045)}
.canvas {min-width:0;min-height:0;position:relative;display:grid;place-items:center;overflow:hidden;background:var(--mat)}
.canvas iframe {display:block;width:100%;height:100%;border:0;pointer-events:none}
.no-art {max-width:90%;text-align:center;color:#4a6059;overflow-wrap:anywhere;font-size:13px}
.no-art strong,.no-art small {display:block}
.no-art small {margin-top:5px}
.tile-foot {border-top:1px solid var(--rule);padding:9px 12px 10px;min-width:0;display:grid;gap:3px}
.account-retry {justify-self:start;margin-top:4px}
.account-name {margin:0;font-size:14px;font-weight:680;line-height:1.35;overflow-wrap:anywhere}
.facts {display:flex;align-items:center;flex-wrap:wrap;gap:2px 9px;color:var(--muted);font-size:11.5px;font-variant-numeric:tabular-nums}
.result {display:inline-flex;align-items:center;gap:5px}
.result::before {content:"";width:6px;height:6px;border-radius:50%;background:var(--muted)}
[data-status=ok] .result::before {background:var(--accent)}
[data-status=error] .result::before,[data-status=review] .result::before {background:var(--warning)}
@media(max-width:680px){.compare.paired {grid-template-columns:minmax(0,1fr)}}
@media(max-width:480px){.cards {gap:10px}.run-tools {margin-bottom:5px}.tile-foot {padding:8px 10px}}
</style></head><body><main><p id="state" role="status">正在验证管理员登录状态…</p><div id="data"></div></main>
<script nonce="__NONCE__">
'use strict';
const msg=document.getElementById('state'), area=document.getElementById('data');
const batches={running:'检测中',complete:'已完成',partial:'部分完成',failed:'执行失败'};
const statuses={pending:'排队中',running:'检测中',ok:'已返回 SVG',review:'缺少 SVG，待复核',error:'请求失败',skipped:'已跳过',interrupted:'检测中断'};
function node(tag,txt){const n=document.createElement(tag);if(txt!==undefined)n.textContent=txt;return n}
function inMenu(){try{return parent!==window&&parent.location.origin===location.origin&&location.origin===document.documentElement.dataset.origin&&parent.location.pathname.replace(/\\/$/,'')===document.documentElement.dataset.menu}catch{return false}}
function fail(message){area.replaceChildren();msg.textContent=message}
function clockValue(value){return value?new Date(value).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):''}
const rowSnapshots=new WeakMap();
function element(tag,className,text){const el=node(tag,text);el.className=className;return el}
function makeTile(row,canRetry){
 const tile=element('article','account-tile');tile.dataset.status=row.status;
 const canvas=element('div','canvas');
 if(row.preview){
  const frame=node('iframe');frame.setAttribute('sandbox','');frame.referrerPolicy='no-referrer';
  frame.title=row.account+' 的 SVG 作品';frame.tabIndex=-1;frame.srcdoc=row.preview;canvas.append(frame);
 }else{
  const empty=element('div','no-art');empty.append(node('strong',statuses[row.status]||'暂无作品'));
  if(row.reason)empty.append(node('small',row.reason));
  else if(row.status==='ok')empty.append(node('small','当前作品没有可显示的图形。'));
  canvas.append(empty);
 }
 const foot=element('footer','tile-foot'),facts=element('div','facts');
 foot.append(element('h3','account-name',row.account));
 facts.append(element('span','result',statuses[row.status]||'状态未知'));
 if(row.attempts>1)facts.append(node('span','已尝试 '+row.attempts+' 次'));
 if(row.proxy_id)facts.append(node('span','代理 #'+row.proxy_id));
 if(Number.isFinite(row.duration_ms))facts.append(node('span',(row.duration_ms/1000).toFixed(1)+' 秒'));
 if(Number.isFinite(row.input_tokens)&&Number.isFinite(row.output_tokens)){
  const tokens=node('span',(row.input_tokens+row.output_tokens).toLocaleString('zh-CN')+' tokens');
  tokens.title='输入 '+row.input_tokens+' · 输出 '+row.output_tokens;facts.append(tokens);
 }
 if(row.script_omitted){const note=node('span','脚本已过滤');note.title='作品保留 SVG 和 CSS 动画，依赖 JavaScript 的动作不会播放。';facts.append(note)}
 foot.append(facts);
 if(canRetry&&row.retry_key){
  const retry=element('button','account-retry','重试此账号');
  retry.setAttribute('aria-label','重试 '+row.account);
  retry.onclick=()=>retryAccount(row,retry);
  foot.append(retry);
 }
 tile.append(canvas,foot);return tile;
}
function paintBatch(panel,batch){
 let head=panel.querySelector('.batch-head'),cards=panel.querySelector('.cards');
 if(!head){head=element('div','batch-head');cards=element('div','cards');panel.append(head,cards)}
 const keepOpen=Boolean(head.querySelector('details[open]'));
 const info=element('div','batch-info');
 info.append(element('strong','batch-count',batch.rows.length+' 个账号'));
 const status=batches[batch.status]||'状态未知';
 const times=[clockValue(batch.started_at),clockValue(batch.finished_at)].filter(Boolean).join(' – ');
 info.append(element('span','batch-meta',[status,times].filter(Boolean).join(' · ')));
 const effort={xhigh:'超高 (xhigh)',medium:'中等 (medium)'}[batch.effort]||batch.effort||'未记录';
 info.append(element('span','batch-meta',(batch.model||'未记录')+' · '+effort));
 const settings=element('details','settings');settings.open=keepOpen;settings.append(node('summary','查看题目'));
 settings.append(node('p',batch.prompt||'未记录'));
 if(batch.instructions)settings.append(node('p','输出要求　'+batch.instructions));
 head.replaceChildren(info,settings);
 if(batch.comparison_sample)head.append(element('p','batch-note','旧题对照样本 · 1 个账号'));
 if(batch.reason)head.append(element('p','batch-note',batch.reason));
 batch.rows.forEach((row,index)=>{
  const canRetry=panel.classList.contains('current')&&batch.status!=='running';
  const previous=cards.children[index],snapshot=JSON.stringify([row,canRetry]);
  if(previous&&rowSnapshots.get(previous)===snapshot)return;
  const tile=makeTile(row,canRetry);rowSnapshots.set(tile,snapshot);
  if(previous)previous.replaceWith(tile);else cards.append(tile);
 });
 while(cards.children.length>batch.rows.length)cards.lastElementChild.remove();
}
const prefix=document.documentElement.dataset.prefix, runId=location.pathname.split('/view/')[1]||'';
const storageKey='pelican_manual_request:'+prefix, busyMessage='已有检测正在运行。';
let timer,posting=false,confirming=false,waiting=0;
function resize(){if(inMenu()&&window.frameElement&&document.querySelector('main').getBoundingClientRect().height>0)window.frameElement.style.height=Math.ceil(document.querySelector('main').getBoundingClientRect().height+2)+'px'}
new ResizeObserver(resize).observe(document.querySelector('main'));
async function call(path,init={}){
 const token=localStorage.getItem('auth_token');
 if(!inMenu()||!token)throw new Error('请从管理员菜单进入。');
 const res=await fetch(prefix+path,{...init,headers:{...(init.headers||{}),Authorization:'Bearer '+token},cache:'no-store',credentials:'omit',redirect:'error'});
 if(!inMenu()||localStorage.getItem('auth_token')!==token)throw new Error('登录状态已改变。');
 if(res.status===401||res.status===403)throw new Error(res.status===401?'登录已失效，请重新登录。':'此页仅对管理员开放。');
 return res;
}
async function read(path){const res=await call(path);if(!res.ok)throw new Error('暂时无法读取巡检数据。');return res.json()}
function menuIds(){return Array.from(parent.document.querySelectorAll('iframe[src]'),el=>el.getAttribute('src')).filter(src=>src.startsWith(prefix+'view/')).map(src=>src.split('/').pop())}
const button=node('button','一键测试');
async function controls(){
 if(!inMenu()){fail('请从站内巡检菜单进入。');return}
 try{
  const data=await read('history'),ids=data.days.map(d=>d.run_id);
  const mounted=menuIds(),pending=sessionStorage.getItem(storageKey);
  if(pending&&ids.includes(pending))sessionStorage.removeItem(storageKey);
  if(ids.join()!==mounted.join()){parent.location.reload();return}
  const running=data.days.some(d=>d.status==='running');
  const discovering=confirming&&pending&&!ids.includes(pending)&&Date.now()<waiting;
  button.disabled=posting||Boolean(discovering);
  if(!area.contains(button))area.replaceChildren(button);
  msg.textContent=running?'检测中，可在本轮查看进度。':discovering?'已受理，正在等待本轮记录。':
   (pending?'上一次提交尚未确认，可以重试。':(data.days.length?'按时间查看历史作品，或发起新一轮巡检。':'暂无巡检记录。'));
  clearTimeout(timer);timer=setTimeout(controls,running||discovering?2000:15000);
 }catch(e){fail(e.message);clearTimeout(timer);timer=setTimeout(controls,10000)}
}
button.addEventListener('click',async()=>{
 if(button.disabled||posting||!inMenu())return;
 posting=true;button.disabled=true;clearTimeout(timer);
 const id=sessionStorage.getItem(storageKey)||crypto.randomUUID().replaceAll('-','');sessionStorage.setItem(storageKey,id);
 try{
  const res=await call('run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({request_id:id})});
  if(res.status===202){const ack=await res.json();if(ack.run_id!==id)throw new Error('受理回执与本次请求不符。');
   confirming=true;waiting=Date.now()+45000;msg.textContent='已受理，正在更新目录。';timer=setTimeout(controls,500)}
  else if(res.status===409){sessionStorage.removeItem(storageKey);msg.textContent=busyMessage;timer=setTimeout(controls,2000)}
  else throw new Error('暂时未能确认提交，可以按原请求重试。');
 }catch(e){confirming=false;msg.textContent=e.message||'网络中断，可按原请求重试。';button.disabled=false;timer=setTimeout(controls,12000)}
 finally{posting=false}
});
let retryPosting=false;
async function retryAccount(row,trigger){
 if(retryPosting||!inMenu())return;
 retryPosting=true;trigger.disabled=true;
 const key=storageKey+':retry:'+runId+':'+row.retry_key;
 const id=sessionStorage.getItem(key)||crypto.randomUUID().replaceAll('-','');
 sessionStorage.setItem(key,id);
 try{
  const res=await call('run',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({request_id:id,run_id:runId,account_key:row.retry_key})});
  if(res.status===202){
   const ack=await res.json();
   if(ack.run_id!==id)throw new Error('受理回执与本次请求不符。');
   sessionStorage.removeItem(key);
   await loadRun();
  }else if(res.status===409){
   msg.textContent='已有检测正在运行。请稍后再试。';
  }else if(res.status===422){
   sessionStorage.removeItem(key);
   msg.textContent='该账号的结果已变化，或此轮题目和当前配置不同。请刷新查看。';
  }else throw new Error('暂时未能确认提交，可以按原请求重试。');
 }catch(e){msg.textContent=e.message}
 finally{retryPosting=false;trigger.disabled=false}
}
function setupRun(){
 const tools=element('div','run-tools'),grid=element('div','compare'),current=element('section','batch current'),other=element('section','batch other');
 other.hidden=true;grid.append(current,other);
 const compare=node('button','对比轮次');tools.append(compare);area.replaceChildren(tools,grid);
 compare.onclick=async()=>{
  compare.disabled=true;
  try{
   const history=await read('history'),select=node('select'),label=node('label','对比轮次　');
   const empty=node('option','不对比');empty.value='';select.append(empty);
   for(const d of history.days.filter(x=>x.run_id!==runId)){const op=node('option',d.label);op.value=d.run_id;select.append(op)}
   if(select.length===1){compare.textContent='暂无其他轮次';return}
   label.append(select);tools.replaceChildren(label);select.focus();let serial=0;
   select.onchange=async()=>{
    const n=++serial;other.replaceChildren();other.hidden=!select.value;grid.classList.toggle('paired',!other.hidden);
    if(other.hidden)return;
    other.append(element('p','caption',select.selectedOptions[0].textContent));
    try{const r=await read('report/'+select.value);if(n===serial)paintBatch(other,r.days[0])}
    catch(e){if(n===serial)other.append(element('p','batch-note',e.message))}
   };
  }catch(e){compare.disabled=false;msg.textContent=e.message}
 };
 return current;
}
async function loadRun(){
 if(!inMenu()){fail('请从管理员菜单进入。');return}
 try{
  const report=await read('report/'+runId),batch=report.days[0];
  let current=area.querySelector('.current');if(!current)current=setupRun();
  msg.textContent='';paintBatch(current,batch);
  clearTimeout(timer);if(batch.status==='running')timer=setTimeout(loadRun,4000);
 }catch(e){fail(e.message);clearTimeout(timer);timer=setTimeout(loadRun,15000)}
}
if(!runId)document.querySelector('main').classList.add('controls');
if(inMenu()){
 const root=parent.document.documentElement;
 const setTheme=()=>{document.documentElement.dataset.theme=root.classList.contains('dark')?'dark':'light'};
 setTheme();new MutationObserver(setTheme).observe(root,{attributes:true,attributeFilter:['class']});
}
const start=runId?loadRun:controls;
addEventListener('storage',ev=>{if(ev.key==='auth_token'||ev.key===null){clearTimeout(timer);sessionStorage.removeItem(storageKey);fail('正在验证登录状态…');start()}});
if(runId&&'IntersectionObserver' in window){
 const observer=new IntersectionObserver(entries=>{if(entries.some(e=>e.isIntersecting)){observer.disconnect();start()}});
 observer.observe(document.querySelector('main'));
}else start();
</script></body></html>"""


def page_html(nonce):
    fields = {
        'NONCE': nonce,
        'PREFIX': PREFIX,
        'MENU': '/custom/' + cfg.slug,
        'ORIGIN': cfg.origin,
        'GROUP': cfg.group_label,
    }
    return re.sub(r'__(NONCE|PREFIX|MENU|ORIGIN|GROUP)__',
                  lambda m: html.escape(fields[m.group(1)], quote=True), PAGE).encode()


class Handler(BaseHTTPRequestHandler):
    server_version = 'PelicanViewer'
    sys_version = ''

    def log_message(self, *args):
        pass

    def send(self, status, content, mime='application/json; charset=utf-8', policy="default-src 'none'; frame-ancestors 'none'"):
        self.send_response(status)
        for name, value in {'Content-Type': mime, 'Content-Length': str(len(content)),
                            'Content-Security-Policy': policy, 'Cache-Control': 'private, no-store',
                            'Referrer-Policy': 'same-origin', 'X-Frame-Options': 'SAMEORIGIN',
                            'X-Content-Type-Options': 'nosniff', 'Cross-Origin-Resource-Policy': 'same-origin',
                            'Vary': 'Authorization'}.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(content)

    def do_POST(self):
        from manual_request import handle_post
        handle_post(self, admin_status)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if self.path == PREFIX or re.fullmatch(re.escape(PREFIX) + 'view/' + RUN_PATTERN, self.path):
            nonce = secrets.token_urlsafe(24)
            csp = ("default-src 'none'; script-src 'nonce-" + nonce + "'; "
                   "style-src 'unsafe-inline'; connect-src 'self'; frame-src 'self' about:; "
                   "base-uri 'none'; object-src 'none'; form-action 'none'; frame-ancestors 'self'")
            self.send(200, page_html(nonce), 'text/html; charset=utf-8', csp)
            return
        match = re.fullmatch(re.escape(PREFIX) + 'report/(' + RUN_PATTERN + ')', self.path)
        if not match and self.path not in (PREFIX + 'report', PREFIX + 'history', NATIVE_PAGE):
            self.send(404, b'{}')
            return
        status = admin_status(self.headers.get('Authorization'), self.server.auth_url)
        if status != 200:
            self.send(status, b'{}')
            return
        try:
            value = published(self.server.report_path, match.group(1) if match else None,
                              self.path in (NATIVE_PAGE, PREFIX + 'history'))
            if self.path == NATIVE_PAGE:
                self.send(200, markdown(value), 'text/markdown; charset=utf-8')
            else:
                self.send(200, json.dumps(value, ensure_ascii=False).encode())
        except KeyError:
            self.send(404 if match else 503, b'{}')
        except (ValueError, OSError, TypeError):
            self.send(503, b'{}')


if __name__ == '__main__':
    server = ThreadingHTTPServer((cfg.bind_host, cfg.bind_port), Handler)
    server.report_path = REPORT
    server.auth_url = cfg.auth_url
    server.serve_forever()
