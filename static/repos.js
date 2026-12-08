const state = {
  repos: [],
  editingId: null,
  discoverItems: [],
  discoverSelected: new Set(),
  discoverRoots: [],
  dirPickerCurrent: '',
  dirPickerTarget: 'working-copy',
  dirPickerRow: null,
};

const $ = (id) => document.getElementById(id);
let autoRepoName = '';

function repoNameFromUrl(value) {
  const raw = String(value || '').trim();
  if (!raw) return '';
  let path = raw;
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(raw)) {
    try {
      path = new URL(raw).pathname;
    } catch (error) {
      path = raw;
    }
  } else if (/^[^/\\]+@[^:]+:/.test(raw)) {
    path = raw.slice(raw.indexOf(':') + 1);
  }
  path = path.replace(/[?#].*$/, '').replace(/\\/g, '/').replace(/\/+$/, '');
  const parts = path.split('/').filter(Boolean);
  const last = parts[parts.length - 1] || '';
  return last.replace(/\.git$/i, '');
}

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

async function api(url, { timeout = 20000, ...options } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    const response = await fetch(url, {
      ...options,
      signal: controller.signal,
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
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
    if (error.name === 'AbortError') {
      throw new Error('请求超时，请检查服务是否运行、SVN 服务器是否可访问');
    }
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

let toastTimer = null;
let confirmResolve = null;
function toast(message, isError = false) {
  const el = $('toast');
  el.textContent = message;
  el.style.background = isError ? '#b91c1c' : '#111827';
  el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 2600);
}

document.addEventListener('DOMContentLoaded', () => {
  bindEvents();
  loadRepos();
});

function bindEvents() {
  $('add-repo').addEventListener('click', () => openForm(null));
  $('refresh-repos').addEventListener('click', loadRepos);
  $('sync-repos').addEventListener('click', syncLocalRepos);
  $('discover-cancel').addEventListener('click', closeDiscover);
  $('discover-save').addEventListener('click', () => {
    scanLocalRepos(getDiscoverRoots());
  });
  $('discover-all').addEventListener('change', toggleDiscoverAll);
  $('discover-import').addEventListener('click', importDiscovered);
  $('cancel-form').addEventListener('click', closeForm);
  $('repo-edit-close').addEventListener('click', closeForm);
  $('repo-edit-modal').addEventListener('click', (event) => {
    if (event.target.closest('[data-close-edit]')) closeForm();
  });
  $('pick-working-copy').addEventListener('click', () => chooseDirectory('working-copy'));
  $('discover-add-root').addEventListener('click', () => chooseDirectory('discover-roots', null));
  $('discover-roots-list').addEventListener('click', (event) => {
    const button = event.target.closest('button[data-root-action]');
    if (!button) return;
    const roots = getDiscoverRoots();
    const index = Number(button.dataset.index);
    if (button.dataset.rootAction === 'remove') {
      roots.splice(index, 1);
      setDiscoverRoots(roots);
    } else if (button.dataset.rootAction === 'pick') {
      chooseDirectory('discover-roots', index);
    }
  });
  $('dir-picker-close').addEventListener('click', closeDirPicker);
  $('dir-picker-cancel').addEventListener('click', closeDirPicker);
  $('dir-picker').addEventListener('click', (event) => {
    if (event.target.closest('[data-close-dir-picker]')) closeDirPicker();
  });
  $('dir-picker-list').addEventListener('click', (event) => {
    const button = event.target.closest('button[data-dir]');
    if (button) loadDirs(button.dataset.dir);
  });
  $('dir-picker-roots').addEventListener('click', (event) => {
    const button = event.target.closest('button[data-dir]');
    if (button) loadDirs(button.dataset.dir);
  });
  $('dir-picker-up').addEventListener('click', () => {
    const parent = $('dir-picker-up').dataset.parent;
    if (parent) loadDirs(parent);
  });
  $('dir-picker-go').addEventListener('click', () => {
    loadDirs($('dir-picker-path').value.trim());
  });
  $('dir-picker-path').addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      loadDirs(event.target.value.trim());
    }
  });
  $('dir-picker-select').addEventListener('click', () => {
    if (!state.dirPickerCurrent) return;
    if (state.dirPickerTarget === 'discover-roots') {
      applyDiscoverRoot(state.dirPickerCurrent, state.dirPickerRow);
    } else {
      $('f-working-copy').value = state.dirPickerCurrent;
    }
    closeDirPicker();
  });
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    if (!$('confirm-modal').classList.contains('hidden')) {
      closeConfirm(false);
      return;
    }
    if (!$('dir-picker').classList.contains('hidden')) {
      closeDirPicker();
      return;
    }
    if (!$('repo-edit-modal').classList.contains('hidden')) closeForm();
  });
  $('confirm-ok').addEventListener('click', () => closeConfirm(true));
  $('confirm-cancel').addEventListener('click', () => closeConfirm(false));
  $('confirm-modal').addEventListener('click', (event) => {
    if (event.target.closest('[data-close-confirm]')) closeConfirm(false);
  });
  $('repo-form').addEventListener('submit', saveRepo);
  $('test-repo').addEventListener('click', testConnection);
  $('purge-repo').addEventListener('click', async () => {
    const id = $('purge-repo').dataset.id;
    const repo = state.repos.find((item) => Number(item.id) === Number(id));
    if (repo) await purgeRepo(repo);
  });
  $('f-provider').addEventListener('change', toggleProviderFields);

  const syncRepoName = () => {
    const nameInput = $('f-name');
    const next = repoNameFromUrl($('f-url').value);
    if (!nameInput.value || nameInput.value === autoRepoName) {
      nameInput.value = next;
      autoRepoName = next;
    }
  };
  $('f-url').addEventListener('input', syncRepoName);
  $('f-url').addEventListener('change', syncRepoName);
  $('f-url').addEventListener('blur', syncRepoName);
  $('f-url').addEventListener('paste', () => setTimeout(syncRepoName, 0));
  $('f-name').addEventListener('input', () => {
    if ($('f-name').value !== autoRepoName) autoRepoName = '';
  });

  $('discover-body').addEventListener('change', (event) => {
    const input = event.target.closest('input[data-key]');
    if (!input) return;
    if (input.checked) state.discoverSelected.add(input.dataset.key);
    else state.discoverSelected.delete(input.dataset.key);
    updateDiscoverControls();
  });

  $('repo-body').addEventListener('click', async (event) => {
    const button = event.target.closest('button[data-action]');
    if (!button) return;
    const repo = state.repos.find((item) => Number(item.id) === Number(button.dataset.id));
    if (!repo) return;
    const action = button.dataset.action;

    if (action === 'edit') {
      openForm(repo);
      return;
    }
    if (action === 'test') {
      await testExistingRepo(repo, button);
      return;
    }
    if (action === 'toggle') {
      await toggleRepo(repo, button);
      return;
    }
  });
}

async function loadRepos({ showLoading = true } = {}) {
  const tbody = $('repo-body');
  if (showLoading) {
    tbody.innerHTML = '<tr><td colspan="7" class="empty">正在加载仓库…</td></tr>';
  }
  try {
    const data = await api('/api/repos');
    state.repos = data.items || [];
    renderRepos();
  } catch (error) {
    tbody.innerHTML = `<tr><td colspan="7" class="empty">${esc(error.message)}</td></tr>`;
    toast(error.message, true);
  }
}

function renderRepos() {
  $('repo-summary').textContent = `共 ${state.repos.length} 个仓库`;
  const tbody = $('repo-body');
  if (!state.repos.length) {
    tbody.innerHTML = '<tr><td colspan="7" class="empty">暂无仓库，点击右上角「新增仓库」开始配置</td></tr>';
    return;
  }
  tbody.innerHTML = state.repos.map((repo) => {
    const enabled = Number(repo.enabled) === 1;
    const provider = repo.provider === 'github' ? 'github' : 'svn';
    const providerTag = provider === 'github'
      ? '<span class="repo-tag">Git</span>'
      : '<span class="repo-tag">SVN</span>';
    const location = provider === 'github'
      ? (repo.branch ? `分支：${esc(repo.branch)}` : '自动识别分支')
      : (repo.working_copy ? esc(repo.working_copy) : '—');
    const lastRef = provider === 'github' && repo.last_external_id
      ? repo.last_external_id.slice(0, 7)
      : `r${Number(repo.last_rev || 0)}`;
    const actions = [
      `<button class="ghost-btn" data-action="edit" data-id="${repo.id}">编辑</button>`,
      `<button class="ghost-btn" data-action="test" data-id="${repo.id}">测试</button>`,
    ].join('');
    return `
      <tr>
        <td class="author-name">${esc(repo.name)} ${providerTag}</td>
        <td class="url-cell" title="${esc(repo.url)}">${esc(repo.url)}</td>
        <td class="url-cell" title="${esc(repo.working_copy || repo.branch || '')}">${location}</td>
        <td>
          <button type="button" class="badge status-toggle ${enabled ? 'done' : 'pending'}"
                  data-action="toggle" data-id="${repo.id}"
                  title="${enabled ? '点击停用' : '点击启用'}">${enabled ? '启用' : '停用'}</button>
        </td>
        <td class="num">${Number(repo.revisions || 0).toLocaleString('zh-CN')}</td>
        <td>${repo.last_collected_at ? esc(repo.last_collected_at) : '未采集'}<span class="muted"> · ${lastRef}</span></td>
        <td><div class="table-actions">${actions}</div></td>
      </tr>`;
  }).join('');
}

async function syncLocalRepos() {
  const button = $('sync-repos');
  button.disabled = true;
  button.textContent = '扫描中…';
  $('discover-panel').classList.remove('hidden');
  $('discover-body').innerHTML = '<tr><td colspan="6" class="empty">正在扫描本机目录…</td></tr>';
  $('discover-roots-hint').textContent = '';
  $('discover-hint').textContent = '正在扫描…';
  $('discover-import').disabled = true;
  $('discover-import').textContent = '导入选中';
  try {
    const settings = await api('/api/repos/discover');
    setDiscoverRoots(settings.roots || []);
    if (settings.max_depth !== undefined) {
      $('discover-depth').value = String(settings.max_depth);
    }
    await scanLocalRepos();
    $('discover-panel').scrollIntoView({ behavior: 'smooth', block: 'start' });
  } catch (error) {
    $('discover-body').innerHTML = `<tr><td colspan="6" class="empty">${esc(error.message)}</td></tr>`;
    $('discover-hint').textContent = '扫描失败';
    toast(error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = '同步本地仓库';
  }
}

async function scanLocalRepos(roots) {
  const saveButton = $('discover-save');
  saveButton.disabled = true;
  saveButton.textContent = '扫描中…';
  $('discover-body').innerHTML = '<tr><td colspan="6" class="empty">正在扫描本机目录…</td></tr>';
  $('discover-roots-hint').textContent = '';
  $('discover-hint').textContent = '正在扫描…';
  try {
    const payload = { max_depth: Number($('discover-depth').value) || 0 };
    if (roots !== undefined) payload.roots = roots;
    const data = await api('/api/repos/discover', {
      method: 'POST',
      timeout: 120000,
      body: JSON.stringify(payload),
    });
    state.discoverItems = data.items || [];
    state.discoverRoots = data.roots || [];
    if (data.max_depth !== undefined) {
      $('discover-depth').value = String(data.max_depth);
    }
    const invalid = data.invalid_roots || [];
    if (!invalid.length) {
      setDiscoverRoots(state.discoverRoots);
    } else {
      $('discover-roots-hint').textContent = `以下目录不存在，已忽略：${invalid.join('；')}`;
    }
    const importable = state.discoverItems.filter((item) => !item.exists && !item.error);
    state.discoverSelected = new Set(importable.map((item) => item.key));
    renderDiscover();
  } catch (error) {
    $('discover-body').innerHTML = `<tr><td colspan="6" class="empty">${esc(error.message)}</td></tr>`;
    $('discover-hint').textContent = '扫描失败';
    toast(error.message, true);
  } finally {
    saveButton.disabled = false;
    saveButton.textContent = '保存并扫描';
  }
}

function renderDiscover() {
  const items = state.discoverItems;
  const tbody = $('discover-body');
  if (!items.length) {
    const message = state.discoverRoots.length
      ? '没有发现本地 SVN 或 Git 仓库，请检查扫描目录或调大扫描深度'
      : '未配置扫描目录：请在上方填写或添加本机 SVN / Git 仓库所在目录，然后点击「保存并扫描」';
    tbody.innerHTML = `<tr><td colspan="6" class="empty">${message}</td></tr>`;
    updateDiscoverControls();
    return;
  }
  tbody.innerHTML = items.map((item) => {
    const selectable = !item.exists && !item.error;
    const checked = selectable && state.discoverSelected.has(item.key);
    const providerTag = item.provider === 'github'
      ? '<span class="repo-tag">Git</span>'
      : '<span class="repo-tag">SVN</span>';
    const status = item.error
      ? `<span class="badge failed" title="${esc(item.error)}">读取失败</span>`
      : item.exists
        ? '<span class="badge">已存在</span>'
        : '<span class="badge done">可导入</span>';
    return `
      <tr class="${selectable ? '' : 'discover-existing'}">
        <td class="discover-check"><input type="checkbox" data-key="${esc(item.key)}"${checked ? ' checked' : ''}${selectable ? '' : ' disabled'}></td>
        <td class="author-name">${esc(item.name)}</td>
        <td>${providerTag}</td>
        <td class="url-cell" title="${esc(item.url)}">${esc(item.url || '—')}</td>
        <td class="url-cell" title="${esc(item.path)}">${esc(item.path)}</td>
        <td>${status}</td>
      </tr>`;
  }).join('');
  updateDiscoverControls();
}

function updateDiscoverControls() {
  const importable = state.discoverItems.filter((item) => !item.exists && !item.error);
  const selected = importable.filter((item) => state.discoverSelected.has(item.key)).length;
  const existing = state.discoverItems.filter((item) => item.exists).length;
  const errors = state.discoverItems.filter((item) => item.error).length;
  if (state.discoverItems.length) {
    $('discover-hint').textContent = `发现 ${state.discoverItems.length} 个：${importable.length} 个可导入，${existing} 个已存在${errors ? `，${errors} 个读取失败` : ''}`;
  } else {
    $('discover-hint').textContent = state.discoverRoots.length
      ? '没有发现本地仓库'
      : '未配置扫描目录';
  }
  const allBox = $('discover-all');
  allBox.checked = importable.length > 0 && selected === importable.length;
  allBox.indeterminate = selected > 0 && selected < importable.length;
  const button = $('discover-import');
  button.disabled = selected === 0;
  button.textContent = selected ? `导入选中（${selected}）` : '导入选中';
}

function toggleDiscoverAll() {
  const importable = state.discoverItems.filter((item) => !item.exists && !item.error);
  state.discoverSelected = $('discover-all').checked
    ? new Set(importable.map((item) => item.key))
    : new Set();
  renderDiscover();
}

function closeDiscover() {
  $('discover-panel').classList.add('hidden');
  state.discoverItems = [];
  state.discoverSelected = new Set();
  state.discoverRoots = [];
}

async function importDiscovered() {
  const items = state.discoverItems.filter((item) => state.discoverSelected.has(item.key));
  if (!items.length) return;
  const button = $('discover-import');
  button.disabled = true;
  button.textContent = '导入中…';
  try {
    const payload = items.map(({ name, url, provider, working_copy, branch }) => ({
      name, url, provider, working_copy, branch,
    }));
    const result = await api('/api/repos/import', {
      method: 'POST',
      timeout: 120000,
      body: JSON.stringify({ items: payload }),
    });
    const added = (result.added || []).length;
    const skipped = (result.skipped || []).length;
    if (added) {
      toast(`已导入 ${added} 个仓库${skipped ? `，跳过 ${skipped} 个` : ''}`);
      closeDiscover();
      await loadRepos();
      return;
    }
    toast(skipped ? `没有新增仓库，跳过 ${skipped} 个` : '没有可导入的仓库', true);
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
    updateDiscoverControls();
  }
}

function openForm(repo) {
  state.editingId = repo ? Number(repo.id) : null;
  autoRepoName = '';
  $('f-provider').value = repo && repo.provider === 'github' ? 'github' : 'svn';
  $('f-name').value = repo ? repo.name : '';
  $('f-url').value = repo ? repo.url : '';
  $('f-branch').value = repo && repo.branch ? repo.branch : '';
  $('f-working-copy').value = repo && repo.working_copy ? repo.working_copy : '';
  $('f-enabled').checked = repo ? Number(repo.enabled) === 1 : true;
  $('form-error').classList.add('hidden');
  $('test-result').classList.add('hidden');
  $('purge-zone').classList.toggle('hidden', !repo || Number(repo.enabled) === 1);
  $('purge-repo').dataset.id = repo ? repo.id : '';

  const form = $('repo-form');
  const addPanel = $('repo-form-panel');
  if (repo) {
    $('repo-edit-title').textContent = `编辑仓库 · ${repo.name}`;
    $('repo-edit-body').appendChild(form);
    addPanel.classList.add('hidden');
    $('repo-edit-modal').classList.remove('hidden');
    document.body.classList.add('modal-open');
    toggleProviderFields();
    $('f-name').focus();
  } else {
    if (form.parentElement !== addPanel) addPanel.appendChild(form);
    $('repo-form-title').textContent = '新增仓库';
    $('repo-edit-modal').classList.add('hidden');
    document.body.classList.remove('modal-open');
    addPanel.classList.remove('hidden');
    toggleProviderFields();
    addPanel.scrollIntoView({ behavior: 'smooth', block: 'start' });
    $('f-name').focus();
  }
}

function toggleProviderFields() {
  const isGithub = $('f-provider').value === 'github';
  $('branch-field').classList.toggle('hidden', !isGithub);
  $('wc-field').classList.toggle('hidden', isGithub);
}

function closeForm() {
  state.editingId = null;
  const form = $('repo-form');
  const addPanel = $('repo-form-panel');
  if (form.parentElement !== addPanel) addPanel.appendChild(form);
  addPanel.classList.add('hidden');
  $('repo-edit-modal').classList.add('hidden');
  $('purge-zone').classList.add('hidden');
  $('purge-repo').dataset.id = '';
  document.body.classList.remove('modal-open');
  if (!$('dir-picker').classList.contains('hidden')) closeDirPicker();
  form.reset();
}

function renderDirRoots(roots) {
  $('dir-picker-roots').innerHTML = roots.map((root) => `
    <button type="button" class="dir-root" data-dir="${esc(root.path)}">${esc(root.name)}</button>
  `).join('');
}

function renderDirEntries(entries) {
  const list = $('dir-picker-list');
  if (!entries.length) {
    list.innerHTML = '<div class="dir-picker-empty">此目录下没有子目录</div>';
    return;
  }
  list.innerHTML = entries.map((entry) => `
    <button type="button" class="dir-entry" data-dir="${esc(entry.path)}">
      <span>${esc(entry.name)}</span><span class="chevron">›</span>
    </button>
  `).join('');
}

async function loadDirs(path) {
  const list = $('dir-picker-list');
  list.innerHTML = '<div class="dir-picker-empty">加载中…</div>';
  $('dir-picker-hint').textContent = '正在读取目录…';
  $('dir-picker-select').disabled = true;
  try {
    const query = path ? `?path=${encodeURIComponent(path)}` : '';
    const data = await api(`/api/fs/list${query}`);
    state.dirPickerCurrent = data.path;
    $('dir-picker-path').value = data.path;
    $('dir-picker-up').disabled = !data.parent;
    $('dir-picker-up').dataset.parent = data.parent || '';
    renderDirRoots(data.roots || []);
    renderDirEntries(data.entries || []);
    $('dir-picker-hint').textContent = data.truncated
      ? '目录过多，仅显示前 500 个'
      : '浏览的是运行看板的服务器本机目录';
    $('dir-picker-select').disabled = false;
    return true;
  } catch (error) {
    list.innerHTML = `<div class="dir-picker-empty">${esc(error.message)}</div>`;
    $('dir-picker-hint').textContent = '目录读取失败';
    return false;
  }
}

function getDiscoverRoots() {
  return Array.from(
    document.querySelectorAll('#discover-roots-list .discover-root-row input')
  )
    .map((input) => input.value.trim())
    .filter(Boolean);
}

function setDiscoverRoots(roots) {
  const list = $('discover-roots-list');
  if (!roots.length) {
    list.innerHTML = '<div class="discover-roots-empty">尚未添加扫描目录，留空将自动使用已有仓库的上级目录</div>';
    return;
  }
  list.innerHTML = roots.map((root, index) => `
    <div class="discover-root-row">
      <input type="text" value="${esc(root)}" spellcheck="false" aria-label="扫描目录">
      <button type="button" class="ghost-btn" data-root-action="pick" data-index="${index}">选择</button>
      <button type="button" class="ghost-btn danger" data-root-action="remove" data-index="${index}">移除</button>
    </div>`).join('');
}

function applyDiscoverRoot(directory, index) {
  const roots = getDiscoverRoots();
  const normalized = String(directory).replace(/[\\/]+$/, '').toLowerCase();
  if (Number.isInteger(index) && roots[index] !== undefined) {
    roots[index] = directory;
  } else if (!roots.some(
    (item) => item.replace(/[\\/]+$/, '').toLowerCase() === normalized
  )) {
    roots.push(directory);
  }
  setDiscoverRoots(roots);
}

async function chooseDirectory(target, rowIndex = null) {
  const isDiscover = target === 'discover-roots';
  let initial = '';
  if (isDiscover) {
    const inputs = Array.from(
      document.querySelectorAll('#discover-roots-list .discover-root-row input')
    );
    if (Number.isInteger(rowIndex) && inputs[rowIndex]) {
      initial = inputs[rowIndex].value.trim();
    } else {
      const roots = getDiscoverRoots();
      initial = roots[roots.length - 1] || '';
    }
  } else {
    initial = $('f-working-copy').value.trim();
  }
  toast('已打开系统目录选择窗口');
  try {
    const data = await api('/api/fs/pick-directory', {
      method: 'POST',
      timeout: 330000,
      body: JSON.stringify({ initial }),
    });
    if (data.cancelled) return;
    if (isDiscover) applyDiscoverRoot(data.path, rowIndex);
    else $('f-working-copy').value = data.path;
  } catch (error) {
    toast(`${error.message}，已切换为网页选择器`, true);
    await openDirPicker(target, rowIndex);
  }
}

async function openDirPicker(target = 'working-copy', rowIndex = null) {
  state.dirPickerTarget = target;
  state.dirPickerRow = rowIndex;
  const isDiscover = target === 'discover-roots';
  const replacing = isDiscover && Number.isInteger(rowIndex);
  $('dir-picker-title').textContent = isDiscover
    ? (replacing ? '选择扫描目录' : '添加扫描目录')
    : '选择工作副本目录';
  $('dir-picker').classList.remove('hidden');
  document.body.classList.add('modal-open');
  let current = '';
  if (isDiscover) {
    const inputs = Array.from(
      document.querySelectorAll('#discover-roots-list .discover-root-row input')
    );
    current = replacing && inputs[rowIndex] ? inputs[rowIndex].value.trim() : '';
  } else {
    current = $('f-working-copy').value.trim();
  }
  const ok = await loadDirs(current || '');
  if (!ok && current) await loadDirs('');
}

function closeDirPicker() {
  $('dir-picker').classList.add('hidden');
  if ($('repo-edit-modal').classList.contains('hidden')) {
    document.body.classList.remove('modal-open');
  }
}

function openConfirm({ title, message, okText = '确定', danger = true }) {
  return new Promise((resolve) => {
    if (confirmResolve) {
      confirmResolve(false);
      confirmResolve = null;
    }
    confirmResolve = resolve;
    $('confirm-title').textContent = title;
    $('confirm-message').textContent = message;
    $('confirm-ok').textContent = okText;
    $('confirm-ok').classList.toggle('danger', danger);
    $('confirm-modal').classList.remove('hidden');
    document.body.classList.add('modal-open');
    $('confirm-cancel').focus();
  });
}

function closeConfirm(result) {
  if (!confirmResolve) return;
  const resolve = confirmResolve;
  confirmResolve = null;
  $('confirm-modal').classList.add('hidden');
  if (
    $('repo-edit-modal').classList.contains('hidden') &&
    $('dir-picker').classList.contains('hidden')
  ) {
    document.body.classList.remove('modal-open');
  }
  resolve(result);
}

function showFormError(message) {
  const el = $('form-error');
  el.textContent = message;
  el.classList.remove('hidden');
}

function showTestResult(message, isError = false) {
  const el = $('test-result');
  el.textContent = message;
  el.classList.toggle('hidden', false);
  el.style.background = isError ? 'var(--red-soft)' : 'var(--green-soft)';
  el.style.color = isError ? 'var(--red)' : 'var(--green)';
}

async function saveRepo(event) {
  event.preventDefault();
  let name = $('f-name').value.trim();
  const url = $('f-url').value.trim();
  if (!name && url) {
    name = repoNameFromUrl(url);
    $('f-name').value = name;
  }
  const workingCopy = $('f-working-copy').value.trim();
  if (!name || !url) {
    showFormError('仓库名称和 URL 不能为空');
    return;
  }
  const payload = {
    name,
    url,
    provider: $('f-provider').value,
    branch: $('f-branch').value.trim() || null,
    working_copy: workingCopy || null,
    enabled: $('f-enabled').checked ? 1 : 0,
  };
  const button = $('save-repo');
  button.disabled = true;
  button.textContent = '保存中…';
  try {
    if (state.editingId) {
      await api(`/api/repos/${state.editingId}`, {
        method: 'PUT',
        body: JSON.stringify(payload),
      });
    } else {
      await api('/api/repos', { method: 'POST', body: JSON.stringify(payload) });
    }
    closeForm();
    await loadRepos();
    toast('保存成功，已触发采集');
  } catch (error) {
    showFormError(error.message);
  } finally {
    button.disabled = false;
    button.textContent = '保存';
  }
}

async function testConnection() {
  const url = $('f-url').value.trim();
  const provider = $('f-provider').value;
  if (!url) {
    showFormError('请先填写仓库地址');
    return;
  }
  const button = $('test-repo');
  button.disabled = true;
  button.textContent = '测试中…';
  $('form-error').classList.add('hidden');
  try {
    const data = await api('/api/repos/test', {
      method: 'POST',
      body: JSON.stringify({ url, provider }),
    });
    showTestResult(testSuccessText(data));
  } catch (error) {
    showTestResult(error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = '测试连接';
  }
}

function testSuccessText(data) {
  if (data.provider === 'github') {
    const sha = data.head_sha ? data.head_sha.slice(0, 7) : '—';
    return `连接成功，分支 ${data.branch || '默认'}，最新提交 ${sha}`;
  }
  return `连接成功，服务器最新版本 r${Number(data.head_rev).toLocaleString('zh-CN')}`;
}

async function testExistingRepo(repo, button) {
  const original = button.textContent;
  button.disabled = true;
  button.textContent = '测试中…';
  try {
    const data = await api(`/api/repos/${repo.id}/test`, { method: 'POST' });
    toast(`连接成功，${repo.name}：${testSuccessText(data).replace('连接成功，', '')}`);
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = original;
  }
}

async function toggleRepo(repo, button) {
  if (Number(repo.enabled) === 1) {
    const confirmed = await openConfirm({
      title: '停用仓库',
      message: `确定要停用「${repo.name}」吗？\n\n停用后会停止采集，历史统计会保留，可随时重新启用。`,
      okText: '停用',
    });
    if (!confirmed) return;
  }
  const original = button.textContent;
  button.disabled = true;
  button.textContent = '处理中…';
  try {
    const data = await api(`/api/repos/${repo.id}/toggle`, { method: 'POST' });
    const enabled = Number(data.repo && data.repo.enabled) === 1;
    toast(enabled ? `${repo.name} 已启用` : `${repo.name} 已停用，历史数据保留`);
    await loadRepos({ showLoading: false });
  } catch (error) {
    toast(error.message, true);
    button.disabled = false;
    button.textContent = original;
  }
}

async function purgeRepo(repo) {
  const confirmed = await openConfirm({
    title: '清理数据',
    message: `确定要清理「${repo.name}」的全部提交和增删行统计吗？\n\n该操作会删除 ${Number(repo.revisions || 0).toLocaleString('zh-CN')} 个提交记录，且不可恢复。`,
    okText: '清理数据',
  });
  if (!confirmed) return;
  try {
    await api(`/api/repos/${repo.id}?purge=1`, { method: 'DELETE' });
    closeForm();
    await loadRepos({ showLoading: false });
    toast(`${repo.name} 的统计数据已清理`);
  } catch (error) {
    toast(error.message, true);
  }
}
