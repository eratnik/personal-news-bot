'use strict';
const $ = s => document.querySelector(s);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const base = location.pathname.endsWith('/') ? location.pathname : location.pathname + '/';
const state = {token:localStorage.getItem('packaging_token') || '',user:null,view:'dashboard',dashboard:[],orders:[],finance:null,filters:{orders:'all',alerts:'all',category:'all'},search:'',sort:'name',sortDirection:1,group:'none'};
const categories = {hot_reserve:'🔥 Резерв',new:'✦ Новинка',normal:'● Обычная'};
const today = () => { const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`; };
const n = (v,precision=2) => v === null || v === undefined || v === '' ? '—' : Number(v).toLocaleString('ru-RU',{maximumFractionDigits:precision});
function toast(message){ const el=$('#toast'); el.textContent=message; el.classList.add('show'); clearTimeout(toast.timer); toast.timer=setTimeout(()=>el.classList.remove('show'),3500); }
async function api(path, options={}){
  const headers = {...options.headers};
  if(state.token) headers.Authorization = `Bearer ${state.token}`;
  if(options.body && !(options.body instanceof FormData) && !(options.body instanceof Blob)) {headers['Content-Type']='application/json'; options.body=JSON.stringify(options.body);}
  const response = await fetch(base + path.replace(/^\//,''),{...options,headers});
  if(!response.ok){
    let detail; try { const data=await response.json(); detail=data.detail; } catch {detail=await response.text();}
    if(response.status===401 && path!=='api/login'){ state.token=''; localStorage.removeItem('packaging_token'); showLogin(); }
    throw new Error(typeof detail==='string'?detail:JSON.stringify(detail || `Ошибка ${response.status}`));
  }
  return response;
}
const json = async (path,options) => (await api(path,options)).json();
function showLogin(){ $('#app-view').hidden=true; $('#login-view').hidden=false; }
function showApp(){ $('#login-view').hidden=true; $('#app-view').hidden=false; $('#user-name').textContent=`${state.user.login} · ${state.user.role==='admin'?'администратор':'кладовщик'}`; document.querySelectorAll('.admin-only').forEach(el=>el.hidden=state.user.role!=='admin'); }
function isAdmin(){return state.user?.role==='admin';}
async function refresh(){ [state.dashboard,state.orders,state.finance]=await Promise.all([json('api/dashboard'),json('api/orders'),json('api/finance')]); $('#debt-nav').textContent=`Долг ${n(state.finance.debt)} BYN`; }
function head(title,subtitle='',actions=''){ $('#section-head').innerHTML=`<div><h1>${esc(title)}</h1><p>${esc(subtitle)}</p></div><div class="actions">${actions}</div>`; }
function modal(title,html,wide=false){ const box=$('#modal'); $('#modal-title').textContent=title; $('#modal-body').innerHTML=html; box.classList.toggle('wide',wide); if(!box.open) box.showModal(); }
function closeModal(){ if($('#modal').open) $('#modal').close(); }
function table(headers,rows){return `<div class="table-wrap"><table><thead><tr>${headers.map(x=>`<th>${esc(x)}</th>`).join('')}</tr></thead><tbody>${rows || `<tr><td class="empty" colspan="${headers.length}">Нет данных</td></tr>`}</tbody></table></div>`;}
function buttons(html){return `<div class="form-actions">${html}</div>`;}
function input(name,label,value='',type='text',extra=''){return `<label>${esc(label)}<input name="${esc(name)}" type="${type}" value="${esc(value)}" ${extra}></label>`;}
function itemById(id){return state.dashboard.find(x=>x.id===Number(id));}
function formValues(form){return Object.fromEntries(new FormData(form).entries());}
async function changeView(view){ state.view=view; document.querySelectorAll('[data-view]').forEach(x=>x.classList.toggle('nav-active',x.dataset.view===view)); try{await render();}catch(e){toast(e.message);} }
async function render(){
  if(state.view==='dashboard') return renderDashboard();
  if(state.view==='orders') return renderOrders();
  if(state.view==='completed_orders') return renderOrders(true);
  if(state.view==='archive') return renderArchive();
  if(state.view==='deliveries') return renderDeliveries();
  if(state.view==='prices') return renderPrices();
  if(state.view==='finance') return renderFinance();
  if(state.view==='stocktakes') return renderStocktakes();
  if(state.view==='audit') return renderAudit();
  if(state.view==='settings') return renderSettings();
}
function renderDashboard(){
  const plan=state.dashboard.find(p=>p.plan)?.plan;
  const planText=plan?`Планы обновлены: ${new Date(plan.imported_at).toLocaleString('ru-RU')}`:'Планы ещё не загружены';
  head('Остатки упаковки',`Прогноз на сегодня · ${planText}`,isAdmin()?'<button data-action="plans-preview">Обновить планы</button><button data-action="package-add" class="primary">＋ Упаковка</button>':'');
  $('#workspace').innerHTML=`<div class="toolbar"><input id="search" type="search" placeholder="Поиск по упаковке и товарам" value="${esc(state.search)}"><select id="filter-orders" aria-label="Фильтр по заявке"><option value="all">Все заявки</option><option value="with">С активной заявкой</option><option value="without">Без активной заявки</option></select><select id="filter-alerts" aria-label="Фильтр по сигналам"><option value="all">Все сигналы</option><option value="critical">Критичные &lt; 20 дней</option><option value="deviation">Отклонение ≥ 20%</option><option value="either">Критичность или отклонение</option><option value="both">Критичность и отклонение</option></select><select id="filter-category" aria-label="Фильтр по важности"><option value="all">Любая важность</option><option value="hot_reserve">Ходовая с резервом</option><option value="new">Новинка</option><option value="normal">Обычная</option></select><button id="reset-filters" type="button">Сбросить фильтры</button><select id="sort"><option value="name">По названию</option><option value="products">По товарам</option><option value="note">По примечанию</option><option value="current_price">По цене</option><option value="monthly_consumption">По расходу</option><option value="stock">По снятому остатку</option><option value="forecast">По прогнозу</option><option value="moq">По MOQ</option><option value="plan">По сумме планов</option><option value="order">По заявке</option></select><button id="sort-direction" type="button" title="Изменить направление сортировки">${state.sortDirection===1?'↑':'↓'}</button><select id="group"><option value="none">Без группировки</option><option value="category">По важности</option><option value="critical">По критичности</option><option value="order">По наличию заявки</option></select></div><div id="dashboard-table"></div>`;
  $('#filter-orders').value=state.filters.orders; $('#filter-alerts').value=state.filters.alerts; $('#filter-category').value=state.filters.category; $('#sort').value=state.sort; $('#group').value=state.group;
  $('#search').oninput=e=>{state.search=e.target.value; drawDashboard();};
  $('#filter-orders').onchange=e=>{state.filters.orders=e.target.value;drawDashboard();};
  $('#filter-alerts').onchange=e=>{state.filters.alerts=e.target.value;drawDashboard();};
  $('#filter-category').onchange=e=>{state.filters.category=e.target.value;drawDashboard();};
  $('#reset-filters').onclick=()=>{state.filters={orders:'all',alerts:'all',category:'all'};state.search='';renderDashboard();};
  $('#sort').onchange=e=>{state.sort=e.target.value;drawDashboard();};
  $('#group').onchange=e=>{state.group=e.target.value;drawDashboard();};
  $('#sort-direction').onclick=e=>{state.sortDirection*=-1;e.target.textContent=state.sortDirection===1?'↑':'↓';drawDashboard();};
  drawDashboard();
}
function drawDashboard(){
  let rows=state.dashboard.filter(p=>{
    const text=[p.name,p.note,...p.products.map(x=>x.name)].join(' ').toLocaleLowerCase('ru');
    const orders=state.filters.orders, alerts=state.filters.alerts, category=state.filters.category;
    const matchesOrder=orders==='all'||(orders==='with'&&p.orders.length>0)||(orders==='without'&&p.orders.length===0);
    const matchesAlert=alerts==='all'||(alerts==='critical'&&p.critical)||(alerts==='deviation'&&p.deviation_alert)||(alerts==='either'&&(p.critical||p.deviation_alert))||(alerts==='both'&&p.critical&&p.deviation_alert);
    return text.includes(state.search.toLocaleLowerCase('ru').trim())&&matchesOrder&&matchesAlert&&(category==='all'||p.category===category);
  });
  const groupName=p=>state.group==='category'?categories[p.category]:state.group==='critical'?(p.critical?'Критичные':'Остальные'):state.group==='order'?(p.orders.length?'С заявкой':'Без заявки'):'';
  const sortValue=p=>state.sort==='products'?p.products.map(x=>x.name).join(' '):state.sort==='stock'?p.stock?.quantity:state.sort==='plan'?p.plan?.total:state.sort==='order'?p.orders.reduce((sum,o)=>sum+Number(o.remaining),0):p[state.sort];
  rows.sort((a,b)=>{const group=groupName(a).localeCompare(groupName(b),'ru');if(group)return group;const x=sortValue(a),y=sortValue(b);if(['name','products','note'].includes(state.sort))return state.sortDirection*String(x||'').localeCompare(String(y||''),'ru');if(x==null)return y==null?0:1;if(y==null)return -1;return state.sortDirection*(Number(x)-Number(y));});
  const html=rows.map((p,index)=>`${state.group!=='none'&&(!index||groupName(rows[index-1])!==groupName(p))?`<tr class="group-row"><td colspan="12">${esc(groupName(p))}</td></tr>`:''}<tr><td><span title="${esc(categories[p.category])}">${esc(categories[p.category]?.split(' ')[0])}</span> ${p.critical?'<span class="danger" title="Менее 20 дней">●</span>':''} ${p.deviation_alert?`<span class="warning" title="Отклонение расхода">Δ ${n(p.deviation_percent)}%</span>`:''}</td><td class="name"><button class="link" data-action="package-edit" data-id="${p.id}">${esc(p.name)}</button></td><td class="products">${[...new Set(p.products.map(x=>x.name))].map(esc).join(', ')||'—'}</td><td class="note">${esc(p.note||'—')}</td><td class="num">${n(p.current_price,4)}</td><td class="num">${n(p.monthly_consumption)}</td><td class="num">${p.stock?`${n(p.stock.quantity)}<br><span class="muted small">${esc(p.stock.day)}</span>`:'—'}</td><td class="num ${Number(p.forecast)<0?'danger-bg danger':''}">${n(p.forecast)}</td><td class="num">${n(p.moq)}</td><td class="num">${p.plan?`${n(p.plan.ozon)} / ${n(p.plan.wb)}<br><strong>${n(p.plan.total)}</strong>`:'—'}</td><td>${p.orders.map(o=>`${n(o.remaining)} · ${esc(o.day)}`).join('<br>')||'—'}</td><td class="note">${p.orders.map(o=>esc(o.note||'—')).join('<br>')||'—'}</td></tr>`).join('');
  $('#dashboard-table').innerHTML=table(['Важность','Упаковка','Товары','Примечание','Цена без НДС','Расход / мес.','Снятый остаток','Прогноз','MOQ','Озон / ВБ · всего','Текущая заявка','Примечание к заявке'],html);
}
function packageForm(item={}){
  const p={name:'',category:'normal',note:'',moq:0,initial_price:0,monthly_consumption:0,status:'active',products:[],...item};
  const readonly=isAdmin()?'':'disabled';
  modal(item.id?'Карточка упаковки':'Новая упаковка',`<form id="package-form" class="grid">${input('name','Наименование',p.name,'text',`required ${readonly}`)}<label>Важность<select name="category" ${readonly}>${Object.entries(categories).map(([v,t])=>`<option value="${v}" ${v===p.category?'selected':''}>${esc(t)}</option>`).join('')}</select></label>${input('initial_price','Первичная цена без НДС, BYN',p.initial_price,'number',`min="0" step="0.0001" ${readonly}`)}${input('monthly_consumption','Среднемесячный расход',p.monthly_consumption,'number',`min="0" step="0.01" ${readonly}`)}${input('moq','MOQ',p.moq,'number',`min="0" step="1" ${readonly}`)}<label class="full">Примечание<textarea name="note" ${readonly}>${esc(p.note)}</textarea></label><div class="full"><h3>Товары в упаковке</h3><div id="product-list">${p.products.map(x=>`<p>${esc(x.name)} <span class="muted">${esc(x.sku||'без артикула')}</span> ${isAdmin()?`<button type="button" data-action="product-edit" data-id="${x.id}" data-package="${p.id}">Изменить</button> <button type="button" data-action="product-delete" data-id="${x.id}">Удалить</button>`:''}</p>`).join('')||'<p class="muted">Товаров пока нет</p>'}</div>${p.id&&isAdmin()?`<button type="button" data-action="product-add" data-package="${p.id}">＋ Товар</button>`:''}</div><div class="full">${buttons(`${p.id&&isAdmin()?'<button type="button" class="left" data-action="package-archive" data-id="'+p.id+'">В архив</button>':''}<button type="button" data-action="close">Закрыть</button>${isAdmin()?'<button class="primary">Сохранить</button>':''}`)}</div></form>`,true);
  if(p.id) $('#package-form .form-actions').insertAdjacentHTML('afterbegin',`<button type="button" data-action="package-audit" data-id="${p.id}">История изменений</button>`);
  $('#package-form').onsubmit=async e=>{e.preventDefault();try{const v=formValues(e.target); v.status=p.status; await api(item.id?`api/packaging/${item.id}`:'api/packaging',{method:item.id?'PUT':'POST',body:v});closeModal();await refresh();await render();toast('Упаковка сохранена');}catch(err){toast(err.message);}};
}
function productForm(packageId,product={}){
  modal(product.id?'Изменить товар':'Добавить товар',`<form id="product-form" class="stack">${input('name','Название товара',product.name||'','text','required')}${input('sku','Артикул',product.sku||'')}<label>Примечание<textarea name="note">${esc(product.note||'')}</textarea></label>${buttons('<button type="button" data-action="close">Отмена</button><button class="primary">Сохранить</button>')}</form>`);
  $('#product-form').onsubmit=async e=>{e.preventDefault();try{const v=formValues(e.target);v.packaging_id=Number(packageId);await api(product.id?`api/products/${product.id}`:'api/products',{method:product.id?'PUT':'POST',body:v});closeModal();await refresh();packageForm(itemById(packageId));toast('Товар сохранён');}catch(err){toast(err.message);}};
}
function stocktakeForm(existing=null){
  const current=existing?existing.items.map(x=>({id:x.packaging_id,name:x.name,stock:null,forecast:null,value:x.quantity})):state.dashboard.map(p=>({...p,value:''}));
  modal(existing?'Исправить замер остатков':'Добавить остатки',`<form id="stock-form"><div class="toolbar">${input('day','Дата замера',existing?.day||today(),'date','required')}</div><div class="modal-scroll"><table><thead><tr><th>Упаковка</th><th>Последний остаток</th><th>Прогноз сегодня</th><th>Фактический остаток</th></tr></thead><tbody>${current.map(p=>`<tr><td>${esc(p.name)}</td><td>${p.stock?`${n(p.stock.quantity)} · ${esc(p.stock.day)}`:'—'}</td><td>${n(p.forecast)}</td><td><input data-package="${p.id}" type="number" min="0" step="1" value="${esc(p.value)}" aria-label="Остаток ${esc(p.name)}"></td></tr>`).join('')}</tbody></table></div>${buttons('<button type="button" data-action="close">Отмена</button><button class="primary">Сохранить остатки</button>')}</form>`,true);
  $('#stock-form').onsubmit=async e=>{e.preventDefault();const inputs=[...e.target.querySelectorAll('[data-package]')];const filled=inputs.filter(x=>x.value!=='');if(!filled.length){toast('Укажите хотя бы один остаток');return;}const skipped=inputs.filter(x=>x.value==='').map(x=>x.closest('tr').cells[0].textContent);const payload={day:e.target.elements.day.value,items:filled.map(x=>({packaging_id:Number(x.dataset.package),quantity:x.value}))};const signature=JSON.stringify(payload);if(skipped.length&&e.target.dataset.confirmed!==signature){e.target.querySelector('#stock-warning')?.remove();e.target.querySelector('.form-actions').insertAdjacentHTML('beforebegin',`<div id="stock-warning" class="notice warn">Не заполнены позиции:<ul>${skipped.map(x=>`<li>${esc(x)}</li>`).join('')}</ul>Их остатки останутся без изменений.</div>`);e.target.dataset.confirmed=signature;e.target.querySelector('.form-actions .primary').textContent='Сохранить остаток всё равно';return;}try{await api(existing?`api/stocktakes/${existing.id}`:'api/stocktakes',{method:existing?'PUT':'POST',body:payload});closeModal();await refresh();await render();toast('Остатки сохранены');}catch(err){toast(err.message);}};
}
function deliveryForm(existing=null){
  const active=state.orders.filter(o=>o.status==='active');
  const activeEntry=o=>({order_id:o.id,packaging_id:o.packaging_id,name:o.packaging_name,remaining:o.remaining,day:o.day,note:o.note,quantity:'',price:itemById(o.packaging_id)?.current_price||'',force_closed:false});
  const entries=existing?[...existing.items.map(i=>({order_id:i.order_id,packaging_id:i.packaging_id,name:i.packaging_name,remaining:null,day:'',note:'',quantity:i.quantity,price:i.price,force_closed:!!i.force_closed})),...active.filter(o=>!existing.items.some(i=>i.order_id===o.id)).map(activeEntry)]:active.map(activeEntry);
  modal(existing?'Исправить приход':'Добавить приход',`<form id="delivery-form"><div class="toolbar">${input('day','Дата прихода',existing?.day||today(),'date','required')}</div><div class="notice">Пустое количество означает, что позиция не поступила. Перед сохранением проверьте изменения по заявкам.</div><div class="modal-scroll"><table><thead><tr><th>Упаковка / заявка</th><th>Количество</th><th>Цена без НДС</th><th>100% выполнено</th></tr></thead><tbody>${entries.map(x=>`<tr data-order="${esc(x.order_id||'')}" data-package="${x.packaging_id}" data-remain="${esc(x.remaining||'')}" data-original="${esc(x.quantity||'0')}"><td><strong>${esc(x.name)}</strong><br><span class="muted small">${x.remaining===null?'Исторический приход':`Осталось ${n(x.remaining)} · ${esc(x.day)} · ${esc(x.note||'без примечания')}`}</span></td><td><input class="qty" type="number" min="0" step="1" value="${esc(x.quantity)}"></td><td><input class="price" type="number" min="0" step="0.0001" value="${esc(x.price)}"></td><td><input class="done" type="checkbox" ${x.force_closed?'checked':''} ${!x.order_id?'disabled':''}></td></tr>`).join('')||'<tr><td colspan="4" class="empty">Нет активных заявок</td></tr>'}</tbody></table></div>${buttons('<button type="button" data-action="close">Отмена</button><button class="primary">Проверить и сохранить</button>')}</form>`,true);
  $('#delivery-form').onsubmit=async e=>{e.preventDefault();const allRows=[...e.target.querySelectorAll('tbody tr[data-package]')];const rows=allRows.filter(r=>r.querySelector('.qty').value!=='');if(!rows.length){toast('Укажите поступившее количество');return;}const items=[];const preview=[];for(const row of rows){const qty=Number(row.querySelector('.qty').value),price=row.querySelector('.price').value,done=row.querySelector('.done').checked;if(qty<=0||price===''){toast('Количество должно быть больше нуля; укажите цену');return;}items.push({order_id:row.dataset.order?Number(row.dataset.order):null,packaging_id:Number(row.dataset.package),expected_remaining:row.dataset.remain||null,quantity:String(qty),price,force_closed:done});if(row.dataset.remain){const remain=Number(row.dataset.remain);preview.push(`${row.cells[0].querySelector('strong').textContent}: ${n(remain)} → ${done?0:n(Math.max(0,remain-qty))}`);}}if(existing)for(const row of allRows.filter(r=>Number(r.dataset.original)>0))preview.push(`${row.cells[0].querySelector('strong').textContent}: приход ${n(row.dataset.original)} → ${n(row.querySelector('.qty').value||0)}; связанная заявка будет пересчитана`);const payload={day:e.target.elements.day.value,items};const signature=JSON.stringify(payload);if(e.target.dataset.confirmed!==signature){e.target.querySelector('#delivery-preview')?.remove();e.target.querySelector('.form-actions').insertAdjacentHTML('beforebegin',`<div id="delivery-preview" class="notice"><strong>Изменения заявок:</strong><ul>${preview.map(x=>`<li>${esc(x)}</li>`).join('')||'<li>Исторические позиции без заявки</li>'}</ul>Проверьте количество и цены перед подтверждением.</div>`);e.target.dataset.confirmed=signature;e.target.querySelector('.form-actions .primary').textContent='Подтвердить приход';return;}try{await api(existing?`api/deliveries/${existing.id}`:'api/deliveries',{method:existing?'PUT':'POST',body:payload});closeModal();await refresh();await render();toast('Приход сохранён');}catch(err){if(err.message.includes('Заявка изменилась')){closeModal();await refresh();await render();}toast(err.message);}};
}
function orderForm(existing=null){
  const options=state.dashboard.map(p=>`<option value="${p.id}" ${p.id===existing?.packaging_id?'selected':''}>${esc(p.name)}</option>`).join('');
  modal(existing?'Изменить заявку':'Новая заявка',`<form id="order-form" class="grid"><label class="full">Упаковка<select name="packaging_id" required ${existing?'disabled':''}>${options}</select></label>${input('quantity','Количество, шт',existing?.quantity||'','number','min="1" step="1" required')}${input('day','Дата заказа',existing?.day||today(),'date','required')}<label class="full">Примечание<textarea name="note">${esc(existing?.note||'')}</textarea></label><div class="full">${buttons('<button type="button" data-action="close">Отмена</button><button class="primary">Сохранить</button>')}</div></form>`);
  $('#order-form').onsubmit=async e=>{e.preventDefault();try{const v=formValues(e.target);v.packaging_id=existing?.packaging_id||Number(v.packaging_id);await api(existing?`api/orders/${existing.id}`:'api/orders',{method:existing?'PUT':'POST',body:v});closeModal();await refresh();await render();toast('Заявка сохранена');}catch(err){toast(err.message);}};
}
function paymentForm(existing=null){
  modal(existing?'Изменить оплату':'Добавить оплату',`<form id="payment-form" class="grid">${input('day','Дата оплаты',existing?.day||today(),'date','required')}${input('amount','Сумма с НДС, BYN',existing?.amount||'','number','min="0.01" step="0.01" required')}<label class="full">Примечание<textarea name="note">${esc(existing?.note||'')}</textarea></label><div class="full">${buttons('<button type="button" data-action="close">Отмена</button><button class="primary">Сохранить</button>')}</div></form>`);
  $('#payment-form').onsubmit=async e=>{e.preventDefault();try{await api(existing?`api/payments/${existing.id}`:'api/payments',{method:existing?'PUT':'POST',body:formValues(e.target)});closeModal();await refresh();await render();toast('Оплата сохранена');}catch(err){toast(err.message);}};
}
function exportButton(kind,label='Скачать XLSX'){return `<button data-action="export" data-kind="${kind}">${label}</button>`;}
function periodTotals(records,amountKey){
  const months={},years={};
  for(const record of records){const cents=Math.round(Number(record[amountKey])*100);const month=record.day.slice(0,7),year=record.day.slice(0,4);months[month]=(months[month]||0)+cents;years[year]=(years[year]||0)+cents;}
  const rows=[...Object.entries(months).sort().map(([period,value])=>`<tr><td>${esc(period)}</td><td class="num">${n(value/100)}</td></tr>`),...Object.entries(years).sort().map(([period,value])=>`<tr><td><strong>${esc(period)} — год</strong></td><td class="num"><strong>${n(value/100)}</strong></td></tr>`)].join('');
  return `<details class="periods"><summary>Итоги по месяцам и годам</summary>${table(['Период','Сумма с НДС, BYN'],rows)}</details>`;
}
function renderOrders(completed=false){
  head(completed?'Выполненные заявки':'Заявки',completed?'История закрытых заявок':'Активные, выполненные и отменённые заявки',`${exportButton('orders')}${!completed&&isAdmin()?'<button class="primary" data-action="order-add">＋ Заявка</button>':''}`);
  const labels={active:'Активна',completed:'Выполнена',cancelled:'Отменена'};
  $('#workspace').innerHTML=table(['Упаковка','Заказано','Осталось','Дата','Примечание','Статус',''],state.orders.filter(o=>!completed||o.status==='completed').map(o=>`<tr><td>${esc(o.packaging_name)}</td><td class="num">${n(o.quantity)}</td><td class="num">${n(o.remaining)}</td><td>${esc(o.day)}</td><td>${esc(o.note)}</td><td>${esc(labels[o.status])}</td><td>${isAdmin()&&o.status==='active'?`<button data-action="order-edit" data-id="${o.id}">Изменить</button> <button data-action="order-cancel" data-id="${o.id}">Отменить</button>`:''}</td></tr>`).join(''));
}
async function renderArchive(){
  head('Архив упаковки','История архивных позиций сохраняется');
  const rows=await json('api/packaging?status=archived');
  $('#workspace').innerHTML=table(['Упаковка','Важность','Примечание',''],rows.map(p=>`<tr><td>${esc(p.name)}</td><td>${esc(categories[p.category])}</td><td>${esc(p.note)}</td><td>${isAdmin()?`<button data-action="restore" data-id="${p.id}">Восстановить</button>`:''}</td></tr>`).join(''));
  state.archive=rows;
}
function renderDeliveries(){
  head('История приходов','Суммы включают НДС 20%',`${exportButton('deliveries')}<button class="primary" data-action="delivery">＋ Приход</button>`);
  $('#workspace').innerHTML=table(['Дата','Позиции','Количество','Сумма с НДС, BYN','Автор',''],state.finance.deliveries.map(d=>`<tr><td>${esc(d.day)}</td><td>${d.items.map(i=>esc(i.packaging_name)).join('<br>')}</td><td class="num">${d.items.map(i=>n(i.quantity)).join('<br>')}</td><td class="num">${n(d.total)}</td><td>${esc(d.login)}</td><td><button data-action="delivery-edit" data-id="${d.id}">Изменить</button> ${isAdmin()?`<button data-action="delivery-delete" data-id="${d.id}">Удалить</button>`:''}</td></tr>`).join(''))+periodTotals(state.finance.deliveries,'total');
}
async function renderPrices(){
  head('История цен','Цены без НДС, включая исправленные и удалённые приходы');const rows=await json('api/prices');
  const actions={initial:'Первичная цена',initial_change:'Изменение первичной цены',migration_current:'Текущая цена при миграции',delivery:'Приход',delivery_delete:'Удаление прихода',delivery_correction_old:'До исправления прихода',delivery_correction_new:'После исправления прихода'};
  $('#workspace').innerHTML=table(['Дата прихода','Упаковка','Количество','Было, BYN','Стало, BYN','Действие','Автор'],rows.map(x=>`<tr><td>${esc(x.event_day||'—')}</td><td>${esc(x.name)}</td><td class="num">${n(x.quantity)}</td><td class="num">${n(x.old_price,4)}</td><td class="num">${n(x.new_price,4)}</td><td>${esc(actions[x.action]||x.action)}</td><td>${esc(x.login)}</td></tr>`).join(''));
}
function renderFinance(){
  const f=state.finance;head('Взаиморасчёты','Приходы и оплаты одного поставщика',`${exportButton('payments')}${isAdmin()?'<button class="primary" data-action="payment-add">＋ Оплата</button>':''}`);
  $('#workspace').innerHTML=`<div class="cards"><div class="card">Текущая задолженность<strong>${n(f.debt)} BYN</strong></div><div class="card">Начальный долг<strong>${n(f.opening_debt)} BYN</strong></div></div><h2>История оплат</h2>${table(['Дата','Сумма с НДС, BYN','Примечание','Автор',''],f.payments.map(p=>`<tr><td>${esc(p.day)}</td><td class="num">${n(p.amount)}</td><td>${esc(p.note)}</td><td>${esc(p.login)}</td><td>${isAdmin()?`<button data-action="payment-edit" data-id="${p.id}">Изменить</button> <button data-action="payment-delete" data-id="${p.id}">Удалить</button>`:''}</td></tr>`).join(''))}${periodTotals(f.payments,'amount')}`;
}
async function renderStocktakes(){
  head('История остатков','Замеры и корректировки',`<button class="primary" data-action="stocktake">＋ Остатки</button>`);state.stocktakes=await json('api/stocktakes');
  $('#workspace').innerHTML=table(['Дата','Позиции и остатки','Автор',''],state.stocktakes.map(s=>`<tr><td>${esc(s.day)}</td><td>${s.items.map(i=>`${esc(i.name)}: ${n(i.quantity)}`).join('<br>')}</td><td>${esc(s.source_author||s.login)}</td><td><button data-action="stocktake-edit" data-id="${s.id}">Исправить</button></td></tr>`).join(''));
}
async function renderAudit(){
  head('Журнал изменений','Автор, дата и содержимое изменений');const rows=await json('api/audit?limit=500');
  $('#workspace').innerHTML=table(['Дата и время','Автор','Раздел','Действие','Было','Стало'],rows.map(x=>`<tr><td>${esc(x.occurred_at)}</td><td>${esc(x.login||'—')}</td><td>${esc(x.entity)} ${esc(x.entity_id||'')}</td><td>${esc(x.action)}</td><td class="note">${esc(x.old_value||'—')}</td><td class="note">${esc(x.new_value||'—')}</td></tr>`).join(''));
}
async function renderSettings(){
  head('Настройки','Поставщик, уведомления, пользователи и импорт данных');
  const [settings,users]=await Promise.all([json('api/settings'),json('api/users')]);
  $('#workspace').innerHTML=`<div class="settings-panel"><form id="settings-form" class="grid"><h2 class="full">Общие настройки</h2>${input('opening_debt','Начальный долг с НДС, BYN',settings.opening_debt,'number','step="0.01" required')}${input('telegram_time','Время ежедневного сообщения',settings.telegram_time,'time','required')}${input('telegram_chat','Telegram ID пользователя или группы',settings.telegram_chat)}${input('telegram_token',settings.telegram_configured?'Токен Telegram (пусто — без изменений)':'Токен Telegram','','password','autocomplete="new-password"')}${settings.telegram_configured?'<label class="checkbox-label full"><input name="clear_telegram_token" type="checkbox"> Удалить сохранённый токен Telegram</label>':''}<label class="full">Ссылка на Google-таблицу<input name="google_url" type="url" value="${esc(settings.google_url)}" placeholder="https://docs.google.com/spreadsheets/d/…"></label><div class="full"><button class="primary">Сохранить настройки</button></div></form><div class="divider"></div><h2>Импорт и миграция</h2><p class="muted">Сначала показывается предварительный результат и список строк, требующих внимания.</p><div class="stack"><form class="import-form" data-kind="migration"><label>Первичная миграция из шаблона XLSX<input name="file" type="file" accept=".xlsx" required></label><p><button>Проверить файл миграции</button></p></form><form class="import-form" data-kind="products"><label>Привязка артикулов к товарам<input name="file" type="file" accept=".xlsx" required></label><p><button>Проверить справочник товаров</button></p></form><form class="import-form" data-kind="sales"><label>Отчёт 1С «Динамика продаж»<input name="file" type="file" accept=".xlsx" required></label><label>Последних месяцев <input name="months" type="number" min="1" max="12" value="12" required></label><p><button>Проверить расход</button></p></form><div><button data-action="plans-preview">Проверить планы из Google</button></div></div><div class="divider"></div><h2>Пользователи</h2><p class="muted">${users.map(u=>`${esc(u.login)} (${u.role==='admin'?'администратор':'кладовщик'})`).join(' · ')}</p><button data-action="user-add">＋ Пользователь</button></div>`;
  state.users=users;
  const heading=[...document.querySelectorAll('.settings-panel h2')].find(x=>x.textContent==='Пользователи');
  heading.nextElementSibling.innerHTML=users.map(u=>`<div class="user-row">${esc(u.login)} · ${u.role==='admin'?'администратор':'кладовщик'} <button type="button" data-action="user-edit" data-id="${u.id}">Изменить</button> ${u.id!==state.user.id?`<button type="button" data-action="user-disable" data-id="${u.id}">Отключить</button>`:''}</div>`).join('');
  $('#settings-form').onsubmit=async e=>{e.preventDefault();try{const v=formValues(e.target);if(!v.telegram_token)delete v.telegram_token;v.clear_telegram_token=!!e.target.elements.clear_telegram_token?.checked;await api('api/settings',{method:'PUT',body:v});toast('Настройки сохранены');await renderSettings();}catch(err){toast(err.message);}};
  document.querySelectorAll('.import-form').forEach(form=>form.onsubmit=async e=>{e.preventDefault();const file=form.elements.file.files[0];await importPreview(form.dataset.kind,file,form.elements.months?.value||12);});
}
function userForm(existing=null){
  modal(existing?'Изменить пользователя':'Новый пользователь',`<form id="user-form" class="grid">${input('login','Логин',existing?.login||'','text',existing?'disabled':'required')}${input('password',existing?'Новый пароль или PIN (необязательно)':'Пароль или PIN','','password',`minlength="4" ${existing?'':'required'}`)}<label class="full">Роль<select name="role"><option value="warehouse" ${existing?.role==='warehouse'?'selected':''}>Кладовщик</option><option value="admin" ${existing?.role==='admin'?'selected':''}>Администратор</option></select></label><p class="muted full">Пароль администратора должен содержать не менее 12 символов. Изменение пароля или роли завершает текущие сеансы пользователя.</p><div class="full">${buttons('<button type="button" data-action="close">Отмена</button><button class="primary">Сохранить</button>')}</div></form>`);
  $('#user-form').onsubmit=async e=>{e.preventDefault();try{const v=formValues(e.target);if(existing&&!v.password)delete v.password;await api(existing?`api/users/${existing.id}`:'api/users',{method:existing?'PUT':'POST',body:v});closeModal();if(existing?.id===state.user.id){state.token='';localStorage.removeItem('packaging_token');showLogin();toast('Войдите снова');}else{await renderSettings();toast('Пользователь сохранён');}}catch(err){toast(err.message);}};
}
function downloadIssues(issues){
  const quote=value=>{let text=String(value??'');if(/^[=+\-@\t\r]/.test(text))text="'"+text;return '"'+text.replace(/"/g,'""')+'"';};
  const rows=[['Лист','Строка','Столбец','Ячейка','Значение','Артикул','Наименование','Упаковка из таблицы','Упаковка в справочнике','План Озон','План ВБ','Причина'],...issues.map(x=>[x.sheet,x.row,x.column,x.cell,x.value,x.sku,x.name,x.packaging,x.packaging_current,x.ozon,x.wb,x.message||x.reason])];
  const blob=new Blob(['\ufeff'+rows.map(row=>row.map(quote).join(';')).join('\r\n')],{type:'text/csv;charset=utf-8'});
  const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download='import-report.csv';link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
}
async function importPreview(kind,file=null,months=12){
  try{
    toast('Проверяем данные…');
    const endpoint=kind==='plans'?'api/import/plans':`api/import/${kind}`;
    const query=kind==='sales'?`?months=${encodeURIComponent(months)}`:'';
    const upload=()=>{const f=new FormData();f.append('file',file);return f;};
    const data=await json(endpoint+query,{method:'POST',...(file?{body:upload()}:{})});
    const issues=[...(data.issues||[]),...(data.unmatched||[]).map(x=>({...x,message:x.message||'Не удалось сопоставить'})),...(data.conflicts||[]),...(data.skipped||[]).map(x=>({...x,message:x.reason}))];
    const counts=data.counts?Object.entries(data.counts).map(([k,v])=>`${k}: ${v}`).join(' · '):`Изменений: ${(data.changes||[]).length}`;
    const changes=(data.changes||[]).slice(0,100).map(x=>`<li>${esc(x.name||x.id)}: ${esc(x.old??'')} → ${esc(x.new??x.total??'')}</li>`).join('');
    const matchSummary=kind==='plans'&&data.matching?`<p class="muted">Сопоставлено по артикулу: ${n(data.matching.sku)}; из них с отличающейся упаковкой: ${n((data.conflicts||[]).length)}. Предложено проверить связей по названию: ${n(data.matching.suggested_name)}, по упаковке из таблицы: ${n(data.matching.suggested_packaging)}. Предложения не учитываются до сохранения связей.</p>`:'';
    const columns=kind==='plans'?['Строка','Артикул','Товар','Упаковка в таблице','Причина','Привязать к упаковке']:['Лист / строка / ячейка','Значение','Причина'];
    const issueRows=issues.map((x,index)=>kind==='plans'?`<tr><td>${esc(x.row||'')}</td><td>${esc(x.sku||'—')}</td><td>${esc(x.name||x.value||'—')}</td><td>${esc(x.packaging||'—')}${x.packaging_current?`<br><span class="muted small">В справочнике: ${esc(x.packaging_current)}</span>`:''}</td><td>${esc(x.message||'')}${x.suggested_packaging_id?`<br><span class="muted small">Источник предложения: ${x.suggestion_source==='name'?'название товара':'упаковка в таблице'}</span>`:''}</td><td>${x.linkable?`<select data-map-issue="${index}" data-suggested="${esc(x.suggested_packaging_id||'')}" aria-label="Упаковка для артикула ${esc(x.sku)}"><option value="">${x.conflict?'Оставить как есть':'Не привязывать'}</option>${state.dashboard.map(p=>`<option value="${p.id}">${esc(p.name)}</option>`).join('')}</select>`:'—'}</td></tr>`:`<tr><td>${esc(x.sheet||'')} ${esc(x.row||'')} ${x.cell?' / '+esc(x.cell):x.column?' / столбец '+esc(x.column):''}</td><td>${esc(x.value||x.name||x.sku||'')}</td><td>${esc(x.message||'')}</td></tr>`).join('');
    const linkButton=kind==='plans'&&issues.some(x=>x.linkable)?'<button id="link-issues" type="button">Сохранить выбранные связи</button>':'';
    const suggestedButton=kind==='plans'&&issues.some(x=>x.linkable&&x.suggested_packaging_id)?'<button id="choose-suggestions" type="button">Подставить предложения</button>':'';
    const acceptIssues=issues.length&&(kind==='migration'||kind==='plans')?`<label class="checkbox-label"><input id="accept-issues" type="checkbox"> ${kind==='plans'?'Я проверил замечания: несопоставленные планы не будут учтены, а расхождения учтены по справочнику':'Подтверждаю импорт с пропуском проблемных данных'}</label>`:'';
    modal('Предварительная проверка',`<div class="stack"><p class="notice">${esc(counts)}</p>${matchSummary}${issues.length?`<div class="notice warn">Найдено замечаний: ${issues.length}. Проверьте строки перед сохранением.</div><div class="actions"><button id="download-issues" type="button">Скачать отчёт CSV</button>${suggestedButton}${linkButton}</div>${linkButton?'<p class="muted">Выберите упаковку для нужных артикулов и сохраните связи. Предложения по названию и упаковке нужно проверить до сохранения.</p>':''}<div class="modal-scroll"><table class="${kind==='plans'?'plan-issues':''}"><thead><tr>${columns.map(x=>`<th>${esc(x)}</th>`).join('')}</tr></thead><tbody>${issueRows}</tbody></table></div>`:'<p class="notice">Замечаний по формату не обнаружено.</p>'}${changes?`<details><summary>Посмотреть первые изменения</summary><ul>${changes}</ul></details>`:''}${acceptIssues}${buttons('<button type="button" data-action="close">Отмена</button><button id="apply-import" class="primary">Применить импорт</button>')}</div>`,true);
    if(issues.length)$('#download-issues').onclick=()=>downloadIssues(issues);
    if($('#choose-suggestions'))$('#choose-suggestions').onclick=()=>{document.querySelectorAll('[data-map-issue][data-suggested]').forEach(el=>{if(!el.value&&el.dataset.suggested)el.value=el.dataset.suggested;});toast('Проверьте предложенные упаковки перед сохранением');};
    if($('#link-issues'))$('#link-issues').onclick=async()=>{const selected=[...document.querySelectorAll('[data-map-issue]')].filter(el=>el.value);if(!selected.length){toast('Выберите упаковку хотя бы для одного артикула');return;}const assignments=selected.map(el=>{const x=issues[Number(el.dataset.mapIssue)];return {sku:x.sku,name:x.name,packaging_id:Number(el.value),expected_packaging_id:x.expected_packaging_id||null};});try{await api('api/products/assign-skus',{method:'POST',body:assignments});closeModal();await refresh();await importPreview('plans');toast('Связи сохранены; проверьте обновлённый результат');}catch(err){toast(err.message);}};
    $('#apply-import').onclick=async()=>{if((kind==='migration'||kind==='plans')&&issues.length&&!$('#accept-issues').checked){toast('Подтвердите пропуск несопоставленных данных');return;}try{const separator=query?'&':'?';const options={method:'POST',...(file?{body:upload()}:{})};await api(endpoint+query+separator+'apply=true'+(kind==='migration'&&issues.length?'&allow_issues=true':'')+(data.source_hash?'&source_hash='+encodeURIComponent(data.source_hash):''),options);closeModal();await refresh();await render();toast('Импорт выполнен');}catch(err){if(kind==='plans'&&err.message.includes('предварительного просмотра')){closeModal();await refresh();await importPreview('plans');}toast(err.message);}};
  }catch(err){toast(err.message);}
}
async function download(kind){const response=await api(`api/export/${kind}.xlsx`);const blob=await response.blob();const url=URL.createObjectURL(blob);const a=document.createElement('a');a.href=url;a.download=`${kind}.xlsx`;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
document.addEventListener('click',async e=>{
  const button=e.target.closest('button[data-action],button[data-view]');if(!button)return;
  if(button.dataset.view){await changeView(button.dataset.view);return;}
  const action=button.dataset.action,id=Number(button.dataset.id);
  try{
    if(action==='close')closeModal();
    else if(action==='package-add')packageForm();
    else if(action==='package-edit')packageForm(itemById(id));
    else if(action==='package-audit'){const rows=await json(`api/audit?packaging_id=${id}&limit=500`);modal('История изменений упаковки',table(['Дата и время','Автор','Раздел','Действие','Было','Стало'],rows.map(x=>`<tr><td>${esc(x.occurred_at)}</td><td>${esc(x.login||'—')}</td><td>${esc(x.entity)}</td><td>${esc(x.action)}</td><td class="note">${esc(x.old_value||'—')}</td><td class="note">${esc(x.new_value||'—')}</td></tr>`).join('')),true);}
    else if(action==='stocktake')stocktakeForm();
    else if(action==='stocktake-edit')stocktakeForm(state.stocktakes.find(x=>x.id===id));
    else if(action==='delivery')deliveryForm();
    else if(action==='delivery-edit')deliveryForm(state.finance.deliveries.find(x=>x.id===id));
    else if(action==='order-add')orderForm();
    else if(action==='order-edit')orderForm(state.orders.find(x=>x.id===id));
    else if(action==='payment-add')paymentForm();
    else if(action==='payment-edit')paymentForm(state.finance.payments.find(x=>x.id===id));
    else if(action==='user-add')userForm();
    else if(action==='user-edit')userForm(state.users.find(x=>x.id===id));
    else if(action==='user-disable'&&confirm('Отключить пользователя? История действий сохранится.')){await api(`api/users/${id}`,{method:'DELETE'});await renderSettings();toast('Пользователь отключён');}
    else if(action==='plans-preview')await importPreview('plans');
    else if(action==='export')await download(button.dataset.kind);
    else if(action==='product-add')productForm(Number(button.dataset.package));
    else if(action==='product-edit'){const p=itemById(button.dataset.package);productForm(p.id,p.products.find(x=>x.id===id));}
    else if(action==='product-delete'&&confirm('Удалить товар из справочника?')){await api(`api/products/${id}`,{method:'DELETE'});closeModal();await refresh();await render();toast('Товар удалён');}
    else if(action==='package-archive'&&confirm('Переместить упаковку в архив?')){const p=itemById(id);await api(`api/packaging/${id}`,{method:'PUT',body:{...p,status:'archived'}});closeModal();await refresh();await render();toast('Упаковка в архиве');}
    else if(action==='restore'){const p=state.archive.find(x=>x.id===id);await api(`api/packaging/${id}`,{method:'PUT',body:{...p,status:'active'}});await refresh();await render();toast('Упаковка восстановлена');}
    else if(action==='order-cancel'&&confirm('Отменить заявку?')){await api(`api/orders/${id}`,{method:'DELETE'});await refresh();await render();toast('Заявка отменена');}
    else if(action==='delivery-delete'&&confirm('Удалить приход? Заявка, цены, задолженность и прогноз будут пересчитаны.')){await api(`api/deliveries/${id}`,{method:'DELETE'});await refresh();await render();toast('Приход удалён');}
    else if(action==='payment-delete'&&confirm('Удалить оплату?')){await api(`api/payments/${id}`,{method:'DELETE'});await refresh();await render();toast('Оплата удалена');}
  }catch(err){toast(err.message);}
});
$('#modal-close').onclick=closeModal;
$('#logout').onclick=async()=>{try{await api('api/logout',{method:'POST'});}catch(err){toast('Не удалось завершить сеанс на сервере: '+err.message);}state.token='';state.user=null;localStorage.removeItem('packaging_token');showLogin();};
$('#login-form').onsubmit=async e=>{e.preventDefault();$('#login-error').textContent='';try{const result=await json('api/login',{method:'POST',body:formValues(e.target)});state.token=result.access_token;localStorage.setItem('packaging_token',state.token);await initialize();}catch(err){$('#login-error').textContent=err.message;}};
async function initialize(){try{state.user=await json('api/me');showApp();await refresh();await changeView('dashboard');}catch(err){if(!state.token)showLogin();else toast(err.message);}}
if(state.token)initialize();else showLogin();
