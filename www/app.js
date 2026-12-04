/* ============================================================
   Finance App — 100% Open Finance Frontend (Web + PWA + Capacitor)
   Backed by FastAPI + SQLite + Pluggy Open Finance + Insights Engine
   ============================================================ */

const CATS = {
  receita: {
    icons: { Salary: 'Sal\u00e1rio', Investments: 'Investimentos', Freelance: 'Freelance', Other: 'Outro' },
    emojis: { Salary: '\uD83D\uDCB0', Investments: '\uD83D\uDCC8', Freelance: '\uD83D\uDCBB', Other: '\u2728' }
  },
  expense: {
    icons: {
      Food: 'Alimenta\u00e7\u00e3o',
      Transport: 'Transporte',
      Housing: 'Moradia',
      Health: 'Sa\u00fade',
      Entertainment: 'Lazer',
      Shopping: 'Compras',
      Education: 'Educa\u00e7\u00e3o',
      Other: 'Outro'
    },
    emojis: {
      Food: '\uD83C\uDF7D\uFE0F',
      Transport: '\uD83D\uDE97',
      Housing: '\uD83C\uDFE0',
      Health: '\uD83D\uDC8A',
      Entertainment: '\uD83C\uDFAC',
      Shopping: '\uD83D\uDECD\uFE0F',
      Education: '\uD83D\uDCDA',
      Other: '\uD83D\uDCE6'
    }
  }
};

const CAT_NAMES = {};
for (const [, cfg] of Object.entries(CATS)) {
  for (const [key, name] of Object.entries(cfg.icons)) CAT_NAMES[key] = name;
}

const EXPENSE_COLORS = ['#ef4444', '#f97316', '#f59e0b', '#84cc16', '#22c55e', '#06b6d4', '#6366f1', '#a855f7'];
const REVENUE_COLORS = ['#22c55e', '#10b981', '#059669', '#34d399'];

/* ---- App state ---- */
const state = {
  transactions: [],
  budgets: {},
  items: [],
  accountsData: {
    bank_accounts: [],
    credit_cards: [],
    summary: {
      connected_institutions: 0,
      total_bank_balance: 0,
      total_credit_used: 0,
      total_credit_limit: 0,
      total_credit_available: 0,
      net_worth: 0
    }
  },
  insights: null,
  pluggyStatus: null,
  auth: { auth_enabled: false, authenticated: true, username: null, source: null },
  activeTab: 'overview',
  eventSource: null,
  deferredInstallPrompt: null
};

/* ---- Auth Token & API configuration ---- */
function getAuthToken() {
  return (localStorage.getItem('finance_auth_token') || '').trim();
}

function setAuthToken(token) {
  if (token) localStorage.setItem('finance_auth_token', token);
  else localStorage.removeItem('finance_auth_token');
}

function isNativeCapacitor() {
  return Boolean(
    window.Capacitor?.isNativePlatform?.() ||
    window.location.protocol === 'capacitor:' ||
    window.location.protocol === 'file:'
  );
}

function getApiBase() {
  const saved = (localStorage.getItem('finance_api_base') || '').trim().replace(/\/+$/, '');
  if (saved) return saved;
  return '';
}

async function apiFetch(path, options = {}) {
  const url = `${getApiBase()}${path}`;
  const headers = { ...(options.headers || {}) };
  const token = getAuthToken();
  if (token && !headers['Authorization']) {
    headers['Authorization'] = `Bearer ${token}`;
  }
  if (options.body && typeof options.body === 'string' && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }
  const resp = await fetch(url, { ...options, headers });
  const contentType = resp.headers.get('content-type') || '';
  const data = contentType.includes('application/json') ? await resp.json() : await resp.text();
  if (resp.status === 401 && !path.startsWith('/api/auth/login') && !path.startsWith('/api/auth/change-password')) {
    setAuthToken('');
    closeRealtimeEvents();
    showLoginScreen('Sua sess\u00e3o expirou. Fa\u00e7a login novamente.');
    throw new Error('Autentica\u00e7\u00e3o necess\u00e1ria');
  }
  if (!resp.ok) {
    const msg = (data && typeof data === 'object' && (data.detail || data.message)) || `Erro HTTP ${resp.status}`;
    throw new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
  }
  return data;
}

/* ---- Utilities ---- */
const fmt = v => parseFloat(v || 0).toLocaleString('pt-BR', { style: 'currency', currency: 'BRL' });
const safeRound = n => Math.round(Number(n || 0) * 100) / 100;
const esc = s => {
  if (typeof s !== 'string') return '';
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#x27;');
};

function catLabel(type, cat) {
  const emoji = CATS[type]?.emojis?.[cat] || '\uD83D\uDCE6';
  const name = CATS[type]?.icons?.[cat] || CAT_NAMES[cat] || cat;
  return `${emoji} ${esc(name)}`;
}

function fmtDateBR(isoDate) {
  if (!isoDate) return '-';
  try {
    const clean = String(isoDate).slice(0, 10);
    return new Date(clean + 'T12:00:00').toLocaleDateString('pt-BR');
  } catch {
    return esc(String(isoDate));
  }
}

function fmtDateTimeBR(iso) {
  if (!iso) return 'Nunca';
  try {
    return new Date(iso).toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'short' });
  } catch {
    return esc(String(iso));
  }
}

/* ---- Currency mask ---- */
function moneyInput(el) {
  if (!el) return;
  el.addEventListener('input', () => {
    let digits = el.value.replace(/\D/g, '');
    if (!digits) { el.value = ''; return; }
    while (digits.length < 3) digits = '0' + digits;
    el.value = 'R$ ' + Number(digits.slice(0, -2)).toLocaleString('pt-BR') + ',' + digits.slice(-2);
  });
}

function parseMoney(raw) {
  const digits = raw?.replace(/\D/g, '') ?? '';
  if (!digits) return NaN;
  return parseInt(digits, 10) / 100;
}

/* ---- Toasts & Confirm Dialog ---- */
function toast(msg, type = 'success') {
  let c = document.getElementById('toast-c');
  if (!c) {
    c = document.createElement('div');
    c.id = 'toast-c';
    c.className = 'toast-container';
    document.body.appendChild(c);
  }
  const t = document.createElement('div');
  t.className = 'toast toast-' + type;
  t.textContent = msg;
  c.appendChild(t);
  setTimeout(() => {
    t.classList.add('leaving');
    setTimeout(() => t.remove(), 260);
  }, 3100);
}

function confirmDel(msg, onYes) {
  const ev = document.getElementById('confirm-ov');
  document.getElementById('confirm-msg').textContent = msg;
  ev.classList.add('open');
  document.getElementById('confirm-yes').onclick = () => { ev.classList.remove('open'); onYes(); };
  document.getElementById('confirm-no').onclick = () => { ev.classList.remove('open'); };
}

/* ---- PWA Registration & Install Prompt ---- */
function initPwa() {
  if ('serviceWorker' in navigator && window.location.protocol !== 'capacitor:' && window.location.protocol !== 'file:') {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  }
  window.addEventListener('beforeinstallprompt', (e) => {
    e.preventDefault();
    state.deferredInstallPrompt = e;
    const btn = document.getElementById('btn-pwa-install');
    if (btn) btn.style.display = 'inline-block';
  });
  window.addEventListener('appinstalled', () => {
    state.deferredInstallPrompt = null;
    const btn = document.getElementById('btn-pwa-install');
    if (btn) btn.style.display = 'none';
    toast('Finance instalado no seu dispositivo!');
  });
}

async function promptPwaInstall() {
  if (!state.deferredInstallPrompt) return;
  state.deferredInstallPrompt.prompt();
  await state.deferredInstallPrompt.userChoice;
  state.deferredInstallPrompt = null;
  const btn = document.getElementById('btn-pwa-install');
  if (btn) btn.style.display = 'none';
}

/* ---- Real-Time Server-Sent Events (SSE) ---- */
function closeRealtimeEvents() {
  if (state.eventSource) {
    try { state.eventSource.close(); } catch {}
    state.eventSource = null;
  }
}

function initRealtimeEvents() {
  closeRealtimeEvents();
  const badge = document.getElementById('live-badge');
  try {
    const token = getAuthToken();
    const qs = token ? `?token=${encodeURIComponent(token)}` : '';
    const es = new EventSource(`${getApiBase()}/api/events${qs}`);
    state.eventSource = es;

    const markOnline = () => {
      if (badge) { badge.textContent = 'Ao vivo'; badge.classList.add('online'); }
    };
    es.addEventListener('connected', markOnline);
    es.onopen = markOnline;
    es.onerror = () => {
      if (badge) { badge.textContent = 'Reconectando'; badge.classList.remove('online'); }
    };
    es.addEventListener('sync_complete', async () => {
      await refreshAll();
      toast('Dados banc\u00e1rios atualizados em tempo real!', 'info');
    });
    es.addEventListener('item_updated', () => refreshAll());
    es.addEventListener('item_deleted', () => refreshAll());
  } catch {
    if (badge) { badge.textContent = '\u25cf Offline'; badge.classList.remove('online'); }
  }
}

/* ---- Pluggy Open Finance Integration ---- */
async function openPluggyConnect(itemId = null) {
  if (typeof PluggyConnect === 'undefined') {
    return toast('SDK do Pluggy Connect n\u00e3o carregou. Verifique sua conex\u00e3o com a internet.', 'error');
  }
  try {
    toast('Preparando conex\u00e3o segura Open Finance...', 'info');
    const body = itemId ? { item_id: itemId } : {};
    const res = await apiFetch('/api/pluggy/connect-token', {
      method: 'POST',
      body: JSON.stringify(body)
    });
    const { connectToken, includeSandbox } = res.data || {};
    if (!connectToken) throw new Error('Token de conex\u00e3o n\u00e3o retornado pelo servidor.');

    const widget = new PluggyConnect({
      connectToken,
      includeSandbox: Boolean(includeSandbox),
      onSuccess: async (itemData) => {
        const connectedId = itemData?.item?.id || itemId;
        if (!connectedId) {
          toast('Conex\u00e3o conclu\u00edda, mas ID do item n\u00e3o foi retornado.', 'error');
          return;
        }
        toast('Banco conectado! Sincronizando contas, faturas e insights...', 'info');
        try {
          const syncRes = await apiFetch('/api/pluggy/items', {
            method: 'POST',
            body: JSON.stringify({ item_id: connectedId })
          });
          const d = syncRes.data || {};
          await refreshAll();
          goTab('overview');
          toast(`Sincronizado! ${d.accounts_synced || 0} conta(s) e ${d.transactions_inserted || 0} transa\u00e7\u00f5es.`);
        } catch (err) {
          toast('Erro ao sincronizar item: ' + err.message, 'error');
        }
      },
      onError: (err) => {
        console.error('Pluggy Connect error:', err);
        toast('Erro no Pluggy Connect: ' + (err?.message || 'tente novamente'), 'error');
      },
      onClose: () => {}
    });

    widget.init();
  } catch (err) {
    toast(err.message || 'N\u00e3o foi poss\u00edvel abrir o Pluggy Connect', 'error');
  }
}

async function syncItem(itemId, triggerRefresh = true) {
  try {
    toast('Sincronizando institui\u00e7\u00e3o...', 'info');
    const res = await apiFetch(`/api/pluggy/items/${encodeURIComponent(itemId)}/sync`, {
      method: 'POST',
      body: JSON.stringify({ trigger_refresh: triggerRefresh })
    });
    const d = res.data || {};
    await refreshAll();
    toast(`Atualizado: ${d.accounts_synced || 0} conta(s), +${d.transactions_inserted || 0} nova(s) transa\u00e7\u00f5es.`);
  } catch (err) {
    toast('Erro na sincroniza\u00e7\u00e3o: ' + err.message, 'error');
  }
}

async function syncAllItems(triggerRefresh = true) {
  if (!state.items.length) {
    return toast('Nenhum banco conectado ainda. Clique em "+ Conectar banco".', 'info');
  }
  const btnAll = document.getElementById('btn-sync-all');
  const btnTop = document.getElementById('btn-sync-top');
  if (btnAll) btnAll.disabled = true;
  if (btnTop) btnTop.disabled = true;
  try {
    toast('Sincronizando todas as contas...', 'info');
    const res = await apiFetch(`/api/pluggy/sync-all?trigger_refresh=${triggerRefresh ? 'true' : 'false'}`, {
      method: 'POST'
    });
    const synced = res.data?.synced || [];
    const errors = res.data?.errors || [];
    await refreshAll();
    if (errors.length) {
      toast(`${synced.length} atualizado(s), ${errors.length} com erro.`, 'error');
    } else {
      const totalNew = synced.reduce((s, x) => s + (x.transactions_inserted || 0), 0);
      toast(`Todos os bancos sincronizados (+${totalNew} nova(s) transa\u00e7\u00f5es)!`);
    }
  } catch (err) {
    toast('Erro ao sincronizar: ' + err.message, 'error');
  } finally {
    if (btnAll) btnAll.disabled = false;
    if (btnTop) btnTop.disabled = false;
  }
}

function deleteItem(itemId, name) {
  confirmDel(`Desconectar "${name}" e remover suas contas e transa\u00e7\u00f5es sincronizadas?`, async () => {
    try {
      await apiFetch(`/api/pluggy/items/${encodeURIComponent(itemId)}`, { method: 'DELETE' });
      await refreshAll();
      toast(`${name} desconectado.`, 'info');
    } catch (err) {
      toast('Erro ao desconectar: ' + err.message, 'error');
    }
  });
}

function filterByAccount(accountId) {
  const sel = document.getElementById('account-sel');
  if (sel) sel.value = accountId;
  goTab('overview');
  renderOverview();
}

/* ---- Authentication UI & Flows ---- */
let authScreenMode = 'login'; // 'login' | 'setup'

function setAuthMode(mode) {
  showLoginScreen('', mode);
}

function showLoginScreen(errorMsg = '', mode = 'login', openServerConfig = false) {
  authScreenMode = mode;
  const scr = document.getElementById('auth-screen');
  const titleEl = document.getElementById('auth-title');
  const subEl = document.getElementById('auth-subtitle');
  const pass2Wrap = document.getElementById('login-pass2-wrap');
  const pass2In = document.getElementById('login-pass2');
  const userIn = document.getElementById('login-user');
  const btn = document.getElementById('btn-login-submit');
  const errEl = document.getElementById('login-error');
  const apiIn = document.getElementById('login-api-base');
  const tabLogin = document.getElementById('tab-auth-login');
  const tabSetup = document.getElementById('tab-auth-setup');
  const srvDetails = document.getElementById('auth-server-details');

  if (tabLogin) tabLogin.classList.toggle('on', mode === 'login');
  if (tabSetup) tabSetup.classList.toggle('on', mode === 'setup');

  if (mode === 'setup') {
    if (titleEl) titleEl.textContent = 'Criar usu\u00e1rio e senha';
    if (subEl) subEl.textContent = 'Primeiro acesso: defina seu login pessoal para proteger suas finan\u00e7as.';
    if (pass2Wrap) pass2Wrap.style.display = 'flex';
    if (pass2In) pass2In.required = true;
    if (userIn && !userIn.value) userIn.value = 'admin';
    if (btn) btn.textContent = 'Criar acesso e entrar';
  } else {
    if (titleEl) titleEl.textContent = 'Entrar na sua conta';
    if (subEl) subEl.textContent = 'Acesse suas contas, faturas e insights em tempo real.';
    if (pass2Wrap) pass2Wrap.style.display = 'none';
    if (pass2In) { pass2In.required = false; pass2In.value = ''; }
    if (btn) btn.textContent = 'Entrar';
  }

  if (apiIn) apiIn.value = localStorage.getItem('finance_api_base') || '';
  if (srvDetails && (openServerConfig || (isNativeCapacitor() && !getApiBase()))) {
    srvDetails.open = true;
  }
  if (errEl) errEl.textContent = errorMsg || '';
  if (scr) {
    scr.classList.add('open');
    scr.setAttribute('aria-hidden', 'false');
    setTimeout(() => (mode === 'setup' ? document.getElementById('login-pass') : userIn)?.focus(), 120);
  }
}

function hideLoginScreen() {
  const scr = document.getElementById('auth-screen');
  if (scr) {
    scr.classList.remove('open');
    scr.setAttribute('aria-hidden', 'true');
  }
}

function renderAuthSettings() {
  const pill = document.getElementById('auth-status-pill');
  const desc = document.getElementById('auth-settings-desc');
  const setupBox = document.getElementById('auth-setup-box');
  const manageBox = document.getElementById('auth-manage-box');
  const logoutTop = document.getElementById('btn-logout-top');
  const a = state.auth || {};

  if (a.auth_enabled) {
    if (pill) { pill.textContent = 'Protegido'; pill.className = 'status-pill status-ok'; }
    if (desc) desc.textContent = `Sess\u00e3o ativa como "${a.username || 'admin'}". Todas as rotas da API exigem login.`;
    if (setupBox) setupBox.style.display = 'none';
    if (manageBox) manageBox.style.display = 'block';
    if (logoutTop) logoutTop.style.display = 'inline-flex';
  } else {
    if (pill) { pill.textContent = 'Sem senha'; pill.className = 'status-pill status-warn'; }
    if (desc) desc.textContent = 'Ative um usu\u00e1rio e senha abaixo para proteger o acesso pelo celular ou na nuvem.';
    if (setupBox) setupBox.style.display = 'block';
    if (manageBox) manageBox.style.display = 'none';
    if (logoutTop) logoutTop.style.display = 'none';
  }
}

async function checkAuthAndBoot() {
  if (isNativeCapacitor() && !getApiBase()) {
    showLoginScreen('Informe a URL do seu servidor abaixo (ex.: http://192.168.x.x:8000) e toque em Aplicar.', 'login', true);
    return false;
  }
  try {
    const res = await apiFetch('/api/auth/status');
    if (!res || typeof res !== 'object' || !res.data || typeof res.data.auth_enabled !== 'boolean') {
      throw new Error('Resposta inv\u00e1lida do servidor. Verifique a URL configurada abaixo.');
    }
    state.auth = res.data;
    renderAuthSettings();
    if (!state.auth.auth_enabled) {
      showLoginScreen('', 'setup');
      return false;
    }
    if (!state.auth.authenticated) {
      showLoginScreen('', 'login');
      return false;
    }
    hideLoginScreen();
    await refreshAll();
    initRealtimeEvents();
    return true;
  } catch (err) {
    console.error('Auth status check failed:', err);
    showLoginScreen(
      'N\u00e3o foi poss\u00edvel conectar ao servidor. Verifique a URL abaixo e clique em Aplicar.',
      'login',
      true
    );
    return false;
  }
}

async function submitAuthForm(e) {
  e.preventDefault();
  const user = (document.getElementById('login-user')?.value || '').trim();
  const pass = document.getElementById('login-pass')?.value || '';
  const pass2 = document.getElementById('login-pass2')?.value || '';
  const errEl = document.getElementById('login-error');
  const btn = document.getElementById('btn-login-submit');
  if (errEl) errEl.textContent = '';

  if (authScreenMode === 'setup') {
    if (user.length < 2) { if (errEl) errEl.textContent = 'Usu\u00e1rio deve ter pelo menos 2 caracteres.'; return; }
    if (pass.length < 6) { if (errEl) errEl.textContent = 'A senha deve ter pelo menos 6 caracteres.'; return; }
    if (pass !== pass2) { if (errEl) errEl.textContent = 'As senhas n\u00e3o conferem.'; return; }
  }

  if (btn) btn.disabled = true;
  try {
    const endpoint = authScreenMode === 'setup' ? '/api/auth/setup' : '/api/auth/login';
    const res = await apiFetch(endpoint, {
      method: 'POST',
      body: JSON.stringify({ username: user, password: pass })
    });
    setAuthToken(res.data?.token || '');
    document.getElementById('login-pass').value = '';
    if (document.getElementById('login-pass2')) document.getElementById('login-pass2').value = '';
    state.auth = {
      auth_enabled: true,
      authenticated: true,
      username: res.data?.username || user,
      source: authScreenMode === 'setup' ? 'db' : 'login'
    };
    renderAuthSettings();
    hideLoginScreen();
    await refreshAll();
    initRealtimeEvents();
    toast(authScreenMode === 'setup' ? 'Acesso criado e ativado com sucesso!' : `Bem-vindo, ${state.auth.username}!`);
  } catch (err) {
    if (errEl) errEl.textContent = err.message || 'Usu\u00e1rio ou senha inv\u00e1lidos.';
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function applyLoginApiBase() {
  const val = (document.getElementById('login-api-base')?.value || '').trim().replace(/\/+$/, '');
  if (val) localStorage.setItem('finance_api_base', val);
  else localStorage.removeItem('finance_api_base');
  const settingsInput = document.getElementById('api-base-input');
  if (settingsInput) settingsInput.value = val;
  toast('Servidor atualizado. Verificando conex\u00e3o...', 'info');
  await checkAuthAndBoot();
}

async function submitAuthSetup() {
  const user = (document.getElementById('setup-user')?.value || '').trim();
  const p1 = document.getElementById('setup-pass')?.value || '';
  const p2 = document.getElementById('setup-pass2')?.value || '';
  if (user.length < 2) return toast('Usu\u00e1rio deve ter pelo menos 2 caracteres', 'error');
  if (p1.length < 6) return toast('A senha deve ter pelo menos 6 caracteres', 'error');
  if (p1 !== p2) return toast('As senhas n\u00e3o conferem', 'error');

  try {
    const res = await apiFetch('/api/auth/setup', {
      method: 'POST',
      body: JSON.stringify({ username: user, password: p1 })
    });
    setAuthToken(res.data?.token || '');
    document.getElementById('setup-pass').value = '';
    document.getElementById('setup-pass2').value = '';
    state.auth = { auth_enabled: true, authenticated: true, username: res.data?.username || user, source: 'db' };
    renderAuthSettings();
    initRealtimeEvents();
    toast('Login ativado com sucesso! Suas rotas agora est\u00e3o protegidas.');
  } catch (err) {
    toast(err.message || 'Erro ao ativar login', 'error');
  }
}

function toggleChangePassForm() {
  const f = document.getElementById('change-pass-form');
  if (f) f.style.display = f.style.display === 'none' ? 'block' : 'none';
}

async function submitChangePassword() {
  const cur = document.getElementById('cp-current')?.value || '';
  const n1 = document.getElementById('cp-new')?.value || '';
  const n2 = document.getElementById('cp-new2')?.value || '';
  if (n1.length < 6) return toast('A nova senha deve ter pelo menos 6 caracteres', 'error');
  if (n1 !== n2) return toast('A confirma\u00e7\u00e3o da nova senha n\u00e3o confere', 'error');

  try {
    const res = await apiFetch('/api/auth/change-password', {
      method: 'POST',
      body: JSON.stringify({ current_password: cur, new_password: n1 })
    });
    setAuthToken(res.data?.token || '');
    document.getElementById('cp-current').value = '';
    document.getElementById('cp-new').value = '';
    document.getElementById('cp-new2').value = '';
    toggleChangePassForm();
    initRealtimeEvents();
    toast('Senha alterada! Outros dispositivos foram desconectados.');
  } catch (err) {
    toast(err.message || 'Erro ao alterar senha', 'error');
  }
}

function logout() {
  setAuthToken('');
  closeRealtimeEvents();
  state.auth.authenticated = false;
  showLoginScreen('');
  toast('Voc\u00ea saiu da conta.', 'info');
}

function logoutAllDevices() {
  confirmDel('Encerrar sess\u00e3o em todos os celulares e navegadores conectados?', async () => {
    try {
      await apiFetch('/api/auth/logout-all', { method: 'POST' });
    } catch {}
    logout();
  });
}

/* ---- Initial Load & Refresh ---- */
async function load() {
  initPwa();
  fillCats('e');
  moneyInput(document.getElementById('budget-amount-input'));

  const bSel = document.getElementById('budget-cat');
  if (bSel) {
    bSel.innerHTML = '';
    for (const [k, v] of Object.entries(CATS.expense.icons)) {
      const o = document.createElement('option');
      o.value = k;
      o.textContent = `${CATS.expense.emojis[k] || ''} ${v}`;
      bSel.appendChild(o);
    }
  }

  const apiInput = document.getElementById('api-base-input');
  if (apiInput) apiInput.value = localStorage.getItem('finance_api_base') || '';

  await checkAuthAndBoot();
}

async function fetchInsightsForSelectedMonth() {
  const month = document.getElementById('month-sel')?.value || '';
  const query = month && month !== 'all' ? `?month=${encodeURIComponent(month)}` : '';
  const res = await apiFetch(`/api/insights${query}`);
  state.insights = res.data || null;
}

async function refreshAll() {
  try {
    const [txRes, accRes, itemsRes, statusRes, budRes] = await Promise.all([
      apiFetch('/api/transactions'),
      apiFetch('/api/accounts'),
      apiFetch('/api/pluggy/items'),
      apiFetch('/api/pluggy/status'),
      apiFetch('/api/budgets')
    ]);

    state.transactions = txRes.data || [];
    state.accountsData = accRes.data || state.accountsData;
    state.items = itemsRes.data || [];
    state.pluggyStatus = statusRes.data || null;
    state.budgets = budRes.data || {};

    populateMonthFilter();
    populateAccountFilter();
    await fetchInsightsForSelectedMonth();

    renderOverview();
    renderAccountsPage();
    renderBudgets();
    renderAnalysis();
    renderSettingsPluggyInfo();
  } catch (err) {
    console.error('Failed to refresh data:', err);
    toast('Erro ao conectar na API: ' + err.message, 'error');
  }
}

/* ---- Filters ---- */
function populateMonthFilter() {
  const sel = document.getElementById('month-sel');
  if (!sel) return;
  const prevVal = sel.value;
  const months = new Set();
  for (const t of state.transactions) {
    if (t.date) months.add(t.date.slice(0, 7));
  }
  const ym = new Date().toISOString().slice(0, 7);
  months.add(ym);

  sel.innerHTML = '<option value="all">Todos os meses</option>';
  for (const m of [...months].sort().reverse()) {
    const [y, mo] = m.split('-');
    const d = new Date(parseInt(y, 10), parseInt(mo, 10) - 1);
    const opt = document.createElement('option');
    opt.value = m;
    opt.textContent = d.toLocaleDateString('pt-BR', { month: 'long', year: 'numeric' });
    sel.appendChild(opt);
  }
  if (prevVal && [...sel.options].some(o => o.value === prevVal)) {
    sel.value = prevVal;
  } else {
    sel.value = ym;
  }
}

function populateAccountFilter() {
  const sel = document.getElementById('account-sel');
  if (!sel) return;
  const prevVal = sel.value;

  sel.innerHTML = '<option value="all">Todas as contas</option>';
  const allAccounts = [
    ...(state.accountsData.bank_accounts || []),
    ...(state.accountsData.credit_cards || [])
  ];
  for (const acc of allAccounts) {
    const opt = document.createElement('option');
    opt.value = acc.id;
    const tag = acc.type === 'CREDIT' ? '\uD83D\uDCB3' : '\uD83C\uDFE6';
    opt.textContent = `${tag} ${acc.connector_name || ''} \u2022 ${acc.name}`;
    sel.appendChild(opt);
  }
  if (prevVal && [...sel.options].some(o => o.value === prevVal)) {
    sel.value = prevVal;
  }
}

function getFilteredTransactions() {
  const month = document.getElementById('month-sel')?.value || 'all';
  const accountId = document.getElementById('account-sel')?.value || 'all';
  const query = (document.getElementById('tx-search')?.value || '').trim().toLowerCase();

  return state.transactions.filter(t => {
    if (month !== 'all' && !(t.date && t.date.startsWith(month))) return false;
    if (accountId !== 'all' && t.account_id !== accountId) return false;
    if (query) {
      const catPt = (CAT_NAMES[t.category] || t.category || '').toLowerCase();
      const hay = `${t.description || ''} ${catPt} ${t.connector_name || ''} ${t.account_name || ''}`.toLowerCase();
      if (!hay.includes(query)) return false;
    }
    return true;
  });
}

/* ---- Pierre Insights Rendering Helpers ---- */
function renderSuggestionCards(suggestions, limit = null) {
  const list = limit ? suggestions.slice(0, limit) : suggestions;
  if (!list || !list.length) {
    return '<div class="empty">Nenhum alerta no momento.</div>';
  }
  return list.map(s => {
    const saveTag = s.potential_savings
      ? `<span class="suggestion-save-tag">Economia potencial: ${fmt(s.potential_savings)}</span>`
      : '';
    return `
      <div class="suggestion-item suggestion-${esc(s.severity || 'tip')}">
        <div class="suggestion-icon">${esc(s.icon || '\uD83D\uDCA1')}</div>
        <div class="suggestion-body">
          <div class="suggestion-title">
            <span>${esc(s.title)}</span>
            ${saveTag}
          </div>
          <div class="suggestion-detail">${esc(s.detail)}</div>
        </div>
      </div>`;
  }).join('');
}

function fmtMonthBR(ym) {
  if (!ym || !ym.includes('-')) return ym || '-';
  const [y, m] = ym.split('-');
  return `${m}/${y}`;
}

function renderInstallmentsMarkup(instData) {
  const items = instData?.items || [];
  if (!items.length) {
    return '<div class="empty">Nenhum parcelamento ativo detectado.</div>';
  }
  return items.map(i => {
    const pct = Math.min(100, Math.round((i.current_installment / Math.max(1, i.total_installments)) * 100));
    const remLabel = i.remaining_installments > 0
      ? `Restam ${i.remaining_installments} (${fmt(i.remaining_total)})`
      : '\u00daltima parcela';
    return `
      <div class="inst-row">
        <div class="inst-top">
          <div>
            <div class="sub-name">${esc(i.merchant)}</div>
            <div class="sub-meta">${catLabel('expense', i.category)} \u2022 Parcela ${i.current_installment}/${i.total_installments} \u2022 Termina em ${fmtMonthBR(i.end_month)}</div>
          </div>
          <div class="sub-amount">
            <div>${fmt(i.installment_amount)}/m\u00eas</div>
            <div class="meta-text">${remLabel}</div>
          </div>
        </div>
        <div class="inst-bar-bg"><div class="inst-bar-fill" style="width:${pct}%"></div></div>
      </div>`;
  }).join('');
}

function renderSubscriptionsMarkup(subsData) {
  const items = subsData?.items || [];
  if (!items.length) {
    return '<div class="empty">Nenhuma assinatura fixa detectada ainda.</div>';
  }
  return items.map(s => `
    <div class="sub-row">
      <div>
        <div class="sub-name">${esc(s.merchant)}</div>
        <div class="sub-meta">${catLabel('expense', s.category)} \u2022 Pr\u00f3xima prevista: ${fmtDateBR(s.next_expected_date)} (${s.months_detected} m\u00eas/meses)</div>
      </div>
      <div class="sub-amount">
        <div>${fmt(s.amount)}/m\u00eas</div>
        <div class="meta-text">${fmt(s.amount * 12)}/ano</div>
      </div>
    </div>`).join('');
}

function renderOneOffMarkup(oneOffData) {
  const items = oneOffData?.items || [];
  if (!items.length) {
    return '<div class="empty">Nenhum gasto pontual fora do padr\u00e3o neste m\u00eas.</div>';
  }
  return items.map(o => `
    <div class="sub-row">
      <div>
        <div class="sub-name">${esc(o.merchant)}</div>
        <div class="sub-meta">${catLabel('expense', o.category)} \u2022 ${fmtDateBR(o.date)} (contado 1x na proje\u00e7\u00e3o)</div>
      </div>
      <div class="sub-amount">
        <div>${fmt(o.amount)}</div>
      </div>
    </div>`).join('');
}

function renderProjectionCard() {
  const ins = state.insights;
  if (!ins) return;
  const p = ins.projection;
  const h = ins.health;
  const subs = ins.subscriptions;
  const inst = ins.installments;

  const badge = document.getElementById('health-badge');
  if (badge) {
    badge.textContent = h.score != null ? `Sa\u00fade: ${h.score}/100 \u2022 ${h.label}` : 'Sa\u00fade: --';
    badge.className = `health-badge ${h.tone && h.tone !== 'neutral' ? 'health-' + h.tone : ''}`;
  }

  const sub = document.getElementById('proj-subtitle');
  if (sub) {
    sub.textContent = p.is_current_month
      ? `Dia ${p.days_elapsed} de ${p.days_in_month} (${p.days_remaining} dias restantes) \u2022 Fixos e pontuais contados 1x`
      : `M\u00eas encerrado (${p.month})`;
  }

  document.getElementById('proj-exp').textContent = fmt(p.projected_expenses);
  const vsAvgEl = document.getElementById('proj-vs-avg');
  if (vsAvgEl) {
    if (p.vs_avg_pct != null) {
      const sign = p.vs_avg_pct > 0 ? '+' : '';
      vsAvgEl.innerHTML = `<span class="${p.vs_avg_pct > 10 ? 'red' : p.vs_avg_pct < 0 ? 'green' : ''}">${sign}${p.vs_avg_pct}% vs m\u00e9dia (${fmt(p.avg_monthly_expense)})</span>`;
    } else {
      vsAvgEl.textContent = 'Sem hist\u00f3rico anterior ainda';
    }
  }

  const balEl = document.getElementById('proj-bal');
  balEl.textContent = fmt(p.projected_balance);
  balEl.className = p.projected_balance >= 0 ? 'green' : 'red';
  document.getElementById('proj-savings').textContent =
    p.savings_rate != null ? `Taxa de poupan\u00e7a atual: ${p.savings_rate}%` : 'Aguardando receitas do m\u00eas';

  document.getElementById('proj-daily').textContent = `${fmt(p.daily_avg)}/dia`;
  document.getElementById('proj-safe-daily').textContent =
    p.days_remaining > 0 && p.safe_daily_spend > 0
      ? `Ritmo vari\u00e1vel seguro: at\u00e9 ${fmt(p.safe_daily_spend)}/dia`
      : '';

  const bdEl = document.getElementById('proj-breakdown');
  if (bdEl) {
    const chips = [
      `<span class="proj-chip">Fixos &amp; Parcelas: <strong>${fmt((p.fixed_and_installments_so_far || 0) + (p.expected_remaining_fixed || 0))}</strong></span>`,
      `<span class="proj-chip">Pontuais (1x): <strong>${fmt(p.one_off_so_far || 0)}</strong></span>`,
      `<span class="proj-chip">Vari\u00e1veis j\u00e1 gastos: <strong>${fmt(p.variable_so_far || 0)}</strong></span>`
    ];
    if (p.projected_variable_remaining > 0) {
      chips.push(`<span class="proj-chip">Vari\u00e1veis previstos: <strong>+${fmt(p.projected_variable_remaining)}</strong></span>`);
    }
    if (p.internal_transfers_excluded > 0) {
      chips.push(`<span class="proj-chip">${p.internal_transfers_excluded} mov. interna(s) ignorada(s)</span>`);
    }
    bdEl.innerHTML = chips.join('');
  }

  const pctDays = Math.min(100, Math.round((p.days_elapsed / Math.max(1, p.days_in_month)) * 100));
  const fill = document.getElementById('proj-progress-fill');
  if (fill) fill.style.width = `${pctDays}%`;

  document.getElementById('proj-days-left').textContent = `${pctDays}% do m\u00eas decorrido`;
  const parts = [];
  if (inst && inst.count > 0) parts.push(`\uD83E\uDDFE ${inst.count} parcelamento(s): faltam ${fmt(inst.remaining_total)}`);
  if (subs && subs.count > 0) parts.push(`\uD83D\uDD01 ${subs.count} assinatura(s): ${fmt(subs.monthly_total)}/m\u00eas`);
  document.getElementById('proj-subs-pill').textContent = parts.join(' \u2022 ');
}

/* ---- Overview Rendering ---- */
function renderOverview() {
  const txs = getFilteredTransactions();
  const month = document.getElementById('month-sel')?.value || 'all';
  const sum = state.accountsData.summary || {};

  const onboarding = document.getElementById('overview-onboarding');
  const strip = document.getElementById('overview-bank-strip');
  if (sum.connected_institutions > 0) {
    if (onboarding) onboarding.style.display = 'none';
    if (strip) {
      strip.style.display = 'flex';
      document.getElementById('ov-bank-bal').textContent = fmt(sum.total_bank_balance);
      document.getElementById('ov-cc-used').textContent = fmt(sum.total_credit_used);
      document.getElementById('ov-cc-avail').textContent = fmt(sum.total_credit_available);
      document.getElementById('ov-net-worth').textContent = fmt(sum.net_worth);
    }
  } else {
    if (strip) strip.style.display = 'none';
    if (onboarding) onboarding.style.display = 'flex';
  }

  const nonInternalTxs = txs.filter(t => !t.is_internal_transfer);
  const ine = safeRound(nonInternalTxs.filter(t => t.type === 'receita').reduce((s, t) => s + Number(t.amount), 0));
  const exp = safeRound(nonInternalTxs.filter(t => t.type === 'expense').reduce((s, t) => s + Number(t.amount), 0));
  const bal = safeRound(ine - exp);

  document.getElementById('lbl-bal').textContent = month === 'all' ? 'Saldo total' : 'Saldo do m\u00eas';
  document.getElementById('v-ine').textContent = fmt(ine);
  document.getElementById('v-exp').textContent = fmt(exp);
  const balEl = document.getElementById('v-bal');
  balEl.textContent = fmt(bal);
  balEl.className = `value ${bal > 0 ? 'green' : bal < 0 ? 'red' : 'white'}`;

  renderProjectionCard();

  const ovSugg = document.getElementById('overview-suggestions');
  if (ovSugg && state.insights) {
    ovSugg.innerHTML = renderSuggestionCards(state.insights.suggestions || [], 3);
  }

  document.getElementById('tx-count').textContent = String(txs.length);
  renderTable(txs);
  renderDetailCharts(nonInternalTxs);
  renderBudgets();
  renderAnalysis();
}

function renderTable(txs) {
  const tb = document.getElementById('tx-list');
  if (!tb) return;
  if (!txs.length) {
    tb.innerHTML = '<tr><td colspan="7"><div class="empty">Nenhuma transa\u00e7\u00e3o encontrada neste filtro</div></td></tr>';
    return;
  }
  tb.innerHTML = '';
  for (const t of txs) {
    const tr = document.createElement('tr');
    if (t.is_internal_transfer) tr.className = 'tx-internal';
    const lbl = t.type === 'receita' ? 'Receita' : 'Despesa';
    const p = t.type === 'receita' ? 'pill-r' : 'pill-e';
    const pendTag = t.status === 'PENDING' ? '<span class="source-tag pending">pendente</span>' : '';
    const instTag = (t.total_installments && t.total_installments > 1)
      ? `<span class="source-tag inst-badge">${t.installment_number || '?'}/${t.total_installments}</span>`
      : '';
    const intTag = t.is_internal_transfer ? '<span class="source-tag internal">\u21c4 Interna</span>' : '';

    let originBadge = '<span class="source-tag">Sincronizada</span>';
    if (t.account_name || t.connector_name) {
      const icon = t.account_type === 'CREDIT' ? '\uD83D\uDCB3' : '\uD83C\uDFE6';
      const label = t.connector_name
        ? `${t.connector_name}${t.account_name ? ' \u2022 ' + t.account_name : ''}`
        : t.account_name;
      originBadge = `<span class="source-tag pluggy">${icon} ${esc(label)}</span>`;
    }

    tr.innerHTML = `
      <td><span class="pill ${p}">${lbl}</span></td>
      <td>${catLabel(t.type, t.category)}</td>
      <td>${esc(String(t.description))}${instTag}${intTag}${pendTag}</td>
      <td>${originBadge}</td>
      <td style="font-weight:600;white-space:nowrap;text-align:right;font-variant-numeric:tabular-nums">${fmt(t.amount)}</td>
      <td style="white-space:nowrap;color:var(--muted)">${fmtDateBR(t.date)}</td>
      <td class="tx-actions">
        <button class="btn-s" onclick="editTx(${t.id})" aria-label="Recategorizar" title="Recategorizar">\u270f\ufe0f</button>
        <button class="btn-s" onclick="delTx(${t.id})" aria-label="Excluir" title="Excluir">\u2715</button>
      </td>`;
    tb.appendChild(tr);
  }
}

function renderDetailCharts(txs) {
  const cc = document.getElementById('ch-cat');
  if (cc) {
    const byC = {};
    for (const t of txs) {
      const k = t.type + '|' + t.category;
      byC[k] = safeRound((byC[k] || 0) + Number(t.amount));
    }
    const mc = Math.max(1, ...Object.values(byC));
    const entries = Object.entries(byC).sort((a, b) => b[1] - a[1]);

    cc.innerHTML = entries.length
      ? entries.map(([k, v]) => {
          const [type, cat] = k.split('|');
          const color = type === 'receita' ? '#4ade80' : '#f87171';
          return `<div class="bar-row"><span>${catLabel(type, cat)}</span><div class="bar-bg"><div class="bar-fill" style="width:${(v / mc) * 100}%;background:${color}"></div></div><div class="bar-amt">${fmt(v)}</div></div>`;
        }).join('')
      : '<div class="empty">Sem dados no per\u00edodo</div>';
  }

  const chm = document.getElementById('ch-mth');
  if (chm) {
    const byM = {};
    const curYm = new Date().toISOString().slice(0, 7);
    for (const t of state.transactions) {
      if (t.is_internal_transfer) continue;
      const m = t.date?.slice(0, 7);
      if (!m || m > curYm) continue;
      const tag = t.type === 'receita' ? '\uD83D\uDC9A' : '\u2764\ufe0f';
      const k = m + '|' + tag;
      byM[k] = safeRound((byM[k] || 0) + Number(t.amount));
    }
    const mm = Math.max(1, ...Object.values(byM));
    const mEntries = Object.entries(byM).sort((a, b) => a[0].localeCompare(b[0])).slice(-12);

    chm.innerHTML = mEntries.length
      ? mEntries.map(([k, v]) => {
          const [mon, tag] = k.split('|');
          const color = tag === '\uD83D\uDC9A' ? '#4ade80' : '#f87171';
          return `<div class="bar-row"><span>${mon} ${tag}</span><div class="bar-bg"><div class="bar-fill" style="width:${(v / mm) * 100}%;background:${color}"></div></div><div class="bar-amt">${fmt(v)}</div></div>`;
        }).join('')
      : '<div class="empty">Sem dados</div>';
  }
}

/* ---- Accounts & Credit Cards Page ---- */
function statusBadgeHtml(status) {
  const s = String(status || '').toUpperCase();
  if (s === 'UPDATED') return '<span class="status-pill status-ok">Sincronizado</span>';
  if (s === 'UPDATING') return '<span class="status-pill status-sync">Atualizando...</span>';
  if (s === 'WAITING_USER_INPUT' || s === 'OUTDATED') return '<span class="status-pill status-warn">A\u00e7\u00e3o necess\u00e1ria</span>';
  if (s === 'LOGIN_ERROR') return '<span class="status-pill status-err">Erro de login</span>';
  return `<span class="status-pill status-warn">${esc(s || 'Pendente')}</span>`;
}

function subtypeLabel(subtype) {
  const map = { CHECKING_ACCOUNT: 'Conta Corrente', SAVINGS_ACCOUNT: 'Poupan\u00e7a', CREDIT_CARD: 'Cart\u00e3o de Cr\u00e9dito' };
  return map[subtype] || subtype || 'Conta';
}

function renderAccountsPage() {
  const alertEl = document.getElementById('pluggy-setup-alert');
  if (alertEl && state.pluggyStatus) {
    alertEl.style.display = state.pluggyStatus.configured ? 'none' : 'block';
  }

  const sum = state.accountsData.summary || {};
  document.getElementById('acc-total-bank').textContent = fmt(sum.total_bank_balance);
  document.getElementById('acc-total-credit').textContent = fmt(sum.total_credit_used);
  document.getElementById('acc-credit-avail').textContent = fmt(sum.total_credit_available);
  const nwEl = document.getElementById('acc-net-worth');
  nwEl.textContent = fmt(sum.net_worth);
  nwEl.className = `value ${sum.net_worth >= 0 ? 'green' : 'red'}`;

  const lastSyncEl = document.getElementById('pluggy-last-sync');
  if (lastSyncEl) {
    lastSyncEl.textContent = state.pluggyStatus?.last_sync
      ? `\u00daltima sincroniza\u00e7\u00e3o: ${fmtDateTimeBR(state.pluggyStatus.last_sync)}`
      : '';
  }

  const itemsEl = document.getElementById('items-list');
  if (itemsEl) {
    if (!state.items.length) {
      itemsEl.innerHTML = `
        <div class="empty-cta">
          <p>Nenhuma institui\u00e7\u00e3o conectada via Open Finance ainda.</p>
          <button class="btn-primary" onclick="openPluggyConnect()">+ Conectar primeiro banco</button>
        </div>`;
    } else {
      itemsEl.innerHTML = state.items.map(item => {
        const initials = esc((item.connector_name || 'BK').slice(0, 2).toUpperCase());
        const avatar = item.connector_image_url
          ? `<img src="${esc(item.connector_image_url)}" alt="${esc(item.connector_name)}" onerror="this.remove()">`
          : initials;
        const needsReconnect = ['LOGIN_ERROR', 'WAITING_USER_INPUT', 'OUTDATED'].includes(String(item.status || '').toUpperCase());
        const accCount = (item.accounts || []).length;
        return `
          <div class="item-card">
            <div class="item-left">
              <div class="bank-avatar">${avatar}</div>
              <div>
                <div class="item-title">${esc(item.connector_name)} ${statusBadgeHtml(item.status)}</div>
                <div class="item-meta">${accCount} conta(s) \u2022 Atualizado: ${fmtDateTimeBR(item.last_updated_at)}</div>
                ${item.error_message ? `<div class="item-error">${esc(item.error_message)}</div>` : ''}
              </div>
            </div>
            <div class="item-actions">
              ${needsReconnect ? `<button class="btn-primary" onclick="openPluggyConnect('${esc(item.id)}')">\uD83D\uDD11 Reconectar</button>` : ''}
              <button class="btn-secondary" onclick="syncItem('${esc(item.id)}', true)">\u21bb Atualizar</button>
              <button class="btn-danger-outline" onclick="deleteItem('${esc(item.id)}', '${esc(item.connector_name)}')">Desconectar</button>
            </div>
          </div>`;
      }).join('');
    }
  }

  const bankEl = document.getElementById('bank-accounts-grid');
  const bankAccounts = state.accountsData.bank_accounts || [];
  if (bankEl) {
    bankEl.innerHTML = !bankAccounts.length
      ? '<div class="empty">Nenhuma conta banc\u00e1ria sincronizada.</div>'
      : bankAccounts.map(acc => `
          <div class="account-card">
            <div class="account-card-top">
              <div>
                <div class="account-bank-label">${esc(acc.connector_name || 'Banco')}</div>
                <div class="account-name">${esc(acc.name)}</div>
              </div>
              <span class="account-subtype">${esc(subtypeLabel(acc.subtype))}</span>
            </div>
            <div class="account-balance ${acc.balance >= 0 ? 'green' : 'red'}">${fmt(acc.balance)}</div>
            <div class="account-footer">
              <span>${acc.number ? `Conta ${esc(acc.number)}` : esc(acc.currency_code || 'BRL')}</span>
              <button class="btn-link" onclick="filterByAccount('${esc(acc.id)}')">Ver extrato \u2192</button>
            </div>
          </div>`).join('');
  }

  const ccEl = document.getElementById('credit-cards-grid');
  const cards = state.accountsData.credit_cards || [];
  if (ccEl) {
    ccEl.innerHTML = !cards.length
      ? '<div class="empty">Nenhum cart\u00e3o de cr\u00e9dito sincronizado.</div>'
      : cards.map(cc => {
          const pct = Math.min(100, Math.max(0, Number(cc.utilization_pct || 0)));
          const barColor = pct > 85 ? '#ef4444' : pct > 60 ? '#f59e0b' : '#6366f1';
          const brandLabel = [cc.brand, cc.level].filter(Boolean).join(' ') || 'CART\u00c3O';
          const recentBills = (cc.bills || []).slice(0, 3);
          const billsHtml = recentBills.length
            ? `<div class="cc-bills">
                <div class="cc-bills-title">Faturas recentes</div>
                ${recentBills.map(b => `<div class="bill-row"><span>Venc. ${fmtDateBR(b.due_date)}</span><strong>${fmt(b.total_amount)}</strong></div>`).join('')}
              </div>`
            : '';

          return `
            <div class="cc-card">
              <div class="account-card-top">
                <div>
                  <div class="account-bank-label">${esc(cc.connector_name || 'Cart\u00e3o')} ${cc.number ? `\u2022 ${esc(cc.number)}` : ''}</div>
                  <div class="account-name">${esc(cc.name)}</div>
                </div>
                <span class="cc-brand-badge">${esc(brandLabel)}</span>
              </div>
              <div class="cc-metrics">
                <div><small>Fatura atual</small><strong class="amber">${fmt(cc.balance)}</strong></div>
                <div><small>Dispon\u00edvel</small><strong class="green">${cc.available_credit_limit != null ? fmt(cc.available_credit_limit) : '-'}</strong></div>
                <div><small>Limite total</small><strong>${cc.credit_limit != null ? fmt(cc.credit_limit) : '-'}</strong></div>
              </div>
              ${cc.credit_limit ? `
                <div class="limit-bar-wrap">
                  <div class="limit-bar-bg"><div class="limit-bar-fill" style="width:${pct}%;background:${barColor}"></div></div>
                  <div class="limit-bar-meta"><span>Uso do limite</span><span>${pct}%</span></div>
                </div>` : ''}
              <div class="cc-dates">
                ${cc.balance_close_date ? `<span>Fecha: <strong>${fmtDateBR(cc.balance_close_date)}</strong></span>` : ''}
                ${cc.balance_due_date ? `<span>Vence: <strong>${fmtDateBR(cc.balance_due_date)}</strong></span>` : ''}
                ${cc.minimum_payment != null ? `<span>M\u00ednimo: <strong>${fmt(cc.minimum_payment)}</strong></span>` : ''}
              </div>
              ${billsHtml}
              <div class="account-footer">
                <span>${esc(cc.currency_code || 'BRL')}</span>
                <button class="btn-link" onclick="filterByAccount('${esc(cc.id)}')">Ver compras \u2192</button>
              </div>
            </div>`;
        }).join('');
  }
}

/* ---- Category Select Helper ---- */
function fillCats(prefix) {
  const t = document.getElementById(prefix + '-type')?.value || 'expense';
  const sel = document.getElementById(prefix + '-cat');
  if (!sel) return;
  sel.innerHTML = '';
  const cfg = CATS[t] || CATS.expense;
  for (const [k, v] of Object.entries(cfg.icons)) {
    const o = document.createElement('option');
    o.value = k;
    o.textContent = `${cfg.emojis[k] || ''} ${v}`;
    sel.appendChild(o);
  }
}

/* ---- Transaction Recategorize / Delete ---- */
function editTx(id) {
  const t = state.transactions.find(x => x.id === id);
  if (!t) return;
  document.getElementById('e-id').value = t.id;
  document.getElementById('e-type').value = t.type;
  fillCats('e');
  document.getElementById('e-cat').value = t.category;
  document.getElementById('e-desc').value = t.description;
  document.getElementById('e-internal').checked = Boolean(t.is_internal_transfer);
  document.getElementById('e-apply-merchant').checked = false;
  document.getElementById('m-ov').classList.add('open');
}

async function saveTx() {
  const id = parseInt(document.getElementById('e-id').value, 10);
  const applyToMerchant = document.getElementById('e-apply-merchant').checked;
  const isInternal = document.getElementById('e-internal').checked;
  try {
    await apiFetch(`/api/transactions/${id}`, {
      method: 'PUT',
      body: JSON.stringify({
        type: document.getElementById('e-type').value,
        category: document.getElementById('e-cat').value,
        description: document.getElementById('e-desc').value.trim(),
        is_internal_transfer: isInternal,
        apply_to_merchant: applyToMerchant
      })
    });
    closeM();
    await refreshAll();
    toast(applyToMerchant ? 'Categoria aplicada a todo o estabelecimento!' : 'Transa\u00e7\u00e3o atualizada!');
  } catch (err) {
    toast(err.message || 'Erro ao atualizar', 'error');
  }
}

function delTx(id) {
  confirmDel('Ocultar/apagar esta transa\u00e7\u00e3o do hist\u00f3rico local?', async () => {
    try {
      await apiFetch(`/api/transactions/${id}`, { method: 'DELETE' });
      await refreshAll();
      toast('Transa\u00e7\u00e3o removida', 'info');
    } catch (err) {
      toast(err.message || 'Erro ao apagar', 'error');
    }
  });
}

function closeM() {
  document.getElementById('m-ov').classList.remove('open');
}

/* ---- Budgets & Auto-Detected Recurring ---- */
function renderBudgets() {
  const container = document.getElementById('budgets-grid');
  if (container) {
    const budgets = state.budgets || {};
    const keys = Object.keys(budgets);
    if (!keys.length) {
      container.innerHTML = '<p class="empty">Nenhum or\u00e7amento definido ainda. Clique em "+ Novo or\u00e7amento".</p>';
    } else {
      const month = document.getElementById('month-sel')?.value || new Date().toISOString().slice(0, 7);
      const activeMonth = month === 'all' ? new Date().toISOString().slice(0, 7) : month;
      const monthExpenses = state.transactions.filter(
        t => !t.is_internal_transfer && t.type === 'expense' && t.date && t.date.startsWith(activeMonth)
      );
      const byCat = {};
      for (const t of monthExpenses) {
        byCat[t.category] = safeRound((byCat[t.category] || 0) + Number(t.amount));
      }

      container.innerHTML = '';
      for (const [cat, limit] of Object.entries(budgets)) {
        const spent = byCat[cat] || 0;
        const pct = Math.min(100, Math.round((spent / Math.max(limit, 1)) * 100));
        const color = pct > 90 ? '#ef4444' : pct > 70 ? '#f59e0b' : '#22c55e';
        container.innerHTML += `
          <div class="budget-card">
            <div class="budget-info">
              <div class="budget-label">${catLabel('expense', cat)} (${pct}%)</div>
              <div class="budget-bar-bg"><div class="budget-bar-fill" style="width:${pct}%;background:${color}"></div></div>
              <div class="budget-amount">${fmt(spent)} / ${fmt(limit)}</div>
            </div>
            <button class="btn-s" onclick="delBudget('${esc(cat)}')" title="Remover">\u2715</button>
          </div>`;
      }
    }
  }

  const instGrid = document.getElementById('budgets-inst-grid');
  const instTotal = document.getElementById('budgets-inst-total');
  const inst = state.insights?.installments;
  if (instTotal) {
    instTotal.textContent = inst && inst.count > 0
      ? `${fmt(inst.monthly_total)}/m\u00eas \u2022 Faltam ${fmt(inst.remaining_total)}`
      : '';
  }
  if (instGrid) instGrid.innerHTML = renderInstallmentsMarkup(inst);

  const subsGrid = document.getElementById('budgets-subs-grid');
  const subsTotal = document.getElementById('budgets-subs-total');
  const subs = state.insights?.subscriptions;
  if (subsTotal) {
    subsTotal.textContent = subs && subs.count > 0 ? `${fmt(subs.monthly_total)}/m\u00eas (${fmt(subs.yearly_total)}/ano)` : '';
  }
  if (subsGrid) {
    subsGrid.innerHTML = renderSubscriptionsMarkup(subs);
  }
}

function showBudgetForm() {
  const f = document.getElementById('budget-form');
  f.style.display = f.style.display === 'none' ? 'flex' : 'none';
}

async function addBudget() {
  const cat = document.getElementById('budget-cat').value;
  const amount = parseMoney(document.getElementById('budget-amount-input').value);
  if (isNaN(amount) || amount <= 0) return toast('Valor inv\u00e1lido', 'error');

  try {
    await apiFetch('/api/budgets', {
      method: 'POST',
      body: JSON.stringify({ category: cat, amount: safeRound(amount) })
    });
    document.getElementById('budget-amount-input').value = '';
    document.getElementById('budget-form').style.display = 'none';
    await refreshAll();
    toast('Or\u00e7amento definido!');
  } catch (err) {
    toast(err.message || 'Erro ao salvar or\u00e7amento', 'error');
  }
}

function delBudget(cat) {
  confirmDel('Remover or\u00e7amento de ' + (CAT_NAMES[cat] || cat) + '?', async () => {
    try {
      await apiFetch(`/api/budgets/${encodeURIComponent(cat)}`, { method: 'DELETE' });
      await refreshAll();
      toast('Or\u00e7amento removido', 'info');
    } catch (err) {
      toast(err.message || 'Erro ao remover', 'error');
    }
  });
}

/* ---- Analysis & Insights Page ---- */
function getPrevMonth(ym) {
  const [y, m] = ym.split('-');
  return new Date(parseInt(y, 10), parseInt(m, 10) - 2).toISOString().slice(0, 7);
}

function renderAnalysis() {
  const ins = state.insights;
  if (ins) {
    const suggEl = document.getElementById('analysis-suggestions');
    if (suggEl) suggEl.innerHTML = renderSuggestionCards(ins.suggestions || []);

    // Total potential monthly savings pill
    const totalPotential = (ins.suggestions || []).reduce((acc, s) => acc + Number(s.potential_savings || 0), 0);
    const pill = document.getElementById('total-potential-savings');
    if (pill) {
      if (totalPotential > 0) {
        pill.style.display = 'inline-block';
        pill.textContent = `\uD83D\uDCB8 Economia potencial: ${fmt(totalPotential)}/m\u00eas`;
      } else {
        pill.style.display = 'none';
      }
    }

    // Installments (finite remaining total, NEVER x12!)
    const inst = ins.installments || {};
    const instMeta = document.getElementById('inst-summary-meta');
    if (instMeta) {
      instMeta.textContent = inst.count ? `${fmt(inst.monthly_total)}/m\u00eas \u2022 Faltam ${fmt(inst.remaining_total)}` : '';
    }
    const instList = document.getElementById('installments-list');
    if (instList) instList.innerHTML = renderInstallmentsMarkup(inst);

    // Subscriptions
    const subs = ins.subscriptions || {};
    const subsMeta = document.getElementById('subs-summary-meta');
    if (subsMeta) {
      subsMeta.textContent = subs.count ? `${fmt(subs.monthly_total)}/m\u00eas \u2022 ${fmt(subs.yearly_total)}/ano` : '';
    }
    const subsList = document.getElementById('subscriptions-list');
    if (subsList) subsList.innerHTML = renderSubscriptionsMarkup(subs);

    // One-off punctual expenses
    const oneOff = ins.one_off_expenses || {};
    const oneOffMeta = document.getElementById('oneoff-summary-meta');
    if (oneOffMeta) {
      oneOffMeta.textContent = oneOff.count ? `${fmt(oneOff.total)} (${oneOff.count} item/itens) \u2022 contado 1x` : 'N\u00e3o extrapolados na proje\u00e7\u00e3o';
    }
    const oneOffList = document.getElementById('oneoff-list');
    if (oneOffList) oneOffList.innerHTML = renderOneOffMarkup(oneOff);

    // Top Merchants
    const merchantsEl = document.getElementById('top-merchants-list');
    const merchants = ins.top_merchants || [];
    if (merchantsEl) {
      merchantsEl.innerHTML = !merchants.length
        ? '<div class="empty">Sem gastos registrados neste m\u00eas.</div>'
        : merchants.map(m => `
            <div class="merchant-row">
              <div>
                <div class="merchant-name">${esc(m.merchant)}</div>
                <div class="merchant-meta">${catLabel('expense', m.category)} \u2022 ${m.count}x (ticket ${fmt(m.avg_ticket)})</div>
              </div>
              <div class="merchant-amount">
                <div>${fmt(m.total)}</div>
                <div class="meta-text">${m.share_pct}% do m\u00eas</div>
              </div>
            </div>`).join('');
    }
  }

  const allTxs = (state.transactions || []).filter(t => !t.is_internal_transfer);
  const monthFilter = document.getElementById('month-sel')?.value || 'all';
  const now = monthFilter !== 'all' ? monthFilter : new Date().toISOString().slice(0, 7);
  const currentMonthTxs = allTxs.filter(t => t.date && t.date.startsWith(now));
  const prevTxs = allTxs.filter(t => t.date && t.date.startsWith(getPrevMonth(now)));

  const byCat = {};
  for (const t of currentMonthTxs.filter(x => x.type === 'expense')) {
    byCat[t.category] = safeRound((byCat[t.category] || 0) + Number(t.amount));
  }
  const donut = document.getElementById('donut-chart');
  if (donut) donut.innerHTML = renderDonut(byCat, EXPENSE_COLORS, 'expense');

  const byCatInc = {};
  for (const t of currentMonthTxs.filter(x => x.type === 'receita')) {
    byCatInc[t.category] = safeRound((byCatInc[t.category] || 0) + Number(t.amount));
  }
  const donutInc = document.getElementById('donut-receita');
  if (donutInc) donutInc.innerHTML = renderDonut(byCatInc, REVENUE_COLORS, 'receita');

  const comp = document.getElementById('comparison-section');
  if (comp) comp.innerHTML = renderComparison(byCat, prevTxs, now);

  const trend = document.getElementById('trend-section');
  if (trend) trend.innerHTML = renderBalanceTrend(allTxs);

  const summary = document.getElementById('monthly-summary');
  if (summary) summary.innerHTML = renderMonthlySummary(currentMonthTxs, now);

  catBreakdownTable(byCat);
}

function renderDonut(data, colors, type = 'expense') {
  const entries = Object.entries(data).sort((a, b) => b[1] - a[1]);
  const total = entries.reduce((s, [, v]) => s + v, 0);
  if (!total) return `<p class="empty">Sem ${type === 'expense' ? 'despesas' : 'receitas'} no per\u00edodo</p>`;

  const r = 54, cx = 70, cy = 70;
  const circumference = 2 * Math.PI * r;
  let segments = '', legend = '', offset = 0;

  entries.forEach(([cat, amount], i) => {
    const pct = amount / total;
    const dashLen = pct * circumference;
    const dashOff = -offset * circumference;
    const col = colors[i % colors.length];
    segments += `<circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="${col}" stroke-width="18" stroke-dasharray="${dashLen} ${circumference - dashLen}" stroke-dashoffset="${dashOff}" transform="rotate(-90 ${cx} ${cy})" />`;
    legend += `<div class="donut-legend-item"><span class="dot" style="background:${col}"></span>${catLabel(type, cat)} ${Math.round(pct * 100)}%</div>`;
    offset += pct;
  });

  const title = type === 'expense' ? 'Despesas do m\u00eas' : 'Receitas do m\u00eas';
  return `<p style="font-size:0.75rem;color:#94a3b8;margin-bottom:6px">${title}</p>
    <svg viewBox="0 0 140 140" class="donut-svg">${segments}</svg>
    <div class="donut-center"><div style="font-size:0.68rem;color:#94a3b8">Total</div><div style="font-weight:700;font-size:0.9rem">${fmt(total)}</div></div>
    <div class="donut-legend">${legend}</div>`;
}

function renderComparison(currentByCat, prevTxs, monthStr) {
  const prevByCat = {};
  for (const t of prevTxs.filter(x => x.type === 'expense')) {
    prevByCat[t.category] = safeRound((prevByCat[t.category] || 0) + Number(t.amount));
  }
  const allCats = new Set([...Object.keys(currentByCat), ...Object.keys(prevByCat)]);
  if (!allCats.size) return '<h3>Compara\u00e7\u00e3o mensal</h3><p class="empty">Sem dados para comparar</p>';

  const label = new Date(monthStr + '-15').toLocaleDateString('pt-BR', { month: 'long', year: 'numeric' });
  const items = [];
  for (const cat of allCats) {
    const cur = currentByCat[cat] || 0;
    const prev = prevByCat[cat] || 0;
    if (!cur && !prev) continue;
    const diff = prev > 0 ? ((cur - prev) / prev) * 100 : (cur > 0 ? 100 : 0);
    const arrow = diff > 0 ? '\u2191' : diff < 0 ? '\u2193' : '=';
    const color = diff > 0 ? '#ef4444' : diff < 0 ? '#22c55e' : '#94a3b8';
    items.push(`<div class="comparison-row"><span>${catLabel('expense', cat)}</span><span style="color:${color};font-weight:600">${arrow} ${Math.abs(Math.round(diff))}%</span><span style="font-size:0.72rem;color:#94a3b8">${fmt(prev)} \u2192 ${fmt(cur)}</span></div>`);
  }
  return `<h3>Compara\u00e7\u00e3o mensal</h3><p style="font-size:0.74rem;color:#94a3b8;margin-bottom:8px">${esc(label)} vs m\u00eas anterior</p>${items.join('')}`;
}

function renderBalanceTrend(allTxs) {
  const months = {};
  const curYm = new Date().toISOString().slice(0, 7);
  for (const t of allTxs) {
    const m = t.date?.slice(0, 7);
    if (!m || m > curYm) continue;
    if (!months[m]) months[m] = { income: 0, expense: 0 };
    if (t.type === 'receita') months[m].income += Number(t.amount);
    else months[m].expense += Number(t.amount);
  }
  const sorted = Object.entries(months).sort((a, b) => a[0].localeCompare(b[0]));
  let cumulative = 0;
  const points = sorted.map(([month, data]) => {
    cumulative = safeRound(cumulative + data.income - data.expense);
    return { month, balance: cumulative };
  });
  if (!points.length) return '<h3>Tend\u00eancia de saldo</h3><p class="empty">Sem dados</p>';

  const absMax = Math.max(1, ...points.map(p => Math.abs(p.balance)));
  const w = 280, h = 100, pad = 10;
  const stepX = points.length > 1 ? (w - pad * 2) / (points.length - 1) : 0;
  let pathD = '', dots = '', labels = '';

  points.forEach((p, i) => {
    const x = pad + i * stepX;
    const mid = (h - pad * 2) / 2;
    const y = (h - pad) - ((p.balance / absMax) * mid + mid);
    pathD += i === 0 ? `M${x},${y}` : ` L${x},${y}`;
    dots += `<circle cx="${x}" cy="${y}" r="2.8" fill="${p.balance >= 0 ? '#4ade80' : '#f87171'}" />`;
    if (i === 0 || i === points.length - 1) {
      const [y2, m] = p.month.split('-');
      const d = new Date(parseInt(y2, 10), parseInt(m, 10) - 1);
      labels += `<text x="${x}" y="${h - 1}" fill="#64748b" font-size="6.5" text-anchor="middle">${d.toLocaleDateString('pt-BR', { month: 'short', year: '2-digit' })}</text>`;
    }
  });

  const lastPt = points[points.length - 1];
  const color = lastPt.balance >= 0 ? '#4ade80' : '#f87171';
  return `<h3>Tend\u00eancia de saldo</h3>
    <p style="font-size:0.8rem;color:${color};margin-bottom:8px">${lastPt.balance >= 0 ? '\u2191' : '\u2193'} ${fmt(lastPt.balance)} acumulado</p>
    <svg viewBox="0 0 ${w} ${h}" width="100%" style="overflow:visible">
      <line x1="${pad}" y1="${h / 2}" x2="${w - pad}" y2="${h / 2}" stroke="#334155" stroke-dasharray="2,3" />
      <path d="${pathD}" fill="none" stroke="${color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />
      ${dots}${labels}
    </svg>`;
}

function renderMonthlySummary(txs, monthStr) {
  const inc = safeRound(txs.filter(t => t.type === 'receita').reduce((s, t) => s + Number(t.amount), 0));
  const exp = safeRound(txs.filter(t => t.type === 'expense').reduce((s, t) => s + Number(t.amount), 0));
  const bal = safeRound(inc - exp);
  const label = new Date(monthStr + '-15').toLocaleDateString('pt-BR', { month: 'long', year: 'numeric' });

  const byCat = {};
  for (const t of txs.filter(x => x.type === 'expense')) {
    byCat[t.category] = safeRound((byCat[t.category] || 0) + Number(t.amount));
  }
  const topCat = Object.entries(byCat).sort((a, b) => b[1] - a[1])[0];
  let topHtml = '';
  if (topCat && topCat[1] > 0) {
    const pct = Math.round((topCat[1] / Math.max(1, exp)) * 100);
    topHtml = `Maior gasto: ${catLabel('expense', topCat[0])} (${pct}%)`;
  }

  return `<h3>Resumo do m\u00eas</h3>
    <p style="font-size:0.8rem;color:#94a3b8;margin-bottom:6px">${esc(label)}</p>
    <p style="font-size:0.84rem;line-height:1.75">
      Receitas: <span class="green" style="font-weight:600">${fmt(inc)}</span><br>
      Despesas: <span class="red" style="font-weight:600">${fmt(exp)}</span><br>
      Sobra: <span class="${bal >= 0 ? 'green' : 'red'}" style="font-weight:600">${fmt(bal)}</span><br>
      ${topHtml ? topHtml + '<br>' : ''}
      Transa\u00e7\u00f5es: ${txs.length}
    </p>`;
}

function catBreakdownTable(byCat) {
  const container = document.getElementById('cat-breakdown');
  if (!container) return;
  const total = Object.values(byCat).reduce((s, v) => s + v, 0);
  if (!total) {
    container.innerHTML = '<h3>Gastos por categoria</h3><p class="empty">Sem transa\u00e7\u00f5es</p>';
    return;
  }
  const sorted = Object.entries(byCat).sort((a, b) => b[1] - a[1]);
  const rows = sorted.map(([cat, amount]) => {
    const pct = Math.round((amount / total) * 100);
    return `<tr><td>${catLabel('expense', cat)}</td><td>${fmt(amount)}</td><td>${pct}%</td></tr>`;
  }).join('');
  container.innerHTML = `<h3>Gastos por categoria</h3><table><thead><tr><th>Categoria</th><th>Valor</th><th>%</th></tr></thead><tbody>${rows}</tbody></table>`;
}

/* ---- Settings ---- */
function renderSettingsPluggyInfo() {
  const infoEl = document.getElementById('pluggy-settings-info');
  const whBox = document.getElementById('webhook-box');
  const whInput = document.getElementById('webhook-url-display');
  const s = state.pluggyStatus;
  if (!infoEl || !s) return;

  infoEl.innerHTML = `
    <div>Credenciais Pluggy: <strong class="${s.configured ? 'green' : 'amber'}">${s.configured ? 'Configuradas' : 'Pendentes (.env)'}</strong></div>
    <div>Modo Sandbox: <strong>${s.sandbox ? 'Ativado' : 'Desativado (Produ\u00e7\u00e3o)'}</strong></div>
    <div>Assinatura de Webhook (HMAC): <strong>${s.webhook_secret_configured ? 'Ativa' : 'Opcional (n\u00e3o definida)'}</strong></div>
    <div>Institui\u00e7\u00f5es conectadas: <strong>${s.items_count}</strong> (${s.accounts_count} contas)</div>`;

  if (whBox && whInput && s.webhook_url) {
    whBox.style.display = 'block';
    whInput.value = s.webhook_url;
  }
}

async function saveApiBase() {
  const val = (document.getElementById('api-base-input')?.value || '').trim().replace(/\/+$/, '');
  if (val) localStorage.setItem('finance_api_base', val);
  else localStorage.removeItem('finance_api_base');
  toast('URL do servidor salva! Reconectando...', 'info');
  await refreshAll();
  initRealtimeEvents();
}

async function testApiConnection() {
  const statusEl = document.getElementById('api-status-info');
  try {
    const res = await apiFetch('/api/health');
    if (statusEl) {
      statusEl.innerHTML = `<span class="green">\u2705 Conectado com sucesso! Pluggy: ${res.pluggy_configured ? 'configurado' : 'aguardando .env'}</span>`;
    }
    toast('Conex\u00e3o com API OK!');
  } catch (err) {
    if (statusEl) statusEl.innerHTML = `<span class="red">\u274c Falha: ${esc(err.message)}</span>`;
    toast('Erro ao conectar: ' + err.message, 'error');
  }
}

async function copyWebhookUrl() {
  const input = document.getElementById('webhook-url-display');
  if (!input?.value) return;
  try {
    await navigator.clipboard.writeText(input.value);
    toast('URL do webhook copiada!');
  } catch {
    input.select();
    document.execCommand('copy');
    toast('URL do webhook copiada!');
  }
}

/* ---- Tabs ---- */
function goTab(name) {
  if (state.activeTab === name) return;
  state.activeTab = name;
  document.querySelectorAll('.page').forEach(p => p.classList.remove('on'));
  const target = document.getElementById('pg-' + name);
  if (target) {
    void target.offsetWidth; // trigger smooth entrance animation cleanly
    target.classList.add('on');
  }
  document.querySelectorAll('.bnav button, .topnav button').forEach(b => {
    b.classList.toggle('on', b.dataset.tab === name);
  });
  window.scrollTo({ top: 0, behavior: 'smooth' });
  if (name === 'analysis') renderAnalysis();
  if (name === 'budgets') renderBudgets();
  if (name === 'accounts') renderAccountsPage();
  if (name === 'settings') renderSettingsPluggyInfo();
}

/* ---- Export & Maintenance ---- */
async function exportData() {
  try {
    const data = await apiFetch('/api/export-json');
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'finance_backup_' + new Date().toISOString().slice(0, 10) + '.json';
    a.click();
    toast('Backup JSON exportado!');
  } catch (err) {
    toast('Erro ao exportar: ' + err.message, 'error');
  }
}

async function exportCSV() {
  try {
    const csvText = await apiFetch('/api/export-csv');
    const blob = new Blob([csvText], { type: 'text/csv;charset=utf-8' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'finance_' + new Date().toISOString().slice(0, 10) + '.csv';
    a.click();
    toast('CSV exportado!');
  } catch (err) {
    toast('Erro ao exportar CSV: ' + err.message, 'error');
  }
}

function clearAll() {
  confirmDel('Apagar todos os dados locais (incluindo bancos sincronizados e transa\u00e7\u00f5es)?', async () => {
    try {
      await apiFetch('/api/clear-all', { method: 'DELETE' });
      await refreshAll();
      toast('Todos os dados locais foram apagados', 'info');
    } catch (err) {
      toast('Erro ao limpar: ' + err.message, 'error');
    }
  });
}

/* ---- Event Listeners & Bootstrap ---- */
document.getElementById('month-sel')?.addEventListener('change', async () => {
  try {
    await fetchInsightsForSelectedMonth();
  } catch {}
  renderOverview();
});
document.getElementById('account-sel')?.addEventListener('change', renderOverview);
document.getElementById('tx-search')?.addEventListener('input', renderOverview);

load();
