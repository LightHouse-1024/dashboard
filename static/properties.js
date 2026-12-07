const state = {
  repos: [],
  current: '',
  data: null,
  search: '',
  seq: 0,
  loading: false,
};

const $ = (id) => document.getElementById(id);

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

async function getJSON(url) {
  const response = await fetch(url);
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
}

document.addEventListener('DOMContentLoaded', () => {
  bindEvents();
  init();
});

async function init() {
  try {
    const data = await getJSON('/api/filters');
    state.repos = (data.repos || []).filter((repo) => repo.provider !== 'github');
    renderRepoChips();
    if (state.repos.length) {
      selectRepo(state.repos[0].name);
    } else {
      $('prop-meta').textContent = '暂无 SVN 仓库可查看属性';
      $('repo-chips').innerHTML = '<span class="muted">暂无 SVN 仓库</span>';
    }
  } catch (error) {
    showError(error);
  }
}

function bindEvents() {
  $('repo-chips').addEventListener('click', (event) => {
    const chip = event.target.closest('.chip');
    if (!chip) return;
    selectRepo(chip.dataset.repo);
  });

  $('prop-search').addEventListener('input', (event) => {
    state.search = event.target.value.trim();
    if (state.data) renderCards();
  });

  $('refresh-props').addEventListener('click', () => {
    if (!state.current || state.loading) return;
    selectRepo(state.current, true);
  });

  $('prop-content').addEventListener('click', (event) => {
    const button = event.target.closest('.copy-btn');
    if (!button) return;
    const item = button.closest('.prop-item');
    const value = item ? item.querySelector('.prop-value').textContent : '';
    copyText(value, button);
  });
}

function renderRepoChips() {
  const container = $('repo-chips');
  container.innerHTML = '';
  if (!state.repos.length) {
    container.innerHTML = '<span class="muted">配置中暂无仓库</span>';
    return;
  }
  state.repos.forEach((repo) => {
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = repo.name === state.current ? 'chip active' : 'chip';
    chip.dataset.repo = repo.name;
    chip.title = repo.url;
    chip.innerHTML = `${esc(repo.name)}<span class="rev">r${Number(repo.last_rev || 0).toLocaleString('zh-CN')}</span>`;
    container.appendChild(chip);
  });
}

function setLoading(loading) {
  state.loading = loading;
  $('prop-loading').classList.toggle('hidden', !loading);
  $('refresh-props').disabled = loading;
  if (loading) {
    $('prop-content').innerHTML = '';
    $('prop-error').classList.add('hidden');
  }
}

function showError(error) {
  setLoading(false);
  const panel = $('prop-error');
  panel.classList.remove('hidden');
  panel.textContent = String(error && error.message ? error.message : error);
}

async function selectRepo(name, refresh = false) {
  if (!name) return;
  state.current = name;
  state.search = '';
  $('prop-search').value = '';
  renderRepoChips();
  setLoading(true);
  $('prop-meta').textContent = `正在读取 ${name} 的属性…`;
  const seq = ++state.seq;
  try {
    const query = `?repo=${encodeURIComponent(name)}${refresh ? '&refresh=1' : ''}`;
    const data = await getJSON(`/api/repo-properties${query}`);
    if (seq !== state.seq) return;
    state.data = data;
    setLoading(false);
    renderMeta();
    renderCards();
  } catch (error) {
    if (seq !== state.seq) return;
    $('prop-meta').textContent = '读取失败';
    showError(error);
  }
}

function renderMeta() {
  const data = state.data;
  if (!data) return;
  const repo = data.repo || {};
  const counts = data.counts || {};
  const cached = data.cached ? '<span class="cache-tag">缓存</span>' : '<span class="cache-tag fresh">实时读取</span>';
  const sourceBadge = data.source_type === 'working_copy'
    ? '<span class="cache-tag fresh">本地工作副本</span>'
    : '<span class="cache-tag">SVN 服务器</span>';
  const sourceNote = data.source_type === 'working_copy'
    ? ' 属性来自本地工作副本，可能落后于仓库最新版本，请先 svn update 再查看。'
    : '';
  $('prop-meta').innerHTML = `
    <div class="prop-meta-main">
      <strong>${esc(repo.name)}</strong>
      ${cached}
      ${sourceBadge}
      <span class="muted">最后采集 r${Number(repo.last_rev || 0).toLocaleString('zh-CN')}</span>
    </div>
    <div class="prop-meta-sub">
      <span>来源：${esc(data.source || repo.url)}</span>
      <span>读取时间：${esc(data.fetched_at || '')}</span>
      <span>目录/文件：${Number(counts.targets || 0)} 个</span>
      <span>属性：${Number(counts.properties || 0)} 条</span>
    </div>
    <div class="prop-meta-note">已隐藏 svn:mime-type、svn:mergeinfo 等技术属性；本页面只读。${esc(sourceNote)}</div>`;
}

function renderCards() {
  const data = state.data;
  if (!data) return;
  const term = state.search.toLowerCase();
  const cards = [];
  let matchedProperties = 0;

  (data.targets || []).forEach((target) => {
    const pathMatch = !term || target.path.toLowerCase().includes(term);
    const properties = pathMatch
      ? target.properties
      : target.properties.filter(
          (prop) =>
            prop.name.toLowerCase().includes(term) ||
            String(prop.value || '').toLowerCase().includes(term)
        );
    if (!properties.length) return;
    matchedProperties += properties.length;
    const items = properties
      .map(
        (prop) => `
        <div class="prop-item">
          <div class="prop-name">
            <span>${esc(prop.name)}</span>
            <button class="copy-btn" type="button">复制</button>
          </div>
          <pre class="prop-value">${esc(prop.value || '（空）')}</pre>
        </div>`
      )
      .join('');
    cards.push(`
      <article class="panel prop-card">
        <div class="prop-card-head">
          <span class="prop-path">${esc(target.path)}</span>
          <span class="hint">${properties.length} 个属性</span>
        </div>
        <div class="prop-list">${items}</div>
      </article>`);
  });

  const content = $('prop-content');
  if (!cards.length) {
    content.innerHTML = '<div class="panel empty-panel">没有匹配的属性</div>';
    return;
  }
  content.innerHTML = `
    <div class="prop-result-info">匹配 ${cards.length} 个路径 / ${matchedProperties} 条属性</div>
    ${cards.join('')}`;
}

async function copyText(text, button) {
  try {
    await navigator.clipboard.writeText(text);
  } catch (error) {
    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.style.position = 'fixed';
    textarea.style.opacity = '0';
    document.body.appendChild(textarea);
    textarea.select();
    document.execCommand('copy');
    textarea.remove();
  }
  const original = button.textContent;
  button.textContent = '已复制';
  setTimeout(() => {
    button.textContent = original;
  }, 1200);
}
