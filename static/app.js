const state = {
  repos: new Set(),
  allRepos: [],
  provider: 'all',
  range: 'all',
  month: '',
  granularity: 'week',
  author: 'all',
  branch: 'all',
  dir: 'all',
  page: 1,
  size: 20,
  q: '',
  commitAuthor: 'all',
  modalRow: null,
  customStart: '',
  customEnd: '',
  heatmapYear: null,
  heatmapYears: [],
  repoReloadTimer: null,
};

const charts = { trend: null, author: null, branch: null, dir: null };
let authorRows = [];
let authorRepos = [];
let lastCommitItems = [];
const authorSort = { key: 'commits', dir: 'desc' };
let lastStatus = null;
let lastCoverageTotal = null;
let lastCoverageDone = null;
let collectorRunning = false;
let lastDataAt = 0;
let loadSeq = 0;
let commitSeq = 0;
let heatmapSeq = 0;
let lastHeatmapData = null;
let lastAiData = null;
let heatmapResizeTimer = null;
let searchTimer = null;

const $ = (id) => document.getElementById(id);

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

function num(value) {
  return Number(value || 0).toLocaleString('zh-CN');
}

function setText(id, value) {
  const el = $(id);
  if (el) el.textContent = num(value);
}

function localISO(date) {
  const pad = (n) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

const FILTER_KEY = 'svn-dashboard.filters.v1';
let filtersRestored = false;
let filtersInitialized = false;
let restoreReposAll = false;
let filterSeq = 0;

function saveFilters() {
  try {
    const visible = visibleRepos();
    localStorage.setItem(FILTER_KEY, JSON.stringify({
      provider: state.provider,
      repos: [...state.repos],
      reposAll: state.repos.size > 0 && state.repos.size === visible.length,
      range: state.range,
      month: state.month,
      granularity: state.granularity,
      author: state.author,
      branch: state.branch,
      dir: state.dir,
      commitAuthor: state.commitAuthor,
      customStart: state.customStart,
      customEnd: state.customEnd,
      heatmapYear: state.heatmapYear,
    }));
  } catch (error) {
    /* 隐私模式或存储不可用时忽略 */
  }
}

function restoreFilters() {
  let saved = null;
  try {
    saved = JSON.parse(localStorage.getItem(FILTER_KEY) || 'null');
  } catch (error) {
    saved = null;
  }
  if (!saved || typeof saved !== 'object') return;
  if (['all', 'svn', 'github'].includes(saved.provider)) state.provider = saved.provider;
  if (Array.isArray(saved.repos)) {
    state.repos = new Set(saved.repos.filter((item) => typeof item === 'string'));
  }
  restoreReposAll = saved.reposAll === true;
  const ranges = ['today', 'week', 'lastweek', 'month', 'lastmonth', '30d', '90d', 'year', 'all', 'custom'];
  if (ranges.includes(saved.range)) state.range = saved.range;
  if (['day', 'week', 'month'].includes(saved.granularity)) state.granularity = saved.granularity;
  ['author', 'branch', 'dir', 'commitAuthor'].forEach((key) => {
    if (typeof saved[key] === 'string') state[key] = saved[key];
  });
  if (typeof saved.month === 'string') state.month = saved.month;
  if (typeof saved.customStart === 'string') state.customStart = saved.customStart;
  if (typeof saved.customEnd === 'string') state.customEnd = saved.customEnd;
  const year = Number(saved.heatmapYear);
  if (Number.isFinite(year) && year > 0) state.heatmapYear = year;
  filtersRestored = true;
}

function applyFilterUI() {
  [...$('provider-segmented').children].forEach((item) => {
    item.classList.toggle('active', item.dataset.provider === state.provider);
  });
  [...$('range-segmented').children].forEach((item) => {
    item.classList.toggle('active', item.dataset.range === state.range);
  });
  const custom = $('custom-range');
  custom.classList.toggle('hidden', state.range !== 'custom');
  if (state.range === 'custom') {
    if (!state.customStart) state.customStart = localISO(new Date(Date.now() - 29 * 86400000));
    if (!state.customEnd) state.customEnd = localISO(new Date());
    $('start-date').value = state.customStart;
    $('end-date').value = state.customEnd;
  }
  $('month-select').value = state.month || '';
  [...$('granularity-segmented').children].forEach((item) => {
    item.classList.toggle('active', item.dataset.gran === state.granularity);
  });
  ['author', 'branch', 'dir'].forEach((key) => {
    const select = $(`${key}-select`);
    if ([...select.options].some((option) => option.value === state[key])) {
      select.value = state[key];
    } else {
      select.value = 'all';
      state[key] = 'all';
    }
  });
  const commitSelect = $('commit-author-select');
  if ([...commitSelect.options].some((option) => option.value === state.commitAuthor)) {
    commitSelect.value = state.commitAuthor;
  } else {
    commitSelect.value = 'all';
    state.commitAuthor = 'all';
  }
  updateRepoPickerLabel();
}

function buildParams(extra = {}) {
  const params = new URLSearchParams();
  if (state.repos.size) {
    state.repos.forEach((name) => params.append('repo', name));
  } else {
    params.append('repo', '__none__');
  }
  if (state.provider !== 'all') params.set('provider', state.provider);
  params.set('range', state.range);
  if (state.range === 'custom') {
    if (state.customStart) params.set('start', state.customStart);
    if (state.customEnd) params.set('end', state.customEnd);
  }
  if (state.month) params.set('month', state.month);
  if (state.author !== 'all') params.set('author', state.author);
  if (state.branch !== 'all') params.set('branch', state.branch);
  if (state.dir !== 'all') params.set('dir', state.dir);
  Object.entries(extra).forEach(([key, value]) => params.set(key, value));
  return params;
}

async function getJSON(url, params) {
  const query = params ? `?${params.toString()}` : '';
  const response = await fetch(`${url}${query}`);
  if (!response.ok) throw new Error(`${url} 请求失败（${response.status}）`);
  return response.json();
}

async function postJSON(url, payload, { timeout = 60000 } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload || {}),
      signal: controller.signal,
    });
    let data = null;
    try {
      data = await response.json();
    } catch (error) {
      data = null;
    }
    if (!response.ok) {
      throw new Error((data && data.error) || `请求失败（${response.status}）`);
    }
    return data;
  } catch (error) {
    if (error.name === 'AbortError') throw new Error('请求超时');
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

function commitParams() {
  const params = buildParams();
  params.delete('author');
  if (state.commitAuthor !== 'all') params.set('author', state.commitAuthor);
  params.set('page', state.page);
  params.set('size', state.size);
  if (state.q) params.set('q', state.q);
  return params;
}

function heatmapParams() {
  const params = new URLSearchParams();
  if (state.repos.size) {
    state.repos.forEach((name) => params.append('repo', name));
  } else {
    params.append('repo', '__none__');
  }
  if (state.provider !== 'all') params.set('provider', state.provider);
  if (state.author !== 'all') params.set('author', state.author);
  if (state.branch !== 'all') params.set('branch', state.branch);
  if (state.dir !== 'all') params.set('dir', state.dir);
  if (state.heatmapYear) params.set('year', state.heatmapYear);
  return params;
}

/* ---------------- 初始化 ---------------- */

document.addEventListener('DOMContentLoaded', () => {
  if (window.Chart) {
    Chart.defaults.font.family = '-apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", system-ui, "PingFang SC", "Microsoft YaHei", sans-serif';
    Chart.defaults.color = '#86868b';
    Chart.register(emptyStatePlugin);
  }
  bindEvents();
  restoreFilters();
  init();
});

async function init() {
  try {
    await loadFilters();
    await loadAll();
  } catch (error) {
    showError(error);
  }
  loadAiStatus();
  pollStatus();
  setInterval(pollStatus, 5000);
}

function showError(error) {
  const el = $('collector-status');
  el.classList.remove('running', 'idle');
  el.classList.add('error');
  $('status-text').textContent = String(error && error.message ? error.message : error);
}

async function loadFilters() {
  const token = ++filterSeq;
  const params = new URLSearchParams();
  if (state.repos.size) {
    state.repos.forEach((name) => params.append('repo', name));
  } else if (filtersInitialized || filtersRestored) {
    params.append('repo', '__none__');
  }
  if (state.provider !== 'all') params.set('provider', state.provider);
  const data = await getJSON('/api/filters', params);
  if (token !== filterSeq) return;
  state.allRepos = data.repos || [];
  const visible = visibleRepos();
  const names = new Set(visible.map((repo) => repo.name));
  if (restoreReposAll) {
    state.repos = new Set(names);
    restoreReposAll = false;
  } else if (state.repos.size === 0 && !filtersRestored && !filtersInitialized) {
    state.repos = new Set(names);
  } else {
    state.repos = new Set([...state.repos].filter((name) => names.has(name)));
  }
  renderRepoPicker();
  fillSelect('author-select', data.authors || [], '全部作者');
  fillSelect('commit-author-select', data.authors || [], '全部作者');
  fillSelect('branch-select', data.branches || [], '全部分支');
  fillSelect('dir-select', data.dirs || [], '全部目录');
  fillMonthSelect(data.months || []);
  applyFilterUI();
  filtersInitialized = true;
}

async function reloadFiltersAndData() {
  try {
    await loadFilters();
  } catch (error) {
    showError(error);
    return;
  }
  await loadAll();
}

function visibleRepos() {
  return (state.allRepos || []).filter(
    (repo) => state.provider === 'all' || (repo.provider || 'svn') === state.provider,
  );
}

function updateRepoPickerLabel() {
  const visible = visibleRepos();
  const total = visible.length;
  const selected = visible.filter((repo) => state.repos.has(repo.name)).length;
  let text = '暂无仓库';
  if (total) {
    if (selected === total) text = `全部 ${total} 个仓库`;
    else if (selected === 0) text = '未选择仓库';
    else text = `已选 ${selected} / ${total}`;
  }
  $('repo-picker-label').textContent = text;
  $('repo-picker-count').textContent = total ? `已选 ${selected} / ${total}` : '';
  $('repo-picker-btn').classList.toggle('active', $('repo-picker-panel').classList.contains('hidden') === false);
}

function renderRepoPicker() {
  const list = $('repo-picker-list');
  const keyword = ($('repo-search').value || '').trim().toLowerCase();
  const repos = visibleRepos().filter(
    (repo) => !keyword || repo.name.toLowerCase().includes(keyword),
  );
  if (!repos.length) {
    list.innerHTML = '<div class="repo-picker-empty">没有匹配的仓库</div>';
    updateRepoPickerLabel();
    return;
  }
  list.innerHTML = repos.map((repo) => {
    const checked = state.repos.has(repo.name);
    const ref = repo.provider === 'github' ? 'GitHub' : `r${num(repo.last_rev)}`;
    return `
      <label class="repo-picker-item">
        <input type="checkbox" data-repo="${esc(repo.name)}"${checked ? ' checked' : ''}>
        <span class="repo-picker-name" title="${esc(repo.url)}">${esc(repo.name)}</span>
        <span class="repo-picker-ref">${ref}</span>
      </label>`;
  }).join('');
  updateRepoPickerLabel();
}

function openRepoPicker() {
  renderRepoPicker();
  $('repo-picker-panel').classList.remove('hidden');
  $('repo-picker-btn').setAttribute('aria-expanded', 'true');
  updateRepoPickerLabel();
  $('repo-search').focus();
}

function closeRepoPicker() {
  $('repo-picker-panel').classList.add('hidden');
  $('repo-picker-btn').setAttribute('aria-expanded', 'false');
  updateRepoPickerLabel();
}

function scheduleRepoReload() {
  clearTimeout(state.repoReloadTimer);
  state.repoReloadTimer = setTimeout(() => reloadFiltersAndData(), 250);
}

function fillSelect(id, values, allLabel) {
  const select = $(id);
  const current = select.value;
  select.innerHTML = '';
  const allOption = document.createElement('option');
  allOption.value = 'all';
  allOption.textContent = allLabel;
  select.appendChild(allOption);
  values.forEach((value) => {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = value;
    select.appendChild(option);
  });
  if ([...select.options].some((option) => option.value === current)) select.value = current;
}

function fillMonthSelect(months) {
  const select = $('month-select');
  const current = state.month || select.value;
  select.innerHTML = '';
  const allOption = document.createElement('option');
  allOption.value = '';
  allOption.textContent = '全部月份';
  select.appendChild(allOption);
  months.forEach((month) => {
    const option = document.createElement('option');
    option.value = month;
    option.textContent = `${month.slice(0, 4)}年${month.slice(5, 7)}月`;
    select.appendChild(option);
  });
  if (months.includes(current)) {
    select.value = current;
    state.month = current;
  } else {
    select.value = '';
    state.month = '';
  }
}

/* ---------------- 个人 AI 分析 ---------------- */

const AI_PRESETS = {
  week: '请基于当前筛选范围的数据生成一份研发周报：先总结整体情况，再列出主要工作、关键指标、风险和建议。',
  risk: '请分析当前数据中的异常和风险，例如提交集中在少数人、目录活跃度失衡、增删行异常等，并给出建议。',
  authors: '请对比作者工作量，指出负载是否均衡、是否存在集中风险，并给出建议。',
  dirs: '请分析目录/模块活跃度，指出热点模块和长期不活跃模块，并给出建议。',
};

/* 常用平台预设：选择平台后自动带出接口地址和候选模型 */
const AI_PLATFORMS = {
  deepseek: {
    baseUrl: 'https://api.deepseek.com/v1',
    models: ['deepseek-chat', 'deepseek-reasoner'],
  },
  openai: {
    baseUrl: 'https://api.openai.com/v1',
    models: ['gpt-4o-mini', 'gpt-4o', 'gpt-4.1-mini'],
  },
  moonshot: {
    baseUrl: 'https://api.moonshot.cn/v1',
    models: ['kimi-latest', 'moonshot-v1-32k', 'moonshot-v1-8k'],
  },
  zhipu: {
    baseUrl: 'https://open.bigmodel.cn/api/paas/v4',
    models: ['glm-4-plus', 'glm-4-flash', 'glm-4-air'],
  },
  qwen: {
    baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    models: ['qwen-plus', 'qwen-turbo', 'qwen-max'],
  },
  custom: { baseUrl: '', models: [] },
};

function matchAiPlatform(baseUrl) {
  const url = (baseUrl || '').trim().replace(/\/+$/, '').toLowerCase();
  if (!url) return 'deepseek';
  const hit = Object.entries(AI_PLATFORMS).find(
    ([key, item]) => key !== 'custom'
      && item.baseUrl.replace(/\/+$/, '').toLowerCase() === url,
  );
  return hit ? hit[0] : 'custom';
}

function applyAiPlatform(platform, { fillModel = true } = {}) {
  const config = AI_PLATFORMS[platform] || AI_PLATFORMS.custom;
  $('ai-platform').value = platform;
  if (platform !== 'custom') $('ai-base-url').value = config.baseUrl;
  $('ai-base-url-field').classList.toggle('hidden', platform !== 'custom');
  $('ai-model-options').innerHTML = config.models
    .map((name) => `<option value="${name}"></option>`)
    .join('');
  $('ai-model').placeholder = config.models[0] || '模型名称';
  if (fillModel) $('ai-model').value = config.models[0] || '';
}


function openAiWidget(open = true) {
  $('ai-panel').classList.toggle('hidden', !open);
  if (!open) return;
  const thread = $('ai-thread');
  thread.scrollTop = thread.scrollHeight;
}

async function loadAiStatus(openConfig = false) {
  try {
    const data = await getJSON('/api/ai/status');
    $('ai-fab').classList.remove('hidden');
    $('ai-base-url').value = data.base_url || '';
    $('ai-model').value = data.model || '';
    applyAiPlatform(matchAiPlatform(data.base_url), { fillModel: !data.model });
    $('ai-enabled').checked = !!data.enabled;
    $('ai-max-tokens').value = data.max_tokens || 1500;
    $('ai-api-key').value = '';
    $('ai-api-key').placeholder = data.key_masked
      ? `已保存 ${data.key_masked}，留空不修改`
      : '填写 API Key';
    $('ai-status-text').textContent = data.configured
      ? (data.enabled ? `已启用 · ${data.model}` : '已配置，未启用')
      : '未配置';
    $('ai-config-hint').textContent = data.configured
      ? 'Key 已保存，留空表示不修改'
      : 'Key 只保存在本机 ai.local.json';
    const showConfig = openConfig || !data.configured;
    $('ai-config').classList.toggle('hidden', !showConfig);
    if (!data.configured) openAiWidget(true);
  } catch (error) {
    $('ai-fab').classList.add('hidden');
    $('ai-panel').classList.add('hidden');
  }
}

function buildAiSnapshot(includeMessages) {
  if (!lastAiData) return null;
  const summary = lastAiData.summary || {};
  const trend = lastAiData.trend || {};
  const authors = lastAiData.authors || {};
  const branches = lastAiData.branches || {};
  const dirs = lastAiData.dirs || {};
  const commits = lastAiData.commits || {};
  return {
    generated_at: new Date().toISOString(),
    filters: {
      repos: [...state.repos],
      provider: state.provider,
      range: state.range,
      month: state.month,
      author: state.author,
      branch: state.branch,
      dir: state.dir,
      granularity: state.granularity,
      start: state.customStart,
      end: state.customEnd,
    },
    summary: summary.summary || null,
    range: summary.range || null,
    trend: (trend.items || []).slice(-120),
    authors: (authors.items || []).slice(0, 20).map((item) => ({
      author: item.author,
      commits: item.commits,
      added: item.added,
      deleted: item.deleted,
      total: item.total,
      files: item.files,
      active_days: item.active_days,
      last_date: item.last_date,
    })),
    branches: (branches.items || []).slice(0, 20),
    dirs: (dirs.items || []).slice(0, 20),
    commits: (commits.items || []).slice(0, 30).map((item) => {
      const row = {
        repo: item.repo,
        rev: item.rev,
        author: item.author,
        date: item.date,
        branch: item.branch,
        dir: item.top_dir,
        files: item.files,
        added: item.added,
        deleted: item.deleted,
      };
      if (includeMessages) row.message = String(item.message || '').slice(0, 300);
      return row;
    }),
  };
}

/* 对话消息：assistant 支持 Markdown 渲染与原文编辑 */
let aiMessages = [];

function renderInlineMarkdown(text) {
  const codes = [];
  let html = esc(text).replace(/`([^`]+)`/g, (match, code) => {
    codes.push(`<code>${code}</code>`);
    return `\u0000${codes.length - 1}\u0000`;
  });
  html = html
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/~~([^~]+)~~/g, '<del>$1</del>')
    .replace(/(^|[\s（(])\*([^*\n]+)\*(?=[\s）).,。，；：！？]|$)/g, '$1<em>$2</em>')
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noreferrer">$1</a>');
  return html.replace(/\u0000(\d+)\u0000/g, (match, index) => codes[Number(index)]);
}

/* 轻量 Markdown 渲染：先转义再生成标签，避免 HTML 注入 */
function renderMarkdown(source) {
  const lines = String(source || '').replace(/\r\n/g, '\n').split('\n');
  const out = [];
  let paragraph = [];
  let listOpen = false;
  let inCode = false;
  let codeLines = [];

  const closeParagraph = () => {
    if (!paragraph.length) return;
    out.push(`<p>${paragraph.map(renderInlineMarkdown).join('<br>')}</p>`);
    paragraph = [];
  };
  const closeList = () => {
    if (!listOpen) return;
    out.push('</div>');
    listOpen = false;
  };
  const closeBlocks = () => { closeParagraph(); closeList(); };
  const splitRow = (row) => row
    .trim()
    .replace(/^\|/, '')
    .replace(/\|$/, '')
    .split('|')
    .map((cell) => cell.trim());

  for (let i = 0; i < lines.length; i += 1) {
    const raw = lines[i];
    const line = raw.replace(/\t/g, '  ');
    if (/^```/.test(line.trim())) {
      closeBlocks();
      if (inCode) {
        out.push(`<pre><code>${esc(codeLines.join('\n'))}</code></pre>`);
        codeLines = [];
        inCode = false;
      } else {
        inCode = true;
      }
      continue;
    }
    if (inCode) { codeLines.push(raw); continue; }
    if (!line.trim()) { closeBlocks(); continue; }

    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      closeBlocks();
      const level = heading[1].length;
      out.push(`<h${level}>${renderInlineMarkdown(heading[2])}</h${level}>`);
      continue;
    }

    if (/^\s*([-*_])\s*(?:\1\s*){2,}$/.test(line)) {
      closeBlocks();
      out.push('<hr>');
      continue;
    }

    if (
      /^\s*\|.*\|\s*$/.test(line)
      && i + 1 < lines.length
      && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1])
    ) {
      closeBlocks();
      const headers = splitRow(line);
      const bodyRows = [];
      i += 2;
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) {
        bodyRows.push(splitRow(lines[i]));
        i += 1;
      }
      i -= 1;
      const headHtml = headers
        .map((cell) => `<th>${renderInlineMarkdown(cell)}</th>`)
        .join('');
      const bodyHtml = bodyRows
        .map((cells) => `<tr>${cells.map((cell) => `<td>${renderInlineMarkdown(cell)}</td>`).join('')}</tr>`)
        .join('');
      out.push(`<table class="ai-md-table"><thead><tr>${headHtml}</tr></thead><tbody>${bodyHtml}</tbody></table>`);
      continue;
    }

    const quote = line.match(/^\s*>\s?(.*)$/);
    if (quote) {
      closeBlocks();
      out.push(`<blockquote>${renderInlineMarkdown(quote[1])}</blockquote>`);
      continue;
    }

    const item = line.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
    if (item) {
      closeParagraph();
      if (!listOpen) {
        out.push('<div class="ai-md-list">');
        listOpen = true;
      }
      const level = Math.min(4, Math.floor(item[1].length / 2));
      const marker = /^\d/.test(item[2]) ? item[2] : '•';
      out.push(
        `<div class="ai-md-item" style="padding-left:${level * 16}px">`
        + `<span class="ai-md-marker">${marker}</span>${renderInlineMarkdown(item[3])}</div>`,
      );
      continue;
    }

    closeList();
    paragraph.push(line.trim());
  }
  if (inCode) out.push(`<pre><code>${esc(codeLines.join('\n'))}</code></pre>`);
  closeBlocks();
  return out.join('');
}

async function copyAiText(text, button) {
  try {
    await navigator.clipboard.writeText(text);
    button.textContent = '已复制';
  } catch (error) {
    button.textContent = '复制失败';
  }
  setTimeout(() => { button.textContent = '复制'; }, 1500);
}

function createAiButton(text, onClick) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'ai-copy';
  button.textContent = text;
  button.addEventListener('click', onClick);
  return button;
}

function renderAiThread() {
  const thread = $('ai-thread');
  thread.innerHTML = '';
  aiMessages.forEach((msg) => {
    const row = document.createElement('div');
    row.className = `ai-msg ai-msg-${msg.role}`;
    if (msg.error) row.classList.add('ai-msg-error');
    const bubble = document.createElement('div');
    bubble.className = 'ai-bubble';
    if (msg.pending) {
      bubble.classList.add('ai-pending');
      bubble.textContent = '分析中…';
      row.append(bubble);
      thread.append(row);
      return;
    }
    if (msg.role === 'assistant' && !msg.error) {
      const foot = document.createElement('div');
      foot.className = 'ai-msg-foot';
      if (msg.editing) {
        bubble.classList.add('ai-editing');
        const editor = document.createElement('textarea');
        editor.className = 'ai-edit-input';
        editor.value = msg.draft ?? msg.content;
        editor.rows = Math.min(24, Math.max(6, editor.value.split('\n').length + 1));
        editor.addEventListener('input', () => { msg.draft = editor.value; });
        bubble.append(editor);
        foot.append(
          createAiButton('保存', () => {
            msg.content = (msg.draft ?? msg.content).trim();
            msg.editing = false;
            msg.draft = null;
            renderAiThread();
          }),
          createAiButton('取消', () => {
            msg.editing = false;
            msg.draft = null;
            renderAiThread();
          }),
        );
      } else {
        bubble.classList.add('markdown');
        bubble.innerHTML = renderMarkdown(msg.content);
        foot.append(
          createAiButton('编辑', () => {
            msg.editing = true;
            msg.draft = msg.content;
            renderAiThread();
          }),
          createAiButton('复制', (event) => copyAiText(msg.content, event.currentTarget)),
        );
      }
      row.append(bubble, foot);
    } else {
      bubble.textContent = msg.content || '';
      row.append(bubble);
    }
    thread.append(row);
  });
  thread.scrollTop = thread.scrollHeight;
}

async function saveAiConfig({ silent = false } = {}) {
  const button = $('ai-save');
  if (!silent) {
    button.disabled = true;
    button.textContent = '保存中…';
  }
  try {
    await postJSON('/api/ai/settings', {
      enabled: $('ai-enabled').checked,
      base_url: $('ai-base-url').value.trim(),
      model: $('ai-model').value.trim(),
      api_key: $('ai-api-key').value,
      max_tokens: Number($('ai-max-tokens').value) || 1500,
    });
    $('ai-config-hint').textContent = '配置已保存';
    await loadAiStatus(false);
    return true;
  } catch (error) {
    $('ai-config-hint').textContent = error.message;
    return false;
  } finally {
    if (!silent) {
      button.disabled = false;
      button.textContent = '保存配置';
    }
  }
}

async function testAi() {
  if (!$('ai-enabled').checked) {
    $('ai-config-hint').textContent = '请先勾选「启用 AI」并填写配置';
    return;
  }
  const saved = await saveAiConfig({ silent: true });
  if (!saved) return;
  $('ai-config').classList.remove('hidden');
  openAiWidget(true);
  const button = $('ai-test');
  button.disabled = true;
  button.textContent = '测试中…';
  try {
    const data = await postJSON('/api/ai/test', {}, { timeout: 90000 });
    $('ai-config-hint').textContent = `连接正常：${data.answer}`;
  } catch (error) {
    $('ai-config-hint').textContent = error.message;
  } finally {
    button.disabled = false;
    button.textContent = '测试连接';
  }
}

async function runAi() {
  const prompt = $('ai-prompt').value.trim();
  if (!prompt) {
    $('ai-hint').textContent = '请输入分析指令';
    $('ai-prompt').focus();
    return;
  }
  const snapshot = buildAiSnapshot($('ai-include-messages').checked);
  if (!snapshot) {
    $('ai-hint').textContent = '统计数据还在加载，请稍后再试';
    return;
  }
  const history = aiMessages
    .filter((msg) => !msg.pending && !msg.error && msg.content)
    .map(({ role, content }) => ({ role, content }));
  const pending = { role: 'assistant', content: '', pending: true };
  aiMessages.push({ role: 'user', content: prompt }, pending);
  $('ai-prompt').value = '';
  renderAiThread();
  const button = $('ai-run');
  button.disabled = true;
  button.textContent = '发送中…';
  $('ai-hint').textContent = '正在请求 AI…';
  openAiWidget(true);
  try {
    const data = await postJSON(
      '/api/ai/analyze',
      { prompt, snapshot, history },
      { timeout: 180000 },
    );
    pending.pending = false;
    pending.content = data.answer || '';
    $('ai-hint').textContent = data.model ? `模型：${data.model}` : '分析完成';
  } catch (error) {
    pending.pending = false;
    pending.error = true;
    pending.content = error.message;
    $('ai-hint').textContent = '分析失败';
  } finally {
    button.disabled = false;
    button.textContent = '发送';
    renderAiThread();
  }
}

function previewAiData() {
  const snapshot = buildAiSnapshot($('ai-include-messages').checked);
  if (!snapshot) {
    $('ai-hint').textContent = '统计数据还在加载，请稍后再试';
    return;
  }
  const text = JSON.stringify(snapshot, null, 2);
  $('ai-preview-box').textContent = text;
  $('ai-preview-box').classList.remove('hidden');
  $('ai-hint').textContent = `预览约 ${text.length} 字符，确认后点击发送`;
}

/* ---------------- 事件绑定 ---------------- */

function bindEvents() {
  $('provider-segmented').addEventListener('click', (event) => {
    const button = event.target.closest('button[data-provider]');
    if (!button) return;
    state.provider = button.dataset.provider;
    [...$('provider-segmented').children].forEach((item) => {
      item.classList.toggle('active', item === button);
    });
    state.repos = new Set(visibleRepos().map((repo) => repo.name));
    state.author = 'all';
    state.branch = 'all';
    state.dir = 'all';
    state.commitAuthor = 'all';
    $('author-select').value = 'all';
    $('branch-select').value = 'all';
    $('dir-select').value = 'all';
    $('commit-author-select').value = 'all';
    renderRepoPicker();
    reloadFiltersAndData();
  });

  $('repo-picker-btn').addEventListener('click', (event) => {
    event.stopPropagation();
    if ($('repo-picker-panel').classList.contains('hidden')) openRepoPicker();
    else closeRepoPicker();
  });

  $('repo-picker-panel').addEventListener('click', (event) => event.stopPropagation());

  $('repo-search').addEventListener('input', renderRepoPicker);

  $('repo-picker-list').addEventListener('change', (event) => {
    const input = event.target.closest('input[data-repo]');
    if (!input) return;
    if (input.checked) state.repos.add(input.dataset.repo);
    else state.repos.delete(input.dataset.repo);
    updateRepoPickerLabel();
    saveFilters();
    scheduleRepoReload();
  });

  $('repo-select-all').addEventListener('click', () => {
    visibleRepos().forEach((repo) => state.repos.add(repo.name));
    renderRepoPicker();
    reloadFiltersAndData();
  });

  $('repo-clear').addEventListener('click', () => {
    state.repos.clear();
    renderRepoPicker();
    reloadFiltersAndData();
  });

  $('repo-picker-close').addEventListener('click', closeRepoPicker);

  document.addEventListener('click', (event) => {
    if ($('repo-picker-panel').classList.contains('hidden')) return;
    if (event.target.closest('.repo-picker')) return;
    closeRepoPicker();
  });

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') closeRepoPicker();
  });

  $('range-segmented').addEventListener('click', (event) => {
    const button = event.target.closest('button');
    if (!button) return;
    const range = button.dataset.range;
    state.range = range;
    state.month = '';
    $('month-select').value = '';
    [...$('range-segmented').children].forEach((item) => item.classList.toggle('active', item === button));
    const custom = $('custom-range');
    if (range === 'custom') {
      custom.classList.remove('hidden');
      if (!$('start-date').value) $('start-date').value = localISO(new Date(Date.now() - 29 * 86400000));
      if (!$('end-date').value) $('end-date').value = localISO(new Date());
      state.customStart = $('start-date').value;
      state.customEnd = $('end-date').value;
    } else {
      custom.classList.add('hidden');
    }
    loadAll();
  });

  $('apply-range').addEventListener('click', () => {
    state.customStart = $('start-date').value;
    state.customEnd = $('end-date').value;
    state.range = 'custom';
    state.month = '';
    $('month-select').value = '';
    [...$('range-segmented').children].forEach((item) => {
      item.classList.toggle('active', item.dataset.range === 'custom');
    });
    loadAll();
  });

  $('month-select').addEventListener('change', (event) => {
    state.month = event.target.value;
    if (state.month) {
      state.range = 'all';
      state.granularity = 'day';
      [...$('range-segmented').children].forEach((item) => {
        item.classList.toggle('active', item.dataset.range === 'all');
      });
      [...$('granularity-segmented').children].forEach((item) => {
        item.classList.toggle('active', item.dataset.gran === 'day');
      });
      $('custom-range').classList.add('hidden');
    }
    loadAll();
  });

  $('granularity-segmented').addEventListener('click', (event) => {
    const button = event.target.closest('button');
    if (!button) return;
    state.granularity = button.dataset.gran;
    [...$('granularity-segmented').children].forEach((item) => item.classList.toggle('active', item === button));
    loadTrendOnly();
  });

  $('heatmap-years').addEventListener('click', (event) => {
    const button = event.target.closest('button[data-year]');
    if (!button) return;
    state.heatmapYear = Number(button.dataset.year);
    loadHeatmapOnly();
  });

  window.addEventListener('resize', () => {
    if (!lastHeatmapData) return;
    clearTimeout(heatmapResizeTimer);
    heatmapResizeTimer = setTimeout(() => renderHeatmap(lastHeatmapData), 150);
  });

  ['author-select', 'branch-select', 'dir-select'].forEach((id) => {
    $(id).addEventListener('change', () => {
      state[id.replace('-select', '')] = $(id).value;
      if (id === 'author-select') {
        state.commitAuthor = $(id).value;
        $('commit-author-select').value = $(id).value;
        state.page = 1;
      }
      loadAll();
    });
  });

  $('commit-author-select').addEventListener('change', () => {
    state.commitAuthor = $('commit-author-select').value;
    state.page = 1;
    loadCommitsOnly();
  });

  $('author-table').addEventListener('click', (event) => {
    const header = event.target.closest('th.sortable');
    if (!header) return;
    const key = header.dataset.key;
    if (authorSort.key === key) {
      authorSort.dir = authorSort.dir === 'desc' ? 'asc' : 'desc';
    } else {
      authorSort.key = key;
      authorSort.dir = 'desc';
    }
    renderAuthorHead();
    drawAuthorTable();
  });

  $('export-authors').addEventListener('click', exportAuthors);
  $('export-commits').addEventListener('click', exportCommits);

  $('ai-save').addEventListener('click', () => saveAiConfig());
  $('ai-test').addEventListener('click', testAi);
  $('ai-run').addEventListener('click', runAi);
  $('ai-preview').addEventListener('click', previewAiData);
  $('ai-platform').addEventListener('change', () => {
    applyAiPlatform($('ai-platform').value);
  });
  $('ai-fab').addEventListener('click', () => {
    openAiWidget($('ai-panel').classList.contains('hidden'));
  });
  $('ai-close').addEventListener('click', () => openAiWidget(false));
  $('ai-config-toggle').addEventListener('click', () => {
    $('ai-config').classList.toggle('hidden');
    openAiWidget(true);
    if (!$('ai-config').classList.contains('hidden')) $('ai-platform').focus();
  });
  $('ai-presets').addEventListener('click', (event) => {
    const button = event.target.closest('button[data-ai-preset]');
    if (!button) return;
    const prompt = AI_PRESETS[button.dataset.aiPreset];
    if (!prompt) return;
    $('ai-prompt').value = prompt;
    $('ai-prompt').focus();
  });
  $('author-body').addEventListener('click', (event) => {
    const button = event.target.closest('button[data-export-author]');
    if (!button) return;
    exportAuthorCommits(button.dataset.exportAuthor);
  });

  $('commits-body').addEventListener('click', (event) => {
    const row = event.target.closest('tr[data-commit-index]');
    if (!row) return;
    openCommitModal(Number(row.dataset.commitIndex), row);
  });

  $('commits-body').addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const row = event.target.closest('tr[data-commit-index]');
    if (!row) return;
    event.preventDefault();
    openCommitModal(Number(row.dataset.commitIndex), row);
  });

  $('commit-modal-close').addEventListener('click', closeCommitModal);
  $('commit-modal').addEventListener('click', (event) => {
    if (event.target.closest('[data-close-modal]')) closeCommitModal();
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') closeCommitModal();
  });

  $('search-input').addEventListener('input', (event) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.q = event.target.value.trim();
      state.page = 1;
      loadCommitsOnly();
    }, 350);
  });

  $('prev-page').addEventListener('click', () => {
    if (state.page <= 1) return;
    state.page -= 1;
    loadCommitsOnly();
  });

  $('next-page').addEventListener('click', () => {
    state.page += 1;
    loadCommitsOnly();
  });

  $('refresh-btn').addEventListener('click', async () => {
    const button = $('refresh-btn');
    button.disabled = true;
    button.textContent = '正在触发…';
    try {
      await fetch('/api/collect', { method: 'POST' });
    } catch (error) {
      showError(error);
    }
    setTimeout(() => {
      button.disabled = false;
      button.textContent = '刷新数据';
      pollStatus();
    }, 800);
  });
}

/* ---------------- 加载数据 ---------------- */

async function loadAll({ resetPage = true } = {}) {
  saveFilters();
  if (resetPage) state.page = 1;
  const token = ++loadSeq;
  const [summary, trend, authors, branches, dirs, commits, heatmap] = await Promise.all([
    getJSON('/api/summary', buildParams()),
    getJSON('/api/trend', buildParams({ granularity: state.granularity })),
    getJSON('/api/authors', buildParams()),
    getJSON('/api/branches', buildParams()),
    getJSON('/api/dirs', buildParams()),
    getJSON('/api/commits', commitParams()),
    getJSON('/api/heatmap', heatmapParams()),
  ]);
  if (token !== loadSeq) return;
  lastDataAt = Date.now();
  lastAiData = { summary, trend, authors, branches, dirs, commits };
  renderSummary(summary);
  renderTrend(trend);
  renderAuthors(authors);
  renderAuthorTable(authors);
  renderBranches(branches);
  renderDirs(dirs);
  renderCommits(commits);
  renderHeatmap(heatmap);
}

async function loadTrendOnly() {
  saveFilters();
  const token = ++loadSeq;
  const data = await getJSON('/api/trend', buildParams({ granularity: state.granularity }));
  if (token !== loadSeq) return;
  if (lastAiData) lastAiData.trend = data;
  renderTrend(data);
}

async function loadCommitsOnly() {
  saveFilters();
  const token = ++commitSeq;
  const data = await getJSON('/api/commits', commitParams());
  if (token !== commitSeq) return;
  if (lastAiData) lastAiData.commits = data;
  renderCommits(data);
}

async function loadHeatmapOnly() {
  saveFilters();
  const token = ++heatmapSeq;
  const data = await getJSON('/api/heatmap', heatmapParams());
  if (token !== heatmapSeq) return;
  renderHeatmap(data);
}

function renderHeatmapYears() {
  const years = state.heatmapYears.length
    ? state.heatmapYears
    : [state.heatmapYear || new Date().getFullYear()];
  $('heatmap-years').innerHTML = years
    .map(
      (year) =>
        `<button type="button" class="${Number(year) === Number(state.heatmapYear) ? 'active' : ''}" data-year="${year}">${year}</button>`
    )
    .join('');
}

function renderHeatmap(data) {
  lastHeatmapData = data;
  const year = Number(data.year || new Date().getFullYear());
  state.heatmapYear = year;
  state.heatmapYears = (data.years || []).map(Number);
  renderHeatmapYears();

  const total = Number(data.total || 0);
  $('heatmap-summary').textContent = `${year} 年共 ${num(total)} 次提交`;

  const counts = new Map();
  (data.items || []).forEach((item) => {
    counts.set(item.day, Number(item.commits || 0));
  });
  const max = Math.max(1, ...counts.values());
  const firstDay = new Date(year, 0, 1).getDay();
  const isLeap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const daysInYear = isLeap ? 366 : 365;
  const weeks = Math.ceil((firstDay + daysInYear) / 7);
  const pad = (value) => String(value).padStart(2, '0');

  const scrollEl = document.querySelector('.heatmap-scroll');
  const available = scrollEl ? scrollEl.clientWidth : 0;
  const cellSize = available > 100
    ? Math.max(8, Math.min(20, Math.floor((available - (weeks - 1) * 3) / weeks)))
    : 11;
  $('heatmap-layout').style.setProperty('--cell', `${cellSize}px`);

  const weekColumns = [];
  for (let week = 0; week < weeks; week += 1) {
    let cells = '';
    for (let day = 0; day < 7; day += 1) {
      const offset = week * 7 + day - firstDay;
      if (offset < 0 || offset >= daysInYear) {
        cells += '<span class="heatmap-cell empty"></span>';
        continue;
      }
      const date = new Date(year, 0, 1 + offset);
      const key = `${year}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
      const count = counts.get(key) || 0;
      const level = count === 0 ? 0 : Math.min(4, Math.max(1, Math.ceil((count / max) * 4)));
      const title = `${key}：${count} 次提交`;
      cells += `<span class="heatmap-cell level${level}" title="${esc(title)}"></span>`;
    }
    weekColumns.push(`<div class="heatmap-week">${cells}</div>`);
  }

  const monthLabels = [];
  let dayOffset = 0;
  for (let month = 0; month < 12; month += 1) {
    const weekIndex = Math.floor((firstDay + dayOffset) / 7);
    monthLabels.push(
      `<span class="heatmap-month-label" style="grid-column:${weekIndex + 1}">${month + 1}月</span>`
    );
    dayOffset += new Date(year, month + 1, 0).getDate();
  }

  $('heatmap-layout').innerHTML = `
    <div class="heatmap-weekdays">
      <span></span><span>一</span><span></span><span>三</span><span></span><span>五</span><span></span>
    </div>
    <div class="heatmap-main">
      <div class="heatmap-months">${monthLabels.join('')}</div>
      <div class="heatmap-weeks">${weekColumns.join('')}</div>
    </div>`;

  let longestStreak = 0;
  let currentStreak = 0;
  for (let offset = 0; offset < daysInYear; offset += 1) {
    const date = new Date(year, 0, 1 + offset);
    const key = `${year}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
    if ((counts.get(key) || 0) > 0) {
      currentStreak += 1;
      longestStreak = Math.max(longestStreak, currentStreak);
    } else {
      currentStreak = 0;
    }
  }
  let maxEntry = null;
  counts.forEach((count, day) => {
    if (!maxEntry || count >= maxEntry[1]) maxEntry = [day, count];
  });
  const activeDays = counts.size;
  const average = activeDays ? (total / activeDays).toFixed(1) : '0';

  $('heatmap-stats').innerHTML = `
    <div class="heatmap-stat">
      <span>活跃天数</span>
      <strong>${num(activeDays)} 天</strong>
    </div>
    <div class="heatmap-stat">
      <span>日均提交</span>
      <strong>${average} 次</strong>
      <small>按活跃日计算</small>
    </div>
    <div class="heatmap-stat">
      <span>单日最高</span>
      <strong>${num(maxEntry ? maxEntry[1] : 0)} 次</strong>
      <small>${esc(maxEntry ? maxEntry[0] : '—')}</small>
    </div>
    <div class="heatmap-stat">
      <span>最长连续提交</span>
      <strong>${num(longestStreak)} 天</strong>
    </div>`;
}

function renderSummary(data) {
  const summary = data.summary || {};
  setText('kpi-commits', summary.commits);
  setText('kpi-added', summary.added);
  setText('kpi-deleted', summary.deleted);
  setText('kpi-files', summary.files);
  setText('kpi-authors', summary.authors);
  updateCoverage(data.coverage || {});
  if (lastCoverageTotal === null) lastCoverageTotal = (data.coverage || {}).total ?? 0;
  if (lastCoverageDone === null) lastCoverageDone = (data.coverage || {}).done ?? 0;
}

function updateCoverage(coverage) {
  const total = Number(coverage.total || 0);
  const done = Number(coverage.done || 0);
  const failed = Number(coverage.failed || 0);
  const partial = done < total;
  let text = '增删行统计准备中…';
  if (total > 0) {
    const percent = Math.round((done / total) * 100);
    text = `增删行统计：已完成 ${num(done)} / ${num(total)} 个提交（${percent}%）`;
    if (failed > 0) text += `，失败 ${num(failed)}`;
    if (partial) text += '，当前为部分数据，完成前数值会持续变化';
  }
  $('coverage-text').textContent = text;
  $('coverage-fill').style.width = total > 0 ? `${(done / total) * 100}%` : '0%';
  $('coverage-bar').classList.toggle('recalculating', partial && collectorRunning);
}

/* ---------------- 图表 ---------------- */

const chartColors = ['#0071e3', '#5ac8fa', '#8e8e93', '#c7c7cc', '#48484a', '#a1a1a6', '#64d2ff', '#30d158', '#ff9f0a', '#ff375f'];

const emptyStatePlugin = {
  id: 'emptyState',
  afterDraw(chart) {
    const datasets = chart.data.datasets || [];
    const hasData = datasets.some((dataset) => (dataset.data || []).some((value) => Number(value) !== 0));
    if (hasData) return;
    const { ctx, chartArea } = chart;
    if (!chartArea) return;
    ctx.save();
    ctx.fillStyle = '#86868b';
    ctx.font = '13px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText('暂无数据', (chartArea.left + chartArea.right) / 2, (chartArea.top + chartArea.bottom) / 2);
    ctx.restore();
  },
};

function destroyChart(name) {
  if (charts[name]) {
    charts[name].destroy();
    charts[name] = null;
  }
}

function renderTrend(data) {
  const items = data.items || [];
  const labels = items.map((item) => item.bucket);
  const added = items.map((item) => item.added);
  const deleted = items.map((item) => -(item.deleted || 0));
  const commits = items.map((item) => item.commits);

  destroyChart('trend');
  charts.trend = new Chart($('trend-chart').getContext('2d'), {
    type: 'line',
    data: {
      labels,
      datasets: [
        {
          label: '新增行', data: added, borderColor: '#34c759', backgroundColor: 'rgba(52,199,89,.10)',
          fill: true, tension: 0.32, pointRadius: 2, pointHoverRadius: 4, borderWidth: 2, yAxisID: 'y',
        },
        {
          label: '删除行', data: deleted, borderColor: '#ff3b30', backgroundColor: 'rgba(255,59,48,.08)',
          fill: true, tension: 0.32, pointRadius: 2, pointHoverRadius: 4, borderWidth: 2, yAxisID: 'y',
        },
        {
          label: '提交次数', data: commits, borderColor: '#0071e3', backgroundColor: 'rgba(0,113,227,.10)',
          fill: false, tension: 0.32, pointRadius: 2, pointHoverRadius: 4, borderWidth: 2, yAxisID: 'y1',
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { position: 'top', align: 'end', labels: { usePointStyle: true, boxWidth: 8 } },
        tooltip: {
          callbacks: {
            label: (context) => {
              const value = context.dataset.label === '删除行'
                ? Math.abs(context.parsed.y)
                : context.parsed.y;
              return `${context.dataset.label}：${num(value)}`;
            },
          },
        },
      },
      scales: {
        x: {
          grid: { display: false },
          ticks: { maxRotation: 0, autoSkip: true, maxTicksLimit: 10, autoSkipPadding: 12, font: { size: 11 } },
        },
        y: {
          position: 'left',
          grid: { color: '#f0f0f2' },
          ticks: {
            callback: (value) => {
              const abs = Math.abs(value);
              return abs >= 10000 ? `${(value / 10000).toFixed(1)}万` : num(value);
            },
          },
          title: { display: true, text: '行数', color: '#86868b' },
        },
        y1: {
          position: 'right',
          grid: { display: false },
          ticks: { precision: 0 },
          title: { display: true, text: '提交次数', color: '#86868b' },
        },
      },
    },
  });
}

function renderAuthors(data) {
  const items = (data.items || []).slice(0, 20);
  destroyChart('author');
  charts.author = new Chart($('author-chart').getContext('2d'), {
    type: 'bar',
    data: {
      labels: items.map((item) => item.author),
      datasets: [{
        label: '提交次数',
        data: items.map((item) => item.commits),
        backgroundColor: '#0071e3',
        hoverBackgroundColor: '#0077ed',
        borderRadius: 6,
        maxBarThickness: 20,
      }],
    },
    options: {
      indexAxis: 'y',
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            label: (context) => `提交 ${num(context.parsed.x)} 次`,
            afterLabel: (context) => {
              const item = items[context.dataIndex] || {};
              return `新增 ${num(item.added)} 行 / 删除 ${num(item.deleted)} 行`;
            },
          },
        },
      },
      scales: {
        x: { grid: { color: '#f0f0f2' }, ticks: { precision: 0 } },
        y: { grid: { display: false }, ticks: { font: { size: 11 } } },
      },
    },
  });
}

function parseRepoKey(key) {
  const rest = key.slice(5);
  const index = rest.lastIndexOf(':');
  return { name: rest.slice(0, index), metric: rest.slice(index + 1) };
}

function renderAuthorTable(data) {
  authorRepos = data.repos || [];
  if (authorSort.key.startsWith('repo:')) {
    const { name } = parseRepoKey(authorSort.key);
    if (!authorRepos.includes(name)) {
      authorSort.key = 'commits';
      authorSort.dir = 'desc';
    }
  }
  authorRows = (data.items || []).map((item) => ({
    ...item,
    total: Number(item.total || Number(item.added || 0) + Number(item.deleted || 0)),
  }));
  renderAuthorHead();
  drawAuthorTable();
}

function renderAuthorHead() {
  const showRepos = authorRepos.length > 1;
  const span = showRepos ? ' rowspan="2"' : '';
  const arrow = (key) => (authorSort.key === key ? (authorSort.dir === 'desc' ? '↓' : '↑') : '');
  const active = (key) => (authorSort.key === key ? ' active' : '');
  const repoGroups = showRepos
    ? authorRepos.map((name) => `<th colspan="3" class="repo-group">${esc(name)}</th>`).join('')
    : '';
  const repoSubHeaders = showRepos
    ? authorRepos.map((name) => {
        const commitKey = `repo:${name}:commits`;
        const addedKey = `repo:${name}:added`;
        const deletedKey = `repo:${name}:deleted`;
        return `<th class="num sortable repo-th${active(commitKey)}" data-key="${esc(commitKey)}">提交<span class="arrow">${arrow(commitKey)}</span></th>
                <th class="num sortable repo-th${active(addedKey)}" data-key="${esc(addedKey)}">新增<span class="arrow">${arrow(addedKey)}</span></th>
                <th class="num sortable repo-th${active(deletedKey)}" data-key="${esc(deletedKey)}">删除<span class="arrow">${arrow(deletedKey)}</span></th>`;
      }).join('')
    : '';
  const subRow = showRepos ? `<tr>${repoSubHeaders}</tr>` : '';
  $('author-head').innerHTML = `
    <tr>
      <th${span} class="rank-col">#</th>
      <th${span}>作者</th>
      ${repoGroups}
      <th${span} class="num sortable${active('commits')}" data-key="commits">总提交数<span class="arrow">${arrow('commits')}</span></th>
      <th${span} class="num sortable${active('added')}" data-key="added">新增行<span class="arrow">${arrow('added')}</span></th>
      <th${span} class="num sortable${active('deleted')}" data-key="deleted">删除行<span class="arrow">${arrow('deleted')}</span></th>
      <th${span} class="num sortable${active('total')}" data-key="total">影响行数<span class="arrow">${arrow('total')}</span></th>
      <th${span} class="num sortable${active('files')}" data-key="files">变更文件<span class="arrow">${arrow('files')}</span></th>
      <th${span} class="num sortable${active('active_days')}" data-key="active_days">活跃天数<span class="arrow">${arrow('active_days')}</span></th>
      <th${span}>最近提交</th>
      <th${span} class="export-col">导出</th>
    </tr>
    ${subRow}`;
}

function authorSortValue(row, key) {
  if (key.startsWith('repo:')) {
    const { name, metric } = parseRepoKey(key);
    const stats = (row.repo_stats || {})[name] || {};
    return Number(stats[metric] || 0);
  }
  return Number(row[key] || 0);
}

function drawAuthorTable() {
  const tbody = $('author-body');
  const showRepos = authorRepos.length > 1;
  const columnCount = 10 + (showRepos ? authorRepos.length * 3 : 0);
  if (!authorRows.length) {
    tbody.innerHTML = `<tr><td colspan="${columnCount}" class="empty">当前筛选条件下暂无作者数据</td></tr>`;
    return;
  }
  const rows = [...authorRows].sort((a, b) => {
    const left = authorSortValue(a, authorSort.key);
    const right = authorSortValue(b, authorSort.key);
    return authorSort.dir === 'asc' ? left - right : right - left;
  });
  tbody.innerHTML = rows.map((row, index) => {
    const rankClass = index < 3 ? ` top${index + 1}` : '';
    const repoCells = showRepos
      ? authorRepos.map((name) => {
          const stats = (row.repo_stats || {})[name] || {};
          const commits = Number(stats.commits || 0);
          const added = Number(stats.added || 0);
          const deleted = Number(stats.deleted || 0);
          return `<td class="num repo-cell${commits ? '' : ' zero'}">${commits ? num(commits) : '—'}</td>
                  <td class="num repo-cell added${added ? '' : ' zero'}">${added ? num(added) : '—'}</td>
                  <td class="num repo-cell deleted${deleted ? '' : ' zero'}">${deleted ? num(deleted) : '—'}</td>`;
        }).join('')
      : '';
    return `
      <tr>
        <td><span class="rank${rankClass}">${index + 1}</span></td>
        <td class="author-name">${esc(row.author)}</td>
        ${repoCells}
        <td class="num">${num(row.commits)}</td>
        <td class="num added">${num(row.added)}</td>
        <td class="num deleted">${num(row.deleted)}</td>
        <td class="num total-lines">${num(row.total)}</td>
        <td class="num">${num(row.files)}</td>
        <td class="num">${num(row.active_days)}</td>
        <td class="last-date">${esc((row.last_date || '').slice(0, 16))}</td>
        <td class="export-cell"><button class="ghost-btn" data-export-author="${esc(row.author)}">导出</button></td>
      </tr>`;
  }).join('');
}

function openCommitModal(index, row) {
  const item = lastCommitItems[index];
  if (!item) return;
  const version = item.provider === 'github' && item.external_id
    ? item.external_id
    : `r${num(item.rev)}`;
  const statusMap = { done: '已统计', pending: '待统计', failed: '失败' };
  const added = item.added == null ? '—' : num(item.added);
  const deleted = item.deleted == null ? '—' : num(item.deleted);
  $('commit-modal-title').textContent = `${item.repo} · ${version}`;
  $('commit-modal-meta').innerHTML = `
    <div><span>仓库</span><strong>${esc(item.repo)}</strong></div>
    <div><span>类型</span><strong>${item.provider === 'github' ? 'Git' : 'SVN'}</strong></div>
    <div><span>版本 / 提交</span><strong>${esc(version)}</strong></div>
    <div><span>作者</span><strong>${esc(item.author || '—')}</strong></div>
    <div><span>提交时间</span><strong>${esc(item.date || '—')}</strong></div>
    <div><span>分支</span><strong>${esc(item.branch || '—')}</strong></div>
    <div><span>目录</span><strong>${esc(item.top_dir || '—')}</strong></div>
    <div><span>变更文件</span><strong>${num(item.files)}</strong></div>
    <div><span>新增 / 删除</span><strong class="change-values"><span class="modal-added">+${added}</span><span class="change-sep">/</span><span class="modal-deleted">-${deleted}</span></strong></div>
    <div><span>统计状态</span><strong>${esc(statusMap[item.line_status] || item.line_status || '—')}</strong></div>
  `;
  $('commit-modal-message').textContent = item.message || '（无提交说明）';
  state.modalRow = row;
  $('commit-modal').classList.remove('hidden');
  document.body.classList.add('modal-open');
  $('commit-modal-close').focus();
}

function closeCommitModal() {
  const modal = $('commit-modal');
  if (modal.classList.contains('hidden')) return;
  modal.classList.add('hidden');
  document.body.classList.remove('modal-open');
  if (state.modalRow) state.modalRow.focus();
  state.modalRow = null;
}

function renderBranches(data) {
  const items = data.items || [];
  destroyChart('branch');
  charts.branch = new Chart($('branch-chart').getContext('2d'), {
    type: 'doughnut',
    data: {
      labels: items.map((item) => item.branch),
      datasets: [{
        data: items.map((item) => item.commits),
        backgroundColor: chartColors,
        borderColor: '#fff',
        borderWidth: 2,
        hoverOffset: 6,
      }],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      cutout: '62%',
      plugins: {
        legend: { position: 'bottom', labels: { usePointStyle: true, boxWidth: 8 } },
        tooltip: {
          callbacks: {
            label: (context) => {
              const item = items[context.dataIndex] || {};
              return `${item.branch}：${num(item.commits)} 次提交 / ${num(item.files)} 个文件`;
            },
          },
        },
      },
    },
  });
}

function renderDirs(data) {
  const items = data.items || [];
  destroyChart('dir');
  charts.dir = new Chart($('dir-chart').getContext('2d'), {
    type: 'bar',
    data: {
      labels: items.map((item) => item.name),
      datasets: [{
        label: '提交次数',
        data: items.map((item) => item.commits),
        backgroundColor: '#5ac8fa',
        hoverBackgroundColor: '#0071e3',
        borderRadius: 6,
        maxBarThickness: 18,
      }],
    },
    options: {
      indexAxis: 'y',
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            label: (context) => {
              const item = items[context.dataIndex] || {};
              return `${item.name}：${num(item.commits)} 次提交 / ${num(item.files)} 个文件`;
            },
          },
        },
      },
      scales: {
        x: { grid: { color: '#f0f0f2' }, ticks: { precision: 0 } },
        y: { grid: { display: false }, ticks: { font: { size: 11 } } },
      },
    },
  });
}

/* ---------------- 提交明细 ---------------- */

function downloadExport(url) {
  const link = document.createElement('a');
  link.href = url;
  link.download = '';
  document.body.appendChild(link);
  link.click();
  link.remove();
}

function exportParams() {
  const params = buildParams();
  if (state.q) params.set('q', state.q);
  return params;
}

function exportCommits() {
  const params = buildParams();
  params.delete('author');
  if (state.commitAuthor !== 'all') params.set('author', state.commitAuthor);
  if (state.q) params.set('q', state.q);
  downloadExport(`/api/export/commits.xlsx?${params.toString()}`);
}

function exportAuthors() {
  downloadExport(`/api/export/authors.xlsx?${exportParams().toString()}`);
}

function exportAuthorCommits(author) {
  const params = exportParams();
  params.set('author', author);
  downloadExport(`/api/export/commits.xlsx?${params.toString()}`);
}

function renderCommits(data) {
  const items = data.items || [];
  const total = Number(data.total || 0);
  const size = Number(data.size || state.size);
  const pages = Math.max(1, Math.ceil(total / size));
  if (data.page) state.page = Number(data.page);

  $('table-total').textContent = `共 ${num(total)} 条提交`;
  $('page-info').textContent = `第 ${num(state.page)} / ${num(pages)} 页`;
  $('prev-page').disabled = state.page <= 1;
  $('next-page').disabled = state.page >= pages;

  const tbody = $('commits-body');
  if (!items.length) {
    tbody.innerHTML = '<tr><td colspan="9" class="empty">当前筛选条件下暂无提交数据</td></tr>';
    return;
  }
  lastCommitItems = items;

  const badgeMap = {
    done: ['done', '已统计'],
    pending: ['pending', '待统计'],
    failed: ['failed', '失败'],
  };

  tbody.innerHTML = items.map((row, index) => {
    const [badgeClass, badgeText] = badgeMap[row.line_status] || ['pending', row.line_status || '未知'];
    const added = row.added == null ? '—' : num(row.added);
    const deleted = row.deleted == null ? '—' : num(row.deleted);
    const version = row.provider === 'github' && row.external_id
      ? row.external_id.slice(0, 7)
      : `r${num(row.rev)}`;
    return `
      <tr class="commit-row" data-commit-index="${index}" tabindex="0" aria-label="查看提交详情">
        <td><span class="repo-tag">${esc(row.repo)}</span></td>
        <td>${esc(version)}</td>
        <td>${esc(row.author)}</td>
        <td>${esc((row.date || '').slice(0, 16))}</td>
        <td class="msg">${esc(row.message || '')}</td>
        <td class="num">${num(row.files)}</td>
        <td class="num added">${added}</td>
        <td class="num deleted">${deleted}</td>
        <td><span class="badge ${badgeClass}">${esc(badgeText)}</span></td>
      </tr>`;
  }).join('');
}

/* ---------------- 状态轮询 ---------------- */

async function pollStatus() {
  try {
    const data = await getJSON('/api/status');
    const collector = data.collector || {};
    collectorRunning = Boolean(collector.running);
    updateStatus(collector);
    updateCoverage(data.coverage || {});

    const coverage = data.coverage || {};
    const finished = lastStatus && lastStatus.running && !collector.running;
    const coverageTotal = Number(coverage.total || 0);
    const coverageDone = Number(coverage.done || 0);
    const totalChanged = lastCoverageTotal !== null && coverageTotal !== lastCoverageTotal;
    const doneDropped = lastCoverageDone !== null && coverageDone < lastCoverageDone;
    const stale = collector.running && Date.now() - lastDataAt > 30000;

    if (finished || totalChanged || doneDropped) {
      lastCoverageTotal = coverageTotal;
      lastCoverageDone = coverageDone;
      loadFilters().then(() => loadAll({ resetPage: false })).catch(showError);
    } else if (stale) {
      loadAll({ resetPage: false }).catch(() => {});
    }
    lastCoverageDone = coverageDone;
    lastStatus = collector;
  } catch (error) {
    showError(error);
  }
}

function updateStatus(collector) {
  const el = $('collector-status');
  el.classList.remove('running', 'idle', 'error');
  if (collector.running) {
    el.classList.add('running');
    $('status-text').textContent = collector.message || '采集中…';
  } else if (collector.phase === 'error' || (collector.last_error && !collector.running)) {
    el.classList.add('error');
    $('status-text').textContent = `采集异常：${String(collector.last_error || '').slice(0, 60)}`;
  } else {
    el.classList.add('idle');
    $('status-text').textContent = collector.last_finished
      ? `数据已更新 · ${collector.last_finished}`
      : '等待采集';
  }
}
