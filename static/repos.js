const state = {
  repos: [],
  editingId: null,
};

const $ = (id) => document.getElementById(id);

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

async function api(url, options = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 20000);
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
  $('cancel-form').addEventListener('click', closeForm);
  $('repo-form').addEventListener('submit', saveRepo);
  $('test-repo').addEventListener('click', testConnection);
  $('f-provider').addEventListener('change', toggleProviderFields);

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
    if (action === 'purge') {
      await purgeRepo(repo);
    }
  });
}

async function loadRepos() {
  const tbody = $('repo-body');
  tbody.innerHTML = '<tr><td colspan="7" class="empty">正在加载仓库…</td></tr>';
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
      ? '<span class="repo-tag">GitHub</span>'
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
      enabled
        ? `<button class="ghost-btn" data-action="toggle" data-id="${repo.id}">停用</button>`
        : `<button class="ghost-btn" data-action="toggle" data-id="${repo.id}">启用</button>
           <button class="ghost-btn danger" data-action="purge" data-id="${repo.id}">清理数据</button>`,
    ].join('');
    return `
      <tr>
        <td class="author-name">${esc(repo.name)} ${providerTag}</td>
        <td class="url-cell" title="${esc(repo.url)}">${esc(repo.url)}</td>
        <td class="url-cell" title="${esc(repo.working_copy || repo.branch || '')}">${location}</td>
        <td><span class="badge ${enabled ? 'done' : 'pending'}">${enabled ? '启用' : '停用'}</span></td>
        <td class="num">${Number(repo.revisions || 0).toLocaleString('zh-CN')}</td>
        <td>${repo.last_collected_at ? esc(repo.last_collected_at) : '未采集'}<span class="muted"> · ${lastRef}</span></td>
        <td><div class="table-actions">${actions}</div></td>
      </tr>`;
  }).join('');
}

function openForm(repo) {
  state.editingId = repo ? Number(repo.id) : null;
  $('repo-form-title').textContent = repo ? `编辑仓库 · ${repo.name}` : '新增仓库';
  $('f-provider').value = repo && repo.provider === 'github' ? 'github' : 'svn';
  $('f-name').value = repo ? repo.name : '';
  $('f-url').value = repo ? repo.url : '';
  $('f-branch').value = repo && repo.branch ? repo.branch : '';
  $('f-working-copy').value = repo && repo.working_copy ? repo.working_copy : '';
  $('f-enabled').checked = repo ? Number(repo.enabled) === 1 : true;
  $('form-error').classList.add('hidden');
  $('test-result').classList.add('hidden');
  $('repo-form-panel').classList.remove('hidden');
  toggleProviderFields();
  $('repo-form-panel').scrollIntoView({ behavior: 'smooth', block: 'start' });
  $('f-name').focus();
}

function toggleProviderFields() {
  const isGithub = $('f-provider').value === 'github';
  $('branch-field').classList.toggle('hidden', !isGithub);
  $('wc-field').classList.toggle('hidden', isGithub);
}

function closeForm() {
  state.editingId = null;
  $('repo-form-panel').classList.add('hidden');
  $('repo-form').reset();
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
  const name = $('f-name').value.trim();
  const url = $('f-url').value.trim();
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
  const original = button.textContent;
  button.disabled = true;
  button.textContent = '处理中…';
  try {
    const data = await api(`/api/repos/${repo.id}/toggle`, { method: 'POST' });
    const enabled = Number(data.repo && data.repo.enabled) === 1;
    toast(enabled ? `${repo.name} 已启用` : `${repo.name} 已停用，历史数据保留`);
    await loadRepos();
  } catch (error) {
    toast(error.message, true);
    button.disabled = false;
    button.textContent = original;
  }
}

async function purgeRepo(repo) {
  const confirmed = window.confirm(
    `确定要清理「${repo.name}」的全部提交和增删行统计吗？\n\n该操作会删除 ${Number(repo.revisions || 0).toLocaleString('zh-CN')} 个提交记录，且不可恢复。`
  );
  if (!confirmed) return;
  try {
    await api(`/api/repos/${repo.id}?purge=1`, { method: 'DELETE' });
    await loadRepos();
    toast(`${repo.name} 的统计数据已清理`);
  } catch (error) {
    toast(error.message, true);
  }
}
