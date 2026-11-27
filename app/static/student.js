const $ = id => document.getElementById(id);
const api = async (path, options = {}) => {
  const response = await fetch(path, { credentials: 'same-origin', ...options });
  let data = {};
  try { data = await response.json(); } catch {}
  if (!response.ok) throw new Error(data.detail || data.message || `请求失败（${response.status}）`);
  return data;
};
const jsonPost = body => ({
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
});

let history = [];
let busy = false;
const welcomeMessage = $('chat-log').firstElementChild.cloneNode(true);

function scrollBottom() {
  const log = $('chat-log');
  log.scrollTop = log.scrollHeight;
}

function makeTurn(role) {
  const article = document.createElement('article');
  article.className = `chat-turn chat-turn-${role}`;
  const avatar = document.createElement('span');
  avatar.className = role === 'assistant' ? 'assistant-avatar' : 'student-avatar';
  avatar.textContent = role === 'assistant' ? 'AI' : '我';
  avatar.setAttribute('aria-hidden', 'true');
  const content = document.createElement('div');
  content.className = 'turn-content';
  article.append(avatar, content);
  $('chat-log').appendChild(article);
  return content;
}

function addSources(container, result) {
  const docs = new Map();
  for (const group of result.answer_view?.groups || []) {
    if (group.document_id && group.title) docs.set(group.document_id, group.title);
  }
  for (const source of result.sources || []) {
    if (source.document_id && source.title) docs.set(source.document_id, source.title);
  }
  if (!docs.size) return;
  const section = document.createElement('section');
  section.className = 'source-list';
  const title = document.createElement('h3');
  title.textContent = '相关文档';
  section.appendChild(title);
  for (const [id, name] of docs) {
    const row = document.createElement('div');
    row.className = 'source-row';
    const text = document.createElement('span');
    text.textContent = name;
    const download = document.createElement('a');
    download.href = `/api/documents/${encodeURIComponent(id)}/download`;
    download.textContent = '查看';
    download.setAttribute('aria-label', `查看${name}`);
    row.append(text, download);
    section.appendChild(row);
  }
  container.appendChild(section);
}

function renderAnswer(container, result) {
  container.replaceChildren();
  const title = document.createElement('p');
  title.className = 'answer-title';
  title.textContent = 'AI 辅导员';
  container.appendChild(title);

  const view = result.answer_view || {};
  const paragraphs = Array.isArray(view.paragraphs) && view.paragraphs.length
    ? view.paragraphs
    : [result.answer || '暂时无法回答。'];
  for (const text of paragraphs) {
    const p = document.createElement('p');
    p.className = 'answer-paragraph';
    p.textContent = text;
    container.appendChild(p);
  }
  if (view.context_note) {
    const note = document.createElement('p');
    note.className = 'answer-context';
    note.textContent = view.context_note;
    container.appendChild(note);
  }
  const notFound = result.mode === 'insufficient_evidence';
  if (!notFound) addSources(container, result);
}

function setBusy(next) {
  busy = next;
  $('ask').disabled = next;
  $('ask').innerHTML = next
    ? '<span class="send-spinner" aria-hidden="true"></span><span>处理中</span>'
    : '<span>发送</span><span aria-hidden="true">↑</span>';
  $('question').disabled = next;
  $('chat-log').setAttribute('aria-busy', String(next));
}

async function ask(rawQuestion) {
  const question = rawQuestion.trim();
  if (!question || busy) return;
  $('chat-log').querySelector('.welcome-message')?.remove();
  const userTurn = makeTurn('user');
  userTurn.textContent = question;
  $('question').value = '';
  $('question').style.height = 'auto';
  const answer = makeTurn('assistant');
  answer.classList.add('turn-pending');
  answer.textContent = '正在查找相关资料…';
  setBusy(true);
  scrollBottom();
  try {
    const result = await api('/api/chat', jsonPost({
      question,
      history: history.slice(-8),
      web_search: false,
    }));
    renderAnswer(answer, result);
    history = [...history, {
      question: result.context_question || result.resolved_question || question,
      document_ids: result.document_ids || [],
      competition_id: result.competition_id || null,
    }].slice(-30);
  } catch (error) {
    answer.textContent = `暂时无法连接问答服务。${error.message}`;
  } finally {
    answer.classList.remove('turn-pending');
    setBusy(false);
    scrollBottom();
    $('question').focus({ preventScroll: true });
  }
}

function resetChat() {
  if (busy) return;
  history = [];
  $('chat-log').replaceChildren(welcomeMessage.cloneNode(true));
  $('question').value = '';
  $('question').style.height = 'auto';
  bindQuickPrompts();
  $('question').focus();
}

function bindQuickPrompts() {
  document.querySelectorAll('[data-question]').forEach(button => {
    button.onclick = () => ask(button.dataset.question);
  });
}

$('chat-form').addEventListener('submit', event => {
  event.preventDefault();
  ask($('question').value);
});

$('question').addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $('chat-form').requestSubmit();
  }
});

$('question').addEventListener('input', () => {
  const field = $('question');
  field.style.height = 'auto';
  field.style.height = `${Math.min(field.scrollHeight, 160)}px`;
});

$('new-chat').addEventListener('click', resetChat);
bindQuickPrompts();

Promise.all([
  api('/api/health').then(data => {
    $('health').textContent = data.chat_ready ? '服务在线' : '服务暂不可用';
    $('health').previousElementSibling.classList.toggle('state-dot-off', !data.chat_ready);
  }).catch(() => {
    $('health').textContent = '连接异常';
    $('health').previousElementSibling.classList.add('state-dot-off');
  }),
  api('/api/coverage').then(data => {
    $('document-count').textContent = Number(data.published ?? data.documents ?? 0).toLocaleString('zh-CN');
    $('coverage').textContent = '问答资料已就绪';
    $('coverage-dot').classList.add('coverage-dot-on');
  }).catch(() => {
    $('coverage').textContent = '资料状态暂不可用';
    $('coverage-dot').classList.add('coverage-dot-off');
  }),
]);
