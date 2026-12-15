const $ = selector => document.querySelector(selector);
const login = $('#login'), edit = $('#edit'), search = $('#search');
const compact = matchMedia('(max-width:800px)');
let cards = [], selected, filter = 'Все', timer;

function toast(text) {
  clearTimeout(timer);
  $('output').textContent = text;
  $('output').hidden = false;
  timer = setTimeout(() => $('output').hidden = true, 2800);
}

function showLogin() {
  sessionStorage.removeItem('token');
  sessionStorage.removeItem('role');
  current = '';
  $('#desk').hidden = true;
  $('#role').textContent = 'Панель сотрудников';
  document.querySelectorAll('.page').forEach(el => el.hidden = true);
  $('#workspace').hidden = $('#logout').hidden = true;
  login.hidden = false;
  login.reset();
  selected = null;
  filter = 'Все';
  search.value = '';
}

async function api(path, method = 'GET', body) {
  const headers = {'Content-Type':'application/json'};
  if (sessionStorage.token) headers.Authorization = 'Bearer ' + sessionStorage.token;
  let res;
  try {
    res = await fetch(path.startsWith('/') ? path : '/manager/' + path, {method, headers, body: JSON.stringify(body)});
  } catch {
    throw Error('Нет связи с сервером. Проверьте подключение.');
  }
  if (res.status === 204) return;
  if (path !== '/staff/login' && [401,403].includes(res.status)) {
    showLogin();
    throw Error('Войдите в панель заново.');
  }
  if (res.ok && path.startsWith("summary.csv")) return res.blob();
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw Error(typeof data.detail === 'string' ? data.detail : 'Проверьте данные и повторите попытку.');
  return data;
}

function icon(id) {
  const bg = ['#fae7cd','#e9ede0','#f4e3db','#e4eef0'][id%4];
  const color = ['#945733','#73402a','#502d1e','#b67340','#c08256','#934633','#dba56f',
    '#713824','#bb7947','#553221','#6a3721','#a46025','#768743','#e3911f','#954722','#62331c','#a03d4d'][id];
  const cup = '<path d="M32 20q11-2 7 6-2 4-9 4" stroke="#996343" fill="none" stroke-width="2.5"/>' +
    '<ellipse cx="22" cy="33" rx="17" ry="4" fill="#cca880"/><path d="M8 18q2 17 14 17t13-17" fill="#fffcf3" stroke="#996343"/>' +
    '<ellipse cx="21.5" cy="18" rx="13.5" ry="5.6" fill="white" stroke="#996343"/>' +
    '<ellipse cx="21.5" cy="18.5" rx="11" ry="4" fill="'+color+'"/>' +
    ([3,4,5,6,7,14].includes(id)?'<path fill="#fff1d7" d="M22 22q-9-6-4-6l4 1 4-1q4 0-4 6"/>':'');
  const pastry = '<path d="M7 32Q8 10 23 12q14-3 17 20l-7-2-4-6H17l-5 6Z" fill="#eaa247" stroke="#995429" stroke-width="1.5"/>' +
    '<path d="m12 18 5 7m17-7-5 7M17 13l3 12h6l3-12" fill="#ffc771" stroke="#995429" stroke-width="1.5"/>';
  const biscuit = '<circle cx="23" cy="23" r="13" fill="#e6a558" stroke="#ae622c"/><path stroke="#813e22" stroke-linecap="round" stroke-width="4" d="M18 18h1m8 2h1m-6 7h1"/>';
  return '<svg class="icon" aria-hidden="true" viewBox="0 0 46 46" style="background:'+bg+'">'+
    (id<17?cup:id<19?pastry:biscuit)+'</svg>';
}

function choose(card) {
  selected = card;
  edit.hidden = false;
  for (const key of ['name','price_m','load','description','allergens']) {
    edit.elements[key].value = key === 'allergens' ? card[key].join(', ') : card[key];
  }
  edit.elements.in_stop_list.checked = card.in_stop_list;
  edit.querySelector('p').textContent = '';
  for (const row of document.querySelectorAll('.row')) {
    row.setAttribute('aria-pressed', Number(row.dataset.id) === card.id);
  }
}

function render() {
  const nav = $('nav'), list = $('#list');
  nav.textContent='';
  list.textContent='';
  for (const category of ['Все', ...new Set(cards.map(c => c.category)), 'Стоп-лист']) {
    const button = document.createElement('button');
    button.textContent = category;
    button.setAttribute('aria-pressed', filter === category);
    button.onclick = () => { filter = category; render(); };
    nav.append(button);
  }
  const visible = cards.filter(c => (filter === 'Все' || c.category === filter ||
    (filter === 'Стоп-лист' && c.in_stop_list)) && c.name.toLowerCase().includes(search.value.trim().toLowerCase()));
  $('#count').textContent = visible.length + ' из ' + cards.length;
  for (const card of visible) {
    const row = document.createElement('button');
    row.className = 'row';
    row.dataset.id = card.id;
    row.innerHTML = icon(card.id) + '<span></span><em></em><b></b><i aria-hidden="true">›</i>';
    const name = row.querySelector('span');
    name.textContent = card.name;
    const info = document.createElement('small');
    info.textContent = card.category + ' · ' + card.sizes.join(' / ');
    name.append(info);
    const status = row.querySelector('em');
    status.textContent = card.in_stop_list ? 'Стоп-лист' : 'В продаже';
    status.classList.toggle('stop', card.in_stop_list);
    row.querySelector('b').textContent = card.price_m + ' ₽';
    row.onclick = () => choose(card);
    list.append(row);
  }
  if (!visible.length) {
    const empty = document.createElement('section');
    empty.textContent = filter === 'Стоп-лист' && !search.value ? 'Все позиции в продаже.' : 'Ничего не найдено. Измените запрос или категорию.';
    list.append(empty);
  }
  if (compact.matches || !visible.length) edit.hidden = true;
  else choose(visible.includes(selected) ? selected : visible[0]);
}

function submit(form, run) {
  form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('.primary');
    button.disabled = true;
    form.querySelector('p').textContent = '';
    try {
      await run(Object.fromEntries(new FormData(form)));
    } catch (error) {
      (login.hidden ? edit : login).querySelector('p').textContent = error.message;
    } finally {
      button.disabled = false;
    }
  };
}
submit(login, async data => {
  const session = await api('/staff/login','POST',data);
  sessionStorage.token = session.access_token;
  sessionStorage.role = session.role;
  login.reset();
  await openPanel();
});
submit(edit, async data => {
  const card = selected;
  data.price_m = Number(data.price_m);
  data.load = Number(data.load);
  data.allergens = data.allergens.split(',').map(s => s.trim()).filter(Boolean);
  data.in_stop_list = edit.elements.in_stop_list.checked;
  data.name = data.name.trim();
  data.description = data.description.trim();
  if (!data.description || !data.name) throw Error('Заполните название и описание.');
  const changes = Object.fromEntries(Object.entries(data).filter(([k,v]) => JSON.stringify(v) !== JSON.stringify(card[k])));
  if (!Object.keys(changes).length) return toast('Изменений нет');
  Object.assign(card, await api('menu/'+card.id, 'PATCH', changes));
  render();
  toast('Изменения сохранены');
});
edit.onreset = e => { e.preventDefault(); choose(selected); };
search.oninput = render;
compact.onchange = render;
$('#close').onclick = () => edit.hidden = true;
$('#logout').onclick = async () => {
  try { await api('/staff/logout','POST'); } catch { toast('Сессия закрыта только в браузере'); }
  showLogin();
};
