const $ = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({
  '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;',
}[char]));
const jsonPost = body => ({
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
});
async function api(path, options = {}) {
  const response = await fetch(path, { credentials: 'same-origin', ...options });
  let data = {};
  try { data = await response.json(); } catch {}
  if (!response.ok) throw new Error(data.detail || data.message || `请求失败（${response.status}）`);
  return data;
}

let documents = [];
let total = 0;
let offset = 0;
let selectedFiles = [];
let deleteTarget = null;
let searchTimer = 0;

const statusNames = {
  published: '可问答', partial_parse: '部分解析', parse_failed: '解析失败',
  pending_review: '可问答', withdrawn: '已撤回', superseded: '旧版本',
};

function showStatus(node, message, error = false) {
  node.textContent = message || '';
  node.classList.toggle('status-error', error);
}

async function runAction(action, button) {
  if (button) button.disabled = true;
  showStatus($('admin-status'), '');
  try { await action(); }
  catch (error) { showStatus($('admin-status'), error.message, true); }
  finally { if (button) button.disabled = false; }
}

function setAuthenticated(yes) {
  $('login-box').classList.toggle('hidden', yes);
  $('workspace').classList.toggle('hidden', !yes);
  $('logout').classList.toggle('hidden', !yes);
}

function formatDate(value) {
  if (!value) return '时间未记录';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleDateString('zh-CN');
}

function renderDocuments() {
  $('document-count').textContent = `已载入 ${documents.length} / ${total} 份`;
  $('documents').innerHTML = documents.map(doc => {
    const failed = ['parse_failed', 'partial_parse'].includes(doc.status);
    const warnings = [...(doc.warnings || []), doc.error].filter(Boolean).join('；');
    const suffix = (doc.mime || '').toLowerCase() === '.pdf' ? 'PDF' : 'DOCX';
    return `<article class="document-row">
      <div class="document-main">
        <h3 class="document-title">${esc(doc.title)}</h3>
        <div class="document-meta">
          <span class="status-pill ${failed ? 'status-bad' : ''}">${esc(statusNames[doc.status] || doc.status || '未知状态')}</span>
          <span>${suffix}</span><span>版本 ${esc(doc.version || 1)}</span>
          <span>导入于 ${esc(formatDate(doc.imported_at))}</span>
        </div>
        ${warnings ? `<p class="document-error">${esc(warnings)}</p>` : ''}
      </div>
      <div class="document-actions">
        <a class="button button-quiet" href="/api/documents/${encodeURIComponent(doc.id)}/download">下载</a>
        <button class="button button-quiet" data-reparse="${esc(doc.id)}" type="button">重新解析</button>
        <button class="button button-danger" data-delete="${esc(doc.id)}" data-title="${esc(doc.title)}" type="button">删除</button>
      </div>
    </article>`;
  }).join('') || '<p class="field-hint">没有找到资料。可以拖入 PDF 或 Word 文件开始添加。</p>';
  $('more-documents').classList.toggle('hidden', documents.length >= total || documents.length === 0);
}

async function loadDocuments({ append = false } = {}) {
  const params = new URLSearchParams({
    q: $('document-search').value.trim(), offset: append ? offset : 0, limit: 30,
  });
  const page = await api(`/api/admin/documents?${params}`);
  total = page.total;
  offset = page.offset;
  documents = append ? [...documents, ...page.items] : page.items;
  offset = documents.length;
  renderDocuments();
}

async function loadSummary() {
  const [health, coverage] = await Promise.all([
    api('/api/health').catch(() => null),
    api('/api/coverage').catch(() => null),
  ]);
  $('total-documents').textContent = Number(coverage?.documents || 0).toLocaleString('zh-CN');
  $('ready-documents').textContent = Number(coverage?.searchable || 0).toLocaleString('zh-CN');
  $('service-status').textContent = health?.chat_ready ? '问答服务正常' : '问答服务待检查';
  $('service-dot').classList.toggle('ready', Boolean(health?.chat_ready));
  $('service-dot').classList.toggle('error', !health?.chat_ready);
}

async function loadWechat() {
  const info = await api('/api/admin/wechat/status');
  $('h5-url').textContent = info.h5_url;
  $('callback-url').textContent = info.callback_url;
  $('wechat-status').textContent = info.enabled ? '已配置 Token' : '尚未配置 Token';
  $('wechat-status').classList.toggle('status-pill', true);
  $('wechat-hint').textContent = info.mode;
  $('copy-h5').dataset.copy = info.h5_url;
}

async function refreshAll() {
  await Promise.all([loadDocuments(), loadSummary(), loadWechat()]);
}

function displayQueue(files) {
  selectedFiles = [...files].filter(file => /\.(pdf|docx)$/i.test(file.name));
  $('upload-queue').classList.toggle('hidden', selectedFiles.length === 0);
  $('upload-queue').innerHTML = selectedFiles.map((file, index) =>
    `<div class="queue-item"><span>${esc(file.name)}</span><span class="queue-status" data-queue-status="${index}">待上传</span></div>`
  ).join('');
  $('upload-submit').disabled = selectedFiles.length === 0;
}

$('login-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true;
  showStatus($('login-status'), '');
  try {
    await api('/api/admin/login', jsonPost({ password: $('password').value }));
    $('password').value = '';
    setAuthenticated(true);
    await refreshAll();
  } catch (error) {
    showStatus($('login-status'), error.message, true);
  } finally {
    button.disabled = false;
  }
});

$('toggle-password').addEventListener('click', () => {
  const input = $('password');
  input.type = input.type === 'password' ? 'text' : 'password';
  $('toggle-password').textContent = input.type === 'password' ? '显示' : '隐藏';
});

$('files').addEventListener('change', event => displayQueue(event.target.files));
$('drop-zone').addEventListener('dragover', event => {
  event.preventDefault();
  $('drop-zone').classList.add('dragging');
});
$('drop-zone').addEventListener('dragleave', () => $('drop-zone').classList.remove('dragging'));
$('drop-zone').addEventListener('drop', event => {
  event.preventDefault();
  $('drop-zone').classList.remove('dragging');
  displayQueue(event.dataTransfer.files);
});

$('upload-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (!selectedFiles.length) return;
  const button = $('upload-submit');
  button.disabled = true;
  const statusNodes = [...$('upload-queue').querySelectorAll('[data-queue-status]')];
  const results = [];
  for (let index = 0; index < selectedFiles.length; index += 1) {
    const file = selectedFiles[index];
    const startedAt = Date.now();
    statusNodes[index].textContent = '正在解析 PDF · 0:00';
    const progressTimer = window.setInterval(() => {
      const elapsed = Math.floor((Date.now() - startedAt) / 1000);
      const minutes = Math.floor(elapsed / 60);
      const seconds = String(elapsed % 60).padStart(2, '0');
      statusNodes[index].textContent = `正在解析 PDF 与生成向量 · ${minutes}:${seconds}`;
    }, 1000);
    const form = new FormData();
    form.append('file', file);
    try {
      const result = await api('/api/admin/upload', { method: 'POST', body: form });
      window.clearInterval(progressTimer);
      statusNodes[index].textContent = `完成 · ${result.chunks || 0} 个片段`;
      results.push({ ok: true, title: file.name });
    } catch (error) {
      window.clearInterval(progressTimer);
      statusNodes[index].textContent = '失败';
      statusNodes[index].classList.add('failed');
      results.push({ ok: false, title: file.name, message: error.message });
    }
  }
  selectedFiles = [];
  $('files').value = '';
  button.disabled = true;
  await Promise.all([loadDocuments(), loadSummary()]);
  const failed = results.filter(item => !item.ok);
  showStatus($('admin-status'), failed.length
    ? `${results.length - failed.length} 份完成，${failed.length} 份失败：${failed.map(item => `${item.title}：${item.message}`).join('；')}`
    : `${results.length} 份资料已解析并加入问答库。`, failed.length > 0);
});

$('document-search').addEventListener('input', () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => runAction(() => loadDocuments(), null), 250);
});
$('more-documents').addEventListener('click', () => runAction(() => loadDocuments({ append: true }), $('more-documents')));
$('refresh').addEventListener('click', () => runAction(refreshAll, $('refresh')));

$('documents').addEventListener('click', event => {
  const reparse = event.target.closest('[data-reparse]');
  if (reparse) {
    runAction(async () => {
      const result = await api(`/api/admin/documents/${encodeURIComponent(reparse.dataset.reparse)}/reparse`, jsonPost({}));
      showStatus($('admin-status'), `${result.document.title}：${result.message}`);
      await Promise.all([loadDocuments(), loadSummary()]);
    }, reparse);
    return;
  }
  const remove = event.target.closest('[data-delete]');
  if (remove) {
    deleteTarget = { id: remove.dataset.delete, title: remove.dataset.title };
    $('delete-title').textContent = deleteTarget.title;
    $('delete-dialog').showModal();
  }
});

$('confirm-delete').addEventListener('click', async event => {
  event.preventDefault();
  if (!deleteTarget) return;
  const button = $('confirm-delete');
  button.disabled = true;
  try {
    await api(`/api/admin/documents/${encodeURIComponent(deleteTarget.id)}`, { method: 'DELETE' });
    $('delete-dialog').close();
    showStatus($('admin-status'), `已删除：${deleteTarget.title}`);
    deleteTarget = null;
    await Promise.all([loadDocuments(), loadSummary()]);
  } catch (error) {
    $('delete-title').textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

$('password-form').addEventListener('submit', async event => {
  event.preventDefault();
  const currentPassword = $('current-password').value;
  const newPassword = $('new-password').value;
  const confirmation = $('confirm-password').value;
  showStatus($('password-status'), '');
  if (newPassword !== confirmation) {
    showStatus($('password-status'), '两次输入的新密码不一致。', true);
    return;
  }
  try {
    const result = await api('/api/admin/password', jsonPost({
      current_password: currentPassword,
      new_password: newPassword,
    }));
    $('password-form').reset();
    showStatus($('password-status'), result.message || '密码已更新。');
  } catch (error) {
    showStatus($('password-status'), error.message, true);
  }
});

$('copy-h5').addEventListener('click', async event => {
  const value = event.currentTarget.dataset.copy;
  try {
    await navigator.clipboard.writeText(value);
    event.currentTarget.textContent = '已复制';
    setTimeout(() => { event.currentTarget.textContent = '复制链接'; }, 1500);
  } catch {
    showStatus($('admin-status'), value);
  }
});

$('logout').addEventListener('click', async () => {
  try { await api('/api/admin/logout', jsonPost({})); } finally { location.reload(); }
});

api('/api/admin/session').then(() => {
  setAuthenticated(true);
  return refreshAll();
}).catch(() => setAuthenticated(false));
