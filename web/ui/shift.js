let lastBoard;
let current = '', clock, previousIds, queueData = [], stock = [], revision = 0;
const next = {'Принят':'Готовится','Готовится':'Готов','Готов':'Выдан'};
const actions = {'Принят':'Начать готовить','Готовится':'Готов','Готов':'Выдать'};
const safe = value => String(value ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
const localDate = value => value.slice(0,10).split('-').reverse().join('.');
const dateTime = value => localDate(value)+' · '+value.slice(11,19);
const percent = value => (value*100).toLocaleString('ru',{maximumFractionDigits:1})+'%';
const guard = fn => async event => {
  try { await fn(event); } catch (error) { toast(error.message); }
};

async function tick() {
  const data = await api('/staff/clock');
  clock = data.now;
  $('#clock').textContent = (data.demo ? 'Демо · ' : '') + dateTime(clock)+' МСК';
}
async function openPanel() {
  await tick();
  const manager = sessionStorage.role === 'manager';
  $('#role').textContent = manager ? 'Управляющая' : 'Бариста';
  document.querySelectorAll('.manager').forEach(el => el.hidden = !manager);
  login.hidden = true;
  $('#desk').hidden = $('#logout').hidden = false;
  $('#query').value = $('#find').value = '';
  $('#stage').selectedIndex = 0;
  previousIds = null;
  await navigate('queue');
}
async function navigate(tab) {
  current = tab;
  revision++;
  document.querySelectorAll('.page').forEach(el => el.hidden = el.id !== tab);
  document.querySelectorAll('[data-tab]').forEach(el => el.classList.toggle('on',el.dataset.tab === tab));
  if (tab === 'workspace') {
    cards = await api('menu');
    selected = cards.find(c => c.id === selected?.id) || cards.find(c => c.id === 3);
    render();
  }
  if (tab === 'queue') await loadQueue();
  if (tab === 'stock') await loadStock();
  if (tab === 'settings') await settings();
  if (tab === 'report') {
    $('#day').value = clock.slice(0,10);
    await report();
  }
  if (tab === 'audit') await audit();
}
document.querySelectorAll('[data-tab]').forEach(el => el.onclick = guard(() => navigate(el.dataset.tab)));

async function loadQueue() {
  const version = ++revision;
  const rows = await api('/barista/orders');
  if (version !== revision) return;
  if (previousIds && rows.some(o => !previousIds.has(o.id) && o.status === 'Принят')) toast('Новый заказ в очереди');
  previousIds = new Set(rows.map(o => o.id));
  queueData = rows;
  renderQueue();
}
function renderQueue() {
  const stage = $('#stage').value, q = $('#query').value.trim().replace(/^№\s*/,'').toLowerCase();
  const active = queueData.filter(o => next[o.status]);
  $('#active').textContent = active.length+' в работе';
  const groups = new Map();
  for (const o of queueData) {
    if (q && !o.guest_name.toLowerCase().includes(q) && Number(o.number) !== Number(q)) continue;
    if (stage === 'В работе' ? !next[o.status] : stage === 'Отменены' ? !o.status.startsWith('Отменён') :
        stage !== 'Все заказы' && stage !== o.status) continue;
    if (!groups.has(o.slot)) groups.set(o.slot,[]);
    groups.get(o.slot).push(o);
  }
  let html = '';
  for (const [slot, rows] of groups) {
    html += `<h2 class="slot">${slot} <small>${rows.length} шт.</small></h2><div class="tiles">${rows.map(ticket).join('')}</div>`;
  }
  html = html || `<section class="box"><h2>${q || queueData.length ? 'Нет подходящих заказов' : 'Пока нет заказов'}</h2>
    ${q || queueData.length ? 'Попробуйте другой фильтр.' : 'Новые заказы появятся здесь автоматически.'}</section>`;
  if (lastBoard !== html) { lastBoard = html; $('#board').innerHTML = html; }
}
function ticket(o) {
  const style = {'Принят':'new','Готовится':'prep','Готов':'ready'}[o.status] || 'done';
  const late = next[o.status] && clock.slice(11,16) > o.slot;
  const note = o.awaiting_move ? 'Слот закрыт · ждём переноса' : late ? 'Время выдачи прошло' :
    o.due_soon ? 'До выдачи ≤ 5 минут' : o.status === 'Просрочен' ? 'Срок хранения истёк' : '';
  const lines = o.lines.map(l => {
    const mods = [l.size,l.milk,l.syrup && 'сироп',l.extra_shot && 'доп. шот'].filter(Boolean).join(' · ');
    return `<div class="line"><b>${l.qty} × ${safe(l.name)}</b><small>${safe(mods)}</small>
      ${o.stop_list_items.includes(l.item_id) ? '<div class="warn">Позиция в стоп-листе</div>' : ''}</div>`;
  }).join('');
  return `<article class="box ticket ${style}" data-id="${o.id}">
    <div class="flex"><strong>№ ${o.number}</strong><b class="grow">${safe(o.guest_name)}</b><span class="state">${o.status}</span></div>
    <small>Принят в ${o.accepted_at.slice(11,16)} · ${o.total_rub} ₽</small>
    ${note ? '<div class="warn">'+note+'</div>' : ''}${lines}
    ${o.cancel_reason ? '<p>'+safe(o.cancel_reason)+'</p>' : ''}
    ${next[o.status] ? `<div class="flex">${o.awaiting_move ? '' : `<button class="primary" data-status="${next[o.status]}">${actions[o.status]}</button>`}
    <button class="danger" data-status="Отменён баром">Отмена</button></div>` : ''}</article>`;
}
$('#stage').onchange = $('#query').oninput = renderQueue;
$('#board').onclick = guard(async e => {
  const button = e.target.closest('button');
  if (!button) return;
  const id = button.closest('article').dataset.id;
  const status = button.dataset.status;
  const body = {status};
  if (status === 'Отменён баром') {
    body.reason = prompt('Причина отмены для гостя')?.trim();
    if (!body.reason) return;
  }
  button.disabled = true;
  try {
    await api('/barista/orders/'+id+'/status','PATCH',body);
    toast('Заказ · '+status);
    if (current === 'queue') await loadQueue();
  } finally { button.disabled = false; }
});
async function loadStock() {
  stock = await api('/menu');
  renderStock();
}
function renderStock() {
  const q = $('#find').value.trim().toLowerCase();
  const html = stock.filter(c => c.name.toLowerCase().includes(q)).map(c =>
    `<button data-key="${c.id}" aria-pressed="${c.in_stop_list}" class="quick ${c.in_stop_list?'danger':''}">
    ${icon(c.id)}<span>${safe(c.name)}<small>${c.in_stop_list?'Стоп-лист · вернуть':'В продаже · остановить'}</small></span></button>`).join('');
  $('#products').innerHTML = html || 'Ничего не найдено';
}
$('#find').oninput = renderStock;
$('#products').onclick = guard(async e => {
  const button = e.target.closest('button');
  if (!button) return;
  button.disabled = true;
  try {
    const card = await api('/barista/stop-list/'+button.dataset.key,'PATCH',{in_stop_list:button.getAttribute('aria-pressed') !== 'true'});
    toast(card.name + (card.in_stop_list ? ' · в стоп-листе' : ' · в продаже'));
    await loadStock();
  } finally {button.disabled = false;}
});

function bindForm(id, fn) {
  const form = $(id);
  form.onsubmit = guard(async e => {
    e.preventDefault();
    const submit = form.querySelector('button');
    submit.disabled = true;
    try { await fn(Object.fromEntries(new FormData(form))); }
    finally { submit.disabled = false; }
  });
}
async function settings() {
  const config = await api('slots');
  $('#timeForm').elements.value.value = clock.slice(0,19);
  for (const field of $('#limits').elements) {
    if (field.name) field.value = field.name === 'preorder_share' ? +(config.preorder_share*100).toFixed(4) : config[field.name];
  }
  const fields = $('#closing').elements;
  fields.start_date.value = fields.end_date.value = clock.slice(0,10);
  fields.start_slot.value = fields.end_slot.value = '08:35';
  $('#affected').textContent = '';
  showLimit();
}
function showLimit() {
  const f = $('#limits').elements;
  $('#limit').textContent = 'Лимит на слот · '+ +(f.slot_capacity.value*f.preorder_share.value/100).toFixed(4)+' бариста-мин';
}
$('#limits').oninput = showLimit;
bindForm('#limits', async data => {
  for (const key of ['step_min','slot_capacity','preorder_share']) data[key] = Number(data[key]);
  data.preorder_share /= 100;
  await api('slots','PATCH',data);
  toast('Настройки сохранены');
});
async function setClock(value) {
  await api('clock','PUT',{value});
  await tick();
  $('#timeForm').elements.value.value = clock.slice(0,19);
  $('#closing').elements.start_date.value = $('#closing').elements.end_date.value = clock.slice(0,10);
  toast('Время изменено');
}
bindForm('#timeForm', data => setClock(data.value));
$('#live').onclick = guard(() => setClock(''));
document.querySelectorAll('[data-at]').forEach(el => el.onclick = guard(() => setClock(
  $('#timeForm').elements.value.value.slice(0,10)+'T'+el.dataset.at)));
bindForm('#closing',async data => {
  if (!confirm('Закрыть выбранные слоты и уведомить гостей?')) return;
  const result = await api('slots/close','POST',{...data,immediate_cancel:false});
  $('#affected').textContent = 'Диапазон закрыт. Затронуто заказов — '+result.count;
});
async function report() {
  const date = $('#day').value;
  if (!date) return;
  const data = await api('summary?date='+date);
  if ($('#day').value !== date) return;
  const metrics = [['Заказов',data.order_count],['До готовности',data.avg_ready_seconds == null?'—':(data.avg_ready_seconds/60).toFixed(1)+' мин'],
    ['Отменено',percent(data.cancelled_share)],['Просрочено',percent(data.expired_share)]];
  const top = data.top_items.map(item => `<div class="stat flex">${safe(item.name)}<b>${item.quantity} шт.</b></div>`).join('');
  const slots = data.slots.map(s => `<div class="stat flex"><span>${s.slot}</span><progress max="${s.capacity}" value="${s.load}"></progress>
    <small>${s.order_count} шт.</small><b>${s.load} / ${s.capacity}</b></div>`).join('');
  $('#stats').innerHTML = `<div class="metrics">${metrics.map(([k,v])=>`<section class="box">${k}<b>${v}</b></section>`).join('')}</div>
    <div class="columns"><section class="box"><h2>Топ-5 позиций</h2>${top || 'Продаж пока нет'}</section>
    <section class="box"><h2>Загрузка по слотам</h2><small>Использовано / лимит, бариста-мин</small>${slots}</section></div>`;
}
$('#day').onchange = guard(report);
$('#csv').onclick = guard(async () => {
  const day = $('#day').value;
  const file = await api('summary.csv?date='+day);
  const a = document.createElement('a');
  a.href = URL.createObjectURL(file);
  a.download = 'orders-'+day+'.csv';
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href),1000);
});
async function audit() {
  const entries = await api('audit?limit=500');
  const titles = {'menu.update':'Правка меню','order.status':'Статус заказа','slot.close':'Закрытие слотов',
    'slot_config.update':'Настройки слотов','order.reschedule':'Перенос заказа'};
  const labels = {price_m:'Цена',name:'Название',load:'Нагрузка',description:'Описание',allergens:'Аллергены',
    in_stop_list:'Стоп-лист',slot_capacity:'Ёмкость',preorder_share:'Доля',step_min:'Шаг',window_start:'Начало',
    window_end:'Конец',start_date:'С даты',end_date:'По дату',start_slot:'С',end_slot:'По',reason:'Причина',cancelled_count:'Затронуто'};
  const fmt = v => v === true?'да':v === false?'нет':v ?? '—';
  $('#entries').innerHTML = entries.map(e => {
    const c = e.changes;
    let diff = 'after' in c ? fmt(c.before)+' → '+fmt(c.after) : Object.entries(c).map(([k,v]) =>
      (labels[k] || k)+' · '+(v && typeof v === 'object' ? fmt(v.before)+' → '+fmt(v.after):fmt(v))).join('\n');
    if (c.refund_rub) diff += " · тестовый возврат "+c.refund_rub+" ₽";
    return `<div class="log"><span>${dateTime(e.at)}</span><b>${safe(e.actor)}</b><div>${safe(titles[e.action] || e.action)} ${e.entity_id?'#'+e.entity_id:''}<small>${safe(diff)}</small></div></div>`;
  }).join('') || '<section>Действий пока нет.</section>';
}
$('#refresh').onclick = guard(audit);
let checking = false;
setInterval(guard(async () => {
  if (!current || checking) return;
  checking = true;
  try {
    await tick();
    if (current === 'queue') await loadQueue();
  } finally { checking = false; }
}),2000);
if (sessionStorage.token) openPanel().catch(error => {showLogin(); toast(error.message);});
else showLogin();
