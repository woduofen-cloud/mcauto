"""网页面板的 JavaScript（与 ``webui.py`` 的 CSS/HTML 配套）。

约定几条，后面看代码时不用再猜：

* ``S`` 是全局状态（当前实例、日志偏移、历史采样）。没有前端框架，所以
  所有重绘都是"改数据 → 调 render"。
* 轮询只跑在当前可见、且窗口在前台的页面上：``document.hidden`` 时整条
  定时器休息。一台 VPS 面板开着不管，不该白白每秒打一个请求。
* 控制台日志用**字节偏移增量拉取**（``?after=``），不是每次重读整个文件。
  整合包服务端的日志能到几十 MB，全量重读会让面板自己变成性能问题。
"""

JS = r"""
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const TOKEN = location.search.includes('token=')
  ? new URLSearchParams(location.search).get('token') : '';
const HDR = TOKEN ? { 'x-mcauto-token': TOKEN } : {};

const S = {
  // 一进来就当"在首页"：否则 loadInstances 会顺手选中第一台，把人直接扔进控制台
  name: null, list: [], info: null, tab: 'home',
  logOff: 0, logLines: [], stats: null, hist: { cpu: [], rss: [] },
  props: null, tasks: [], sys: null, timer: null, busy: false,
  host: null, policy: null, backups: [],
  pack: null, mods: null, tools: null,
  worlds: null, plugins: null, recommend: null, plugres: null,
  memory: null,
  crash: null, watchTimer: null,
  bench: null, benchTask: '',
  doctor: null,
  tunnel: null, tp: { pick: '', cfg: {} },
  lite: localStorage.getItem('mc-lite') === '1',
};

/* ------------------------------------------------------------ HTTP */
async function api(path, opt = {}) {
  const init = { headers: { ...HDR, ...(opt.body ? { 'content-type': 'application/json' } : {}) }, ...opt };
  if (init.body && typeof init.body !== 'string') init.body = JSON.stringify(init.body);
  // 没有超时的话，网络一卡界面就永远转圈，看起来像"点了没反应"
  const ms = opt.timeout || 30000;
  const ac = new AbortController();
  const tid = setTimeout(() => ac.abort(), ms);
  let r;
  try {
    r = await fetch('/api' + path, { ...init, signal: ac.signal });
  } catch (e) {
    clearTimeout(tid);
    throw new Error(e && e.name === 'AbortError'
      ? '请求超时：' + Math.round(ms / 1000) + ' 秒没有响应（可能是连不上 Modrinth）'
      : '网络错误：' + (e && e.message ? e.message : e));
  }
  clearTimeout(tid);
  const txt = await r.text();
  let data = null;
  try { data = txt ? JSON.parse(txt) : null; } catch (e) { data = { detail: txt }; }
  if (!r.ok) throw new Error((data && (data.detail || data.error)) || ('HTTP ' + r.status));
  return data;
}

function toast(msg, kind = '') {
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.textContent = msg;
  $('#toasts').appendChild(el);
  setTimeout(() => { el.style.opacity = 0; el.style.transition = '.3s'; }, 3200);
  setTimeout(() => el.remove(), 3600);
}
const esc = (s) => String(s == null ? '' : s)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

// 单位约定：hbytes 收的是 MB；hbl 收的是字节。混用一次就会显示成
// "115179849.0 GB 可用"（真发生过），所以名字里带 b 的只管字节。
function hbytes(mb) {
  if (mb == null) return '—';
  const n = Number(mb);
  if (!isFinite(n) || n <= 0) return '0';
  if (n >= 1024) return (n / 1024).toFixed(1) + ' GB';
  if (n < 1) return Math.max(1, Math.round(n * 1024)) + ' KB';
  if (n < 10) return n.toFixed(1) + ' MB';
  return Math.round(n) + ' MB';
}
function hbl(bytes) {
  if (bytes == null) return '—';
  return hbytes(Number(bytes) / 1048576);
}
function hdur(s) {
  if (s == null) return '—';
  s = Math.floor(s);
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  if (d) return d + '天' + h + '小时';
  if (h) return h + '小时' + m + '分';
  if (m) return m + '分' + (s % 60) + '秒';
  return s + '秒';
}
function hcount(n) {
  if (n == null) return '—';
  if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
  return String(n);
}
// "2026-11-30T04:29:28+08:00" → "2026-11-30 04:29"，原来的 ISO 串又长又难读
function hts(v) {
  if (!v) return '—';
  const m = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/.exec(String(v));
  return m ? m[1] + ' ' + m[2] : String(v);
}
// unix 秒 → 浏览器本地时区的 "MM-DD HH:MM"。后端给的是 UTC 秒，
// 直接用 toISOString() 再截字符串会显示成 UTC（差 8 小时），所以要过 Date。
function hdt(sec) {
  if (!sec) return '—';
  const d = new Date(Number(sec) * 1000);
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

/* ------------------------------------------------------------ 侧栏 */
async function loadInstances(silent) {
  try {
    const list = await api('/instances');
    S.list = list;
    renderInstances();
    // 首页是入口，不抢着陆点：停在首页时不自动选中第一台
    if (!S.name && list.length && S.tab !== 'home') select(list[0].name);
  } catch (e) { if (!silent) toast('读取服务器列表失败: ' + e.message, 'bad'); }
}

function renderInstances() {
  const box = $('#instlist');
  if (!S.list.length) {
    box.innerHTML = '<div class="empty">还没有服务器<br>点上面的按钮装一个</div>';
    return;
  }
  // 每台一个色调：颜色只用来区分"这是哪一台"，不代表状态（状态看圆点）
  box.innerHTML = S.list.map((i, idx) => `
    <div class="inst ${i.name === S.name ? 'active' : ''} ${i.running ? 'run' : ''}" style="--c:${INST_HUES[idx % INST_HUES.length]}" onclick="select(&quot;${esc(i.name)}&quot;)">
      <div class="row">
        <span class="dot ${i.running ? 'on' : ''}"></span>
        <span class="nm">${esc(i.name)}</span>
        <span class="ab">${esc((i.name || '?').slice(0, 1).toUpperCase())}</span>
      </div>
      <div class="sub">${esc(i.loaders || '')} · ${esc(i.minecraft || '')} · ${esc(i.memory || '')}</div>
    </div>`).join('');
}

const INST_HUES = ['#8b5cf6', '#22d3ee', '#f472b6', '#34d399', '#fbbf24', '#60a5fa', '#fb923c', '#a3e635'];

async function loadSystem() {
  try {
    S.sys = await api('/system');
    const s = S.sys;
    const cpu = s.cpu_percent;
    const memPct = s.mem_total_mb ? (s.mem_used_mb / s.mem_total_mb) * 100 : null;
    const disk = s.disk;
    const diskPct = disk && disk.total ? (disk.used / disk.total) * 100 : null;
    // 三个环：颜色按"危不危险"变，不是按数值渐变——一眼要能看出哪项红了
    const ring = (pct, label, tip, color) => `
      <div class="cell" title="${esc(tip)}">
        <div class="ring" style="--p:${pct == null ? 0 : Math.max(0, Math.min(100, pct)).toFixed(1)};--c:${color}">
          <b>${pct == null ? '—' : Math.round(pct) + '%'}</b>
        </div>
        <span>${label}</span>
      </div>`;
    const tone = (v) => v == null ? 'var(--dim2)' : v > 88 ? 'var(--bad)' : v > 70 ? 'var(--warn)' : 'var(--acc)';
    $('#sysrings').innerHTML =
      ring(cpu, 'CPU', `整机 ${s.cpu_count} 线程`, tone(cpu)) +
      ring(memPct, '内存', `${hbytes(s.mem_used_mb)} / ${hbytes(s.mem_total_mb)}`, tone(memPct)) +
      ring(diskPct, '磁盘', disk ? `${hbl(disk.free)} 可用 / ${hbl(disk.total)}` : '读不到', tone(diskPct));
    $('#syshost').innerHTML = `<span>${esc(s.host || '')}</span>` +
      (disk ? `<b>${hbl(disk.free)} 可用</b>` : '');
  } catch (e) { /* 面板还能用，静默 */ }
}

/* ------------------------------------------------------------ 选中实例 */
async function select(name) {
  // 从首页点同一台服务器时，S.info 已经有了，但那不等于"已经在看它"——该进控制台
  if (S.name === name && S.info) {
    if (S.tab !== 'console') { S.tab = 'console'; renderTop(); render(); resetTimer(); }
    return;
  }
  S.name = name; S.logOff = 0; S.logLines = []; S.hist = { cpu: [], rss: [] };
  history.replaceState(null, '', '#' + encodeURIComponent(name));
  renderInstances();
  S.tab = 'console';
  await reloadInfo();
  renderTop();
  render();
  resetTimer();
}

async function reloadInfo() {
  if (!S.name) return;
  try {
    S.info = await api('/instances/' + encodeURIComponent(S.name));
  } catch (e) {
    toast('实例 ' + S.name + ' 读取失败: ' + e.message, 'bad');
    S.name = null; S.info = null; render(); return;
  }
  renderTop();
}

const TAB_DEFS = [['home', '首页'], ['console', '控制台'], ['pack', '整合包'], ['worlds', '地图'],
                  ['players', '玩家'], ['plugins', '插件'], ['tunnel', '公网'], ['doctor', '体检'],
                  ['tools', '工具'], ['host', '托管'], ['settings', '设置'], ['discover', '发现'],
                  ['tasks', '任务'], ['info', '信息']];

function paintTabs() {
  $('#tabs').innerHTML = TAB_DEFS.map(([k, t]) =>
    `<button class="tab ${S.tab === k ? 'active' : ''}" onclick="switchTab('${k}')">${t}</button>`).join('');
  // 顶栏页签只在窄屏显示；宽屏用右侧悬浮栏，两份一起画省得漏掉一处调用
  paintRail();
}

/* ------------------------------------------------ 右侧刻度栏（SAO 式）
   每个选项自带一个色调，选中就放大 + 发光；左边那条刻度线由 CSS 画，
   发光滑块的位置按选中项的 offsetTop 算，所以换页签时它会滑过去。 */
const RAIL_DEFS = [
  ['home', '⌂', '首页', '#a78bfa'],
  ['console', '▤', '控制台', '#22d3ee'],
  ['pack', '❖', '整合包', '#f472b6'],
  ['worlds', '◎', '地图', '#34d399'],
  ['players', '☺', '玩家', '#fbbf24'],
  ['plugins', '✚', '插件', '#fb923c'],
  ['tunnel', '☁', '公网', '#7dd3fc'],
  ['doctor', '✚', '体检', '#4ade80'],
  ['tools', '◈', '工具', '#60a5fa'],
  ['host', '⏱', '托管', '#a3e635'],
  ['settings', '⚙', '设置', '#c084fc'],
  ['discover', '⌕', '发现', '#38bdf8'],
  ['tasks', '≡', '任务', '#fb7185'],
  ['info', '◎', '信息', '#94a3b8'],
];

function paintRail() {
  const el = $('#rail');
  if (!el) return;
  const items = RAIL_DEFS.map(([k, ic, lb, c]) =>
    `<button class="r ${S.tab === k ? 'on' : ''}" style="--c:${c}" data-l="${lb}" title="${lb}" onclick="switchTab('${k}')">
       <span class="ic">${ic}</span><span class="lb">${lb}</span>
     </button>`).join('');
  // 分隔线下面放全局开关：主题（整站换肤）——它不属于任何一台服务器
  el.innerHTML = '<div class="rk" id="railrk"></div>' + items +
    '<div class="sep"></div>' +
    `<button class="r" style="--c:var(--acc2)" data-l="配色" title="切换总体配色" onclick="openTheme()">
       <span class="ic">◑</span><span class="lb">配色</span>
     </button>`;
  requestAnimationFrame(moveRailKey);
}

function moveRailKey() {
  const el = $('#rail');
  const rk = $('#railrk');
  if (!el || !rk) return;
  const on = el.querySelector('.r.on');
  if (!on) { rk.style.opacity = '0'; return; }
  const c = on.style.getPropertyValue('--c') || '#8b5cf6';
  rk.style.opacity = '1';
  rk.style.top = (on.offsetTop + on.offsetHeight / 2 - 5) + 'px';
  rk.style.background = c;
  rk.style.color = c;
}

/* 左侧服务器列表收起/展开：状态记在 localStorage，刷新后保持 */
function toggleSide(force) {
  // 覆盖式抽屉：收起只是把整条滑出去，主内容宽度不变（和桌面版一致）
  const app = document.getElementById('app');
  const on = typeof force === 'boolean' ? force : !app.classList.contains('sidelo');
  app.classList.toggle('sidelo', on);
  try { localStorage.setItem('mc-side-collapsed', on ? '1' : '0'); } catch (e) {}
}

function toggleRail(force) {
  const app = document.getElementById('app');
  const on = typeof force === 'boolean' ? force : !app.classList.contains('raillo');
  app.classList.toggle('raillo', on);
  try { localStorage.setItem('mc-rail-collapsed', on ? '1' : '0'); } catch (e) {}
}

function initSide() {
  let saved = 'full';
  try { saved = localStorage.getItem('mc-side') || 'full'; } catch (e) { /* 隐私模式忽略 */ }
  // ?side=slim|full 强制指定一次（截图与演示用，正常打开走 localStorage）
  const forced = new URLSearchParams(location.search).get('side');
  toggleSide(forced ? forced === 'slim' : saved === 'slim');
  window.addEventListener('resize', () => requestAnimationFrame(moveRailKey), { passive: true });
}

function renderTop() {
  const i = S.info;
  // 首页（或还没选服务器）：顶栏换成总览口径，页签照样都在——首页本身就是导航
  if (!i || S.tab === 'home') {
    const list = S.list || [];
    const on = list.filter((x) => x.running).length;
    const sys = S.sys || {};
    $('#ttl').textContent = '总览';
    $('#tmeta').innerHTML = [
      `<span class="pill ${on ? 'on' : 'off'}">${on} 台在运行</span>`,
      `<span>共 ${list.length} 台服务器</span>`,
      sys.mem_total_mb ? `<span>· 内存 ${hbytes(sys.mem_used_mb)} / ${hbytes(sys.mem_total_mb)}</span>` : '',
      sys.host ? `<span>· <span class="mono">${esc(sys.host)}</span></span>` : '',
    ].join('');
    // 「全部停止」是紧急刹车：一键停掉所有服务器并挂起守护进程（不再自启、重启、跑定时任务）。
    // 挂起之后同一个位置换成「恢复托管」，不然用户找不到撤销的入口。
    const paused = !!(S.host && S.host.paused);
    if (!S.host) loadHostSilent();
    $('#tacts').innerHTML = `${densitySeg()}
      ${paused
        ? `<button class="btn sm" title="撤销「全部停止」，让守护进程重新接管自启/重启/定时任务" onclick="resumeHost()">恢复托管</button>`
        : `<button class="btn bad sm" title="停掉所有服务器，并挂起守护进程（不再自启、重启、跑定时任务）" onclick="stopAll()">全部停止</button>`}
      <button class="btn primary" onclick="openInstaller()">＋ 新建服务器</button>`;
    paintTabs();
    return;
  }
  const running = !!i.running;
  $('#ttl').textContent = i.name;
  $('#tmeta').innerHTML = [
    `<span class="pill ${running ? 'on' : 'off'}">${running ? '运行中' : '已停止'}</span>`,
    `<span>${esc(i.pack || i.loaders || '')}</span>`,
    `<span>· MC ${esc(i.minecraft)}</span>`,
    `<span>· ${esc(i.loaders || '')}</span>`,
    `<span>· ${esc(i.memory)}</span>`,
    running && i.pid ? `<span>· PID <span class="mono">${i.pid}</span></span>` : '',
  ].join('');
  $('#tacts').innerHTML = `
    ${densitySeg()}
    ${running
      ? `<button class="btn bad" onclick="act('stop')">停止</button>
         <button class="btn" onclick="act('restart')">重启</button>`
      : `<button class="btn primary" onclick="act('start')">启动</button>`}
    <button class="btn ghost sm" title="更多" onclick="openDanger()">⋯</button>`;
  paintTabs();
}

/* 详细 / 简略：一条设置贯穿全站，存在 localStorage 里，下次打开还生效 */
function densitySeg() {
  return `<div class="seg" id="dseg" title="简略模式会藏掉走势图和说明，一屏能看更多">
    <button class="${S.lite ? '' : 'on'}" onclick="setLite(0)">详细</button>
    <button class="${S.lite ? 'on' : ''}" onclick="setLite(1)">简略</button>
  </div>`;
}

function setLite(on) {
  S.lite = !!on;
  localStorage.setItem('mc-lite', S.lite ? '1' : '0');
  document.body.classList.toggle('lite', S.lite);
  const el = document.getElementById('dseg');
  if (el) el.outerHTML = densitySeg();
  render();
}

/* 滚动进入动画：卡片依次淡入，像官网那样"往下拉有反应" */
let _IO = null;
let _revealTimer = null;
function revealAll() {
  const pending = $$('.reveal:not(.in)');
  // 已经在视口里的直接显示：IntersectionObserver 的回调是异步的，
  // 只靠它会在首屏出现"卡片空着"的一瞬间（截图和慢机器上尤其明显）。
  const vh = window.innerHeight || 900;
  pending.forEach((el, i) => {
    const r = el.getBoundingClientRect();
    if (r.top < vh && r.bottom > 0) { el.style.transitionDelay = Math.min(i * 28, 260) + 'ms'; el.classList.add('in'); }
  });
  if (!('IntersectionObserver' in window)) { pending.forEach((el) => el.classList.add('in')); return; }
  if (!_IO) {
    _IO = new IntersectionObserver((entries) => {
      entries.forEach((e) => {
        if (e.isIntersecting) { e.target.classList.add('in'); _IO.unobserve(e.target); }
      });
    }, { rootMargin: '0px 0px -30px 0px', threshold: 0.02 });
  }
  $$('.reveal:not(.in)').forEach((el, i) => {
    el.style.transitionDelay = Math.min(i * 28, 260) + 'ms';
    _IO.observe(el);
  });
  // 兜底：万一观察器没回调（容器高度为 0、页面被整体替换等），1.2 秒后一律显示
  if (_revealTimer) clearTimeout(_revealTimer);
  _revealTimer = setTimeout(() => { $$('.reveal:not(.in)').forEach((el) => el.classList.add('in')); }, 1200);
}

/* 整合包大横幅随滚动轻微收缩（纯 CSS 过渡，JS 只切 class） */
function onScroll() {
  const hero = document.getElementById('packhero');
  if (hero) hero.classList.toggle('shrunk', window.scrollY > 40);
}

/* 页面渲染的门卫：接口是异步的，数据回来时用户很可能已经点走了。
   少了这一句，上一个页签的响应会把它自己的内容糊回 #body —— 表现就是
   "点一下新页签，闪一下又回到上一页"。 */
function onTab(tab) { return S.tab === tab; }

function switchTab(k) {
  // 点的是当前页签：只回到顶部，不重绘（重绘会重新触发淡入，看着像闪了一下）
  const box0 = document.getElementById('body');
  if (k === S.tab && box0 && box0.dataset.tab === k) {
    box0.scrollTop = 0;
    return;
  }
  S.tab = k;
  // 还没选过服务器就点了具体页签：自动进第一台，别让用户对着"未选择服务器"发呆
  if (k !== 'home' && !S.info && (S.list || []).length) { enterServer(S.list[0].name); return; }
  // 页签也进地址栏（#实例/页签）：刷新不跳回控制台，也能直接把链接发给别人
  if (k === 'home') history.replaceState(null, '', '#home');
  else if (S.name) history.replaceState(null, '', '#' + encodeURIComponent(S.name) + '/' + k);
  const box = document.getElementById('body');
  if (box) box.scrollTop = 0;
  renderTop();
  render();
  if (k === 'home') { loadSystem(); }
  if (k === 'settings' && !S.props) loadProps();
  if (k === 'host') loadHost();
  if (k === 'pack') { loadPack(); loadMods(); }
  if (k === 'worlds') loadWorlds();
  if (k === 'plugins') { loadPlugins(); loadRecommend(); loadPluginMarket(); }
  if (k === 'tunnel') loadTunnel();
  if (k === 'doctor') loadDoctor();
  if (k === 'tools') loadTools();
  if (k === 'discover' && !$('#packlist')) renderDiscover();
  if (k === 'tasks') loadTasks();
}

async function act(what) {
  if (!S.info || S.busy) return;
  S.busy = true;
  try {
    if (what === 'start') {
      toast('正在启动（要等 Java 起来，整合包可能要 1 分钟）…');
      const r = await api('/instances/' + encodeURIComponent(S.name) + '/start', { method: 'POST' });
      toast('已启动，PID ' + (r.pid || '?'), 'ok');
      S.crash = null;
      S.logOff = 0; S.logLines = [];
      watchStart(S.name);
    } else if (what === 'stop' || what === 'restart') {
      toast(what === 'stop' ? '正在优雅关服…' : '正在重启…');
      await api('/instances/' + encodeURIComponent(S.name) + '/' + what, { method: 'POST' });
      toast(what === 'stop' ? '已停止' : '已重启', 'ok');
    }
  } catch (e) {
    toast(e.message, 'bad');
  } finally {
    S.busy = false;
    await reloadInfo();
    await loadInstances(true);
    render();
    resetTimer();
  }
}

/* 顶栏那个「全部停止」的状态来源：只想知道守护进程挂没挂起，
   不需要整套 /host + policy，所以单独拉一次、拿到就重画顶栏。 */
async function loadHostSilent() {
  if (S.hostLoading) return;
  S.hostLoading = true;
  try {
    S.host = await api('/host');
    renderTop();
  } catch (e) {
    /* 托管没跑也不影响首页，静默忽略 */
  } finally {
    S.hostLoading = false;
  }
}

async function stopAll() {
  if (S.busy) return;
  if (!confirm('停掉所有服务器，并挂起守护进程？\n\n挂起期间不会自启、不会崩溃重启、也不会跑定时备份。\n想恢复点顶栏的「恢复托管」。')) return;
  S.busy = true;
  try {
    toast('正在全部停止（优雅关服，可能要几十秒）…');
    const r = await api('/stop-all', { method: 'POST', body: {} });
    const ok = (r.stopped || []).length;
    const bad = (r.failed || []).length;
    toast(`已停 ${ok} 台${bad ? `，${bad} 台没在超时内退出（可再来一次强制）` : ''}`, bad ? '' : 'ok');
    S.host = { ...(S.host || {}), paused: true };
    await loadInstances(true);
    await reloadInfo();
    render();
  } catch (e) {
    toast(e.message, 'bad');
  } finally {
    S.busy = false;
  }
}

async function resumeHost() {
  if (S.busy) return;
  S.busy = true;
  try {
    await api('/resume', { method: 'POST' });
    toast('托管已恢复：守护进程会重新接管自启和定时任务', 'ok');
    S.host = { ...(S.host || {}), paused: false };
    renderTop();
    await loadInstances(true);
  } catch (e) {
    toast(e.message, 'bad');
  } finally {
    S.busy = false;
  }
}
/* ------------------------------------------------------------ 主渲染 */
function render() {
  const body = $('#body');
  // 记下"这一屏画的是哪个页签"，switchTab 用它判断是不是重复点击
  if (body) body.dataset.tab = S.tab;
  // 首页不依赖"选中哪台服务器"：它就是选服务器的入口
  if (S.tab === 'home') {
    renderHome();
    revealAll();
    applyParallax();
    return;
  }
  if (!S.info) {
    body.innerHTML = '<div class="empty" style="padding:60px 20px">请选择左侧服务器，或新建一个。</div>';
    return;
  }
  if (S.tab === 'console') renderConsole();
  else if (S.tab === 'pack') renderPack();
  else if (S.tab === 'worlds') renderWorlds();
  else if (S.tab === 'players') renderPlayers();
  else if (S.tab === 'plugins') renderPlugins();
  else if (S.tab === 'tools') renderTools();
  else if (S.tab === 'host') renderHost();
  else if (S.tab === 'tunnel') renderTunnel();
  else if (S.tab === 'doctor') renderDoctor();
  else if (S.tab === 'settings') renderSettings();
  else if (S.tab === 'info') renderInfo();
  else if (S.tab === 'discover') renderDiscover();
  else if (S.tab === 'tasks') renderTasks();
  revealAll();
}

/* ------------------------------------------------------------ 控制台 */
function renderConsole() {
  const running = !!S.info.running;
  $('#body').innerHTML = `
    <div id="crashbox"></div>
    <div class="stats" id="statcards"></div>
    <div class="console">
      <div class="term" id="term"></div>
      <div class="cmdbar">
        <input id="cmd" placeholder="${running ? '输入命令并回车（经 RCON 发送，例如 say hi、list）' : '服务端未运行，启动后可发送命令'}"
               ${running ? '' : 'disabled'}
               onkeydown="if(event.key==='Enter')sendCmd()">
        <button class="btn ${running ? 'primary' : ''}" onclick="sendCmd()" ${running ? '' : 'disabled'}>发送</button>
        <button class="btn ghost sm" onclick="S.logOff=0;S.logLines=[];renderConsole()" title="重新从头拉日志">⟳</button>
      </div>
    </div>`;
  drawStats();
  paintLog();
  pollLog(true);
  // 进来先看有没有"上次失败的结论"（不重新判，省一次日志扫描）
  loadCrash(0);
}

function paintLog() {
  const term = $('#term');
  if (!term) return;
  if (!S.logLines.length) {
    term.innerHTML = `<span class="l sys">${S.info.running
      ? '正在等待服务器输出…（加载世界要几秒到几十秒，Done 出现就绪）'
      : '服务器没在运行。点右上角「启动」；启动后这里的实时输出会自动刷出来。'}</span>`;
    return;
  }
  term.innerHTML = S.logLines.map(l => {
    const cls = /ERROR|Exception|\bat .*\(/.test(l) ? 'err'
      : /WARN/.test(l) ? 'warn' : /=====|mcauto/.test(l) ? 'sys' : '';
    return `<span class="l ${cls}">${esc(l)}</span>`;
  }).join('');
  term.scrollTop = term.scrollHeight;
}

async function pollLog(force) {
  if (!S.name || S.tab !== 'console') return;
  if (document.hidden && !force) return;
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/logs?after=' + S.logOff + '&limit=800');
    if (r.text) {
      const add = r.text.split('\n').filter(l => l.length);
      S.logLines = S.logLines.concat(add).slice(-1500);
      paintLog();
    } else if (!S.logLines.length) {
      paintLog();
    }
    // 服务端清空过日志（换版本重装）会让我们手里的偏移超过文件大小，归零重拉
    S.logOff = r.offset;
  } catch (e) { /* 下次心跳再来 */ }
}

async function sendCmd() {
  const el = $('#cmd');
  if (!el || !el.value.trim()) return;
  const text = el.value; el.value = '';
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/command', { method: 'POST', body: { text } });
    S.logLines.push('> ' + text);
    if (r.reply) S.logLines.push(r.reply);
    paintLog();
  } catch (e) { toast(e.message, 'bad'); }
}

/* ------------------------------------------------------------ 启动失败诊断 */
/* 后端有一个 watcher：进程没等到 "Done" 就退出时，它会读这次增量日志、
   跑一遍 crash.analyse()，把结论写进实例的 mcauto.json（field: last_crash）。
   这里只负责把结论摆出来——为什么、怎么办、能一键修的就给个按钮。
   为什么不在点启动时同步等：起服要几十秒，HTTP 卡住比失败还难受。 */
const FIX_LABEL = {
  memory: '改成合理的堆内存',
  eula: '同意 EULA',
  port: '换个空闲端口',
  java: '换一个能用的 Java',
};

function crashPick(r) {
  if (!r) return null;
  if (r.diagnosis) return { d: r.diagnosis, tail: r.tail || '', at: r.at || '' };
  const s = r.saved || {};
  if (s.diagnosis) return { d: s.diagnosis, tail: s.tail || '', at: s.at || '' };
  return null;
}

async function loadCrash(fresh) {
  if (!S.name) return;
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/crash?fresh=' + (fresh ? 1 : 0));
    S.crash = crashPick(r);
    paintCrash();
  } catch (e) { /* 读不到就别打扰用户 */ }
}

function paintCrash() {
  const box = $('#crashbox');
  if (!box) return;
  if (!S.crash) { box.innerHTML = ''; return; }
  const spot = S.crash;
  const d = spot.d || {};
  const fixes = (d.fixes || []).map((s) => `<li>${esc(s)}</li>`).join('');
  const auto = FIX_LABEL[d.auto] ? d.auto : '';
  box.innerHTML = `
    <div class="crashcard">
      <h4>⛔ 上次启动失败：${esc(d.title || '原因不明')}
        ${spot.at ? `<span style="margin-left:auto;font-size:11px;font-family:var(--mono);color:var(--dim2)">${esc(spot.at)}</span>` : ''}</h4>
      <div class="why">${esc(d.why || '')}</div>
      ${fixes ? `<ol>${fixes}</ol>` : ''}
      <div class="fixes">
        ${auto ? `<button class="btn primary sm" onclick="crashFix('${auto}')">修复：${esc(FIX_LABEL[auto])}</button>` : ''}
        <button class="btn sm" onclick="loadCrash(1)">重新检测</button>
        <button class="btn ghost sm" onclick="S.crash=null;paintCrash()">先不管</button>
      </div>
      ${spot.tail ? `<details><summary>看日志末尾（判断依据）</summary><pre>${esc(spot.tail)}</pre></details>` : ''}
    </div>`;
}

async function crashFix(kind) {
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/crash/fix', { method: 'POST', body: { kind } });
    toast(r.message || '改好了，再启动一次试试', r.changed ? 'ok' : '');
    S.crash = crashPick(r.crash);
    paintCrash();
    await reloadInfo();
    await loadInstances(true);
    renderTop();
  } catch (e) { toast(e.message, 'bad'); }
}

/* 点了启动就盯 3 分钟：起来了什么都不说；没起来就把人带到控制台看原因。
   只在"进程提前退出"时才写 last_crash，所以正常启动不会误报。 */
function watchStart(name) {
  const t0 = Date.now();
  clearInterval(S.watchTimer);
  S.watchTimer = setInterval(async () => {
    if (S.name !== name || Date.now() - t0 > 180000) { clearInterval(S.watchTimer); return; }
    try {
      const r = await api('/instances/' + encodeURIComponent(name) + '/crash?fresh=0');
      const c = crashPick(r);
      if (!c) return;
      clearInterval(S.watchTimer);
      S.crash = c;
      if (S.tab !== 'console') S.tab = 'console';
      renderTop();
      render();
      toast('没起来：' + (c.d.title || '看控制台') + '（解决办法在控制台上方）', 'bad');
    } catch (e) { /* 下一轮再说 */ }
  }, 4000);
}

/* ------------------------------------------------------------ 指标 */
async function pollStats() {
  if (!S.name || !S.info) return;
  if (S.tab !== 'console' && S.tab !== 'players' && S.tab !== 'tools') return;
  if (document.hidden) return;
  try {
    const s = await api('/instances/' + encodeURIComponent(S.name) + '/stats');
    S.stats = s;
    if (s.running) {
      pushHist('cpu', s.cpu_percent == null ? 0 : s.cpu_percent);
      pushHist('rss', s.rss_mb == null ? 0 : s.rss_mb);
    } else { S.hist = { cpu: [], rss: [] }; }
    drawStats();
    if (S.tab === 'players') paintPlayers();
    if (S.tab === 'tools') drawPerf();
    if (!!s.running !== !!S.info.running) { await reloadInfo(); await loadInstances(true); render(); }
  } catch (e) { /* ignore */ }
}

function pushHist(k, v) {
  const a = S.hist[k];
  a.push(v);
  if (a.length > 120) a.shift();
}

function drawStats() {
  const box = $('#statcards');
  if (!box) return;
  const s = S.stats || {};
  const running = !!S.info.running;
  const cpu = running && s.cpu_percent != null ? s.cpu_percent : null;
  const rss = running && s.rss_mb != null ? s.rss_mb : null;
  const total = (S.sys && S.sys.mem_total_mb) || null;
  const rssPct = rss != null && total ? (rss / total) * 100 : null;
  const tps = s.tps;
  const pl = s.players || {};
  const tone = (v) => v == null ? 'var(--dim2)' : v > 85 ? 'var(--bad)' : v > 60 ? 'var(--warn)' : 'var(--acc)';
  const cards = [
    { lab: 'CPU 占用', ring: cpu, color: tone(cpu),
      sub: (S.sys ? S.sys.cpu_count : '?') + ' 线程整机', chart: 'cpu',
      cls: cpu != null && cpu > 85 ? 'bad' : cpu != null && cpu > 60 ? 'warn' : '',
      tip: '整机占比（已除以 ' + (S.sys ? S.sys.cpu_count : 16) + ' 线程）' },
    { lab: '内存', ring: rssPct, color: tone(rssPct), chart: 'rss',
      sub: rss == null ? '—' : hbytes(rss) + (total ? ' / ' + hbytes(total) : ''),
      tip: total ? '占整机的 ' + Math.round(rssPct || 0) + '%' : '' },
    { lab: '线程', val: running && s.threads != null ? s.threads : '—', sub: 'JVM 线程数' },
    { lab: '运行时长', val: running ? hdur(s.uptime_s) : '—', sub: running ? '本次启动以来' : '未运行' },
    { lab: 'TPS', ring: tps == null ? null : Math.min(100, (tps / 20) * 100),
      color: tps != null && tps < 15 ? 'var(--warn)' : 'var(--ok)',
      cls: tps != null && tps < 15 ? 'warn' : '', sub: tps == null ? '需要 spark 插件' : Number(tps).toFixed(1) + ' / 20',
      tip: '20 是满分；低于 15 玩家能感觉到卡' },
    { lab: '在线玩家', ring: pl.max ? (pl.online / pl.max) * 100 : null, color: 'var(--acc2)',
      sub: (pl.online ?? 0) + ' 人 · 上限 ' + (pl.max ?? '?') },
  ];
  box.innerHTML = cards.map(c => `
    <div class="stat ${c.cls || ''}" title="${esc(c.tip || '')}">
      ${c.ring == null ? '' : `<div class="ring" style="--p:${Math.max(0, Math.min(100, c.ring)).toFixed(1)};--c:${c.color || 'var(--acc)'}"><b>${Math.round(c.ring)}<i>%</i></b></div>`}
      <div class="txt">
        <div class="lab">${c.lab}</div>
        ${c.val == null ? '' : `<div class="val">${c.val}</div>`}
        <div class="sub">${esc(c.sub || '')}</div>
      </div>
      ${c.chart ? `<canvas data-chart="${c.chart}" height="26"></canvas>` : ''}
    </div>`).join('');
  $$('canvas[data-chart]').forEach(c => drawSpark(c, S.hist[c.dataset.chart], c.dataset.chart));
}

function drawSpark(cv, data, kind) {
  const dpr = window.devicePixelRatio || 1;
  const w = cv.clientWidth || 120, h = cv.clientHeight || 26;
  cv.width = w * dpr; cv.height = h * dpr;
  const ctx = cv.getContext('2d');
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);
  if (!data || data.length < 2) return;
  const max = Math.max(...data, kind === 'cpu' ? 100 : 1);
  const grad = ctx.createLinearGradient(0, 0, 0, h);
  grad.addColorStop(0, kind === 'cpu' ? 'rgba(124,92,255,.65)' : 'rgba(34,211,238,.6)');
  grad.addColorStop(1, 'rgba(0,0,0,0)');
  ctx.beginPath();
  data.forEach((v, i) => {
    const x = (i / (data.length - 1)) * w;
    const y = h - (v / max) * (h - 3) - 1.5;
    i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
  });
  ctx.strokeStyle = kind === 'cpu' ? '#7c5cff' : '#22d3ee';
  ctx.lineWidth = 1.4; ctx.stroke();
  ctx.lineTo(w, h); ctx.lineTo(0, h); ctx.closePath();
  ctx.fillStyle = grad; ctx.fill();
}

/* ------------------------------------------------------------ 玩家 */
function renderPlayers() {
  $('#body').innerHTML = `
    <div class="grid" style="grid-template-columns:1fr 1fr">
      <div class="card">
        <h3>在线玩家</h3>
        <div id="plist" class="empty">读取中…</div>
      </div>
      <div class="card">
        <h3>白名单 <span class="hint">走 RCON，服务器需在运行</span></h3>
        <div style="display:flex;gap:8px;margin-bottom:10px">
          <input id="wlname" placeholder="玩家名" style="flex:1;background:#0c1017;border:1px solid var(--line2);border-radius:9px;padding:8px 11px;outline:none">
          <button class="btn sm primary" onclick="whitelist('add')">加入</button>
          <button class="btn sm" onclick="whitelist('remove')">移除</button>
        </div>
        <div id="wlist" class="empty">读取中…</div>
      </div>
    </div>
    <div class="grid" style="grid-template-columns:1fr 1fr;margin-top:12px">
      <div class="card">
        <h3>管理员（OP） <span class="hint">读 ops.json，加/删走 RCON</span></h3>
        <div style="display:flex;gap:8px;margin-bottom:10px">
          <input id="opname" placeholder="玩家名" style="flex:1;background:#0c1017;border:1px solid var(--line2);border-radius:9px;padding:8px 11px;outline:none">
          <button class="btn sm primary" onclick="ops('add')">设为 OP</button>
          <button class="btn sm" onclick="ops('remove')">取消 OP</button>
        </div>
        <div id="oplist" class="empty">读取中…</div>
      </div>
      <div class="card">
        <h3>常用操作 <span class="hint">发到服务器控制台</span></h3>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <button class="btn sm" onclick="rcon('save-all')">立即存档</button>
          <button class="btn sm" onclick="rcon('whitelist reload')">重载白名单</button>
          <button class="btn sm" onclick="rcon('weather clear')">关天气</button>
          <button class="btn sm" onclick="rcon('time set day')">设为白天</button>
          <button class="btn sm" onclick="rcon('difficulty peaceful')">和平模式</button>
          <button class="btn sm" onclick="rcon('list')">看在线</button>
        </div>
        <div class="tip" style="margin-top:10px;color:var(--dim2);font-size:12px">
          存档是异步的；关服前建议先点「立即存档」，避免丢进度。</div>
      </div>
    </div>`;
  pollStats();
  loadPlayers();
  loadWhitelist();
  loadOps();
}

async function loadOps() {
  const box = $('#oplist');
  if (!box) return;
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/ops');
    const names = r.names || [];
    box.className = names.length ? '' : 'empty';
    box.innerHTML = names.length
      ? `<div class="mono" style="font-size:12px;line-height:1.9">${names.map(n => esc(n) + '　<span style="color:var(--dim2)">L' + (r.levels[n] ?? 4) + '</span>').join('<br>')}</div>`
      : '还没有管理员';
  } catch (e) {
    box.className = 'empty';
    box.innerHTML = esc(e.message);
  }
}

async function ops(op) {
  const el = $('#opname');
  const name = (el.value || '').trim();
  if (!name) return toast('先填玩家名', 'bad');
  try {
    await api('/instances/' + encodeURIComponent(S.name) + '/ops', { method: 'POST', body: { op, name } });
    toast(op === 'add' ? name + ' 已设为管理员' : name + ' 已取消管理员', 'ok');
    el.value = '';
    loadOps();
  } catch (e) { toast(e.message, 'bad'); }
}

async function loadPlayers() {
  const box = $('#plist');
  if (!box) return;
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/players');
    paintPlayers(r);
  } catch (e) {
    box.className = 'empty';
    box.innerHTML = esc(e.message);
  }
}

function paintPlayers(r) {
  if (!onTab('players')) return;
  const box = $('#plist');
  if (!box) return;
  r = r || (S.stats && S.stats.players) || {};
  const names = r.names || [];
  if (!r.online && !names.length) {
    box.className = 'empty';
    box.innerHTML = S.info.running ? '当前没有玩家在线' : '服务器没运行';
    return;
  }
  box.className = '';
  box.innerHTML = `<div style="color:var(--dim2);font-size:12px;margin-bottom:8px">
      ${r.online ?? names.length} / ${r.max ?? '?'} 人在线</div>
    <table><thead><tr><th>玩家</th><th class="right">操作</th></tr></thead><tbody>
    ${names.map(n => `<tr><td>${esc(n)}</td>
      <td class="right"><button class="btn sm ghost" onclick="kick('${esc(n).replace(/'/g, '')}')">踢出</button>
      <button class="btn sm ghost" onclick="opPlayer('${esc(n).replace(/'/g, '')}')">OP</button></td></tr>`).join('')}
    </tbody></table>`;
}

async function kick(n) { await rcon('kick ' + n); toast('已踢出 ' + n, 'ok'); }
async function opPlayer(n) { await rcon('op ' + n); toast(n + ' 已设为管理员', 'ok'); }
async function rcon(text) {
  return api('/instances/' + encodeURIComponent(S.name) + '/command', { method: 'POST', body: { text } });
}

async function loadWhitelist() {
  const box = $('#wlist');
  if (!box) return;
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/whitelist');
    box.className = r.names.length ? '' : 'empty';
    box.innerHTML = r.names.length
      ? `<div class="mono" style="font-size:12px;line-height:1.9">${r.names.map(esc).join('<br>')}</div>`
      : (r.note || '白名单是空的');
  } catch (e) { box.className = 'empty'; box.innerHTML = esc(e.message); }
}

async function whitelist(op) {
  const el = $('#wlname');
  const name = el && el.value.trim();
  if (!name) return toast('先填玩家名', 'bad');
  try {
    await api('/instances/' + encodeURIComponent(S.name) + '/whitelist',
      { method: 'POST', body: { op, name } });
    el.value = '';
    toast((op === 'add' ? '已加入 ' : '已移除 ') + name, 'ok');
    setTimeout(loadWhitelist, 600);
  } catch (e) { toast(e.message, 'bad'); }
}

/* ------------------------------------------------------------ 设置 */
const PSCHEMA = [
  ['基础', [
    ['motd', '服务器标语', 'text', '玩家在列表里看到的描述'],
    ['server-port', '端口', 'number', '对外端口，改完要重启'],
    ['max-players', '最大玩家数', 'number'],
    ['online-mode', '正版验证', 'bool', '关掉才能让离线客户端进来（有被冒名的风险）'],
    ['white-list', '启用白名单', 'bool', '配合下面的 enforce-whitelist'],
    ['enforce-whitelist', '强制白名单', 'bool'],
    ['gamemode', '默认模式', 'enum:survival,creative,adventure,spectator'],
    ['difficulty', '难度', 'enum:peaceful,easy,normal,hard'],
    ['hardcore', '极限模式', 'bool', '死亡即旁观'],
    ['pvp', '允许 PVP', 'bool'],
    ['allow-flight', '允许飞行', 'bool', '装了飞行类 mod 才需要开'],
    ['player-idle-timeout', '挂机踢出(分钟)', 'number', '0 = 不踢'],
    ['spawn-protection', '出生点保护(格)', 'number'],
    ['level-name', '世界目录名', 'text'],
    ['level-seed', '世界种子', 'text', '只对新世界生效'],
    ['level-type', '世界类型', 'text', '整合包常改，例如 minecraft:normal'],
  ]],
  ['性能', [
    ['view-distance', '视距(区块)', 'number', '最影响 CPU 和带宽的一项'],
    ['simulation-distance', '模拟距离(区块)', 'number', '红石/刷怪的范围'],
    ['max-tick-time', '卡死判定(ms)', 'number', '-1 = 永不判定为卡死（整合包常用）'],
    ['sync-chunk-writes', '同步写区块', 'bool', '关掉能减轻磁盘压力'],
    ['network-compression-threshold', '压缩阈值', 'number', '-1 关闭，256 常用'],
    ['entity-broadcast-range-percentage', '实体广播范围%', 'number', '调低省带宽'],
    ['max-entity-collisions', '实体碰撞上限', 'number'],
    ['use-native-transport', '原生传输', 'bool', 'Linux 上开，Windows 上开也行'],
    ['prevent-proxy-connections', '阻止代理连接', 'bool'],
    ['rate-limit', '包限速(次/秒)', 'number', '0 = 不限'],
  ]],
  ['世界', [
    ['allow-nether', '允许下界', 'bool'],
    ['generate-structures', '生成结构', 'bool'],
    ['max-world-size', '世界边界半径', 'number'],
    ['spawn-monsters', '生成怪物', 'bool'],
    ['spawn-animals', '生成动物', 'bool'],
    ['spawn-npcs', '生成 NPC', 'bool'],
    ['pause-when-empty-seconds', '空服暂停(秒)', 'number', '0 = 不暂停，省 CPU 有用'],
  ]],
  ['远程管理', [
    ['enable-rcon', '启用 RCON', 'bool', '面板发命令、优雅关服都靠它'],
    ['rcon.port', 'RCON 端口', 'number'],
    ['rcon.password', 'RCON 密码', 'text'],
    ['enable-query', '启用 Query', 'bool'],
    ['query.port', 'Query 端口', 'number'],
  ]],
  ['资源包 / 其它', [
    ['resource-pack', '资源包 URL', 'text'],
    ['resource-pack-sha1', '资源包 SHA1', 'text'],
    ['require-resource-pack', '强制资源包', 'bool'],
    ['enable-command-block', '启用命令方块', 'bool'],
    ['op-permission-level', 'OP 权限等级', 'number', '1-4'],
    ['function-permission-level', '函数权限等级', 'number'],
    ['force-gamemode', '强制默认模式', 'bool'],
    ['hide-online-players', '隐藏在线列表', 'bool'],
    ['broadcast-console-to-ops', '广播面板命令给OP', 'bool'],
    ['log-ips', '记录玩家 IP', 'bool'],
  ]],
];

async function loadProps() {
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/properties');
    S.props = r.properties || {};
    if (S.tab === 'settings') renderSettings();
  } catch (e) { toast('读取配置失败: ' + e.message, 'bad'); }
}

function fieldHtml(key, label, spec, tip, value) {
  const id = 'p_' + key.replace(/[.\-]/g, '_');
  if (spec === 'bool') {
    const on = String(value).toLowerCase() === 'true';
    return `<div class="field"><label>${label}</label>
      <label class="switch"><input id="${id}" data-k="${key}" data-t="bool" type="checkbox" ${on ? 'checked' : ''}>
      <span style="color:var(--dim2);font-size:12px">${on ? '开' : '关'}</span></label>
      ${tip ? `<div class="tip">${tip}</div>` : ''}</div>`;
  }
  if (spec.startsWith('enum:')) {
    const opts = spec.slice(5).split(',');
    return `<div class="field"><label>${label}</label>
      <select id="${id}" data-k="${key}" data-t="str">
        ${opts.map(o => `<option value="${o}" ${String(value) === o ? 'selected' : ''}>${o}</option>`).join('')}
      </select>${tip ? `<div class="tip">${tip}</div>` : ''}</div>`;
  }
  const t = spec === 'number' ? 'number' : 'text';
  return `<div class="field"><label>${label}</label>
    <input id="${id}" data-k="${key}" data-t="${t === 'number' ? 'num' : 'str'}" type="${t}" value="${esc(value)}">
    ${tip ? `<div class="tip">${tip}</div>` : ''}</div>`;
}

function renderSettings() {
  if (!onTab('settings')) return;
  const i = S.info;
  if (!S.props) {
    $('#body').innerHTML = '<div class="empty">读取配置中…</div>';
    loadProps();
    return;
  }
  const p = S.props;
  const known = new Set();
  let html = `
    <div class="card" style="margin-bottom:14px">
      <h3>实例 <span class="hint">由 mcauto 记录，修改后下次启动生效</span></h3>
      <div class="form">
        <div class="field"><label>堆内存</label>
          <input id="cf_memory" type="text" value="${esc(i.memory)}">
          <div class="tip">-Xmx，4G/6G 这种写法都行。不设上限，按需填</div></div>
        <div class="field"><label>端口</label><input id="cf_port" type="number" value="${i.port}"></div>
        <div class="field wide"><label>额外的 JVM 参数</label>
          <textarea id="cf_jvm" rows="3" spellcheck="false"
                 placeholder="-XX:+UseZGC …（留空用默认 Aikar 参数）">${esc((i.launcher && i.launcher.jvm_flags || []).join(' '))}</textarea>
          <div class="tip">留空则使用内置 Aikar G1 参数集</div></div>
        <div class="field wide"><label>性能预设 <span class="hint">一次性填入内存、视距、模拟距离与 JVM 参数</span></label>
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            <button type="button" class="btn sm" onclick="applyPreset('low')">低配（2 人 / 1 核 2G）</button>
            <button type="button" class="btn sm" onclick="applyPreset('mid')">均衡（10 人 / 4G）</button>
            <button type="button" class="btn sm" onclick="applyPreset('high')">高配（20 人 / 6G+）</button>
            <button type="button" class="btn sm ghost" onclick="applyPreset('aikar')">只重置 JVM 为 Aikar</button>
          </div>
          <div class="tip">视距与模拟距离越小越省 CPU 与带宽，10 人以上建议模拟距离 ≤ 6</div></div>
      </div>
      <div style="margin-top:12px;display:flex;gap:8px">
        <button class="btn primary" onclick="saveInstanceConfig()">保存实例设置</button>
        <span style="color:var(--dim2);font-size:12px;align-self:center">Java: <span class="mono">${esc(i.java || '自动')}</span></span>
      </div>
    </div>
    <form id="pform" onsubmit="return saveProps(event)">`;

  for (const [group, fields] of PSCHEMA) {
    html += `<fieldset><legend>${group}</legend><div class="form">`;
    for (const [key, label, spec, tip] of fields) {
      known.add(key);
      html += fieldHtml(key, label, spec, tip, key in p ? p[key] : (spec === 'bool' ? 'false' : ''));
    }
    html += '</div></fieldset>';
  }

  const extra = Object.keys(p).filter(k => !known.has(k)).sort();
  if (extra.length) {
    html += `<fieldset><legend>其它键（原样保留）</legend><div class="form">`;
    for (const k of extra) html += fieldHtml(k, k, 'text', '', p[k]);
    html += '</div></fieldset>';
  }

  html += `</form>
    <div style="display:flex;gap:8px;margin-top:12px;align-items:center">
      <button class="btn primary" onclick="saveProps()">保存 server.properties</button>
      <span style="color:var(--dim2);font-size:12px">改完需要重启服务器才生效</span>
    </div>
    <div class="card reveal" style="margin-top:14px" id="updcard"><div class="empty">正在查 mcauto 更新…</div></div>`;
  $('#body').innerHTML = html;
  loadUpdate();
}

/* ------------------------------------------------------------ 程序更新 */
/* 这里更新的是 mcauto 自己（面板+客户端），不是 Minecraft 服务端。
   下载完只解包、生成替换脚本，不覆盖正在运行的目录——Windows 上正被占用的
   exe 换不掉，硬换会把装好的东西搞成两半。 */
async function loadUpdate(force) {
  const card = $('#updcard');
  if (!card) return;
  if (force) card.innerHTML = '<div class="empty">正在重新检查…</div>';
  try {
    S.update = await api('/update', { method: force ? 'POST' : 'GET' });
  } catch (e) {
    card.innerHTML = `<div class="empty">检查更新失败：${esc(e.message)}</div>`;
    return;
  }
  paintUpdate();
}

function paintUpdate() {
  const card = $('#updcard');
  if (!card) return;
  const u = S.update;
  if (!u) { card.innerHTML = '<div class="empty">没有更新信息</div>'; return; }
  const cur = esc(u.current || '?');
  const latest = u.latest ? esc(u.latest) : '—';
  let state;
  if (u.error) {
    state = `<span class="pill off">检查失败</span><div class="muted" style="margin-top:6px">${esc(u.error)}</div>`;
  } else if (u.newer) {
    state = `<span class="pill on">有新版本 ${latest}</span>
      <div class="muted" style="margin-top:6px">${esc((u.notes || '').slice(0, 600))}</div>`;
  } else {
    state = '<span class="pill ok">已经是最新</span>';
  }
  card.innerHTML = `
    <h3>更新 mcauto <span class="hint">面板和客户端本体，跟服务端版本无关</span></h3>
    <div class="kv" style="margin-bottom:10px">
      <b>当前版本</b><span class="mono">${cur}</span>
      <b>最新版本</b><span class="mono">${latest}</span>
      <b>检查于</b><span>${u.checked_at ? hdt(u.checked_at) : '—'}${u.cached ? '（缓存）' : ''}</span>
    </div>
    ${state}
    <div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap">
      <button class="btn sm" onclick="loadUpdate(1)">重新检查</button>
      ${u.newer ? '<button class="btn primary sm" onclick="applyUpdate(this)">下载并准备安装</button>' : ''}
    </div>
    ${u.newer ? `<div class="tip" style="margin-top:8px">下载后会解包到 .mcauto-update 并生成替换脚本；
      关掉 mcauto 再运行那个脚本才算装上——正在用的 exe 换不掉。</div>` : ''}`;
}

async function applyUpdate(btn) {
  if (btn) { btn.disabled = true; btn.textContent = '下载中…'; }
  try {
    const r = await api('/update/apply', { method: 'POST' });
    toast('已下载并准备好：' + (r.script || '见 .mcauto-update'), 'ok');
    S.update = null;
    loadUpdate();
  } catch (e) {
    toast(e.message, 'bad');
    if (btn) { btn.disabled = false; btn.textContent = '下载并准备安装'; }
  }
}

/* 性能预设：开服最常见的问题就是视距/内存/GC 参数不配套。
   这里只负责把表单填好（用户还能手改），保存仍然走各自的按钮。 */
const PRESETS = {
  low:    { mem: '2G', view: '6',  sim: '4', players: '4',  compress: '256' },
  mid:    { mem: '4G', view: '10', sim: '6', players: '10', compress: '256' },
  high:   { mem: '6G', view: '12', sim: '8', players: '20', compress: '128' },
};

function applyPreset(kind) {
  if (kind === 'aikar') {
    const el = $('#cf_jvm');
    if (el) { el.value = ''; toast('JVM 参数已清空，保存后使用内置 Aikar 参数', 'ok'); }
    return;
  }
  const p = PRESETS[kind];
  if (!p) return;
  const setV = (sel, v) => { const el = $(sel); if (el) el.value = v; };
  setV('#cf_memory', p.mem);
  setV('#pform [data-k="view-distance"]', p.view);
  setV('#pform [data-k="simulation-distance"]', p.sim);
  setV('#pform [data-k="max-players"]', p.players);
  setV('#pform [data-k="network-compression-threshold"]', p.compress);
  // 卡顿的一大来源是每次存盘都强制刷盘；性能优先就关掉（Paper 也这么建议）
  const cbOff = (sel) => { const el = $(sel); if (el && el.type === 'checkbox') el.checked = false; };
  cbOff('#pform [data-k="sync-chunk-writes"]');
  toast('已填入「' + ({ low: '低配', mid: '均衡', high: '高配' }[kind]) + '」预设，确认后再点两个保存', 'ok');
}

function collectProps() {  const out = {};
  $$('#pform [data-k]').forEach(el => {
    const k = el.dataset.k, t = el.dataset.t;
    if (t === 'bool') out[k] = el.checked ? 'true' : 'false';
    else out[k] = el.value;
  });
  return out;
}

async function saveProps(ev) {
  if (ev) ev.preventDefault();
  const updates = collectProps();
  const changed = {};
  for (const [k, v] of Object.entries(updates)) {
    if (String(S.props[k] ?? '') !== String(v)) changed[k] = v;
  }
  if (!Object.keys(changed).length) return toast('没有改动'), false;
  try {
    await api('/instances/' + encodeURIComponent(S.name) + '/properties',
      { method: 'PUT', body: { updates: changed } });
    S.props = { ...S.props, ...changed };
    toast('已保存 ' + Object.keys(changed).length + ' 项，重启后生效', 'ok');
    if (S.info.running) toast('服务器在跑，改动要重启才生效', '');
  } catch (e) { toast(e.message, 'bad'); }
  return false;
}

async function saveInstanceConfig() {
  const body = {
    memory: $('#cf_memory').value.trim(),
    port: Number($('#cf_port').value),
    jvm_flags: $('#cf_jvm').value.trim(),
  };
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/config', { method: 'POST', body });
    // 后端会把 "5120" 规范成 "5120M"；输入框要跟着变，否则用户以为存的是原样
    const saved = (r && r.memory) || '';
    if (saved && saved !== body.memory) {
      toast('已保存。堆内存按 MB 理解，实际存成 ' + saved, 'ok');
    } else {
      toast('实例设置已保存', 'ok');
    }
    await reloadInfo();
    renderSettings();
    if (saved && $('#cf_memory')) $('#cf_memory').value = saved;
  } catch (e) { toast(e.message, 'bad'); }
}

/* ------------------------------------------------------------ 信息 */
async function loadJava() {
  try {
    const r = await api('/java');
    S.java = r;
    if (S.tab === 'info') renderInfo();
  } catch (e) { /* ignore */ }
}

function renderInfo() {
  const i = S.info;
  const cmd = (i.command || []).join(' ');
  $('#body').innerHTML = `
    <div class="grid" style="grid-template-columns:1fr 1fr">
      <div class="card">
        <h3>实例</h3>
        <div class="kv">
          <div class="k">名称</div><div class="v">${esc(i.name)}</div>
          <div class="k">整合包</div><div class="v">${esc(i.pack || '—')}</div>
          <div class="k">版本</div><div class="v">${esc(i.pack_version || '—')}</div>
          <div class="k">MC / 加载器</div><div class="v">${esc(i.minecraft)} / ${esc(i.loaders || '')}</div>
          <div class="k">Java</div><div class="v">${esc(i.java || '自动')}</div>
          <div class="k">内存 / 端口</div><div class="v">${esc(i.memory)} / ${i.port}</div>
          <div class="k">RCON</div><div class="v">127.0.0.1:${i.rcon_port}</div>
          <div class="k">目录</div><div class="v">${esc(i.path)}</div>
          <div class="k">创建 / 更新</div><div class="v">${esc(hts(i.created))} / ${esc(hts(i.updated))}</div>
        </div>
      </div>
      <div class="card">
        <h3>启动命令 <span class="hint">只读，改参数去「设置」</span></h3>
        <div class="mono" style="font-size:11.5px;line-height:1.7;word-break:break-all;max-height:320px;overflow:auto">${esc(cmd)}</div>
        <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">
          <button class="btn sm" onclick="openTail()">看最新日志</button>
          <button class="btn sm" onclick="copyText()">复制命令</button>
          <button class="btn sm" onclick="openVersion()">换服务端版本</button>
        </div>
      </div>
    </div>
    <div class="card" style="margin-top:12px">
      <h3>本机 Java <span class="hint">mcauto 会自动挑"正好"需要的那个主版本</span></h3>
      <div id="javalist" class="empty">读取中…</div>
    </div>`;
  loadJavaInto();
}

async function loadJavaInto() {
  const box = $('#javalist');
  if (!box) return;
  try {
    const r = await api('/java');
    box.className = '';
    box.innerHTML = `<table><thead><tr><th>路径</th><th>主版本</th></tr></thead><tbody>
      ${(r.javas || []).map(j => `<tr><td class="mono">${esc(j.path)}</td><td>${j.major ?? '?'}</td></tr>`).join('')
        || '<tr><td colspan="2" style="color:var(--dim2)">没找到 Java，装整合包时会自动下载</td></tr>'}
      </tbody></table>`;
  } catch (e) { box.className = 'empty'; box.innerHTML = esc(e.message); }
}

function copyText() {
  navigator.clipboard.writeText((S.info.command || []).join(' ')).then(
    () => toast('已复制', 'ok'), () => toast('复制失败', 'bad'));
}
/* 在弹窗里看最新日志：服务端日志能有几十 MB，绝不能让浏览器整个拖下来 */
async function openTail() {
  if (!S.name) return;
  openModal(`<h2>最新日志 <span class="hint">${esc(S.name)}</span></h2>
    <pre id="tailbox" class="mono" style="margin:0;max-height:60vh;overflow:auto;font-size:11.5px;line-height:1.65;white-space:pre-wrap;word-break:break-all">读取中…</pre>
    <div class="row"><button class="btn ghost" onclick="closeModal()">关闭</button></div>`);
  try {
    const r = await api(`/instances/${encodeURIComponent(S.name)}/logs?tail=300`);
    const box = $('#tailbox');
    if (box) box.textContent = (r.lines || []).join('\n') || '（还没有日志）';
  } catch (e) {
    const box = $('#tailbox');
    if (box) box.textContent = '读取失败: ' + e.message;
  }
}

/* ------------------------------------------------------------ 发现/安装 */
function renderDiscover() {
  $('#body').innerHTML = `
    <div class="card" style="margin-bottom:14px">
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:end">
        <div class="field" style="flex:2;min-width:200px"><label>搜索</label>
          <input id="q" placeholder="整合包名 / 关键词，例如 optimize、cobblemon" onkeydown="if(event.key==='Enter')doSearch()"></div>
        <div class="field" style="width:130px"><label>加载器</label>
          <select id="q_loader"><option value="">不限</option><option value="fabric">Fabric</option>
            <option value="neoforge">NeoForge</option><option value="forge">Forge</option></select></div>
        <div class="field" style="width:130px"><label>MC 版本</label>
          <input id="q_mc" placeholder="1.21.1"></div>
        <button class="btn primary" onclick="doSearch()">搜索</button>
      </div>
      <div class="tip" style="margin-top:8px">只显示"服务端能装"的整合包（Modrinth 的 server_side 是 required/optional）</div>
    </div>
    <div id="cats"></div>
    <div class="h2row" style="margin-top:20px"><h3 style="font-size:15px">按下载量排</h3>
      <small>下面的分类行是提前挑好的，点标题右边「更多」就是普通搜索</small></div>
    <div id="packlist" class="packs"><div class="empty"><span class="spin"></span> 正在列出热门服务端整合包…</div></div>`;

  const q = $('#q');
  if (q) q.focus();
  // 打开就先把"能开服的热门包"列出来，省得面对一片空白
  doSearch();
  loadCats();
}

/* 五个分类行：不再只有一片"按相关度"的网格。
   每行一次请求（limit=10，按下载量排），互不阻塞，谁先回来谁先画。 */
const CATS = [
  ['optimized', '优化向', '低配机器也能跑，装完就不怎么卡'],
  ['adventure', '冒险 / RPG', '任务线、地牢、Boss 战'],
  ['cobblemon', '生物 / 宝可梦', '抓宠、养成、对战'],
  ['tech', '科技 / 自动化', '机械、电力、物流'],
  ['skyblock', '空岛 / 生存', '从一块地开始攒家底'],
];

function loadCats() {
  const box = $('#cats');
  if (!box) return;
  box.innerHTML = CATS.map(([id, title, note]) => `
    <div class="catrow" id="cat-${id}">
      <div class="ch"><b>${esc(title)}</b><small>${esc(note)}</small>
        <span class="more" onclick="searchCat('${id}')">更多 →</span></div>
      <div class="hscroll"><div class="empty"><span class="spin"></span></div></div>
    </div>`).join('');
  CATS.forEach(([id]) => fillCat(id));
}

async function fillCat(id) {
  const row = $('#cat-' + id);
  if (!row) return;
  const scroller = row.querySelector('.hscroll');
  try {
    const r = await api('/search?' + new URLSearchParams({ q: id, limit: '10', server_only: '1', sort: 'downloads' }).toString());
    if (!r.packs.length) { scroller.innerHTML = '<div class="empty">这一栏暂时没有</div>'; return; }
    scroller.innerHTML = r.packs.map((k) => `
      <div class="pack" onclick="openProject(&quot;${esc(k.slug)}&quot;)">
        ${k.icon_url ? `<img src="${esc(k.icon_url)}" loading="lazy" onerror="this.style.visibility='hidden'">` : '<span class="pack-ph">MC</span>'}
        <div class="info">
          <div class="t">${esc(k.title)}</div>
          <div class="m"><span>↓ ${hcount(k.downloads)}</span><span>${esc((k.loaders || []).join(' ') || '—')}</span></div>
          <div class="d">${esc(k.description || '')}</div>
        </div>
      </div>`).join('');
  } catch (e) {
    scroller.innerHTML = '<div class="empty">' + esc(e.message) + '</div>';
  }
}

function searchCat(id) {
  const q = $('#q');
  if (q) q.value = id;
  doSearch();
  const box = $('#packlist');
  if (box) box.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

async function doSearch() {
  const box = $('#packlist');
  box.innerHTML = '<div class="empty"><span class="spin"></span> 搜索中…</div>';
  const p = new URLSearchParams({ q: $('#q').value || '', limit: '24', server_only: '1' });
  const l = $('#q_loader').value; if (l) p.set('loader', l);
  const mc = $('#q_mc').value.trim(); if (mc) p.set('mc', mc);
  try {
    const r = await api('/search?' + p.toString());
    if (!r.packs.length) { box.innerHTML = '<div class="empty">没找到，换个关键词试试</div>'; return; }
    box.innerHTML = r.packs.map(k => `
      <div class="pack" onclick="openProject(&quot;${esc(k.slug)}&quot;)">
        ${k.icon_url ? `<img src="${esc(k.icon_url)}" loading="lazy" onerror="this.style.visibility='hidden'">`
                     : '<span class="pack-ph">MC</span>'}
        <div class="info">
          <div class="t">${esc(k.title)}</div>
          <div class="m"><span>↓ ${hcount(k.downloads)}</span>
            <span>${(k.loaders || []).join(' ') || '—'}</span>
            <span class="tag ${k.server_ok ? 'ok' : 'no'}">${k.server_ok ? '可开服' : '仅客户端'}</span></div>
          <div class="d">${esc(k.description || '')}</div>
        </div>
      </div>`).join('');
  } catch (e) { box.innerHTML = '<div class="empty">' + esc(e.message) + '</div>'; }
}

async function openProject(slug) {
  openModal('<h2>读取中…</h2><div class="sub">' + esc(slug) + '</div>');
  try {
    const r = await api('/projects/' + encodeURIComponent(slug));
    const vers = (r.versions || []).slice(0, 40);
    openModal(`
      <h2>${esc(r.title)}</h2>
      <div class="sub">${esc(r.description || '')}</div>
      <div class="form">
        <div class="field"><label>版本</label>
          <select id="iv">${vers.map(v => `<option value="${esc(v.id)}">${esc(v.version_number)} · ${esc((v.game_versions || []).slice(-1)[0] || '')} · ${esc(v.version_type || '')}</option>`).join('')}</select>
          <div class="tip">${r.server_ok ? '这个包服务端可用' : '⚠ Modrinth 标注仅客户端，装了也开不起来'}</div></div>
        <div class="field"><label>实例名</label><input id="iname" value="${esc(r.slug)}"></div>
        <div class="field"><label>堆内存 <span class="unit">写 4G 或 4096 都行</span></label>
          <input id="imem" value="6G">
          <div class="tip">纯原版 2–4G；整合包 6–8G。不设上限，按需填。</div></div>
        <div class="field"><label>端口 <span class="unit">1–65535</span></label>
          <input id="iport" value="25565">
          <div class="tip">玩家进服填的号；同一台机器两个服不能一样。</div></div>
      </div>
      <div class="foot">
        <button class="btn ghost" onclick="closeModal()">取消</button>
        <button class="btn primary" ${r.server_ok ? '' : 'disabled'} onclick="doInstall(&quot;${esc(r.slug)}&quot;)">安装</button>
      </div>`);
  } catch (e) { openModal('<h2>读取失败</h2><div class="sub">' + esc(e.message) + '</div><div class="foot"><button class="btn" onclick="closeModal()">关闭</button></div>'); }
}

async function doInstall(slug) {
  const body = {
    slug,
    version: $('#iv').value,
    name: $('#iname').value.trim() || slug,
    memory: $('#imem').value.trim(),
    port: Number($('#iport').value),
  };
  closeModal();
  toast('开始安装，进度看「任务」标签', 'ok');
  try {
    const r = await api('/install', { method: 'POST', body });
    S.tab = 'tasks'; renderTop(); render();
    pollTask(r.task_id);
  } catch (e) { toast(e.message, 'bad'); }
}

/* ------------------------------------------------------------ 新建服务器向导 */
/* 为什么做成三步而不是一张长表单：四个字段里有两个天生带单位（堆内存、端口），
   还有一个（MC 版本）只有纯净端才要。分步骤才讲得清"这一格到底填什么"。
   另外把"我不知道玩什么"也做成一个选项，省得人卡在第一步。 */
const WAYS = [
  {
    id: 'pack', tag: '推荐', t: '装一个整合包',
    d: '别人配好的玩法：宝可梦、科技、冒险、空岛……只挑服务端要的那部分模组装，客户端专用的不占地方。',
    l: '适合：希望开箱即有内容的服务端',
  },
  {
    id: 'clean', tag: '', t: '开纯净服务端',
    d: '原版内容 + 插件。Paper 有插件生态和内置 /tps 命令，Purpur 是它的增强分支，Vanilla 是纯原版。',
    l: '适合：生存服、小游戏、自行选装插件',
  },
  {
    id: 'upload-server', tag: '', t: '上传服务端包',
    d: '已经有整理好的服务端整合包（.zip / .mrpack，带 mods、config、eula.txt），直接铺开装成实例，不做转换。',
    l: '适合：别人给的服务端包、自己导出的服务端',
  },
  {
    id: 'upload-client', tag: '实验性', t: '上传客户端包转服务端',
    d: '手头只有客户端整合包时用：读 mod 元数据与目录约定，剔掉客户端专用部分，转成服务端。',
    l: '实验性：转换结果需人工复核',
  },
  {
    id: 'browse', tag: '', t: '先看看有什么包',
    d: '尚未确定类型时可浏览「发现」：按下载量排序的服务端整合包，可直接安装。',
    l: '适合：还没想好玩什么',
  },
];

/* 只存在内存里，关掉弹窗就没了——还没装的东西不该留在磁盘上 */
const WIZ = { step: 1, way: '', slug: '', title: '', vers: [], mem: '6G', port: 0, name: '' };

function openInstaller() {
  WIZ.step = 1; WIZ.way = ''; WIZ.slug = ''; WIZ.title = ''; WIZ.vers = [];
  WIZ.port = nextPort();   // 别写死 25565：本机常常已经有一个服占着它
  wizPaint();
}

function wizBars() {
  const cls = (n) => (WIZ.step === n ? 'on' : WIZ.step > n ? 'done' : '');
  return `<div class="wizbar"><span class="${cls(1)}"></span><span class="${cls(2)}"></span><span class="${cls(3)}"></span></div>`;
}

function wizHead(step, title, sub) {
  return `<h2>新建服务器 · ${title}<span class="sub" style="margin-left:8px">第 ${step}/3 步</span></h2>
    ${wizBars()}<div class="sub">${sub}</div>`;
}

function wizPaint() {
  if (WIZ.step === 1) return wizStep1();
  if (WIZ.way.indexOf('upload') === 0) return wizStep2Upload();
  if (WIZ.way === 'clean') return WIZ.step === 3 ? wizStep3() : wizStep2Clean();
  return WIZ.step === 3 ? wizStep3() : wizStep2Pack();
}

function wizStep1() {
  const cards = WAYS.map((w) => `
    <div class="way" onclick="wizPick('${w.id}')">
      <div class="wt">${esc(w.t)}${w.tag ? ` <span class="pill on">${w.tag}</span>` : ''}</div>
      <div class="wd">${esc(w.d)}</div>
      <div class="wl">${esc(w.l)}</div>
    </div>`).join('');
  openModal(`${wizHead(1, '怎么建', '五种创建方式，安装后可切换版本与加载器。')}
    <div class="ways">${cards}</div>
    <div class="tip" style="margin-top:14px">各方式共用同一数据目录；同机可运行多个实例，端口需错开。</div>
    <div class="foot"><button class="btn ghost" onclick="closeModal()">取消</button></div>`);
}

function wizPick(id) {
  if (id === 'browse') {
    closeModal(); S.tab = 'discover'; renderTop(); render(); return;
  }
  WIZ.way = id; WIZ.step = 2;
  if (id === 'clean') WIZ.mem = '4G'; else WIZ.mem = '6G';
  if (id.indexOf('upload') === 0) { PK.plan = null; PK.uid = ''; PK.mode = id === 'upload-client' ? 'convert' : 'server'; }
  WIZ.port = nextPort();
  wizPaint();
}

/* ------------------------------------------------- 上传压缩包（实验性） */
/* 为什么单开一条路径：这类包没有 slug、也没有统一布局，只能先解压看目录结构，
   再按内容分类。所以流程固定为 上传 → 识别 → 人工确认 → 转换，中途不做猜测。 */
const PK = { uid: '', name: '', busy: false, plan: null, err: '', mem: '6G', port: 0, mode: 'server', mc: '', loader: '' };

function pkIsConvert() { return PK.mode === 'convert'; }

function wizStep2Upload() {
  if (!PK.port) PK.port = nextPort();
  const head = pkIsConvert()
    ? `<h2>上传客户端包转服务端<span class="sub" style="margin-left:8px">实验性功能</span></h2>
    <div class="sub">识别 mod 与目录结构后转成服务端，无法保证所有整合包都能完整还原。</div>`
    : `<h2>上传服务端包<span class="sub" style="margin-left:8px">直接安装</span></h2>
    <div class="sub">按包里现有的布局铺开安装，不改动 mod、配置与目录。</div>`;
  const warn = pkIsConvert() ? `<div class="tip" style="border-color:rgba(245,176,75,.35);color:#f5b04b">
      实验性：只做静态识别（jar 内 mod 元数据 + 目录约定），不含运行期验证。转换后请先启动一次并检查日志。</div>`
    : `<div class="tip">包里若有 resourcepacks / shaderpacks / screenshots 这类客户端目录会被跳过；存档默认不导入。</div>`;

  if (!PK.plan) {
    const busy = PK.busy ? '<span class="hint">上传并识别中…</span>' : '';
    return openModal(head + warn + `
      <div class="field" style="margin-top:12px"><label>选择压缩包 <span class="hint">.zip / .mrpack，单文件</span></label>
        <input type="file" id="pkfile" accept=".zip,.mrpack" onchange="pkUpload()">
        ${busy}</div>
      ${PK.err ? '<div class="tip">' + esc(PK.err) + '</div>' : ''}
      <div class="foot"><button class="btn ghost" onclick="closeModal()">取消</button></div>`);
  }

  const p = PK.plan;
  const c = p.counts || {};
  const keep = (p.server_mods || []).slice(0, 8).map(function (m) {
    return '<div class="kv"><span>' + esc(m.split('/').pop()) + '</span><b>保留</b></div>';
  }).join('');
  const gone = (p.client_mods || []).slice(0, 8).map(function (m) {
    return '<div class="kv"><span>' + esc(m.name.split('/').pop()) + '</span><b style="color:var(--dim)">剔除</b></div>';
  }).join('');
  return openModal(head + `
    <div class="card" style="margin-top:10px"><div class="h2row"><h3>识别结果</h3>
      <span class="sub">${esc(p.kind || '-')} · ${esc(p.loader || '未识别')} · MC ${esc(p.minecraft || '未识别')}</span></div>
      <div class="kv"><span>${pkIsConvert() ? '服务端 mod' : 'mod'}</span><b>${c.server_mods || 0} 个</b></div>
      ${pkIsConvert() ? `<div class="kv"><span>客户端专用（已剔除）</span><b>${c.client_mods || 0} 个</b></div>` : ''}
      <div class="kv"><span>保留目录</span><b>${(p.keep_dirs || []).map(esc).join('、') || '无'}</b></div>
      <div class="kv"><span>丢弃目录</span><b>${(p.drop_dirs || []).map(esc).join('、') || '无'}</b></div>
      <div class="kv"><span>存档</span><b>${(p.worlds || []).length ? '发现 ' + p.worlds.length + ' 个，默认不导入' : '无'}</b></div>
      ${keep}${gone}
    </div>
    <div class="grid2" style="margin-top:10px">
      <div class="field"><label>MC 版本 <span class="hint">没认出来就手填</span></label>
        <input id="pk-mc" value="${esc(PK.mc || p.minecraft || '')}" placeholder="1.21.1" oninput="PK.mc=this.value"></div>
      <div class="field"><label>加载器</label>
        <select id="pk-loader" onchange="PK.loader=this.value">
          ${['', 'fabric', 'forge', 'neoforge', 'quilt', 'paper', 'purpur', 'vanilla'].map(function (x) {
            const cur = PK.loader || p.loader || '';
            return '<option value="' + x + '"' + (x === cur ? ' selected' : '') + '>' + (x || '自动 / 原版') + '</option>';
          }).join('')}
        </select></div>
    </div>
    <div class="grid2" style="margin-top:10px">
      <div class="field"><label>堆内存</label><input id="pk-mem" value="${esc(PK.mem)}" oninput="PK.mem=this.value"></div>
      <div class="field"><label>端口 <span class="hint">被占用会自动顺延</span></label><input id="pk-port" value="${PK.port}" oninput="PK.port=this.value"></div>
    </div>
    ${PK.err ? '<div class="tip">' + esc(PK.err) + '</div>' : ''}
    <div class="foot"><button class="btn ghost" onclick="closeModal()">取消</button>
      <button class="btn primary" onclick="pkConvert(this)">${pkIsConvert() ? '开始转换' : '开始安装'}</button></div>`);
}

async function pkUpload() {
  const input = $('#pkfile');
  const file = input && input.files && input.files[0];
  if (!file) return;
  PK.busy = true; PK.err = '';
  wizPaint();
  try {
    const uid = (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));
    const res = await fetch('/api/upload/' + uid, {
      method: 'POST',
      headers: { 'Content-Type': 'application/octet-stream', 'X-Filename': encodeURIComponent(file.name) },
      body: file,
    });
    if (!res.ok) throw new Error('上传失败：HTTP ' + res.status);
    PK.uid = uid; PK.name = file.name.replace(/\.[^.]+$/, '');
    const r = await fetch('/api/pack/inspect', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ upload: uid }),
    });
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail || '识别失败');
    PK.plan = data;
    PK.mc = data.minecraft || '';
    PK.loader = data.loader || '';
    if (data.ports && data.ports.port) PK.port = data.ports.port;
    if (!data.minecraft) PK.err = '没认出 MC 版本，请在下面手填（如 1.21.1）';
  } catch (e) {
    PK.err = String((e && e.message) || e);
  } finally {
    PK.busy = false;
    wizPaint();
  }
}

async function pkConvert(btn) {
  if (!PK.uid) return;
  btn.disabled = true; btn.textContent = '提交中…';
  const plan = PK.plan || {};
  const body = {
    upload: PK.uid, name: PK.name, memory: PK.mem, port: Number(PK.port) || 0,
    convert: pkIsConvert(), with_worlds: false,
    mc: (PK.mc || plan.minecraft || '').trim(), loader: (PK.loader || plan.loader || '').trim(),
  };
  try {
    const r = await fetch('/api/pack/convert', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail || '提交失败');
    closeModal();
    if (typeof loadList === 'function') { await loadList(); }
    S.tab = 'tasks'; renderTop(); render();
    toast(pkIsConvert() ? '已开始转换，进度见「任务」' : '已开始安装，进度见「任务」');
  } catch (e) {
    btn.disabled = false; btn.textContent = pkIsConvert() ? '开始转换' : '开始安装';
    toast(String((e && e.message) || e), true);
  }
}

/* 下一个没被占用的端口：先看面板里已有的实例，再看本机 25565 起有没有人监听 */
function nextPort() {
  const used = new Set((S.list || []).map((x) => Number(x.port)).filter(Boolean));
  for (let p = 25565; p < 25665; p++) if (!used.has(p)) return p;
  return 25565;
}

/* 堆内存的三种常见填法都给个按钮，省得猜单位（第一次踩坑就是这么来的） */
function memChips(clean) {
  const vals = clean ? ['2G', '4G', '6G', '8G'] : ['6G', '8G', '10G', '12G'];
  return `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:2px">
    ${vals.map((v) => `<button class="btn xs ghost" onclick="wizMem('${v}')">${v}</button>`).join('')}
  </div>`;
}

function wizMem(v) {
  const el = $('#w-mem');
  if (el) { el.value = v; wizCheck(); }
}

function wizMemField(label) {
  return `<div class="field">
      <label>${label} <span class="unit">写 6G 或 6144 都行</span></label>
      <input id="w-mem" value="${esc(WIZ.mem)}" oninput="wizCheck()" placeholder="6G">
      ${memChips(WIZ.way === 'clean')}
      <div class="tip">纯原版 2–4G 够；整合包 6–8G 起步；人多再加。<b>不设上限，填多少都放行</b>。写 6G 或 6144 都行（裸数字按 MB 算）。</div>
      <div class="live" id="w-live-mem"></div>
    </div>`;
}

function wizPortField() {
  return `<div class="field">
      <label>端口 <span class="unit">1–65535</span></label>
      <input id="w-port" value="${esc(String(WIZ.port))}" oninput="wizCheck()" placeholder="25565">
      <div class="tip">玩家进服填的就是这个号。同一台机器两个服不能共用同一个端口。</div>
      <div class="live" id="w-live-port"></div>
    </div>`;
}

function wizNameField(def) {
  return `<div class="field">
      <label>实例名</label>
      <input id="w-name" value="${esc(def)}" oninput="wizCheck()" placeholder="cobblemon-fabric">
      <div class="tip">只用来在面板里区分，字母/数字/<span class="mono">-</span>/<span class="mono">_</span> 都行；跟已有的重名会报错。</div>
      <div class="live" id="w-live-name"></div>
    </div>`;
}

/* 前端这层只做减法：能一眼看出"写错单位了"就够，真正兜底在后端 crash.normalize_memory */
function parseMem(text) {
  const s = String(text || '').trim();
  if (!s) return { mb: 0, err: '不能空着' };
  const m = s.match(/^(\d+(?:\.\d+)?)\s*([A-Za-z]{0,2})$/);
  if (!m) return { mb: 0, err: '只认数字 + 单位，例如 6G / 6144 / 5120M' };
  const n = parseFloat(m[1]);
  const u = (m[2] || '').toLowerCase();
  const f = { '': 1, b: 1 / 1048576, k: 1 / 1024, kb: 1 / 1024, m: 1, mb: 1,
              g: 1024, gb: 1024, t: 1048576, tb: 1048576 }[u];
  if (f === undefined) return { mb: 0, err: `不认识的单位「${m[2]}」，用 G / M / T` };
  return { mb: Math.round(n * f), err: '' };
}

function wizCheck() {
  const phys = Number((S.sys || {}).mem_total_mb) || 0;
  let ok = true;

  const memEl = $('#w-mem'), liveMem = $('#w-live-mem');
  if (memEl && liveMem) {
    const r = parseMem(memEl.value);
    if (r.err) { liveMem.className = 'live bad'; liveMem.textContent = '✗ ' + r.err; ok = false; }
    else if (r.mb < 512) { liveMem.className = 'live bad'; liveMem.textContent = `✗ 只有 ${r.mb} MB，JVM 起不来（最少 512 MB）`; ok = false; }
    else {
      // 平台不同，能填多少差很多：
      //   Windows：驱动 + 内核态 + 桌面占用大，超过物理内存 80% 基本就是等 OOM
      //   Linux：页缓存是可回收的，把物理内存几乎全给 JVM 是常规做法，
      //          只有真占满时才会被 OOM killer 挑中，所以这里只警告不拦
      // 用户要求：堆内存不做任何上限拦截，填多少都放行。
      // 只提示"是不是写得有点大/有点小"，不挡下一步；真起不来由启动失败诊断去解释。
      const isWin = !!(S.sys && S.sys.is_windows);
      const gb = (r.mb / 1024).toFixed(1);
      if (phys && r.mb > phys) {
        liveMem.className = 'live';
        liveMem.textContent = `✓ ${r.mb} MB（${gb} GB）已放行；比本机物理内存（${phys} MB）还大，真用满会被系统杀掉`;
      } else if (r.mb < 512) {
        liveMem.className = 'live';
        liveMem.textContent = `✓ ${r.mb} MB 已放行；低于 512 MB 大多数整合包起不来`;
      } else {
        liveMem.className = 'live ok';
        liveMem.textContent = `✓ 等于 ${gb} GB`;
      }
    }
  }

  const portEl = $('#w-port'), livePort = $('#w-live-port');
  if (portEl && livePort) {
    const p = Number(portEl.value);
    const clash = (S.list || []).some((x) => Number(x.port) === p && x.name !== S.name);
    if (!Number.isInteger(p) || p < 1 || p > 65535) { livePort.className = 'live bad'; livePort.textContent = '✗ 端口是 1–65535 的整数'; ok = false; }
    else if (p < 1024) { livePort.className = 'live bad'; livePort.textContent = '✗ 1024 以下是系统保留端口'; ok = false; }
    else if (clash) { livePort.className = 'live bad'; livePort.textContent = '✗ 已经有服务器在用这个端口'; ok = false; }
    else { livePort.className = 'live ok'; livePort.textContent = '✓ 可以用'; }
  }

  const nameEl = $('#w-name'), liveName = $('#w-live-name');
  if (nameEl && liveName) {
    const n = nameEl.value.trim();
    const exists = (S.list || []).some((x) => x.name === n);
    if (!n) { liveName.className = 'live bad'; liveName.textContent = '✗ 起个名字'; ok = false; }
    else if (!/^[A-Za-z0-9._-]+$/.test(n)) { liveName.className = 'live bad'; liveName.textContent = '✗ 只能用字母数字和 . _ -'; ok = false; }
    else if (exists) { liveName.className = 'live bad'; liveName.textContent = '✗ 这个名字已经有了'; ok = false; }
    else { liveName.className = 'live ok'; liveName.textContent = '✓ ' + n; }
  }

  const mcEl = $('#w-mc'), liveMc = $('#w-live-mc');
  if (mcEl && liveMc) {
    const v = mcEl.value.trim();
    if (!/^\d+\.\d+(\.\d+)?$/.test(v)) { liveMc.className = 'live bad'; liveMc.textContent = '✗ 写成 1.21.1 这样'; ok = false; }
    else { liveMc.className = 'live ok'; liveMc.textContent = '✓ ' + v; }
  }

  const next = $('#w-next');
  if (next) next.disabled = !ok;
  return ok;
}

/* ---------- 第二步：整合包 ---------- */
function wizStep2Pack() {
  openModal(`${wizHead(2, '装整合包', '搜索并选中整合包；版本与加载器自动匹配，仅需确认内存与端口。')}
    <div class="field" style="margin-bottom:12px"><label>搜索整合包</label>
      <div style="display:flex;gap:8px">
        <input id="w-q" placeholder="关键词，例如 optimize / cobblemon / skyblock" onkeydown="if(event.key==='Enter'){event.preventDefault();wizSearch()}">
        <button class="btn primary" onclick="wizSearch()">搜索</button>
      </div>
      <div class="tip">仅列出支持服务端的整合包，默认按下载量排序。</div>
    </div>
    <div id="w-packs" class="packs" style="max-height:270px;overflow:auto"></div>
    <div id="w-form"></div>
    <div class="foot" style="justify-content:space-between">
      <button class="btn ghost" onclick="WIZ.step=1;wizPaint()">← 换一种建法</button>
      <span><button class="btn ghost" onclick="closeModal()">取消</button>
      <button class="btn primary" id="w-next" onclick="wizToConfirm()" disabled>下一步</button></span>
    </div>`);
  wizSearch();
}

async function wizSearch() {
  const box = $('#w-packs');
  if (!box) return;
  box.innerHTML = '<div class="empty"><span class="spin"></span> 搜索中…</div>';
  const q = ($('#w-q') || {}).value || '';
  try {
    const r = await api('/search?' + new URLSearchParams({ q, limit: '12', server_only: '1' }).toString());
    if (!r.packs.length) { box.innerHTML = '<div class="empty">没找到，换个词</div>'; return; }
    box.innerHTML = r.packs.map((k) => `
      <div class="pack" onclick="wizChoose(&quot;${esc(k.slug)}&quot;)">
        ${k.icon_url ? `<img src="${esc(k.icon_url)}" loading="lazy" onerror="this.style.visibility='hidden'">` : '<span class="pack-ph">MC</span>'}
        <div class="info">
          <div class="t">${esc(k.title)}</div>
          <div class="m"><span>↓ ${hcount(k.downloads)}</span><span>${esc((k.loaders || []).join(' ') || '—')}</span></div>
          <div class="d">${esc(k.description || '')}</div>
        </div>
      </div>`).join('');
  } catch (e) { box.innerHTML = '<div class="empty">' + esc(e.message) + '</div>'; }
}

async function wizChoose(slug) {
  const box = $('#w-packs');
  if (box) box.innerHTML = '<div class="empty"><span class="spin"></span> 读取版本…</div>';
  try {
    const r = await api('/projects/' + encodeURIComponent(slug));
    WIZ.slug = slug; WIZ.title = r.title; WIZ.vers = r.versions || [];
    if (box) box.innerHTML = `<div class="tip">已选 <b>${esc(r.title)}</b>　<a href="javascript:void 0" onclick="wizSearch()">换一个</a></div>`;
    const opts = WIZ.vers.map((v, n) => `<option value="${esc(v.id)}">${esc(v.version_number)} · MC ${esc((v.game_versions || []).slice(-1)[0] || '?')}${n === 0 ? '（最新）' : ''}</option>`).join('');
    WIZ.name = r.slug;
    $('#w-form').innerHTML = `<div class="form" style="margin-top:12px">
        <div class="field wide"><label>版本</label>
          <select id="w-ver">${opts || '<option value="">这个包没有可用版本</option>'}</select>
          <div class="tip">${r.server_ok ? '✓ 这个包服务端能装' : '⚠ Modrinth 标注仅客户端，可能开不起来'}；默认最新版，带 release 的比 beta 稳。</div></div>
        ${wizNameField(WIZ.name)}
        ${wizMemField('堆内存')}
        ${wizPortField()}
      </div>`;
    wizCheck();
  } catch (e) {
    if (box) box.innerHTML = '<div class="empty">' + esc(e.message) + '</div>';
  }
}

/* ---------- 第二步：纯净端 ---------- */
function wizStep2Clean() {
  openModal(`${wizHead(2, '开纯净服务端', '原版内容 + 插件。先选类型和版本，后面两格是内存和端口。')}
    <div class="form">
      <div class="field"><label>服务端类型</label>
        <select id="w-kind">
          <option value="paper">Paper（推荐）</option>
          <option value="purpur">Purpur（Paper 增强）</option>
          <option value="vanilla">原版 Vanilla</option>
        </select>
        <div class="tip">Paper 有插件生态和 /tps；Purpur 玩法开关更多；Vanilla 最干净但没插件。</div></div>
      <div class="field"><label>MC 版本 <span class="unit">像 1.21.1</span></label>
        <input id="w-mc" list="w-mclist" value="1.21.1" oninput="wizCheck()" placeholder="1.21.1">
        <datalist id="w-mclist">
          <option>1.21.11</option><option>1.21.10</option><option>1.21.9</option><option>1.21.8</option>
          <option>1.21.4</option><option>1.21.1</option><option>1.20.6</option><option>1.20.1</option>
        </datalist>
        <div class="tip">必须和客户端完全一致：<b>1.21.1 和 1.21.11 是两个版本</b>，差一个小版本就连不上。</div>
        <div class="live" id="w-live-mc"></div></div>
      ${wizNameField('paper-server')}
      ${wizMemField('堆内存')}
      ${wizPortField()}
    </div>
    <div class="foot" style="justify-content:space-between">
      <button class="btn ghost" onclick="WIZ.step=1;wizPaint()">← 换一种建法</button>
      <span><button class="btn ghost" onclick="closeModal()">取消</button>
      <button class="btn primary" id="w-next" onclick="wizToConfirm()">下一步</button></span>
    </div>`);
  wizCheck();
}

/* ---------- 第三步：确认 ---------- */
function wizToConfirm() {
  if (!wizCheck() && WIZ.way !== 'clean') { toast('还有格子没填对', 'bad'); return; }
  WIZ.mem = ($('#w-mem') || {}).value || WIZ.mem;
  WIZ.port = Number(($('#w-port') || {}).value || WIZ.port);
  WIZ.name = (($('#w-name') || {}).value || '').trim() || WIZ.name;
  WIZ.ver = ($('#w-ver') || {}).value || '';
  WIZ.mc = (($('#w-mc') || {}).value || '').trim();
  WIZ.kind = ($('#w-kind') || {}).value || 'paper';
  WIZ.step = 3;
  wizPaint();
}

function wizStep3() {
  const mem = parseMem(WIZ.mem);
  const rows = WIZ.way === 'clean'
    ? [['建法', '纯净服务端'], ['类型', WIZ.kind], ['MC 版本', WIZ.mc],
       ['实例名', WIZ.name], ['堆内存', `${WIZ.mem}（${(mem.mb / 1024).toFixed(1)} GB）`], ['端口', String(WIZ.port)]]
    : [['建法', '整合包'], ['整合包', WIZ.title || WIZ.slug],
       ['版本', ((WIZ.vers.find((v) => v.id === WIZ.ver) || {}).version_number) || '最新'],
       ['实例名', WIZ.name], ['堆内存', `${WIZ.mem}（${(mem.mb / 1024).toFixed(1)} GB）`], ['端口', String(WIZ.port)]];
  openModal(`${wizHead(3, '确认', '看一眼再开始。装完会出现在左边的服务器列表里，点「启动」就开服。')}
    <div class="card" style="padding:14px 16px"><div class="sum">
      ${rows.map(([k, v]) => `<div class="sr"><span style="color:var(--dim2)">${esc(k)}</span><b>${esc(v)}</b></div>`).join('')}
    </div></div>
    <div class="tip" style="margin-top:10px">安装是后台任务，进度在「任务」页；下载走国内镜像，整合包一般 1–3 分钟。装完第一次启动要生成世界，也慢。</div>
    <div class="foot" style="justify-content:space-between">
      <button class="btn ghost" onclick="WIZ.step=2;wizPaint()">← 上一步</button>
      <span><button class="btn ghost" onclick="closeModal()">取消</button>
      <button class="btn primary" onclick="wizSubmit()">开始安装</button></span>
    </div>`);
}

async function wizSubmit() {
  const body = { name: WIZ.name, memory: WIZ.mem, port: WIZ.port };
  const url = WIZ.way === 'clean' ? '/server' : '/install';
  if (WIZ.way === 'clean') { body.kind = WIZ.kind; body.mc = WIZ.mc; }
  else { body.slug = WIZ.slug; body.version = WIZ.ver || undefined; }
  closeModal();
  toast('开始安装，进度看「任务」标签', 'ok');
  try {
    const r = await api(url, { method: 'POST', body });
    S.tab = 'tasks'; renderTop(); render();
    pollTask(r.task_id);
  } catch (e) { toast(e.message, 'bad'); }
}

/* 兼容旧入口：别处还有 openVanilla() 的调用点 */
function openVanilla() { WIZ.way = 'clean'; WIZ.step = 2; WIZ.mem = '4G'; WIZ.port = nextPort(); wizPaint(); }

/* ------------------------------------------------------------ 托管 */
/* 这一页回答三个问题：现在有没有人在替我看着服务器、规则设成什么样、备份在哪。
   策略表单是"改完点保存才生效"，跟设置页一样，不玩即时保存那套（误触代价太大）。 */
async function loadHost() {
  try {
    const [h, p] = await Promise.all([
      api('/host'),
      api('/instances/' + encodeURIComponent(S.name) + '/policy'),
    ]);
    S.host = h; S.policy = p;
    if (S.tab === 'host') renderHost();
  } catch (e) {
    if (S.tab === 'host') $('#body').innerHTML = `<div class="empty">读取托管状态失败：${esc(e.message)}</div>`;
  }
}

function renderHost() {
  if (!onTab('host')) return;
  const box = $('#body');
  if (!box) return;
  const h = S.host || { alive: false, instances: [], events: [] };
  const p = (S.policy && S.policy.policy) || {};
  const mine = (h.instances || []).find(x => x.name === S.name) || {};
  const on = k => (p[k] === true ? 'checked' : '');
  const num = (k, v) => `<input id="pl_${k}" type="number" value="${esc(v === undefined ? '' : v)}">`;

  let html = `
    <div class="grid" style="grid-template-columns:1fr 1.4fr;margin-bottom:14px">
      <div class="card">
        <h3>托管状态</h3>
        <div class="kv">
          <b>守护进程</b><span class="pill ${h.alive ? 'on' : 'off'}" style="justify-self:start">${h.alive ? '在跑' : '没跑'}</span>
          <b>已运行</b><span>${h.uptime_s ? hdur(h.uptime_s) : '—'}</span>
          <b>巡检间隔</b><span>${h.tick_s ? h.tick_s + ' 秒' : '—'}</span>
          <b>本机下次重启</b><span>${mine.next_restart ? hts(mine.next_restart) : '不重启'}</span>
          <b>本机下次备份</b><span>${mine.next_backup ? hts(mine.next_backup) : '不备份'}</span>
        </div>
        ${h.alive ? '' : `<div class="tip" style="margin-top:8px">没在跑：崩溃不会自动重启、定时备份也不会执行。
          面板正常启动时会自动带上守护进程；如果是 <span class="mono">--headless</span> 部署，用
          <span class="mono">mcauto host run</span> 或计划任务拉起来。</div>`}
        <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">
          <button class="btn sm" onclick="backupNow()">立即备份本机</button>
          <button class="btn sm ghost" onclick="loadHost()">刷新</button>
        </div>
      </div>
      <div class="card">
        <h3>备份 <span class="hint">存在实例目录下的 backups\，不进归档包</span></h3>
        <div id="bklist"><div class="empty">读取中…</div></div>
      </div>
    </div>

    <div class="card" style="margin-bottom:14px">
      <h3>本机托管策略 <span class="hint">跟着实例走，换机器拷目录一起带走</span></h3>
      <div class="form">
        <div class="field"><label>开机/守护启动时自动启动</label>
          <label class="switch"><input id="pl_auto_start" type="checkbox" ${on('auto_start')}>
          <span style="color:var(--dim2);font-size:12px">开</span></label>
          <div class="tip">服务器重启后自动恢复</div></div>
        <div class="field"><label>崩溃后自动重启</label>
          <label class="switch"><input id="pl_auto_restart" type="checkbox" ${on('auto_restart')}>
          <span style="color:var(--dim2);font-size:12px">开</span></label>
          <div class="tip">仅处理非正常退出；手动停止的实例不会被拉起</div></div>
        <div class="field"><label>重启等待（秒）</label>${num('restart_delay', p.restart_delay)}
          <div class="tip">进程退干净再起，避免世界锁冲突</div></div>
        <div class="field"><label>每小时最多重启</label>${num('restart_burst', p.restart_burst)}
          <div class="tip">防"起来就崩"的循环把 CPU 打满</div></div>
        <div class="field wide"><label>定时重启（24 小时制，逗号分隔）</label>
          <input id="pl_restart_at" type="text" value="${esc((p.restart_at || []).join(', '))}"
                 placeholder="04:00, 16:00">
          <div class="tip">重启前会倒计时公告；留空为不重启</div></div>
        <div class="field"><label>提前多久公告（秒）</label>${num('restart_announce', p.restart_announce)}</div>
        <div class="field"><label>内存超限自动重启（MB，0=关）</label>${num('mem_limit_mb', p.mem_limit_mb)}
          <div class="tip">整合包内存泄漏时兜底，建议留在关闭</div></div>
        <div class="field"><label>自动备份</label>
          <label class="switch"><input id="pl_backup" type="checkbox" ${on('backup')}>
          <span style="color:var(--dim2);font-size:12px">开</span></label></div>
        <div class="field"><label>每几小时备份一次</label>${num('backup_every_hours', p.backup_every_hours)}</div>
        <div class="field"><label>保留几份</label>${num('backup_keep', p.backup_keep)}
          <div class="tip">超出按时间删最旧的</div></div>
        <div class="field"><label>运行中也备份（热备）</label>
          <label class="switch"><input id="pl_backup_while_running" type="checkbox" ${on('backup_while_running')}>
          <span style="color:var(--dim2);font-size:12px">开</span></label>
          <div class="tip">会执行 save-off/save-all flush，备份完再 save-on</div></div>
        <div class="field wide"><label>定时命令</label>
          <textarea id="pl_crons" rows="3" spellcheck="false"
            placeholder="08:30 = say 早上好&#10;20:00 = weather clear">${esc((p.crons || []).map(c => c.at + ' = ' + c.cmd).join('\n'))}</textarea>
          <div class="tip">每行「时间 = 命令」，只支持每天一次</div></div>
      </div>
      <div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap;align-items:center">
        <button class="btn primary" onclick="savePolicy()">保存策略</button>
        <button class="btn sm" onclick="presetPolicy('basic')">基础</button>
        <button class="btn sm" onclick="presetPolicy('standard')">标准</button>
        <button class="btn sm" onclick="presetPolicy('aggressive')">激进</button>
        <span style="color:var(--dim2);font-size:12px">保存后守护进程下一轮巡检就按新规则走</span>
      </div>
    </div>

    <div class="card">
      <h3>托管日志 <span class="hint">最近 80 条</span></h3>
      <div class="term" style="max-height:220px;padding:10px 12px;font-size:12px;overflow:auto">${
        (h.events || []).length
          ? h.events.map(e => `<div style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;line-height:1.85">
              <span style="color:var(--dim2)">${esc(hts(e.at))}</span>
              <span style="color:var(--acc2)">${esc(e.name || '-')}</span>
              <span style="color:var(--dim2)">[${esc(e.kind)}]</span> ${esc(e.text)}</div>`).join('')
          : '<div class="empty">还没有事件。</div>'}</div>
    </div>`;
  box.innerHTML = html;
  loadBackups();
}

async function loadBackups() {
  const box = $('#bklist');
  if (!box) return;
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/backups');
    S.backups = r.backups || [];
    if (!S.backups.length) {
      box.innerHTML = '<div class="empty">还没有备份。点「立即备份」或等自动备份。</div>';
      return;
    }
    box.innerHTML = `
      <div class="tip" style="margin-bottom:6px">共 ${r.count} 份，占 ${hbytes(r.bytes / 1048576)}</div>
      <table class="tbl"><thead><tr><th>时间</th><th>大小</th><th>说明</th><th></th></tr></thead><tbody>
      ${S.backups.map(b => `<tr>
        <td class="mono">${esc(hts(b.mtime) || b.name)}</td>
        <td>${hbytes(b.size / 1048576)}</td>
        <td>${esc(b.reason || '')}</td>
        <td style="text-align:right;white-space:nowrap">
          <button class="btn sm ghost" onclick="restoreBackup('${esc(b.name)}')">还原</button>
          <button class="btn sm ghost" onclick="deleteBackup('${esc(b.name)}')">删</button>
        </td></tr>`).join('')}
      </tbody></table>`;
  } catch (e) {
    box.innerHTML = `<div class="empty">读取失败：${esc(e.message)}</div>`;
  }
}

function policyForm() {
  const val = id => { const el = $(id); return el ? el.value : ''; };
  const chk = id => { const el = $(id); return !!(el && el.checked); };
  const crons = val('#pl_crons').split('\n').map(s => s.trim()).filter(Boolean).map(line => {
    const i = line.indexOf('=');
    return i < 0 ? null : { at: line.slice(0, i).trim(), cmd: line.slice(i + 1).trim() };
  }).filter(Boolean);
  return {
    auto_start: chk('#pl_auto_start'),
    auto_restart: chk('#pl_auto_restart'),
    restart_delay: Number(val('#pl_restart_delay') || 15),
    restart_burst: Number(val('#pl_restart_burst') || 3),
    restart_at: val('#pl_restart_at').split(/[,，]/).map(s => s.trim()).filter(Boolean),
    restart_announce: Number(val('#pl_restart_announce') || 0),
    mem_limit_mb: Number(val('#pl_mem_limit_mb') || 0),
    backup: chk('#pl_backup'),
    backup_every_hours: Number(val('#pl_backup_every_hours') || 0),
    backup_keep: Number(val('#pl_backup_keep') || 1),
    backup_while_running: chk('#pl_backup_while_running'),
    crons,
  };
}

async function savePolicy() {
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/policy',
      { method: 'PUT', body: { policy: policyForm() } });
    S.policy = r;
    toast('策略已保存', 'ok');
    renderHost();
  } catch (e) { toast('保存失败: ' + e.message, 'bad'); }
}

/* 三个预设只动"重启/备份"这几项，其余保持用户当前的选择 */
const POLICY_PRESETS = {
  basic:      { auto_start: true, auto_restart: true, backup: true, backup_every_hours: 12, backup_keep: 7,
                restart_at: [], restart_announce: 120 },
  standard:   { auto_start: true, auto_restart: true, backup: true, backup_every_hours: 6, backup_keep: 14,
                restart_at: ['04:00'], restart_announce: 300 },
  aggressive: { auto_start: true, auto_restart: true, backup: true, backup_every_hours: 3, backup_keep: 24,
                restart_at: ['04:00', '16:00'], restart_announce: 600, restart_burst: 5 },
};

function presetPolicy(kind) {
  const p = POLICY_PRESETS[kind] || {};
  const set = (id, v) => { const el = $(id); if (el) el.value = v; };
  const cb = (id, v) => { const el = $(id); if (el) el.checked = !!v; };
  ['auto_start', 'auto_restart', 'backup', 'backup_while_running'].forEach(k => {
    if (k in p) cb('#pl_' + k, p[k]);
  });
  ['backup_every_hours', 'backup_keep', 'restart_announce', 'restart_burst'].forEach(k => {
    if (k in p) set('#pl_' + k, p[k]);
  });
  if ('restart_at' in p) set('#pl_restart_at', (p.restart_at || []).join(', '));
  toast('已填入「' + ({ basic: '基础', standard: '标准', aggressive: '激进' }[kind]) + '」预设，确认后点保存', 'ok');
}

async function backupNow() {
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/backups', { method: 'POST' });
    toast('备份已开始，完成后会提示');
    pollTask(r.task_id);
  } catch (e) { toast('备份失败: ' + e.message, 'bad'); }
}

async function restoreBackup(file) {
  if (!confirm('把当前存档换成这份备份？\n\n' + file + '\n\n当前世界的改动会丢失（还原前会自动再备一份当保险）。')) return;
  try {
    await api('/instances/' + encodeURIComponent(S.name) + '/backups/restore',
      { method: 'POST', body: { file } });
    toast('已还原：' + file, 'ok');
    loadBackups(); loadHost();
  } catch (e) { toast('还原失败: ' + e.message, 'bad'); }
}

async function deleteBackup(file) {
  if (!confirm('删除这份备份？\n\n' + file)) return;
  try {
    await api('/instances/' + encodeURIComponent(S.name) + '/backups/' + encodeURIComponent(file),
      { method: 'DELETE' });
    toast('已删除', 'ok');
    loadBackups();
  } catch (e) { toast('删除失败: ' + e.message, 'bad'); }
}

/* ------------------------------------------------------------ 任务 */
/* ------------------------------------------------------------ 整合包 / 模组 */
async function loadPack(refresh) {
  if (!S.name) return;
  try {
    S.pack = await api('/instances/' + encodeURIComponent(S.name) + '/pack?refresh=' + (refresh ? 1 : 0));
  } catch (e) { S.pack = null; }
  renderPack(true);
}

async function loadMods(refresh) {
  if (!S.name) return;
  const box = $('#modsbox');
  if (box && !S.mods) box.innerHTML = '<div class="empty">正在读 mods/ 目录…第一次要给每个 jar 算哈希，180 MB 大约 3 秒</div>';
  try {
    S.mods = await api('/instances/' + encodeURIComponent(S.name) + '/mods?refresh=' + (refresh ? 1 : 0));
  } catch (e) {
    toast('模组列表读取失败: ' + e.message, 'bad');
    S.mods = null;
  }
  renderMods(true);
  renderPack(true);
}

function renderPack(keep) {
  if (!onTab('pack')) return;
  if ($('#packhero') && keep) { paintPack(); return; }
  $('#body').innerHTML = `
    <div id="packhero"></div>
    <div class="card" style="margin-top:12px">
      <h3>模组清单 <span class="hint" id="modhint"></span></h3>
      <div style="display:flex;gap:8px;margin-bottom:10px;flex-wrap:wrap">
        <input id="mq" placeholder="搜名字 / 简介 / 文件名" oninput="filterMods()"
               style="flex:1;min-width:180px;background:#0b0f16;border:1px solid var(--line2);border-radius:9px;padding:8px 11px;outline:none">
        <select id="mf" onchange="filterMods()"
                style="background:#0b0f16;border:1px solid var(--line2);border-radius:9px;padding:8px 10px;outline:none">
          <option value="all">全部</option><option value="on">只启用</option><option value="off">只禁用</option>
        </select>
        <button class="btn sm" onclick="loadMods(true)" title="重新算哈希并查询 Modrinth">刷新</button>
      </div>
      <div class="mods" id="modsbox"><div class="empty">读取中…</div></div>
    </div>`;
  paintPack();
  renderMods();
}

function paintPack() {
  const box = $('#packhero');
  if (!box) return;
  const p = S.pack;
  const mods = S.mods || {};
  if (!p) { box.innerHTML = '<div class="card"><h3>整合包</h3><div class="empty">读取中…</div></div>'; return; }
  const chips = [
    `<span class="tag acc">${esc((p.loader || '') + ' ' + (p.loader_version || ''))}</span>`,
    `<span class="tag">MC ${esc(p.minecraft || '')}</span>`,
    p.installed_version ? `<span class="tag">已装 ${esc(p.installed_version)}</span>` : '',
    p.update_available ? `<span class="tag gold">可更新到 ${esc(p.latest_version)}</span>` : '',
    p.online === false && p.slug ? '<span class="tag no">离线：只能看本地信息</span>' : '',
    ...(p.categories || []).slice(0, 4).map(c => `<span class="tag">${esc(c)}</span>`),
  ].filter(Boolean).join('');
  const icon = p.icon_url
    ? `<img class="icon" src="${esc(p.icon_url)}" alt="" onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'icon-ph',textContent:'MC'}))">`
    : `<div class="icon-ph">MC</div>`;
  box.innerHTML = `
    <div class="hero">
      ${icon}
      <div class="h-main">
        <h2 class="h-title">${esc(p.name || S.name)}
          ${p.update_available ? '<span class="tag gold">有新版本</span>' : ''}</h2>
        <div class="chips">${chips}</div>
        <div class="h-desc">${esc(p.description || '（这个整合包没有简介，或者面板没连上 Modrinth）')}</div>
        <div class="h-acts">
          ${p.url ? `<a class="btn sm" href="${esc(p.url)}" target="_blank" rel="noopener">打开 Modrinth 主页 ↗</a>` : ''}
          <button class="btn sm" onclick="loadPack(true);loadMods(true)">刷新信息</button>
          ${p.update_available
            ? `<button class="btn sm primary" onclick="updatePack()">更新到 ${esc(p.latest_version)}</button>`
            : ''}
        </div>
        <div class="h-stats">
          <div>下载量<b>${hcount(p.downloads || 0)}</b></div>
          <div>关注<b>${hcount(p.follows || 0)}</b></div>
          <div>可用版本<b>${p.versions || '—'}</b></div>
          <div>模组<b>${mods.count == null ? '—' : mods.count}</b></div>
          <div>mods 体积<b>${mods.total_bytes == null ? '—' : hbytes(mods.total_bytes / 1048576)}</b></div>
          <div>目录<b class="mono" style="font-size:12px">${esc(S.info.path || '')}</b></div>
        </div>
      </div>
    </div>`;
}

function renderMods(keepScroll) {
  const box = $('#modsbox');
  if (!box) return;
  const m = S.mods;
  if (!m) { box.innerHTML = '<div class="empty">读取失败</div>'; return; }
  if (!m.count) {
    box.innerHTML = '<div class="empty">mods/ 目录是空的。整合包加载器可能把模组放在别处，或者这是纯净服务端。</div>';
    if ($('#modhint')) $('#modhint').textContent = '';
    return;
  }
  if ($('#modhint')) {
    $('#modhint').textContent = `${m.count} 个 · ${m.linked} 个有 Modrinth 主页 · ${hbytes(m.total_bytes / 1048576)}`;
  }
  box.innerHTML = m.mods.map(mod => {
    const p = mod.project || {};
    const icon = p.icon_url
      ? `<img src="${esc(p.icon_url)}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">`
      : `<div class="icon-ph">${esc((mod.name || '?').slice(0, 2).toUpperCase())}</div>`;
    const desc = p.description || mod.description || '（无简介）';
    return `<div class="mod ${mod.enabled ? '' : 'off'}" data-k="${esc((mod.name + ' ' + mod.file + ' ' + desc).toLowerCase())}" data-on="${mod.enabled ? 1 : 0}">
      ${icon}
      <div class="m-main">
        <div class="m-top">
          <span class="m-nm" title="${esc(mod.file)}">${esc(p.title || mod.name)}</span>
          <span class="m-ver">${esc(mod.version || '')}</span>
        </div>
        <div class="m-desc">${esc(desc)}</div>
        <div class="m-foot">
          ${p.url ? `<a href="${esc(p.url)}" target="_blank" rel="noopener">主页 ↗</a>` : '<span>无主页</span>'}
          <span>· ${hbytes(mod.size / 1048576)}</span>
          ${(mod.authors || []).length ? `<span>· ${esc(mod.authors.join(', '))}</span>` : ''}
          <span class="sp"></span>
          <button class="btn xs" onclick="toggleMod('${esc(mod.file)}')">${mod.enabled ? '停用' : '启用'}</button>
        </div>
      </div>
    </div>`;
  }).join('');
  filterMods();
  if (!keepScroll) box.scrollTop = 0;
}

function filterMods() {
  const box = $('#modsbox');
  if (!box) return;
  const q = ($('#mq') && $('#mq').value || '').trim().toLowerCase();
  const mode = ($('#mf') && $('#mf').value) || 'all';
  let shown = 0;
  $$('.mod', box).forEach(el => {
    const okQ = !q || el.dataset.k.includes(q);
    const okM = mode === 'all' || (mode === 'on' ? el.dataset.on === '1' : el.dataset.on === '0');
    const show = okQ && okM;
    el.classList.toggle('hidden', !show);
    if (show) shown++;
  });
  if ($('#modhint') && S.mods) {
    $('#modhint').textContent = `${shown} / ${S.mods.count} 个 · ${S.mods.linked} 个有 Modrinth 主页`;
  }
}

async function toggleMod(file) {
  if (!S.info || S.info.running) { toast('先停止服务器再改模组', 'bad'); return; }
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/mods/toggle', { method: 'POST', body: { file } });
    toast(r.enabled ? '已启用 ' + file : '已停用 ' + file, 'ok');
    await loadMods();
  } catch (e) { toast(e.message, 'bad'); }
}

async function updatePack() {
  if (!S.pack || !S.pack.slug) return;
  if (S.info.running) { toast('先停止服务器再更新整合包', 'bad'); return; }
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/update',
      { method: 'POST', body: { version: S.pack.latest_version || '' } });
    toast('已开始更新，去「任务」页看进度', 'ok');
    switchTab('tasks');
  } catch (e) { toast(e.message, 'bad'); }
}

/* ------------------------------------------------------------ 工具 */
async function loadTools() {
  if (!S.name) return;
  const box = $('#toolsbox');
  if (box && !S.tools) box.innerHTML = '<div class="empty">正在统计目录…</div>';
  try {
    S.tools = await api('/instances/' + encodeURIComponent(S.name) + '/tools');
  } catch (e) {
    toast('工具数据读取失败: ' + e.message, 'bad');
    S.tools = null;
  }
  renderTools(true);
}

function renderTools(keep) {
  if (!onTab('tools')) return;
  if ($('#toolsbox') && keep) { paintTools(); return; }
  $('#body').innerHTML = `
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:12px">
      <button class="btn sm" onclick="loadTools()">重新统计</button>
      <span class="muted" id="toolsat"></span>
    </div>
    <div id="toolsbox"><div class="empty">读取中…</div></div>
    <div class="card perf reveal" style="margin-top:14px">
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:8px">
        <h3 style="margin:0">实时负载</h3>
        <span class="muted">最近两分钟 · 紫=CPU（左轴 %） 青=进程内存（右轴 MB）</span>
        <span style="flex:1"></span>
        <button class="btn ghost xs" onclick="setLite(S.lite ? 0 : 1)">详细 / 简略</button>
      </div>
      <div class="legend"><span><i style="background:#a78bfa"></i>CPU 占用</span><span><i style="background:#22d3ee"></i>进程内存</span></div>
      <canvas id="perfcv"></canvas>
    </div>
    <div class="card reveal" style="margin-top:14px" id="memcard"><div class="empty">正在读 JVM 的内存账本…</div></div>
    <div class="card reveal" style="margin-top:14px" id="ballooncard" hidden></div>
    <div class="card reveal" style="margin-top:14px" id="benchcard"><div class="empty">正在读跑分记录…</div></div>
    <div class="card reveal" style="margin-top:14px" id="auditcard"><div class="empty">正在扫最近一次启动的日志…</div></div>
    <div class="card reveal" style="margin-top:14px" id="gbcard"><div class="empty">正在读 Geekbench 记录…</div></div>`;
  paintTools();
  setTimeout(drawPerf, 40);
  loadMemory();
  loadBalloon();
  loadBench();
  loadAudit();
  loadGb();
}

/* ------------------------------------------------------------ 启动审计 */
/* 服务器"起来但满屏 WARN"是最常见的情况，崩溃检测抓不到。这里扫最近一次启动的
   日志，把认得出的毛病连同解决办法一次列全（和客户端工具页的「启动审计」同一份数据）。 */
async function loadAudit() {
  const card = $('#auditcard');
  if (!card || !S.name) return;
  try {
    S.audit = await api('/instances/' + encodeURIComponent(S.name) + '/startup-audit?tail=400');
  } catch (e) {
    card.innerHTML = `<div class="empty">读不到启动日志：${esc(e.message)}</div>`;
    return;
  }
  paintAudit();
}

function paintAudit() {
  const card = $('#auditcard');
  if (!card) return;
  const a = S.audit || {};
  const items = a.items || [];
  const head = '<div style="display:flex;align-items:center;gap:10px;margin-bottom:8px">'
    + '<h3 style="margin:0">启动审计 <span class="hint">扫最近一次启动的 ' + (a.lines || 0) + ' 行日志</span></h3>'
    + '<span style="flex:1"></span>'
    + '<button class="btn xs ghost" onclick="loadAudit()">重扫</button></div>';
  if (!items.length) {
    card.innerHTML = head + '<div class="muted">没在日志里认出毛病。真出问题就翻下面的日志，或者在控制台搜关键字。</div>';
    return;
  }
  const tone = { error: 'bad', warn: '' };
  card.innerHTML = head + items.map((it) => `
    <div style="padding:8px 0;border-bottom:1px solid var(--line)">
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <span class="tag ${tone[it.level] || ''}">${it.level === 'error' ? '错误' : '警告'}</span>
        <b>${esc(it.title)}</b>
      </div>
      ${it.why ? `<div class="muted" style="margin-top:4px">${esc(it.why)}</div>` : ''}
      ${(it.fixes || []).length
        ? `<div class="muted" style="margin-top:4px;font-size:11.5px">怎么办：${it.fixes.map(esc).join('；')}</div>` : ''}
      ${it.sample ? `<div class="mono" style="margin-top:5px;font-size:11px;color:var(--dim2);overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(it.sample)}">${esc(it.sample)}</div>` : ''}
    </div>`).join('');
}

/* ------------------------------------------------------------ Geekbench */
/* 跟上面那张「跑分」不是一回事：那张量的是 Minecraft 启动/存盘/刻时长，
   这张是整机 Geekbench（客户端工具页也有）。一次好几分钟，所以跑起来是异步的。 */
async function loadGb() {
  const card = $('#gbcard');
  if (!card) return;
  try {
    S.gb = await api('/geekbench');
  } catch (e) {
    card.innerHTML = `<div class="empty">读不到 Geekbench：${esc(e.message)}</div>`;
    return;
  }
  paintGb();
}

function paintGb() {
  const card = $('#gbcard');
  if (!card) return;
  const g = S.gb || {};
  const vers = g.versions || {};
  const hist = g.history || [];
  const runs = vers['6'] || vers['5'] || {};
  const head = '<div style="display:flex;align-items:center;gap:10px;margin-bottom:8px;flex-wrap:wrap">'
    + '<h3 style="margin:0">Geekbench <span class="hint">整机跑分，跟上面的「跑分」不是一回事</span></h3>'
    + `<span class="muted">${esc(g.engine || '')}</span>`
    + '<span style="flex:1"></span>'
    + '<button class="btn xs" onclick="runGb(6)">跑 GB6</button>'
    + '<button class="btn xs ghost" onclick="loadGb()">刷新</button></div>';
  const why = g.why ? `<div class="muted" style="margin-top:4px">${esc(g.why)}</div>` : '';
  const rows = hist.slice(0, 5).map((h) => `<div style="display:flex;gap:10px;padding:6px 0;border-bottom:1px solid var(--line);align-items:baseline">
      <span class="mono" style="min-width:74px">GB${esc(h.version)}</span>
      <span>单核 <b>${h.single == null ? '—' : h.single}</b></span>
      <span>多核 <b>${h.multi == null ? '—' : h.multi}</b></span>
      <span class="muted" style="flex:1">${esc(h.host || '')}</span>
      <span class="muted">${esc(hts(h.at))}</span>
      ${h.url ? `<a class="mono" href="${esc(h.url)}" target="_blank" rel="noopener" style="font-size:11px">结果</a>` : ''}
    </div>`).join('');
  card.innerHTML = head + why + (rows || '<div class="muted">还没有跑过分。</div>')
    + `<div class="muted" style="margin-top:8px;font-size:11.5px">首次运行 GB6 将下载官方包（约 200 MB），完成后自动记录；同一台机器通常无需重复。</div>`;
}

async function runGb(version) {
  try {
    toast('Geekbench 已开始，要几分钟；跑完点「刷新」看成绩');
    await api('/geekbench/run?version=' + encodeURIComponent(version), { method: 'POST', body: {} });
  } catch (e) {
    toast(e.message, 'bad');
  }
}

function paintTools() {
  const box = $('#toolsbox');
  if (!box) return;
  const t = S.tools;
  if (!t) { box.innerHTML = '<div class="empty">读取失败</div>'; return; }
  if ($('#toolsat')) $('#toolsat').textContent = '统计于 ' + hdt(t.at) + '（本机时间）';

  const total = Math.max(1, ...t.sizes.map(s => s.bytes));
  const bars = t.sizes.length
    ? t.sizes.map(s => `<div class="bar" title="${esc(s.name)}">
        <span class="n">${esc(s.name)}</span>
        <span class="track"><i style="width:${(s.bytes / total * 100).toFixed(1)}%"></i></span>
        <span class="v">${hbytes(s.bytes / 1048576)}</span></div>`).join('')
    : '<div class="muted">目录还是空的</div>';

  const portTone = { own: 'ok', free: 'acc', busy: 'no', unknown: '' };
  const portText = { own: '本服占用', free: '空闲', busy: '被别的程序占了', unknown: '未知' };
  const ports = t.ports.length
    ? t.ports.map(p => `<span class="tag ${portTone[p.state] || ''}">${esc(p.kind)} ${p.port} · ${portText[p.state] || p.state}</span>`).join('')
    : '<span class="muted">没有端口信息</span>';

  const crashes = t.crashes.length
    ? t.crashes.map(c => `<div style="padding:7px 0;border-bottom:1px solid var(--line)">
        <div style="font-size:12.5px">${esc(c.description || '（没有 Description 行）')}</div>
        <div class="muted mono" style="font-size:11px">${esc(c.file)} · ${hbl(c.bytes)} · ${hdt(c.mtime)}</div>
      </div>`).join('')
    : '<div class="muted">没有崩溃报告，挺好。</div>';

  const players = t.players.length
    ? `<table><thead><tr><th>玩家</th><th class="right">游玩时长</th><th class="right">死亡</th><th class="right">走过</th></tr></thead><tbody>
       ${t.players.map(p => `<tr><td>${esc(p.name)}</td><td class="right mono">${hdur(p.seconds)}</td>
         <td class="right mono">${p.deaths}</td><td class="right mono">${(p.mined / 1000).toFixed(1)} km</td></tr>`).join('')}
       </tbody></table>`
    : '<div class="muted">还没有玩家统计（世界统计文件要玩一会儿才生成）</div>';

  const logs = (t.logs || []).map(l => `<span class="tag">${esc(l.file)} · ${hbl(l.bytes)}</span>`).join(' ');

  box.innerHTML = `
    <div class="grid" style="grid-template-columns:1.15fr 1fr">
      <div class="card">
        <h3>磁盘都去哪了 <span class="hint">服务器目录 ${hbytes(t.dir.bytes / 1048576)} · ${hcount(t.dir.files)} 个文件</span></h3>
        <div class="bars">${bars}</div>
        <div class="stat-mini">
          <div>磁盘可用<b>${t.disk.total ? hbytes(t.disk.free / 1048576) : '—'}</b></div>
          <div>磁盘总量<b>${t.disk.total ? hbytes(t.disk.total / 1048576) : '—'}</b></div>
          <div>备份<b>${((t.sizes.find(s => s.name === 'backups') || {}).bytes ? hbytes((t.sizes.find(s => s.name === 'backups') || {}).bytes / 1048576) : '0')}</b></div>
        </div>
      </div>
      <div class="card">
        <h3>端口 <span class="hint">同机开第二个服务器最常撞这里</span></h3>
        <div class="chips">${ports}</div>
        <h3 style="margin-top:16px">日志文件 <span class="hint">${(t.logs || []).length} 个</span></h3>
        <div class="chips">${logs || '<span class="muted">还没有日志</span>'}</div>
      </div>
      <div class="card">
        <h3>崩溃报告 <span class="hint">${t.crashes.length} 份</span></h3>
        ${crashes}
      </div>
      <div class="card">
        <h3>谁玩了多久 <span class="hint">来自 world/stats，按游玩时长排</span></h3>
        ${players}
      </div>
      <div class="card" style="grid-column:1/-1">
        <h3>日志里搜东西 <span class="hint">搜的是 latest.log 与面板控制台日志</span></h3>
        <div style="display:flex;gap:8px">
          <input id="lq" placeholder="例如 Exception、Done、Chunk、player joined"
                 onkeydown="if(event.key==='Enter')searchLogs()"
                 style="flex:1;background:#0b0f16;border:1px solid var(--line2);border-radius:9px;padding:9px 12px;outline:none">
          <button class="btn sm primary" onclick="searchLogs()">搜索</button>
        </div>
        <div id="lres" style="margin-top:10px"></div>
      </div>
    </div>`;
}

async function searchLogs() {
  const q = ($('#lq') && $('#lq').value || '').trim();
  const out = $('#lres');
  if (!out) return;
  if (!q) { out.innerHTML = ''; return; }
  out.innerHTML = '<div class="muted">搜索中…</div>';
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/logs/search?q=' +
      encodeURIComponent(q) + '&limit=200');
    if (!r.hits.length) {
      out.innerHTML = `<div class="muted">在 ${esc((r.scanned || []).join(', '))} 里没找到「${esc(q)}」</div>`;
      return;
    }
    out.innerHTML = `<div class="muted" style="margin-bottom:6px">${r.hits.length} 条命中</div>
      <div class="term" style="max-height:320px;height:auto">${r.hits.map(h =>
        `<span class="l">${esc(h.file)}:${h.line}  ${esc(h.text)}</span>`).join('')}</div>`;
  } catch (e) { out.innerHTML = `<div class="muted">${esc(e.message)}</div>`; }
}


/* ============================================================ 地图 */
async function loadWorlds() {
  if (!S.name) return;
  try {
    S.worlds = await api('/instances/' + encodeURIComponent(S.name) + '/worlds');
  } catch (e) {
    toast('世界信息读取失败: ' + e.message, 'bad');
    S.worlds = null;
  }
  renderWorlds();
}

function renderWorlds() {
  if (!onTab('worlds')) return;
  const w = S.worlds;
  const mainName = (w && w.level_name) || 'world';
  const running = w && w.running;
  $('#body').innerHTML = `
    <div class="grid" style="grid-template-columns:1.25fr 1fr">
      <div class="card reveal">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:6px">
          <h3 style="margin:0">服务端世界</h3>
          <span class="tag acc">level-name · ${esc(mainName)}</span>
          <span style="flex:1"></span>
          <button class="btn sm" onclick="loadWorlds()">重新读</button>
        </div>
        <div class="muted" style="margin-bottom:10px">导出就是打包成客户端认的存档；导入反过来。跑图之前先停服，运行中换世界会写坏区块。</div>
        <div id="wlist"><div class="empty">读取中…</div></div>
      </div>
      <div class="card reveal">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:6px">
          <h3 style="margin:0">导出过的存档包</h3>
          <span style="flex:1"></span>
          <span class="muted" id="wexpdir"></span>
        </div>
        <div class="muted" style="margin-bottom:10px">zip 丢进 <span class="mono">.minecraft/saves/</span> 就能单机打开，里面已经带好一层目录。</div>
        <div id="wexp"><div class="empty">读取中…</div></div>
      </div>
    </div>
    <div class="grid" style="grid-template-columns:1.25fr 1fr">
      <div class="card reveal">
        <h3 style="margin:0 0 8px">导入别人的存档</h3>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <input id="wfile" type="file" accept=".zip" style="max-width:280px">
          <input id="was" class="txt" placeholder="装成哪个世界名（留空=沿用）" style="flex:1;min-width:160px">
          <button class="btn primary" onclick="uploadWorld()">上传并导入</button>
        </div>
        <div class="muted" style="margin-top:8px">同名世界会先改名备份成 <span class="mono">&lt;名字&gt;.bak-时间</span>，不会直接盖掉。</div>
        <div id="wimp" style="margin-top:10px"></div>
      </div>
      <div class="card reveal">
        <h3 style="margin:0 0 8px">客户端存档在</h3>
        <div class="mono muted" style="word-break:break-all">${esc((w && w.client_saves_dir) || '这台机器上没找到 .minecraft/saves（装过官方启动器才有）')}</div>
        <div class="muted" style="margin-top:10px">服务端世界与客户端存档是同一种格式，所以这条路只做两件事：搬文件、删掉 session.lock。版本不同的档能用，但 DataVersion 高的档在老版本里会缺方块。</div>
      </div>
    </div>`;
  paintWorlds();
  revealAll();
}

function paintWorlds() {
  const w = S.worlds;
  const list = $('#wlist');
  if (!list) return;
  const exd = $('#wexpdir');
  if (exd && w) exd.textContent = w.exports_dir || '';
  if (!w) { list.innerHTML = '<div class="empty">读取失败</div>'; $('#wexp').innerHTML = '<div class="empty">读取失败</div>'; return; }

  const running = w.running;
  list.innerHTML = (w.worlds || []).length ? `<div class="wgrid">${w.worlds.map((x) => `
    <div class="wcard">
      <div class="wn">${esc(x.name)} ${x.main ? '<span class="tag acc">主世界</span>' : '<span class="tag">维度</span>'}</div>
      <div class="wm">${hbytes(x.bytes / 1048576)} · ${hcount(x.files)} 个文件
        ${x.data_version ? `· dv${x.data_version}` : ''}${x.level_name ? ` · 世界名 ${esc(x.level_name)}` : ''}</div>
      ${x.error ? `<div class="muted" style="color:var(--bad)">${esc(x.error)}</div>` : ''}
      <div class="wa">
        <button class="btn sm" onclick="exportWorld('${esc(x.name)}')">导出成客户端存档</button>
        ${x.main ? '' : `<button class="btn ghost sm" onclick="setLevelName('${esc(x.name)}')">设为 level-name</button>`}
      </div>
    </div>`).join('')}</div>`
    : '<div class="empty">还没有世界目录。服务器第一次启动才会生成。</div>';

  const exp = w.exports || [];
  $('#wexp').innerHTML = exp.length ? exp.map((e) => `
    <div style="display:flex;align-items:center;gap:8px;padding:7px 0;border-bottom:1px solid var(--line)">
      <div style="flex:1;min-width:0">
        <div class="mono" style="font-size:12px;word-break:break-all">${esc(e.file)}</div>
        <div class="muted" style="font-size:11px">${hbl(e.bytes)} · ${hdt(e.mtime)}</div>
      </div>
      <button class="btn xs" onclick="downloadExport('${esc(e.file)}')">下载</button>
      <button class="btn ghost xs" onclick="importExport('${esc(e.file)}')" ${running ? 'disabled title="先停服"' : ''}>装回服务端</button>
      <button class="btn ghost xs" onclick="deleteExport('${esc(e.file)}')">删</button>
    </div>`).join('')
    : '<div class="empty">还没有导出过。点左边的「导出成客户端存档」。</div>';
}

async function exportWorld(world) {
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/worlds/export',
      { method: 'POST', body: JSON.stringify({ world }) });
    toast('正在打包 ' + world + '…');
    pollTask(r.task_id);
    await waitTask(r.task_id);
    await loadWorlds();
  } catch (e) { toast(e.message, 'bad'); }
}

function downloadExport(file) {
  const t = TOKEN ? '?token=' + encodeURIComponent(TOKEN) : '';
  window.open('/api/instances/' + encodeURIComponent(S.name) + '/worlds/download/' + encodeURIComponent(file) + t, '_blank');
}

async function deleteExport(file) {
  if (!confirm('删掉导出包 ' + file + '？')) return;
  try {
    await api('/instances/' + encodeURIComponent(S.name) + '/worlds/export/' + encodeURIComponent(file), { method: 'DELETE' });
    toast('已删除'); await loadWorlds();
  } catch (e) { toast(e.message, 'bad'); }
}

async function importExport(file) {
  const as = prompt('装成哪个世界名？（留空=沿用包里的名字）', '') || '';
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/worlds/import',
      { method: 'POST', body: JSON.stringify({ file, as }) });
    toast('已导入 ' + r.world + '：' + hcount(r.files) + ' 个文件，' + hbytes(r.bytes / 1048576), 'ok');
    if (r.note) toast(r.note, 'warn');
    await loadWorlds();
  } catch (e) { toast(e.message, 'bad'); }
}

async function setLevelName(world) {
  if (!confirm('把主世界切到 ' + world + '？下次启动生效。')) return;
  try {
    await api('/instances/' + encodeURIComponent(S.name) + '/worlds/level-name',
      { method: 'POST', body: JSON.stringify({ world }) });
    toast('level-name 已改为 ' + world, 'ok'); await loadWorlds();
  } catch (e) { toast(e.message, 'bad'); }
}

/* 上传走裸字节：后端用 await request.body() 收，不需要 python-multipart */
async function uploadWorld() {
  const inp = $('#wfile');
  const f = inp && inp.files && inp.files[0];
  if (!f) { toast('先选一个 .zip', 'warn'); return; }
  const box = $('#wimp');
  if (box) box.innerHTML = `<div class="muted">上传中… ${hbl(f.size)}</div>`;
  const h = {};
  if (TOKEN) h['x-mcauto-token'] = TOKEN;
  try {
    const res = await fetch('/api/instances/' + encodeURIComponent(S.name) + '/worlds/upload?filename=' + encodeURIComponent(f.name),
      { method: 'POST', headers: h, body: f });
    const j = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(j.detail || res.status + ' ' + res.statusText);
    const saved = j.file || j.path || j.saved;
    const as = ($('#was') && $('#was').value.trim()) || '';
    if (!saved) throw new Error('上传成功但没拿到文件路径');
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/worlds/import',
      { method: 'POST', body: JSON.stringify({ file: saved, as }) });
    if (box) box.innerHTML = `<div class="muted" style="color:var(--ok)">已导入 ${esc(r.world)}：${hcount(r.files)} 个文件，${hbytes(r.bytes / 1048576)}${r.backup ? '（旧世界备份 ' + esc(r.backup) + '）' : ''}</div>`;
    toast('导入完成', 'ok');
    await loadWorlds();
  } catch (e) {
    if (box) box.innerHTML = `<div class="muted" style="color:var(--bad)">${esc(e.message)}</div>`;
    toast(e.message, 'bad');
  }
}

/* ============================================================ 插件 / 推荐 */
async function loadPlugins() {
  if (!S.name) return;
  try { S.plugins = await api('/instances/' + encodeURIComponent(S.name) + '/plugins'); }
  catch (e) { S.plugins = null; }
  renderPlugins();
}

async function loadRecommend() {
  if (!S.name) return;
  try { S.recommend = await api('/instances/' + encodeURIComponent(S.name) + '/recommend'); }
  catch (e) { S.recommend = null; }
  paintPlugins();
}

async function loadPluginMarket(force) {
  if (!S.name) return;
  if (S.plugres && !force) { paintPlugins(); return; }
  const q = ($('#pq') && $('#pq').value.trim()) || '';
  const mc = ($('#pmc') && $('#pmc').value.trim()) || '';
  try {
    S.plugres = await api('/plugins/search?q=' + encodeURIComponent(q) + '&mc=' + encodeURIComponent(mc) + '&limit=12');
  } catch (e) { S.plugres = { total: 0, packs: [] }; }
  paintPlugins();
}

function renderPlugins() {
  if (!onTab('plugins')) return;
  $('#body').innerHTML = `
    <div id="recbox"></div>
    <div class="grid" style="grid-template-columns:1fr 1fr;align-items:start">
      <div class="card reveal">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:8px">
          <h3 style="margin:0">已装插件</h3><span class="muted" id="plstat"></span>
          <span style="flex:1"></span>
          <button class="btn sm" onclick="loadPlugins()">刷新</button>
        </div>
        <div id="plist"><div class="empty">读取中…</div></div>
      </div>
      <div class="card reveal">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:8px">
          <h3 style="margin:0">插件商城</h3><span class="muted" id="pmsum"></span>
        </div>
        <div style="display:flex;gap:8px;margin-bottom:10px">
          <input id="pq" class="txt" placeholder="搜插件名 / 关键词，例如 economy、claim" style="flex:1">
          <input id="pmc" class="txt" placeholder="MC 版本" style="width:96px">
          <button class="btn primary" onclick="loadPluginMarket(1)">搜</button>
        </div>
        <div id="pms"><div class="empty">搜一下试试，默认给热门</div></div>
      </div>
    </div>`;
  paintPlugins();
  loadPluginMarket();
}

function paintPlugins() {
  const r = S.recommend;
  const rec = $('#recbox');
  if (rec) {
    if (!r || !(r.items || []).length) {
      rec.innerHTML = '';
    } else {
      const kindWord = r.kind === 'plugin' ? '插件' : '模组';
      rec.innerHTML = `<div class="card reveal">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:4px">
          <h3 style="margin:0">开服必备${kindWord}</h3>
          <span class="tag acc">${esc(r.group)}</span>
          <span class="muted">按这个服务端类型挑的，已装 ${r.installed_count} / ${r.total}</span>
          <span style="flex:1"></span>
          <button class="btn sm" onclick="installRecommend()">把必装的都装上</button>
        </div>
        <div class="mods">${r.items.map((m) => `
          <div class="mod ${m.installed ? 'off' : ''}">
            <div class="m-main">
              ${m.icon_url ? `<img class="m-ico" src="${esc(m.icon_url)}" alt="" loading="lazy">` : '<span class="pack-ph">' + esc((m.name || '?').slice(0, 2)) + '</span>'}
              <div class="m-body">
                <div class="m-top"><span class="m-nm">${esc(m.name)}</span>${m.required ? '<span class="tag acc">必装</span>' : '<span class="tag">可选</span>'}</div>
                <div class="m-desc">${esc(m.why)}</div>
                <div class="m-foot">
                  <button class="btn ghost xs" onclick="window.open('https://modrinth.com/${m.kind === 'plugin' ? 'plugin' : 'mod'}/${encodeURIComponent(m.slug)}', '_blank')">主页 ↗</button>
                  <span style="flex:1"></span>
                  ${m.installed ? '<span class="tag ok">已装</span>' : `<button class="btn xs" onclick="installOne('${esc(m.slug)}')">装上</button>`}
                </div>
              </div>
            </div>
          </div>`).join('')}</div>
      </div>`;
    }
  }

  const p = S.plugins;
  const list = $('#plist');
  if (list) {
    if ($('#plstat')) $('#plstat').textContent = p ? `${p.count} 个 · ${hbl(p.total_bytes)}` : '';
    if (!p) list.innerHTML = '<div class="empty">读取失败</div>';
    else if (!p.can_install) list.innerHTML = `<div class="empty">这个服务器是 ${esc(p.loader)}，装不了 Bukkit 系插件。插件只能装在 Paper / Purpur / Spigot 上。</div>`;
    else if (!(p.plugins || []).length) list.innerHTML = '<div class="empty">plugins/ 还是空的。右边搜一个装上，或者先装推荐清单。</div>';
    else list.innerHTML = `<table class="tbl"><thead><tr><th>文件</th><th>插件</th><th class="right">版本</th><th class="right">大小</th><th></th></tr></thead><tbody>
      ${p.plugins.map((x) => `<tr>
        <td class="mono" style="font-size:11.5px;word-break:break-all">${esc(x.file)}</td>
        <td>${x.project ? `<a href="${esc(x.project.url)}" target="_blank" style="color:var(--acc2);text-decoration:none">${esc(x.project.title)}</a>` : esc(x.name)}
            <div class="muted" style="font-size:11px">${esc((x.description || '').slice(0, 70))}</div></td>
        <td class="right mono">${esc(x.version || '—')}</td>
        <td class="right mono">${hbl(x.size)}</td>
        <td class="right"><button class="btn ghost xs" onclick="removePlugin('${esc(x.file)}')">删</button></td>
      </tr>`).join('')}</tbody></table>`;
  }

  const m = S.plugres;
  const ms = $('#pms');
  if (ms) {
    if ($('#pmsum')) $('#pmsum').textContent = m ? m.total + ' 个结果' : '';
    if (!m) ms.innerHTML = '<div class="empty">读取中…</div>';
    else if (!(m.packs || []).length) ms.innerHTML = '<div class="empty">没搜到。换个词，或把 MC 版本清空。</div>';
    else ms.innerHTML = m.packs.map((x) => `
      <div style="display:flex;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid var(--line)">
        ${x.icon_url ? `<img class="m-ico" src="${esc(x.icon_url)}" alt="" loading="lazy">` : '<span class="pack-ph">PL</span>'}
        <div style="flex:1;min-width:0">
          <div style="font-size:13px">${esc(x.title)} <span class="muted" style="font-size:11px">${hcount(x.downloads)} 下载</span></div>
          <div class="muted" style="font-size:11.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(x.description)}</div>
        </div>
        <button class="btn xs" onclick="installOne('${esc(x.slug)}')">装</button>
      </div>`).join('');
  }
  revealAll();
}

async function installOne(slug) {
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/plugins/install',
      { method: 'POST', body: JSON.stringify({ slug }) });
    toast('正在装 ' + slug + '…');
    await waitTask(r.task_id);
    await loadPlugins();
  } catch (e) { toast(e.message, 'bad'); }
}

async function removePlugin(file) {
  if (!confirm('删掉插件 ' + file + '？')) return;
  try {
    await api('/instances/' + encodeURIComponent(S.name) + '/plugins/' + encodeURIComponent(file), { method: 'DELETE' });
    toast('已删除'); await loadPlugins();
  } catch (e) { toast(e.message, 'bad'); }
}

async function installRecommend() {
  const r = S.recommend;
  if (!r) return;
  const slugs = (r.items || []).filter((m) => m.required && !m.installed).map((m) => m.slug);
  if (!slugs.length) { toast('必装的都已经装好了'); return; }
  try {
    const res = await api('/instances/' + encodeURIComponent(S.name) + '/recommend/install',
      { method: 'POST', body: JSON.stringify({ slugs }) });
    toast(`装了 ${res.installed.length} 个` + (res.failed.length ? `，失败 ${res.failed.length} 个` : ''), res.failed.length ? 'warn' : 'ok');
    await loadPlugins();
    await loadRecommend();
  } catch (e) { toast(e.message, 'bad'); }
}

/* ============================================================ 性能大图 */
function drawPerf() {
  const cv = $('#perfcv');
  if (!cv) return;
  const dpr = window.devicePixelRatio || 1;
  const w = cv.clientWidth || 640, h = 184;
  cv.width = w * dpr; cv.height = h * dpr;
  const g = cv.getContext('2d');
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, w, h);

  const cpu = S.hist.cpu || [];
  const rss = S.hist.rss || [];
  const n = Math.max(cpu.length, rss.length);
  const pad = { l: 34, r: 42, t: 12, b: 18 };
  const iw = w - pad.l - pad.r, ih = h - pad.t - pad.b;

  // 网格 + 左轴（CPU 0-100%）
  g.strokeStyle = 'rgba(255,255,255,.07)'; g.lineWidth = 1;
  g.fillStyle = 'rgba(154,160,180,.75)'; g.font = '10px ui-monospace,monospace';
  for (let i = 0; i <= 4; i++) {
    const y = pad.t + ih * i / 4;
    g.beginPath(); g.moveTo(pad.l, y); g.lineTo(pad.l + iw, y); g.stroke();
    g.fillText(String(100 - i * 25), 6, y + 3);
  }
  if (n < 2) { g.fillText('采样不足', pad.l + 8, pad.t + 16); return; }

  const maxRss = Math.max(256, ...rss) * 1.12;
  const x = (i) => pad.l + iw * (i / Math.max(1, n - 1));
  const yCpu = (v) => pad.t + ih * (1 - Math.min(100, Math.max(0, v)) / 100);
  const yRss = (v) => pad.t + ih * (1 - Math.min(1, v / maxRss));

  const fill = (pts, y0, c1, c2) => {
    g.beginPath(); g.moveTo(pts[0][0], y0);
    pts.forEach((p) => g.lineTo(p[0], p[1]));
    g.lineTo(pts[pts.length - 1][0], y0); g.closePath();
    const grad = g.createLinearGradient(0, pad.t, 0, pad.t + ih);
    grad.addColorStop(0, c1); grad.addColorStop(1, c2);
    g.fillStyle = grad; g.fill();
  };
  const line = (pts, color) => {
    g.beginPath(); pts.forEach((p, i) => (i ? g.lineTo(p[0], p[1]) : g.moveTo(p[0], p[1])));
    g.strokeStyle = color; g.lineWidth = 1.8; g.lineJoin = 'round'; g.stroke();
  };

  const cpuPts = cpu.map((v, i) => [x(i), yCpu(v)]);
  const rssPts = rss.map((v, i) => [x(i), yRss(v)]);
  if (rssPts.length > 1) { fill(rssPts, pad.t + ih, 'rgba(34,211,238,.28)', 'rgba(34,211,238,0)'); line(rssPts, '#22d3ee'); }
  if (cpuPts.length > 1) { fill(cpuPts, pad.t + ih, 'rgba(139,92,246,.30)', 'rgba(139,92,246,0)'); line(cpuPts, '#a78bfa'); }

  // 右轴（内存 MB）
  g.fillStyle = 'rgba(34,211,238,.8)'; g.textAlign = 'right';
  for (let i = 0; i <= 2; i++) {
    const v = Math.round(maxRss * (1 - i / 2));
    g.fillText(v >= 1024 ? (v / 1024).toFixed(1) + 'G' : v + 'M', w - 4, pad.t + ih * i / 2 + 3);
  }
  g.textAlign = 'left';
  g.fillStyle = 'rgba(154,160,180,.6)';
  g.fillText('近 ' + n + ' 秒', pad.l, h - 4);
  g.textAlign = 'right';
  g.fillText('MB', w - 4, pad.t - 2);
  g.textAlign = 'left';
  g.fillText('%', pad.l - 26, pad.t - 2);
}

/* ============================================================ 换服务端版本 */
async function openVersion() {
  const cur = S.info ? `${S.info.loaders || ''}` : '';
  openModal(`<h3>换服务端版本</h3>
    <div class="muted" style="margin-bottom:12px">现在是 <span class="mono">${esc(cur)}</span>。换版本会下载新的服务端 jar，把旧 jar 备份进 backups/，mods/plugins/world 都不动。</div>
    <div class="form">
      <div class="field"><label>服务端</label>
        <select id="vkind" onchange="fillVersionList()">
          <option value="paper">Paper（最常用）</option>
          <option value="purpur">Purpur（Paper + 更多可调项）</option>
          <option value="vanilla">Vanilla（官方端，只放原版）</option>
        </select></div>
      <div class="field"><label>MC 版本</label><select id="vmc"><option>读取中…</option></select></div>
    </div>
    <div class="muted" id="vhint" style="margin-top:8px"></div>
    <div style="display:flex;gap:8px;margin-top:14px">
      <button class="btn primary" onclick="doVersion()">开始换</button>
      <button class="btn ghost" onclick="closeModal()">取消</button>
    </div>`);
  await fillVersionList();
}

async function fillVersionList() {
  const kind = ($('#vkind') && $('#vkind').value) || 'paper';
  const sel = $('#vmc');
  if (!sel) return;
  sel.innerHTML = '<option>读取中…</option>';
  try {
    const r = await api('/versions?kind=' + kind);
    const list = Array.isArray(r) ? r : (r.versions || []);
    sel.innerHTML = list.length ? list.map((v) => `<option>${esc(String(v))}</option>`).join('') : '<option value="">（没拿到版本列表）</option>';
    if ($('#vhint')) $('#vhint').textContent = `${kind} 共 ${list.length} 个可选版本，默认是最新的。`;
  } catch (e) {
    sel.innerHTML = '<option value="">读取失败</option>';
    if ($('#vhint')) $('#vhint').textContent = e.message;
  }
}

async function doVersion() {
  const kind = $('#vkind').value, mc = $('#vmc').value;
  if (!mc) { toast('先选一个 MC 版本', 'warn'); return; }
  if (!confirm(`把服务端换成 ${kind} ${mc}？会停服→下新 jar→重启。`)) return;
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/version',
      { method: 'POST', body: JSON.stringify({ kind, mc }) });
    closeModal();
    toast('正在换版本…');
    await waitTask(r.task_id);
    await reloadInfo();
    toast('换好了，可以启动了', 'ok');
  } catch (e) { toast(e.message, 'bad'); }
}

/* ------------------------------------------------------------ 任务 */
/* ------------------------------------------------- 总体配色（与客户端同一套调色板） */
/* 这六套就是原生客户端「配色」页里的六套，色值来自 shared/theme.json；
   客户端使用 client/src/theme_gen.rs，网页直接读 CSS 里的 --p-*。 */
const THEMES = [
  ['mirror', '镜面', '中性冷灰，最接近原版面板', ['#c9d3e0', '#7e8ca3', '#5a6472']],
  ['aurora', '极光', '紫青，默认，客户端同款', ['#a78bfa', '#22d3ee', '#7c5cff']],
  ['sakura', '樱雾', '粉紫偏柔，夜里看舒服', ['#f9a8d4', '#fdba74', '#b06a8e']],
  ['forest', '森野', '绿与青柠，最不刺眼的一套', ['#6ee7b7', '#a3e635', '#2f7d5c']],
  ['ember', '琥珀', '暖橙炭底，长时间盯日志不累', ['#f5b04b', '#f97316', '#8a5a22']],
  ['graphite', '石墨', '几乎无色相，只留一点灰', ['#94a3b8', '#64748b', '#3f4650']],
];

function applyTheme(id, silent) {
  const hit = THEMES.find((t) => t[0] === id) ? id : 'aurora';
  document.documentElement.dataset.pal = hit;
  try { localStorage.setItem('mc-theme', hit); } catch (e) { /* 隐私模式忽略 */ }
  if (!silent) toast('配色换成「' + (THEMES.find((t) => t[0] === hit) || [0, '极光'])[1] + '」了', 'ok');
  requestAnimationFrame(moveRailKey);
}

function initTheme() {
  let saved = 'aurora';
  try { saved = localStorage.getItem('mc-theme') || 'aurora'; } catch (e) { /* 隐私模式忽略 */ }
  // ?theme=mirror 强制指定（截图用）
  const forced = new URLSearchParams(location.search).get('theme');
  applyTheme(forced || saved, true);
}

function openTheme() {
  const cur = document.documentElement.dataset.pal || 'aurora';
  openModal(`<h3>总体配色</h3>
    <div class="muted" style="margin:6px 0 14px;line-height:1.6">
      和原生客户端「配色」页是同一套：背景、面板、边框、强调色一起换，不是只改一个按钮。选完立刻生效，记在本机浏览器。
    </div>
    <div class="themes">${THEMES.map(([id, nm, hint, sw]) => `
      <button class="th ${id === cur ? 'on' : ''}" onclick="applyTheme('${id}');openTheme()">
        <div class="sw" style="background:linear-gradient(135deg,${sw[0]},${sw[1]} 55%,${sw[2]})"></div>
        <div class="nm">${nm}</div><div class="hint">${hint}</div>
      </button>`).join('')}</div>`);
}

/* ------------------------------------------------- 公网（云服务器 / 穿透） */
const TP_ICON = {
  direct: '🛰', playit: '🎮', frp: '🔁', ngrok: '⚡', cloudflared: '🅲', tailscale: '🕸', lan: '🏠',
};

function tpPick(provider) {
  S.tp.pick = provider;
  S.tp.cfg = {};
  renderTunnel(true);
}

function tpCfg(key, value) {
  S.tp.cfg[key] = value;
}

async function setShareMode(mode) {
  try {
    await api('/tunnel/mode', { method: 'PUT', body: { mode } });
    toast(mode === 'auto' ? '改为自动判断' : (mode === 'cloud' ? '按云服务器处理' : '按本机处理'), 'ok');
    await loadTunnel();
  } catch (e) { toast('切换失败：' + e.message, 'bad'); }
}

async function loadTunnel() {
  if (!S.name) return;
  try {
    S.tunnel = await api('/instances/' + encodeURIComponent(S.name) + '/tunnel');
    if (!S.tp.pick) S.tp.pick = (S.tunnel.saved && S.tunnel.saved.provider) || (S.tunnel.provider || 'playit');
    renderTunnel();
  } catch (e) { toast('读公网状态失败：' + e.message, 'bad'); }
}

async function saveTunnel(quiet) {
  const pick = S.tp.pick;
  const cfg = tpCfgAll(pick);
  try {
    await api('/instances/' + encodeURIComponent(S.name) + '/tunnel', { method: 'POST', body: { provider: pick, cfg } });
    if (!quiet) toast('配置已保存', 'ok');
    await loadTunnel();
  } catch (e) { toast('保存失败：' + e.message, 'bad'); }
}

async function startTunnel() {
  const pick = S.tp.pick;
  const cfg = tpCfgAll(pick);
  S.busy = true;
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/tunnel/start', { method: 'POST', body: { provider: pick, cfg } });
    toast('穿透进程已起（pid ' + (r.pid || '?') + '），地址几秒后出现', 'ok');
    // 客户端握手要几秒：连拉三次，拉不到就交给 1 秒心跳
    for (let i = 0; i < 4; i++) { await sleep(1800); await loadTunnel(); }
  } catch (e) { toast('启动失败：' + e.message, 'bad'); }
  finally { S.busy = false; loadTunnel(); }
}

async function stopTunnel() {
  try {
    await api('/instances/' + encodeURIComponent(S.name) + '/tunnel/stop', { method: 'POST' });
    toast('已停止穿透', 'ok');
    await loadTunnel();
  } catch (e) { toast('停止失败：' + e.message, 'bad'); }
}

function tpCfgAll(pick) {
  const saved = (S.tunnel && S.tunnel.saved && S.tunnel.saved.provider === pick) ? (S.tunnel.saved.cfg || {}) : {};
  return { ...saved, ...(S.tp.cfg || {}) };
}

async function showFrps() {
  try {
    const r = await api('/tunnel/frps?port=7000');
    openModal(`<h3>在自有云服务器上作为中转</h3>
      <div class="muted" style="margin:6px 0 12px;line-height:1.6">
        把这段存成 <span class="mono">frps.toml</span>，同目录放 frps 二进制，运行
        <span class="mono">./frps -c frps.toml</span>；然后回到这个页面，服务器地址填它的公网 IP、token 填一样的。
      </div>
      <textarea class="mono" rows="10" readonly style="width:100%;font-size:12px">${esc(r.text)}</textarea>
      <div class="row" style="margin-top:12px;justify-content:flex-end">
        <button class="btn" onclick="copyText(${JSON.stringify(r.text).replace(/"/g, '&quot;')})">复制</button>
        <button class="btn primary" onclick="closeModal()">知道了</button>
      </div>`);
  } catch (e) { toast('生成失败：' + e.message, 'bad'); }
}

function renderTunnel(keep) {
  if (!onTab('tunnel')) return;
  const box = document.getElementById('body');
  if (!box) return;
  if (!S.name) { box.innerHTML = '<div class="empty" style="padding:60px 20px">先选一台服务器</div>'; return; }
  const scroll = keep ? box.scrollTop : 0;
  const st = S.tunnel || {};
  const host = st.host || {};
  const mode = host.effective_mode || host.mode || 'desktop';
  const pick = S.tp.pick || (st.saved && st.saved.provider) || 'playit';
  const provs = st.providers || [];
  const cur = provs.find((p) => p.id === pick) || provs[0] || {};
  const cfg = tpCfgAll(pick);
  const addr = st.address || '';
  const on = !!st.alive;

  const modeCard = (id, icon, title, desc) => `
    <div class="mcard ${mode === id ? 'on' : ''}" onclick="setShareMode('${id}')">
      <div class="mh"><span style="font-size:17px">${icon}</span>${title}
        ${mode === id ? '<span class="tag ok" style="margin-left:auto">当前</span>' : ''}</div>
      <div class="md">${desc}</div>
    </div>`;

  const provCard = (p) => `
    <div class="prov ${p.id === pick ? 'on' : ''}" style="--c:var(--acc2)" onclick="tpPick('${p.id}')">
      <div class="pn"><span style="font-size:16px">${TP_ICON[p.id] || '•'}</span>${esc(p.name)}
        ${p.id === st.provider && on ? '<span class="tag ok" style="margin-left:auto">运行中</span>' : ''}
        ${p.auto ? '' : '<span class="tag" style="margin-left:auto">要手工</span>'}</div>
      <div class="pd">${esc(p.why)}</div>
      <div class="plist">
        <div>免费额度：<b>${esc(p.free || '—')}</b></div>
        <div>延迟：<b>${esc(p.latency || '—')}</b></div>
        <div>玩家要不要装东西：<b>${esc((p.players_install || '—').replace(/\*\*/g, ''))}</b></div>
        ${p.needs && p.needs.length ? `<div>待完成：<b>${p.needs.map((n) => esc(n)).join('；')}</b></div>` : ''}
      </div>
    </div>`;

  const fields = (cur.fields || []).map((f) => `
    <div class="field" style="margin-top:10px">
      <label>${esc(f.label)}${f.secret ? ' <span class="muted">（只存在本机，日志/界面里打码）</span>' : ''}</label>
      <input id="tp_${f.key}" type="${f.secret ? 'password' : 'text'}" value="${esc(cfg[f.key] || '')}"
             placeholder="${esc(f.hint || '')}" oninput="tpCfg('${f.key}', this.value)">
      <div class="tip">${esc(f.hint || '')}</div>
    </div>`).join('');

  box.innerHTML = `
  <div class="grid" style="grid-template-columns:1fr">
    <div class="card">
      <div class="h2row"><h3>这台机器是哪一种</h3>
        <span class="pill ${mode === 'cloud' ? 'on' : 'off'}">${mode === 'cloud' ? '云服务器' : '本机'}</span></div>
      <div class="muted" style="margin:6px 0 12px;line-height:1.6">${esc(host.note || '')}</div>
      <div class="mode">
        ${modeCard('auto', '🤖', '自动判断', '让 mcauto 按主板型号、开机时长、核数去猜。猜错就手动选下面两个。')}
        ${modeCard('cloud', '☁', '云服务器', '有公网 IP，玩家直连。要做的是：绑 0.0.0.0 + 安全组放行端口，不需要穿透。')}
        ${modeCard('desktop', '🖥', '本机', '位于 NAT 之后，默认不可直连。可在路由器做端口映射，或选择下方穿透方案。')}
      </div>
      <div class="kv" style="margin-top:14px">
        <b>主机名</b><span class="mono">${esc(host.hostname || '—')}</span>
        <b>内网地址</b><span class="mono">${esc(host.lan_ip || '—')}:${st.port || ''}</span>
        <b>公网地址</b><span class="mono">${esc(host.public_ip || '（查不到：可能没有公网 IPv4）')}</span>
        <b>判断依据</b><span>${esc((host.reasons || []).join('；'))}</span>
      </div>
    </div>

    <div class="card">
      <div class="h2row"><h3>选一个方案</h3><span class="muted">点卡片选中，下面填参数</span></div>
      <div class="provs" style="margin-top:12px">${provs.map(provCard).join('')}</div>
    </div>

    <div class="card">
      <div class="h2row"><h3>${esc(cur.name || '方案')}</h3>
        <span class="pill ${on ? 'on' : 'off'}">${on ? '穿透在跑' : '未启动'}</span></div>
      ${cur.auto ? '' : `<div class="tip" style="margin-top:8px">这个方案需要手工配置，mcauto 仅提供说明，不承诺一键完成。</div>`}
      ${fields}
      ${pick === 'frp' ? `<div class="row" style="margin-top:10px"><button class="btn ghost sm" onclick="showFrps()">生成 frps 配置（给中转服务器用）</button></div>` : ''}
      <div class="row" style="margin-top:14px;flex-wrap:wrap">
        <button class="btn" onclick="saveTunnel()">保存配置</button>
        ${cur.auto ? `<button class="btn primary" onclick="startTunnel()" ${on ? 'disabled' : ''}>${on ? '已在运行' : '启动穿透'}</button>` : ''}
        ${on ? '<button class="btn bad" onclick="stopTunnel()">停止</button>' : ''}
        <button class="btn ghost" onclick="loadTunnel()">刷新状态</button>
      </div>
      ${addr ? `<div class="glass" style="margin-top:14px;padding:12px 14px">
          <div class="muted" style="font-size:11.5px">把下面这个地址发给玩家</div>
          <div class="mono" style="font-size:16px;margin-top:4px;display:flex;align-items:center;gap:10px">
            ${esc(addr)}<button class="btn xs" onclick="copyText('${esc(addr)}')">复制</button></div>
        </div>` : ''}
      ${st.log ? `<div class="muted" style="margin-top:14px;font-size:11.5px">最近日志</div>
        <div class="term" style="max-height:220px;margin-top:6px">${esc(st.log)}</div>` : ''}
      ${!addr && on ? `<div class="tip" style="margin-top:10px">进程运行中但暂无对外地址：部分客户端（如 playit）需在各自控制台查看，或稍后刷新。</div>` : ''}
    </div>
  </div>`;
  if (keep) box.scrollTop = scroll;
}


/* ------------------------------------------------------------ 体检 */

const DIAG_GROUPS = [['start', '启动'], ['net', '连通'], ['perf', '性能'], ['content', '内容']];
const DIAG_TAG = { error: '错误', warn: '警告', info: '提示', ok: '正常' };

async function loadDoctor() {
  const box = $('#body');
  if (box && !S.doctor) {
    box.innerHTML = `<section class="act"><div class="h2row"><div><h3>体检</h3>
      <div class="muted">正在查启动条件、端口、公网、性能和 mod……要联网探测公网地址，几秒。</div></div></div>
      <div class="glass" style="padding:26px;text-align:center" class="muted">检查中…</div></section>`;
  }
  try {
    // 静态模式（截图/投屏）跳过公网 IP 探测：那几步是外部请求，几十秒后才有结果。
    // 但文档模式下 IP 是本地假值、不花钱，就不跳——否则截图会多出一条"查不到公网"的假告警
    const fastProbe = STATIC && !(S.sys && S.sys.docs);
    S.doctor = await api('/instances/' + encodeURIComponent(S.name) + '/diagnose'
      + (fastProbe ? '?public=0' : ''));
    renderDoctor();
  } catch (e) {
    toast('体检失败：' + e.message, 'bad');
  }
}

function diagScoreColor(p) {
  if (p >= 90) return '#2dd4a7';
  if (p >= 70) return '#fbbf24';
  return '#ff5f6d';
}

function renderDoctor(keep) {
  if (!onTab('doctor')) return;
  const box = $('#body');
  const scroll = box ? box.scrollTop : 0;
  const d = S.doctor;
  if (!d) { loadDoctor(); return; }
  const fixable = d.items.filter((i) => i.auto);
  const items = d.items.filter((i) => i.level !== 'ok');
  const oks = d.items.filter((i) => i.level === 'ok');

  const head = `<div class="dtop">
    <div class="dscore" style="--p:${d.score};--c:${diagScoreColor(d.score)}"><b>${d.score}<i>分</i></b></div>
    <div>
      <div style="font-size:15px;font-weight:700">${d.errors ? `查出 ${d.errors} 个会开不起来/连不上的问题` : (d.warns ? `${d.warns} 项要留意，但没有致命问题` : '全部正常')}</div>
      <div class="dsum">
        ${d.errors ? `<span class="pill bad">错误 ${d.errors}</span>` : ''}
        ${d.warns ? `<span class="pill warn">警告 ${d.warns}</span>` : ''}
        ${d.infos ? `<span class="pill">提示 ${d.infos}</span>` : ''}
        <span class="pill on">正常 ${d.ok}</span>
        <span class="muted" style="font-size:11px">检查于 ${esc(d.at.replace('T', ' '))}</span>
      </div>
    </div>
    <div class="row" style="gap:8px">
      ${fixable.length ? `<button class="btn ok sm" onclick="fixDiag()">修复 ${fixable.length} 项</button>` : ''}
      <button class="btn ghost sm" onclick="S.doctor=null;loadDoctor()">重新体检</button>
    </div>
  </div>`;

  const groups = DIAG_GROUPS.map(([g, gname]) => {
    const rows = items.filter((i) => i.group === g);
    if (!rows.length) return '';
    return `<div class="glass" style="padding:14px 16px">
      <div class="h2row" style="margin-bottom:10px"><h4 style="font-size:13px;letter-spacing:.4px">${gname}</h4>
        <span class="muted" style="font-size:11px">${rows.length} 项</span></div>
      <div class="dg">${rows.map(diagRow).join('')}</div>
    </div>`;
  }).join('');

  const okBox = oks.length ? `<div class="glass" style="padding:14px 16px">
      <div class="h2row" style="margin-bottom:10px"><h4 style="font-size:13px;letter-spacing:.4px">已经没问题</h4>
        <span class="muted" style="font-size:11px">${oks.length} 项</span></div>
      <div class="dg" style="grid-template-columns:1fr 1fr">${oks.map(diagRow).join('')}</div></div>` : '';

  box.innerHTML = `<section class="act">${head}</section>
    <section class="act"><div class="h2row"><div><h3>要处理的</h3>
      <div class="muted">每项均附原因与修改方式；带「修」按钮的为确定性操作，可直接修改文件。</div></div></div>
      <div class="grid" style="gap:14px">${groups || '<div class="glass" style="padding:22px;text-align:center" class="muted">没有需要处理的项。</div>'}</div>
    </section>
    <section class="act">${okBox}</section>`;
  if (keep && box) box.scrollTop = scroll;
  revealAll();
}

function diagRow(i) {
  return `<div class="ditem lv-${i.level}">
    <span class="dot-lv"></span>
    <div class="dt">
      <div class="dn">${esc(i.title)}</div>
      ${i.detail ? `<div class="dd">${esc(i.detail)}</div>` : ''}
      ${i.fix ? `<div class="df">→ <b>${esc(i.fix)}</b></div>` : ''}
    </div>
    <div class="dact">
      ${i.auto ? `<button class="btn sm" onclick="fixDiag('${esc(i.id)}')">修</button>` : ''}
    </div>
  </div>`;
}

async function fixDiag(id) {
  try {
    const body = id ? { ids: [id] } : {};
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/diagnose/fix', { method: 'POST', body });
    S.doctor = r.report;
    renderDoctor(true);
    toast(r.done.length ? r.done.join('；') : '没什么可修的', r.done.length ? 'ok' : 'warn');
    loadInstances(true);
  } catch (e) {
    toast('修不了：' + e.message, 'bad');
  }
}


/* ------------------------------------------------------------ 内存 */
/* 为什么要单独一块：只看 RSS 会骗人。堆按 -Xms 一次性提交，"进程 5 GB"
   可能只用了 500 MB；反过来堆 95% 才是真要 OOM。所以这里显示 JVM 自己的
   账本（jcmd GC.heap_info），三段条分别是 已用 / 已提交未用 / 未提交。 */
async function loadMemory(silent) {
  if (!S.name) return;
  const card = $('#memcard');
  if (card && !silent && !S.memory) card.innerHTML = '<div class="empty">正在读 JVM 的内存账本…</div>';
  try {
    S.memory = await api('/instances/' + encodeURIComponent(S.name) + '/memory');
  } catch (e) {
    if (!silent) toast('内存数据读取失败: ' + e.message, 'bad');
    S.memory = null;
  }
  paintMemory();
}

async function loadBalloon() {
  const card = $('#ballooncard');
  if (!card) return;
  try {
    const data = await api('/memory/balloon');
    const driver = data.driver;
    card.hidden = !driver?.linux;
    if (card.hidden) return;
    card.innerHTML = '<h3>气球驱动</h3><p>' + esc(data.virt.title) + '</p>'
      + '<p>' + esc(driver.reason || data.virt.howto || '') + '</p>'
      + (driver.can_install ? '<button class="btn sm" id="balloon-install">安装（加载模块）</button>' : '')
      + (driver.can_uninstall ? '<p role="note">' + esc(driver.disclaimer) + '</p>'
        + '<button class="btn sm" id="balloon-uninstall">卸载模块…</button>' : '');
    const change = async (action) => {
      if (action === 'uninstall' && !window.confirm(driver.disclaimer + '\n\n确认卸载气球模块？')) return;
      card.querySelectorAll('button').forEach(button => { button.disabled = true; });
      try {
        const result = await api('/memory/balloon/driver', {method: 'POST',
          headers: {...HDR, 'Content-Type': 'application/json', 'X-Mcauto-Balloon': '1'},
          body: {action, confirmation: action === 'uninstall' ? driver.confirmation : ''}});
        toast(result.detail, 'ok');
      } catch (e) { toast(e.message, 'bad'); }
      await loadBalloon();
      await loadMemory(true);
    };
    if (driver.can_install) card.querySelector('#balloon-install').onclick = () => change('install');
    if (driver.can_uninstall) card.querySelector('#balloon-uninstall').onclick = () => change('uninstall');
  } catch (e) {
    if (!card.hidden) card.textContent = '气球驱动状态读取失败：' + e.message;
  }
}

function memBar(seg) {
  const total = seg.reduce((a, s) => a + s.w, 0) || 1;
  return '<span style="display:flex;height:14px;border-radius:7px;overflow:hidden;background:#141a26">'
    + seg.map(s => '<i style="display:block;height:100%;width:' + (s.w / total * 100).toFixed(2)
      + '%;background:' + s.c + '"></i>').join('')
    + '</span>';
}

function paintMemory() {
  const card = $('#memcard');
  if (!card) return;
  const m = S.memory;
  if (!m) { card.innerHTML = '<div class="empty">读不到内存数据</div>'; return; }
  const l = m.live || {};
  const v = l.virt || {};
  // 气球（VPS 上才有意义）：驱动在不在、宿主侧要怎么配合、sysfs 里能读到什么。
  // 机器级信息，所以服务器没跑的时候也要显示。
  const bal = m.balloon || {};
  const parKeys = Object.keys(bal.params || {});
  let balRow = '';
  if (v.is_vm && v.balloon) {
    balRow = '<div style="margin-top:12px;display:flex;gap:8px;align-items:flex-start;flex-wrap:wrap">'
      + '<span class="tag ok">气球 ' + esc(v.balloon_name || bal.driver || '') + '</span>'
      + '<span class="muted" style="font-size:11.5px;line-height:1.55;flex:1;min-width:240px">'
      + esc(v.howto || bal.note || '') + '</span></div>';
  } else if (v.is_vm) {
    balRow = '<div style="margin-top:12px;display:flex;gap:8px;align-items:flex-start;flex-wrap:wrap">'
      + '<span class="tag warn">虚拟机 · 没有气球驱动</span>'
      + '<span class="muted" style="font-size:11.5px;line-height:1.55;flex:1;min-width:240px">'
      + esc(v.howto || '') + '</span></div>';
  }
  const parRow = parKeys.length
    ? '<div class="muted" style="font-size:11px;margin-top:6px;opacity:.85">sysfs：'
      + parKeys.map(k => esc(k) + '=' + esc(String(bal.params[k]))).join(' · ') + '</div>'
    : '';
  const xmx = l.xmx_mb || 0;
  const used = l.heap_used_mb || 0;
  const commit = l.heap_committed_mb || 0;
  const modeTag = l.mode === 'elastic'
    ? '<span class="tag ok">elastic · 空闲会还</span>'
    : '<span class="tag warn">pinned · 钉死</span>';
  const head = '<div style="display:flex;align-items:center;gap:10px;margin-bottom:10px;flex-wrap:wrap">'
    + '<h3 style="margin:0">内存怎么用的</h3>'
    + (l.running ? modeTag : '<span class="tag">已停止</span>')
    + '<span class="muted">' + esc(v.title || '') + '</span>'
    + '<span style="flex:1"></span>'
    + '<button class="btn ghost xs" onclick="loadMemory()">刷新</button></div>';
  if (!l.running) {
    card.innerHTML = head + '<div class="muted">服务器没在运行，读不到 JVM 的堆账本。配置：-Xms '
      + l.xms_mb + ' MB / -Xmx ' + xmx + ' MB。</div>' + balRow + parRow;
    return;
  }
  if (!l.available) {
    card.innerHTML = head + '<div class="muted">' + esc(l.note || '拿不到 jcmd 输出') + '</div>' + balRow + parRow;
    return;
  }
  const seg = [
    { w: used, c: 'linear-gradient(90deg,#8b5cf6,#a78bfa)' },
    { w: Math.max(0, commit - used), c: '#332b5e' },
    { w: Math.max(0, xmx - commit), c: '#171b2b' },
  ];
  // 建议条自己排版，不复用体检页的 .ditem（那边是网格布局，套进来标题会被挤成竖排）
  const tone = (lv) => lv === 'error' ? '#ff5f6d' : lv === 'warn' ? '#fbbf24' : '#22d3ee';
  const advice = (m.advice || []).filter(a => a.level !== 'ok').map(a =>
    '<div style="margin-top:10px;padding:10px 12px;border-radius:10px;border:1px solid var(--line);'
    + 'border-left:3px solid ' + tone(a.level) + ';background:rgba(255,255,255,.02)">'
    + '<div style="font-size:13px;font-weight:600">' + esc(a.title) + '</div>'
    + (a.detail ? '<div class="muted" style="font-size:11.5px;margin-top:4px;line-height:1.55">'
      + esc(a.detail) + '</div>' : '')
    + (a.fix ? '<div class="muted" style="font-size:11.5px;margin-top:4px;line-height:1.55">→ '
      + esc(a.fix) + '</div>' : '')
    + (a.id === 'memory_elastic' || a.id === 'memory_balloon_pinned'
      ? '<div style="margin-top:8px"><button class="btn xs" onclick="setMemMode(\'elastic\')">切成弹性堆</button></div>'
      : '')
    + '</div>').join('');
  card.innerHTML = head
    + '<div style="display:flex;align-items:baseline;gap:10px;margin-bottom:6px;flex-wrap:wrap">'
    + '<b style="font-size:20px">' + used.toFixed(0) + ' MB</b>'
    + '<span class="muted">已用 · 提交 ' + commit.toFixed(0) + ' MB · 上限 ' + xmx + ' MB · 占上限 '
    + l.used_pct_of_max + '%</span></div>'
    + memBar(seg)
    + '<div class="muted" style="font-size:11.5px;margin-top:6px">'
    + '<span style="color:#a78bfa">■</span> 已用 · <span style="color:#332b5e">■</span> 已提交未用 · '
    + '<span style="color:#171b2b">■</span> 未提交</div>'
    + '<div style="display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:12px">'
    + '<div class="stat-mini"><span class="muted">元空间</span><b>' + (l.metaspace_mb || 0).toFixed(0) + ' MB</b></div>'
    + '<div class="stat-mini"><span class="muted">离堆</span><b>' + (l.off_heap_mb || 0).toFixed(0) + ' MB</b></div>'
    + '<div class="stat-mini"><span class="muted">进程 RSS</span><b>' + (l.rss_mb || 0).toFixed(0) + ' MB</b></div>'
    + '<div class="stat-mini"><span class="muted">-Xms</span><b>' + l.xms_mb + ' MB</b></div></div>'
    + balRow + parRow
    + '<div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap">'
    + '<button class="btn sm" onclick="gcMemory()">立即回收一次</button>'
    + '<button class="btn ghost sm" onclick="setMemMode(\'' + (l.mode === 'elastic' ? 'pinned' : 'elastic')
    + '\')">切回 ' + (l.mode === 'elastic' ? 'pinned（TPS 更稳，内存不还）' : 'elastic（省内存）') + '</button></div>'
    + advice;
}

async function gcMemory() {
  if (!S.name) return;
  toast('正在回收…');
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/memory/gc',
      { method: 'POST', body: {} });
    toast('回收完成：' + r.before_mb.toFixed(0) + ' → ' + r.after_mb.toFixed(0)
      + ' MB，省下 ' + r.freed_mb.toFixed(0) + ' MB');
    await loadMemory(true);
  } catch (e) {
    toast('回收失败: ' + e.message, 'bad');
  }
}

async function setMemMode(mode) {
  if (!S.name) return;
  try {
    await api('/instances/' + encodeURIComponent(S.name) + '/memory/mode',
      { method: 'PUT', body: { mode } });
    toast('已切到 ' + mode + '（改的是启动参数，下次启动生效）');
    await loadMemory(true);
    loadInstances(true);
  } catch (e) {
    toast('切换失败: ' + e.message, 'bad');
  }
}


async function loadBench(silent) {
  if (!S.name) return;
  const card = $('#benchcard');
  if (card && !silent && !S.bench) card.innerHTML = '<div class="empty">正在读跑分记录…</div>';
  try {
    S.bench = await api('/instances/' + encodeURIComponent(S.name) + '/bench');
  } catch (e) {
    S.bench = null;
  }
  paintBench();
}

function benchTone(v) {
  return v >= 85 ? '#2dd4a7' : v >= 70 ? '#22d3ee' : v >= 55 ? '#fbbf24' : '#ff5f6d';
}

function paintBench() {
  const card = $('#benchcard');
  if (!card) return;
  const b = S.bench;
  if (!b) { card.innerHTML = '<div class="empty">读不到跑分记录</div>'; return; }
  const sup = b.supported || {};
  const head = '<div style="display:flex;align-items:center;gap:10px;margin-bottom:10px;flex-wrap:wrap">'
    + '<h3 style="margin:0">跑分</h3>'
    + '<span class="muted">一次性世界 · 负载 ' + (b.entities || 0) + ' 只实体 · 存档不受影响</span>'
    + '<span style="flex:1"></span>'
    + '<button class="btn xs" onclick="runBench()" id="benchgo">开始跑分</button></div>';
  const running = S.benchTask
    ? '<div class="muted" style="margin-top:8px" id="benchstat">正在跑…</div>' : '';
  if (!sup.mspt) {
    card.innerHTML = head
      + '<div class="muted" style="margin-top:6px">' + esc(sup.note || '') + '</div>'
      + '<div class="muted" style="margin-top:6px">仍然可以量：启动耗时、存盘耗时。'
      + 'tick 时间是空的，总分只按这两项算。</div>' + running;
    return;
  }
  const last = b.last;
  if (!last) {
    card.innerHTML = head
      + '<div class="muted" style="margin-top:6px">还没有跑过。点「开始跑分」会在一次性世界里'
      + '冷启动一次、空载采样、刷 ' + (b.entities || 0) + ' 只实体再采样、最后强制存盘，全程 1–3 分钟。</div>'
      + running;
    return;
  }
  const ph = last.phases || {};
  const parts = last.parts || {};
  const prev = (b.history || [])[1];
  const delta = prev ? last.total - prev.total : null;
  const deltaTxt = delta === null ? ''
    : '<span class="tag ' + (delta > 0 ? 'ok' : delta < 0 ? 'bad' : '') + '">'
      + (delta > 0 ? '+' : '') + delta + ' vs 上次</span>';
  const row = (label, value, score, unit) =>
    '<div class="stat-mini"><span class="muted">' + label + '</span><b>' + value
    + (unit || '') + '</b><span class="muted" style="font-size:10.5px">'
    + (score == null ? '—' : score + ' 分') + '</span></div>';
  card.innerHTML = head
    + '<div style="display:flex;align-items:center;gap:18px;flex-wrap:wrap;margin-top:6px">'
    + '<div class="dscore" style="--p:' + last.total + ';--c:' + benchTone(last.total)
    + '"><b>' + last.total + '<i>分</i></b></div>'
    + '<div><div style="font-size:15px;font-weight:700">' + last.grade + ' 级 ' + deltaTxt + '</div>'
    + '<div class="muted" style="font-size:11.5px;margin-top:3px">' + esc(hts(last.at)) + ' · '
    + esc((last.hardware || {}).cpu || '') + '</div></div></div>'
    + '<div style="display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:12px">'
    + row('启动', (ph.start || {}).seconds != null ? (ph.start.seconds).toFixed(1) : '—', parts.start, 's')
    + row('空载', (ph.idle || {}).mspt_avg != null ? ph.idle.mspt_avg : '—', parts.idle, ' mspt')
    + row('负载', (ph.load || {}).mspt_avg != null ? ph.load.mspt_avg : '—', parts.load, ' mspt')
    + row('存盘', (ph.save || {}).ms != null ? Math.round(ph.save.ms) : '—', parts.save, 'ms')
    + '</div>'
    + ((last.missing || []).length
      ? '<div class="muted" style="font-size:11.5px;margin-top:8px">缺项：' + last.missing.join('、') + '</div>'
      : '')
    + '<div class="muted" style="font-size:11.5px;margin-top:8px;line-height:1.6">'
    + '分数是「参考值 ÷ 实测值」，参考机器是 8 核 16 线程 + SATA SSD 跑 Paper 1.21。'
    + '它适合比同一台机器的前后变化；Paper 和整合包的总分不可比（后者光启动就要 40 秒）。</div>'
    + running;
}

async function runBench() {
  if (!S.name) return;
  const go = $('#benchgo');
  if (go) { go.disabled = true; go.textContent = '跑分中…'; }
  try {
    const r = await api('/instances/' + encodeURIComponent(S.name) + '/bench', { method: 'POST', body: {} });
    S.benchTask = r.task_id || '';
    toast('跑分开始：先停服，用一次性世界跑，跑完自动恢复');
    const stat = $('#benchstat');
    for (let i = 0; i < 240; i++) {
      await new Promise((res) => setTimeout(res, 2500));
      const t = await api('/tasks/' + encodeURIComponent(S.benchTask));
      if (stat && t.tail) stat.textContent = t.tail.split('\n').filter(Boolean).slice(-1)[0] || '';
      if (t.state !== 'running') {
        if (t.state === 'error') throw new Error(t.error || '跑分失败');
        break;
      }
    }
    S.benchTask = '';
    await loadBench(true);
    await loadInstances(true);
    toast('跑分完成');
  } catch (e) {
    S.benchTask = '';
    toast('跑分失败: ' + e.message, 'bad');
    await loadBench(true);
  }
}


async function loadTasks() {
  try {
    const r = await api('/tasks');
    S.tasks = r;
    renderTasks();
  } catch (e) { /* ignore */ }
}

function renderTasks() {
  if (!onTab('tasks')) return;
  const box = $('#body');
  if (!box) return;
  if (!S.tasks.length) {
    box.innerHTML = '<div class="empty">还没有任务。安装整合包、启动服务器都会在这里显示进度。</div>';
    return;
  }
  box.innerHTML = S.tasks.slice().reverse().map(t => `
    <div class="task" data-task="${esc(t.id)}">
      <div class="h">
        <div class="n">${esc(t.label)}</div>
        <span class="pill ${t.state === 'ok' ? 'on' : t.state === 'error' ? 'bad' : 'busy'}">
          ${t.state === 'ok' ? '完成' : t.state === 'error' ? '失败' : '进行中'}</span>
      </div>
      <pre>${esc(t.tail || '等待输出…')}</pre>
      ${t.state === 'running' ? '<div class="progress"><i></i></div>' : ''}
    </div>`).join('');
}

async function pollTask(id) {
  const iv = setInterval(async () => {
    try {
      const t = await api('/tasks/' + encodeURIComponent(id));
      if (S.tab === 'tasks') { await loadTasks(); }
      if (t.state !== 'running') {
        clearInterval(iv);
        toast(t.state === 'ok' ? '任务完成: ' + t.label : '任务失败: ' + t.label,
              t.state === 'ok' ? 'ok' : 'bad');
        await loadInstances(true);
        await reloadInfo();
        render();
      }
    } catch (e) { clearInterval(iv); }
  }, 1200);
}

/* 等一个后台任务跑完再继续（导出/安装/换版本都靠它，失败时抛错给调用方 toast） */
async function waitTask(id) {
  for (let i = 0; i < 2400; i++) {
    let t = null;
    try { t = await api('/tasks/' + encodeURIComponent(id)); } catch (e) { return null; }
    if (!t || t.state !== 'running') {
      await loadInstances(true);
      if (t && t.state === 'error') throw new Error(t.tail || t.error || '任务失败');
      return t;
    }
    await new Promise((r) => setTimeout(r, 800));
  }
  throw new Error('任务超时（30 分钟）');
}

/* ------------------------------------------------------------ 危险操作 */
function openDanger() {
  openModal(`
    <h2>${esc(S.info.name)}</h2>
    <div class="sub">这些操作不可撤销，请确认。</div>
    <div style="display:flex;flex-direction:column;gap:10px">
      <button class="btn bad block" onclick="removeInstance(true)">移除这个服务器（保留世界和 mod 文件）</button>
      <button class="btn bad block" onclick="removeInstance(false)">连同所有文件一起删除</button>
    </div>
    <div class="foot"><button class="btn ghost" onclick="closeModal()">关闭</button></div>`);
}

async function removeInstance(keep) {
  const name = S.name;
  const sure = prompt('要把 ' + name + ' 删除吗？输入实例名确认:' + (keep ? '（保留文件）' : '（会删文件！）'));
  if (sure !== name) return toast('名字不对，已取消', 'bad');
  try {
    await api('/instances/' + encodeURIComponent(name) + '?keep_files=' + (keep ? 1 : 0), { method: 'DELETE' });
    toast('已删除 ' + name, 'ok');
    closeModal();
    S.name = null; S.info = null;
    await loadInstances(true);
    if (S.list.length) select(S.list[0].name); else render();
  } catch (e) { toast(e.message, 'bad'); }
}

/* ------------------------------------------------------------ 弹窗 */
function openModal(html) { $('#modal').innerHTML = html; $('#mask').classList.add('show'); }
function closeModal() { $('#mask').classList.remove('show'); }
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });

/* ------------------------------------------------------------ 定时器 */
// 一个 1 秒的"心跳"就够：指标、日志、列表刷新都挂在这上面，
// 用计数器错开频率，避免开一堆 setInterval（浏览器对每个定时器都要调度）。
// ?static=1 关掉心跳并做一次取数：给截图 / 无交互展示用（Chrome 的
// --virtual-time-budget 遇到持续轮询会一直不收敛，截不出图）。
const STATIC = /(?:^|[?&])static=1(?:&|$)/.test(location.search);
let tick = 0;
function resetTimer() {
  if (STATIC || S.timer) return;
  S.timer = setInterval(async () => {
    tick++;
    if (document.hidden) return;
    if (S.tab === 'console' || S.tab === 'players') await pollStats();
    if (S.tab === 'console') await pollLog();
    if (S.tab === 'host' && tick % 5 === 1) await loadHost();
    // 工具页的内存卡：jcmd 要起子进程，别跟 1 秒心跳同频，4 秒一次足够
    if (S.tab === 'tools' && tick % 4 === 2) await loadMemory(true);
    if (tick % 5 === 0) { await loadInstances(true); await loadSystem(); paintHomeStats(); }
    if (tick % 5 === 3 && S.tab === 'players') { await loadPlayers(); }
  }, 1000);
}

/* ------------------------------------------------------------ 启动 */
const TABS = ['home', 'console', 'pack', 'worlds', 'players', 'plugins', 'tunnel', 'doctor', 'tools', 'host', 'settings', 'discover', 'tasks', 'info'];

/* ============================================================ 首页：落地页
   一块"大 UI 套小 UI"的入口：视差大图 → 主机现状 → 服务器卡（点进去就是那台
   服务器的小 UI）→ 能力磁贴（点一下切到对应页签）。
   动效取舍：只碰 transform / opacity（不碰 height、top，避免每帧重排），
   滚动回调合并进 requestAnimationFrame，4 核机器上滚也稳。 */

function homeOrbs(speed) {
  return `<div class="layers" data-speed="${speed}">
      <div class="orb o1"></div><div class="orb o2"></div><div class="orb o3"></div>
      <div class="gridveil"></div>
    </div>`;
}

/* 读条：首页里所有"比例"都用同一根条表达，滚到就长出来（二游官网那种交代感） */
function readBar(pct, color) {
  const p = Math.max(0, Math.min(100, Number(pct) || 0));
  return `<div class="readbar"><i style="width:${p.toFixed(1)}%;background:linear-gradient(90deg,${color},rgba(255,255,255,.8))"></i></div>`;
}

function homeStats() {
  const items = homeStatItems();
  return items.map((it, i) => `
    <div class="glass">
      <div style="font-size:11.5px;color:var(--dim2);letter-spacing:.02em">${it.k}</div>
      <div class="hv" id="hv${i}" style="margin-top:4px">${esc(it.v)}</div>
      <div class="readbar"><i id="hb${i}" style="width:${Math.max(0, Math.min(100, it.pct || 0)).toFixed(1)}%;background:linear-gradient(90deg,${it.c},rgba(255,255,255,.8))"></i></div>
      <div style="font-size:11px;color:var(--dim2);margin-top:7px">${esc(it.sub)}</div>
    </div>`).join('');
}

function homeStatItems() {
  const sys = S.sys || {};
  const cpu = sys.cpu_percent == null ? null : Number(sys.cpu_percent);
  const memPct = sys.mem_total_mb ? (sys.mem_used_mb / sys.mem_total_mb) * 100 : 0;
  const disk = sys.disk || {};
  const diskPct = disk.total ? (disk.used / disk.total) * 100 : 0;
  return [
    { k: 'CPU', v: cpu == null ? '—' : cpu.toFixed(0) + '%', pct: cpu || 0,
      sub: (sys.cpu_count || '?') + ' 线程整机', c: 'var(--acc2)' },
    { k: '内存', v: hbytes(sys.mem_used_mb) + ' / ' + hbytes(sys.mem_total_mb), pct: memPct,
      sub: '整机已用', c: 'var(--acc)' },
    { k: '磁盘', v: hbytes((disk.free || 0) / 1048576) + ' 可用', pct: diskPct,
      sub: '总容量 ' + hbytes((disk.total || 0) / 1048576), c: 'var(--gold)' },
  ];
}

/* 心跳里就地更新首页数字：不重绘整页（重绘会把滚动位置弹回顶部） */
function paintHomeStats() {
  if (S.tab !== 'home') return;
  homeStatItems().forEach((it, i) => {
    const v = document.getElementById('hv' + i);
    if (v) v.textContent = it.v;
    const b = document.getElementById('hb' + i);
    if (b) b.style.width = Math.max(0, Math.min(100, it.pct || 0)).toFixed(1) + '%';
  });
}

function homeServers() {
  const list = S.list || [];
  if (!list.length) {
    return `<div class="glass" style="text-align:center;padding:38px;grid-column:1/-1">
      <div style="font-size:14.5px">暂无服务器</div>
      <div style="font-size:12px;color:var(--dim2);margin-top:6px">选择要安装的整合包，或创建纯净 Paper 服务端。</div>
      <div class="hero-acts" style="margin-top:18px">
        <button class="btn primary" onclick="openInstaller()">＋ 装整合包</button>
        <button class="btn" onclick="openVanilla()">开纯净端</button>
      </div></div>`;
  }
  return list.map((i, idx) => {
    const on = !!i.running;
    const initial = (i.name || '?').trim().charAt(0).toUpperCase();
    const hue = INST_HUES[idx % INST_HUES.length];
    return `<div class="glass srvcard" style="--c:${hue}" onclick="enterServer('${esc(i.name)}')">
      <div class="glow"></div>
      <div class="s-top">
        <div class="s-ico" style="display:grid;place-items:center;font-weight:700;color:${hue};font-size:14px;border-color:color-mix(in srgb,${hue} 45%,transparent)">${esc(initial)}</div>
        <div style="min-width:0;flex:1">
          <div class="s-nm">${esc(i.name)}</div>
          <div class="s-meta">${esc(i.loaders || '')} · MC ${esc(i.minecraft || '?')}</div>
        </div>
        <span class="pill ${on ? 'on' : 'off'}">${on ? '运行中' : '已停止'}</span>
      </div>
      <div class="s-row">
        <div class="s-kv">内存<b>${esc(i.memory || '—')}</b></div>
        <div class="s-kv">端口<b>${esc(String(i.port || '—'))}</b></div>
        <div class="s-kv">${on && i.pid ? 'PID<b>' + esc(String(i.pid)) + '</b>' : '状态<b>' + (on ? '在线' : '空闲') + '</b>'}</div>
      </div>
      <div style="font-size:11.5px;color:var(--acc);margin-top:12px">进入控制台 →</div>
    </div>`;
  }).join('');
}

const HOME_TILES = [
  ['host', '⏱', '托管', '自动重启、定时备份、重启前广播'],
  ['plugins', '🧩', '插件', '按服务端版本筛选并安装'],
  ['worlds', '🗺', '世界', '服务端世界与单机存档互转'],
  ['pack', '📦', '整合包', '模组清单、来源与更新'],
  ['tools', '📊', '诊断', '磁盘、端口与日志排查'],
  ['discover', '🔍', '发现', '仅列出服务端可用的整合包'],
];

function renderHome() {
  const list = S.list || [];
  const on = list.filter((x) => x.running).length;
  const sys = S.sys || {};
  const first = list.length ? list[0].name : '';
  // 和客户端首页同一套骨架：指标条 → 服务器卡 → 快捷入口。
  // 不再有官网式大标题/极光球/滚动缩放——面板是工具，不是落地页。
  $('#body').innerHTML = `
  <div class="home">
    <div class="homestat">${homeStats()}</div>
    <section class="card">
      <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px">
        <div><h3 style="margin-bottom:4px">实例监控</h3>
          <span class="muted">管理 TPS 和异常退出告警，无需先选服务器。</span></div>
        <a class="btn" href="/monitor">监控状态与配置</a>
      </div>
    </section>

    <div class="h2row" style="margin-top:2px">
      <h3>服务器</h3>
      <small>${on} 运行中 · 共 ${list.length} 台</small>
    </div>
    <div class="g3">${homeServers()}</div>

    <div class="h2row"><h3>常用</h3><small></small></div>
    <div class="tiles">${HOME_TILES.map(([k, ic, tn, td]) => `
      <div class="glass tile reveal" onclick="switchTab('${k}')">
        <div class="ic">${ic}</div>
        <div class="tn">${tn}</div>
        <div class="td">${td}</div>
      </div>`).join('')}</div>

    <div class="hfoot">mcauto ${esc(S.sys && S.sys.version || '')} · 数据仅保存在本机</div>
  </div>`;
  $$('#body .srvcard').forEach((e) => e.classList.add('reveal'));
  revealAll();
}

async function enterServer(name) {
  await select(name);
  switchTab('console');
}

/* 滚到首页的某一段（用容器自己的滚动量算，getBoundingClientRect 不受 offsetParent 影响） */
function scrollToAct(id) {
  const el = document.getElementById(id);
  const box = document.getElementById('body');
  if (!el || !box) return;
  const delta = el.getBoundingClientRect().top - box.getBoundingClientRect().top;
  box.scrollTo({ top: box.scrollTop + delta - 6, behavior: 'smooth' });
}

/* ------------------------------------------------------------ 视差与缩放
   #body 才是滚动容器（侧栏和顶栏不动），所以监听它而不是 window。 */
let _pxBusy = false;
function initParallax() {
  const box = document.getElementById('body');
  if (!box || box.dataset.px === '1') return;
  box.dataset.px = '1';
  box.addEventListener('scroll', onPxScroll, { passive: true });
  window.addEventListener('resize', onPxScroll);
  onPxScroll();
}

function onPxScroll() {
  if (_pxBusy) return;
  _pxBusy = true;
  requestAnimationFrame(() => { _pxBusy = false; applyParallax(); });
}

function applyParallax() {
  const box = document.getElementById('body');
  if (!box) return;
  const vh = box.clientHeight || 800;
  const max = Math.max(1, box.scrollHeight - vh);
  const prog = Math.max(0, Math.min(1, box.scrollTop / max));
  // 顶部整页读条：滚到哪读到哪
  const fill = document.getElementById('scrollfill');
  if (fill) fill.style.width = (prog * 100).toFixed(1) + '%';
  if (S.tab !== 'home') return;
  const br = box.getBoundingClientRect();
  $$('[data-speed]', box).forEach((n) => {
    const sp = parseFloat(n.dataset.speed) || 0;
    const r = n.getBoundingClientRect();
    const rel = (r.top - br.top) + r.height / 2 - vh / 2;
    n.style.transform = 'translate3d(0,' + (-rel * sp).toFixed(1) + 'px,0)';
  });
  // 卡片随滚动放大：到视口正中最大，往两头缩回去
  $$('.zoom', box).forEach((n) => {
    const r = n.getBoundingClientRect();
    const c = Math.abs((r.top - br.top) + r.height / 2 - vh / 2) / vh;
    const k = Math.min(1, c);
    const s = Math.max(0.93, Math.min(1.05, 1.05 - k * 0.34));
    n.style.transform = 'scale(' + s.toFixed(3) + ')';
  });
}

/* ------------------------------------------------------------ 启动读条 */
function bootStep(pct, text) {
  const bar = document.getElementById('bootbar');
  const num = document.getElementById('bootpct');
  const st = document.getElementById('bootstat');
  if (bar) bar.style.width = pct + '%';
  if (num) num.textContent = Math.round(pct) + '%';
  if (st && text) st.textContent = text;
}

function bootHide() {
  const el = document.getElementById('boot');
  if (el) el.classList.add('gone');
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));


async function boot() {
  document.body.classList.toggle('lite', S.lite);
  window.addEventListener('scroll', onScroll, { passive: true });
  initParallax();
  initSide();
  initTheme();
  // 读条只在真实打开时放；截图用的 static=1 默认跳过（想看就加 &boot=1）
  const wantBoot = /(?:^|[?&])boot=1(?:&|$)/.test(location.search);
  const hasBoot = !!document.getElementById('boot') && (!STATIC || wantBoot);
  // 不放读条时必须主动把遮罩收掉：它盖在最上层，不隐藏整页都是它
  if (!hasBoot) bootHide();
  if (hasBoot) {
    bootStep(10, '正在唤醒守护进程…');
    await sleep(150);
  }
  await loadSystem();
  if (hasBoot) { bootStep(40, '读取主机指标…'); await sleep(160); }
  await loadInstances();
  if (hasBoot) { bootStep(68, '扫描服务器列表…'); await sleep(140); }
  // 地址形如 #实例名/页签，页签可省；也接受 ?tab=页签 与 ?name=实例名
  const qs = new URLSearchParams(location.search);
  const raw = decodeURIComponent((location.hash || '').replace('#', ''));
  const parts = raw.split('/');
  const want = qs.get('name') || parts[0];
  const wantTab = qs.get('tab') || parts[1];
  if (qs.get('trace')) {
    // ?trace=1：只在排查时用，把判定结果摊在标题上（不写文件、不打后端日志）
    document.title = 'TRACE want=' + want + ' tab=' + wantTab
      + ' n=' + S.list.length
      + ' names=' + S.list.map((i) => i.name).join(',')
      + ' match=' + (S.list.some((i) => i.name === want) ? 'y' : 'n')
      + ' S.name=' + S.name + ' S.tab=' + S.tab;
  }
  // #new 直接打开新建向导（截图 / 自检用；正常用法是点「新建服务器」）
  if (want === 'new') {
    openInstaller();
    if (parts[1] === 'clean' || parts[1] === 'browse' || parts[1] === 'pack') {
      WIZ.way = parts[1];
      WIZ.step = 2;
      wizPaint();
    }
  } else if (want && want !== 'home' && S.list.some(i => i.name === want)) {
    await select(want);
    if (wantTab && TABS.includes(wantTab)) switchTab(wantTab);
  } else {
    // 没指定就停在首页：落地页是入口，不是"未选择服务器"这种空状态
    S.tab = 'home';
    renderTop();
    render();
    if (hasBoot) { bootStep(86, '检查托管与备份…'); }
    try { await loadHost(); } catch (e) { /* 托管没起来不该挡住整个面板 */ }
  }
  // 静态模式故意不收起读条：截图/演示时要能看到它停在某个百分比
  if (hasBoot && !STATIC) { bootStep(100, '就绪'); await sleep(260); bootHide(); }
  if (STATIC) {
    // 静态模式：只取一次数，把界面填满就停。
    // 实时负载图需要几帧才有走势，这里补采几帧（仅截图/投屏用，不影响正常运行）
    if (wantBoot) bootStep(72, '正在统计…');
    // 整机 CPU 要两次采样才有值（第一次只是记基准），所以这里采两遍
    await loadSystem();
    await sleep(220);
    await loadSystem();
    for (let i = 0; i < 6; i++) { await pollStats(); await new Promise((r) => setTimeout(r, 220)); }
    if (S.tab === 'console') await pollLog(true);
    if (S.tab === 'pack') { await loadMods(); }
    if (S.tab === 'players') await loadPlayers();
    if (S.tab === 'tasks') await loadTasks();
    if (S.tab === 'tools') await loadTools();
    if (S.tab === 'settings' && !S.props) await loadProps();
    if (S.tab === 'host') { await loadHost(); await loadBackups(); }
    if (S.tab === 'worlds') await loadWorlds();
    if (S.tab === 'plugins') { await loadPlugins(); await loadRecommend(); await loadPluginMarket(); }
    if (S.tab === 'tunnel') await loadTunnel();
    if (S.tab === 'doctor') await loadDoctor();
    // ?themepick=1：静态模式下把配色面板直接打开（文档截图用）
    if (qs.get('themepick')) openTheme();
    revealAll();
    applyParallax();
    paintHomeStats();
    // ?scroll=像素：静态模式下先滚到位再截图（文档与验收用，正常打开不会带这个参数）
    const sc = Number(qs.get('scroll') || 0);
    if (sc > 0) {
      const box = document.getElementById('body');
      if (box) { box.scrollTop = sc; revealAll(); applyParallax(); }
    }
    if (qs.get('trace')) document.title = document.title.split(' | after=')[0] + ' | after=' + S.tab + '/' + S.name;
    return;
  }
  resetTimer();
}
boot();

/* ---- 远程连接向导（启动成功后引导：本机隧道 / 公网映射）---- */
function remoteHelp() {
  var lines = [
    '[远程连接] 现在面板只监听 127.0.0.1，只有本机能打开。想让手机或朋友用，二选一。',
    '',
    '[方案 A · SSH 隧道] 零配置，不动路由器，推荐',
    '  1) 需要一台能从外网 SSH 进去的机器（云服务器 / 已开放的 VPS）',
    '  2) Windows 自带 ssh，命令：',
    '     ssh -N -L 8413:127.0.0.1:8413 用户名@服务器地址 -p 端口',
    '  3) 保持这个窗口开着，浏览器打开 http://127.0.0.1:8413/',
    '  4) 手机在同一局域网时，把 127.0.0.1 换成这台电脑的局域网 IP',
    '',
    '[方案 B · 公网端口映射] 外部可直接访问，需配置路由器或云安全组',
    '  1) 路由器：把外网端口映射到本机 8413（TCP）',
    '  2) 云服务器：安全组放行 8413（建议仅放行来源 IP）',
    '  3) 面板改为监听全部网卡：mcauto web --host 0.0.0.0 --port 8413',
    '  4) 访问 http://<公网IP>:8413/',
    '',
    '提示：面板默认无登录密码，公网开放前请确认访问范围。',
    '详见 GitHub README 的「公网」一节。',
  ];
  alert(lines.join('\n'));
}

(function addRemoteFab() {
  function mount() {
    if (document.getElementById('remote-fab')) return;
    var b = document.createElement('button');
    b.id = 'remote-fab';
    b.className = 'btn ghost sm';
    b.textContent = '远程连接';
    b.style.cssText = 'position:fixed;right:14px;bottom:52px;z-index:80;opacity:.85';
    b.onclick = remoteHelp;
    document.body.appendChild(b);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount);
  else setTimeout(mount, 300);
})();


/* ---- 左右抽屉抓手（与原生客户端一致的交互）---- */
function edgeDrawers() {
  var app = document.getElementById('app');
  if (!app || app.dataset.edges) return;
  app.dataset.edges = '1';
  ['l', 'r'].forEach(function (side) {
    var e = document.createElement('div');
    e.className = 'edge edge-' + side;
    e.textContent = side === 'l' ? '\u203a' : '\u2039';
    e.title = side === 'l' ? '服务器列表' : '导航';
    app.appendChild(e);
    var drawer = side === 'l' ? app.querySelector('.side') : app.querySelector('.rail');
    e.addEventListener('mouseenter', function () { app.classList.add('open-' + side); });
    e.addEventListener('click', function () { app.classList.toggle('open-' + side); });
    if (drawer) drawer.addEventListener('mouseleave', function () { app.classList.remove('open-' + side); });
  });
}
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', edgeDrawers);
else setTimeout(edgeDrawers, 200);

/* ---- 启动兜底：6 秒还没进主界面就强制拉开，并把 JS 错误显示出来 ---- */
(function bootFallback() {
  window.addEventListener('error', function (ev) {
    try {
      var d = document.getElementById('boot-err');
      if (!d) {
        d = document.createElement('div');
        d.id = 'boot-err';
        d.style.cssText = 'position:fixed;left:12px;top:12px;right:12px;z-index:9999;padding:10px 12px;'
          + 'background:#7c2d12;color:#fff;border-radius:8px;font:13px/1.5 ui-monospace,monospace;white-space:pre-wrap';
        (document.body || document.documentElement).appendChild(d);
      }
      d.textContent = 'JS 错误：' + (ev.message || ev.error) + '  @' + (ev.lineno || '?');
    } catch (_) {}
  });
  setTimeout(function () {
    var b = document.getElementById('boot');
    if (b && getComputedStyle(b).display !== 'none') {
      b.style.display = 'none';
      var a = document.getElementById('app');
      if (a) { a.style.display = ''; a.style.visibility = 'visible'; }
    }
  }, 6000);
})();
"""

# /monitor 复用面板 CSS，不加载主面板脚本，也不依赖已存在的服务器。
MONITOR_HTML = r"""
<main class="body" style="max-width:800px;margin:0 auto">
  <header class="h2row" style="flex-wrap:wrap">
    <div>
      <h1 style="margin:0;font-size:22px">实例监控</h1>
      <span class="muted">监控服务端的启动、运行、存档与插件异常。</span>
    </div>
    <a class="btn" href="/">返回控制台</a>
  </header>
  <div class="grid">
    <section class="card" aria-labelledby="monitor-state-title">
      <h3 id="monitor-state-title">监控状态</h3>
      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px">
        <span id="monitor-state" class="pill busy" role="status">正在读取…</span>
        <button type="button" class="btn sm" id="monitor-refresh">刷新状态</button>
        <button type="button" class="btn sm" id="monitor-start" disabled>启动监控</button>
        <button type="button" class="btn sm bad" id="monitor-stop" disabled>停止监控</button>
      </div>
      <p class="muted" id="monitor-status-note" style="margin-bottom:0">监控独立运行，关闭面板不影响它。</p>
    </section>
    <section class="card" aria-labelledby="monitor-incidents-title">
      <h3 id="monitor-incidents-title">最近的监控事件</h3>
      <ul id="monitor-incidents"></ul>
    </section>
    <form id="monitor-form" class="card" autocomplete="off">
      <h3>配置向导</h3>
      <fieldset id="monitor-editor" style="border:0;padding:0;margin:0;min-width:0" disabled>
        <fieldset style="min-width:0">
          <legend>1. 巡检规则</legend>
          <div class="form" style="grid-template-columns:repeat(auto-fit,minmax(min(100%,190px),1fr))">
            <div class="field"><label for="interval_seconds">巡检间隔（秒）</label>
              <input id="interval_seconds" type="number" min="5" max="300" required></div>
            <div class="field"><label for="tps_threshold">低 TPS 阈值（大于 0，不超过 20）</label>
              <input id="tps_threshold" type="number" max="20" step="any" required></div>
            <div class="field"><label for="low_samples">连续低 TPS 次数</label>
              <input id="low_samples" type="number" min="1" max="30" required></div>
            <div class="field"><label for="startup_timeout_seconds">启动超时（秒）</label>
              <input id="startup_timeout_seconds" type="number" min="60" max="7200" required></div>
          </div>
          <p class="muted">每个实例单独控制 9 类告警。关闭只停止外部通知，页面仍记录。</p>
          <div id="monitor-alert-settings"></div>
        </fieldset>
        <fieldset id="monitor-pushplus" style="min-width:0">
          <legend>2. PushPlus（可选）</legend>
          <div class="form" style="grid-template-columns:repeat(auto-fit,minmax(min(100%,190px),1fr))">
            <div class="field"><label for="pushplus-topic">群组 Topic（可留空）</label>
              <input id="pushplus-topic" type="text"></div>
            <div class="field"><label for="pushplus-secret-action">PushPlus Token</label>
              <select id="pushplus-secret-action" aria-describedby="pushplus-secret-state" autocomplete="off">
                <option value="keep">不修改</option><option value="replace">输入新 Token</option>
                <option value="clear">清除并关闭 PushPlus</option>
              </select>
              <span id="pushplus-secret-state" class="tip"></span></div>
            <div class="field wide" id="pushplus-secret-field" hidden>
              <label for="pushplus-secret">新 Token</label>
              <input id="pushplus-secret" type="password" autocomplete="new-password" required disabled></div>
          </div>
        </fieldset>
        <fieldset id="monitor-smtp" style="min-width:0">
          <legend>3. SMTP 邮箱（可选）</legend>
          <div class="form" style="grid-template-columns:repeat(auto-fit,minmax(min(100%,190px),1fr))">
            <div class="field"><label for="smtp-host">SMTP 主机（留空关闭）</label>
              <input id="smtp-host" type="text" placeholder="smtp.example.com"></div>
            <div class="field"><label for="smtp-port">端口</label>
              <input id="smtp-port" type="number" min="1" max="65535" required></div>
            <div class="field"><label for="smtp-mode">加密方式</label>
              <select id="smtp-mode"><option value="tls">TLS</option><option value="starttls">STARTTLS</option></select></div>
            <div class="field"><label for="smtp-sender">发件人邮箱</label>
              <input id="smtp-sender" type="text" inputmode="email"></div>
            <div class="field"><label for="smtp-recipient">收件人邮箱</label>
              <input id="smtp-recipient" type="text" inputmode="email"></div>
            <div class="field"><label for="smtp-username">用户名（无认证时留空）</label>
              <input id="smtp-username" type="text" autocomplete="off"></div>
            <div class="field"><label for="smtp-secret-action">SMTP 密码 / 授权码</label>
              <select id="smtp-secret-action" aria-describedby="smtp-secret-state" autocomplete="off">
                <option value="keep">不修改</option><option value="replace">输入新密码</option>
                <option value="clear">清除已保存的密码</option>
              </select>
              <span id="smtp-secret-state" class="tip"></span></div>
            <div class="field" id="smtp-secret-field" hidden>
              <label for="smtp-secret">新密码 / 授权码</label>
              <input id="smtp-secret" type="password" autocomplete="new-password" required disabled></div>
          </div>
        </fieldset>
        <fieldset style="min-width:0;margin-bottom:0">
          <legend>4. 测试并启用</legend>
          <p class="muted" style="margin-top:0">至少启用一种通知方式。测试使用当前填写的渠道设置并发送一条实际通知，不会保存配置。</p>
          <div style="display:flex;flex-wrap:wrap;gap:8px">
            <button type="button" class="btn" id="monitor-test-pushplus">发送 PushPlus 测试</button>
            <button type="button" class="btn" id="monitor-test-smtp">发送邮件测试</button>
            <button type="button" class="btn primary" id="monitor-save">保存并启用监控</button>
          </div>
        </fieldset>
      </fieldset>
    </form>
    <div id="monitor-result" role="status" aria-live="polite" style="overflow-wrap:anywhere"></div>
  </div>
</main>
<noscript>此配置向导需要启用 JavaScript。</noscript>
"""

MONITOR_JS = r"""
(() => {
  const $ = (id) => document.getElementById(id);
  const channels = ['pushplus', 'smtp'];
  const secretKeys = { pushplus: 'token', smtp: 'password' };
  const ruleIds = ['interval_seconds', 'tps_threshold', 'low_samples', 'startup_timeout_seconds'];
  const smtpKeys = ['host', 'port', 'mode', 'username', 'sender', 'recipient'];
  let status = null;
  let initialized = false;
  let busy = false;
  let dirty = false;
  let syncing = false;

  try {
    const pal = localStorage.getItem('mc-theme');
    if (pal) document.documentElement.dataset.pal = pal;
  } catch (_) { /* 没有 localStorage 也能配置 */ }

  async function request(path = '', body) {
    const options = { cache: 'no-store', redirect: 'error' };
    if (body !== undefined) {
      options.method = 'POST';
      options.headers = { 'Content-Type': 'application/json', 'X-Mcauto-Monitor': '1' };
      options.body = JSON.stringify(body);
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 60000);
    try {
      options.signal = controller.signal;
      const response = await fetch('/api/monitor' + path, options);
      const data = await response.json().catch(() => null);
      if (!response.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : `HTTP ${response.status}`);
      }
      if (!data) throw new Error('面板未返回有效的监控数据');
      return data;
    } catch (error) {
      if (controller.signal.aborted) throw new Error('请求超时，请刷新状态后确认结果。');
      if (error instanceof TypeError) throw new Error('无法连接面板，请检查面板是否运行。');
      throw error;
    } finally {
      clearTimeout(timeout);
    }
  }

  function paintStatus() {
    const state = $('monitor-state');
    let label = '状态未知';
    let kind = 'off';
    if (status?.running) {
      label = `运行中${status.pid ? ` · PID ${status.pid}` : ''}`;
      kind = 'on';
    } else if (status) {
      label = status.installed ? '已安装 · 已停止' : '未安装';
    }
    state.textContent = label;
    state.className = 'pill ' + kind;
    $('monitor-status-note').textContent = status?.installed === false
      ? '监控是选装组件。请运行 mcauto monitor install 从 GitHub Release 安装，然后刷新状态。'
      : '监控独立运行，关闭面板不影响它。';
    $('monitor-refresh').disabled = busy;
    $('monitor-start').disabled = busy || !status?.installed || status.running || status.configured === false;
    $('monitor-stop').disabled = busy || !status?.running;
    $('monitor-editor').disabled = busy || !initialized || !status?.installed;
    const list = $('monitor-incidents');
    const rows = status?.plugin_incidents || [];
    const items = rows.map(({instance, component, reason, count, at}) => {
      const item = document.createElement('li');
      item.textContent = `${instance} · ${component} · ${reason} · ${count} 次 · ${new Date(at).toLocaleString()}`;
      return item;
    });
    if (!items.length) {
      const item = document.createElement('li');
      item.textContent = status?.running ? '本次监控尚未记录事件。' : '启动监控后显示本次运行记录。';
      items.push(item);
    }
    list.replaceChildren(...items);
  }

  function setValue(id, value) {
    const el = $(id);
    if (el && value !== undefined && value !== null) el.value = String(value);
  }

  function fillForm(config, force = false) {
    if (dirty && !force) return;
    syncing = true;
    const cfg = config || {};
    ruleIds.forEach((key) => setValue(key, cfg[key]));
    const settings = status.alert_settings || {};
    const saved = cfg.alert_settings || {};
    const labels = status.alert_labels || {};
    const sections = (status.instances || []).map(name => {
      const section = document.createElement('fieldset');
      section.dataset.instance = name;
      const legend = document.createElement('legend');
      legend.textContent = name;
      section.append(legend);
      for (const [kind, title] of Object.entries(labels)) {
        const label = document.createElement('label');
        label.style.display = 'block';
        const check = document.createElement('input');
        check.type = 'checkbox';
        check.dataset.alert = kind;
        check.checked = settings[name]?.[kind] === true;
        check.defaultChecked = check.checked;
        check.dataset.overridden = String(Object.hasOwn(saved[name] || {}, kind));
        label.append(check, ' ' + title);
        section.append(label);
      }
      return section;
    });
    $('monitor-alert-settings').replaceChildren(...(sections.length ? sections : ['暂无实例']));
    const push = cfg.pushplus || {};
    setValue('pushplus-topic', push.topic || '');
    $('pushplus-secret-state').textContent = push.token_set ? '已保存 Token（不会显示）' : '未设置 Token';
    const smtp = cfg.smtp || {};
    smtpKeys.forEach((key) => setValue('smtp-' + key.replace('_', '-'), smtp[key]));
    $('smtp-secret-state').textContent = smtp.password_set ? '已保存密码（不会显示）' : '未设置密码';
    if (!initialized) {
      setValue('interval_seconds', cfg.interval_seconds ?? 10);
      setValue('tps_threshold', cfg.tps_threshold ?? 15);
      setValue('low_samples', cfg.low_samples ?? 3);
      setValue('startup_timeout_seconds', cfg.startup_timeout_seconds ?? 900);
      setValue('smtp-port', smtp.port ?? 465);
      setValue('smtp-mode', smtp.mode || 'tls');
      initialized = true;
    }
    syncing = false;
    dirty = false;
  }

  function updateSecretField(channel) {
    const select = $(channel + '-secret-action');
    const field = $(channel + '-secret-field');
    const input = $(channel + '-secret');
    const replacing = select.value === 'replace';
    field.hidden = !replacing;
    input.disabled = !replacing;
    input.required = replacing;
    if (!replacing) input.value = '';
  }

  function formConfig() {
    const cfg = {};
    ruleIds.forEach((key) => {
      const input = $(key);
      cfg[key] = key === 'tps_threshold' ? Number(input.value) : Number.parseInt(input.value, 10);
    });
    cfg.alert_settings = { ...status.config.alert_settings };
    $('monitor-alert-settings').querySelectorAll('fieldset[data-instance]').forEach(section => {
      const name = section.dataset.instance;
      const overrides = Object.create(null);
      section.querySelectorAll('input[data-alert]').forEach(check => {
        if (check.checked !== check.defaultChecked || check.dataset.overridden === 'true') {
          overrides[check.dataset.alert] = check.checked;
        }
      });
      if (Object.keys(overrides).length) {
        Object.defineProperty(cfg.alert_settings, name, { value: overrides, enumerable: true });
      }
    });
    cfg.pushplus = { topic: $('pushplus-topic').value.trim() };
    cfg.smtp = {};
    smtpKeys.forEach((key) => {
      const input = $('smtp-' + key.replace('_', '-'));
      cfg.smtp[key] = key === 'port' ? Number.parseInt(input.value, 10) : input.value.trim();
    });
    for (const channel of channels) {
      const action = $(channel + '-secret-action').value;
      if (action === 'replace') cfg[channel][secretKeys[channel]] = $(channel + '-secret').value;
      else if (action === 'clear') cfg[channel][secretKeys[channel]] = '';
    }
    return cfg;
  }

  function selectedChannelConfig(channel) {
    const cfg = formConfig();
    return { channel, config: cfg };
  }

  function showResult(message, kind = '') {
    const el = $('monitor-result');
    el.className = 'toast ' + kind;
    el.textContent = message;
  }

  async function refresh(silent = false) {
    if (busy) return;
    busy = true;
    paintStatus();
    try {
      status = await request();
      fillForm(status.config);
      if (!silent) showResult('状态已刷新。', 'ok');
    } catch (error) {
      if (!silent) showResult(error.message, 'bad');
    } finally {
      busy = false;
      paintStatus();
    }
  }

  async function mutate(path, body, success) {
    if (busy) return;
    busy = true;
    paintStatus();
    try {
      const result = await request(path, body);
      status = result;
      if (status.config) fillForm(status.config, path === '/config');
      if (path === '/config') channels.forEach((channel) => {
        $(channel + '-secret-action').value = 'keep';
        updateSecretField(channel);
      });
      showResult(success, 'ok');
    } catch (error) {
      showResult(error.message, 'bad');
    } finally {
      busy = false;
      paintStatus();
    }
  }

  async function test(channel) {
    const form = $('monitor-form');
    if (!form.reportValidity() || busy) return;
    busy = true;
    paintStatus();
    try {
      const result = await request('/test', selectedChannelConfig(channel));
      showResult(`${channel === 'pushplus' ? 'PushPlus' : 'SMTP'} 测试：${result.detail || (result.ok ? '服务商已接受请求' : '失败')}`, result.ok ? 'ok' : 'bad');
    } catch (error) {
      showResult(error.message, 'bad');
    } finally {
      busy = false;
      paintStatus();
    }
  }

  $('monitor-form').addEventListener('submit', (event) => event.preventDefault());
  $('monitor-form').addEventListener('input', () => { if (!syncing) dirty = true; });
  $('monitor-form').addEventListener('change', () => { if (!syncing) dirty = true; });
  $('monitor-refresh').addEventListener('click', () => refresh());
  $('monitor-start').addEventListener('click', () => mutate('/start', {}, '监控已启动。'));
  $('monitor-stop').addEventListener('click', () => mutate('/stop', {}, '监控已停止。'));
  $('monitor-test-pushplus').addEventListener('click', () => test('pushplus'));
  $('monitor-test-smtp').addEventListener('click', () => test('smtp'));
  $('monitor-save').addEventListener('click', async () => {
    const form = $('monitor-form');
    if (!form.reportValidity()) return;
    await mutate('/config', formConfig(), '配置已保存，监控已启动。');
  });
  channels.forEach((channel) => $(channel + '-secret-action').addEventListener('change', () => updateSecretField(channel)));
  channels.forEach(updateSecretField);
  paintStatus();
  refresh();
  // Refresh the event feed without disabling the editor during background requests.
  setInterval(async () => {
    if (document.hidden || busy) return;
    const previous = status;
    try {
      const current = await request();
      if (busy || previous !== status) return;
      status = current;
      if (!initialized) fillForm(status.config);
      paintStatus();
    } catch (_) { /* Manual refresh exposes errors. */ }
  }, 10000);
})();
"""

