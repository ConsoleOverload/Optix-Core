// "Verified track record" on the account page: the state of the ledger (app/ledger.py), and the public page.
import { api } from './api.js';
import { dialog, toast } from './ui.js';
import { esc, icon, DESKS } from './util.js';

let box = null;
export async function render(root, demo) {
  box = document.createElement('section');
  box.className = 'panel section-gap';
  box.setAttribute('aria-labelledby', 'acR');
  root.append(box);
  try { draw(await api('GET', '/api/proof'), demo); } catch (e) { box.innerHTML = `<div class="empty"><p>${esc(e.message)}</p></div>`; }
}

function draw(d, demo) {
  const used = d.desks.filter(x => x.entries), l = d.link, url = l && location.origin + l.path;
  box.innerHTML = `<div class="panel-head"><h2 id="acR">Verified track record</h2></div><div class="panel-body">
    <div class="set-row"><div><b>Trade ledger</b><p>Every fill is written down with the price the market showed, and sealed so that it cannot be changed unnoticed.
      ${used.length ? used.map(x => `<br>${DESKS[x.desk].name}: ${x.entries} entries. <span class="badge ${x.ok ? 'pos' : 'neg'}">${x.ok ? 'Intact, books balance' : esc(x.problem)}</span>`).join('') : '<br>It starts with your next trade.'}</p></div></div>
    <div class="set-row"><div><b>Public page ${l ? '<span class="badge pos">On</span>' : '<span class="badge">Off</span>'}</b>
      <p>${l ? `Shown as <b>${esc(l.name)}</b>${l.detail ? ', with your trades' : ', figures only'}. <a href="${esc(url)}" target="_blank" rel="noopener">${esc(url)}</a>${/^(localhost|127\.|\[)/.test(location.host) ? '<br>This address works only on this computer. To share it, run Paper Desk where others can reach it.' : ''}`
        : demo ? 'Save this demo as an account first, then you can share your results.' : 'A read-only page with your results in percent. It never shows your username or your balance, and you can switch it off at any time.'}</p></div>
      ${demo ? '' : `<button type="button" class="btn btn-secondary" id="prEdit">${l ? 'Change…' : 'Make a page…'}</button>`}</div>
    ${l ? `<div class="set-row"><button type="button" class="btn btn-secondary btn-sm" id="prCopy">${icon('save', 'ic-sm')}Copy address</button><button type="button" class="btn btn-danger btn-sm" id="prOff">Switch off</button></div>` : ''}</div>`;
  const on = (id, f) => { const b = box.querySelector(id); if (b) b.addEventListener('click', f); };
  const send = async body => draw(await api('POST', '/api/proof', body), demo);
  on('#prEdit', () => dialog({
    title: 'Public track record', confirm: l ? 'Save' : 'Make the page', focus: 'input[name="name"]',
    body: `<p>Anyone with the address can see it. Search engines are asked to leave it out.</p>
      <label class="field mt">Name shown<input class="input" name="name" maxlength="40" value="${esc(l ? l.name : '')}" placeholder="A Paper Desk trader"></label>
      <label class="check mt"><input type="checkbox" name="detail" ${l && l.detail ? 'checked' : ''}> Also show my trades, and let others download the ledger to check it</label>
      <p class="faint mt-s">The ledger holds contracts, quantities, prices and amounts.</p>`,
    onSubmit: fd => send({ on: true, name: fd.get('name'), detail: fd.has('detail') }),
  }));
  on('#prCopy', async () => { try { await navigator.clipboard.writeText(url); toast('Address copied.', { kind: 'success', timeout: 2500 }); } catch { toast('Copying is not allowed here. Select the address instead.', { kind: 'warn' }); } });
  on('#prOff', async () => {
    if (!(await dialog({ title: 'Switch the page off?', body: '<p>The address stops working at once. A new page gets a new address.</p>', confirm: 'Switch off', tone: 'danger', focus: 'cancel' }))) return;
    try { await send({ on: false }); } catch (e) { toast(e.message, { kind: 'warn' }); }
  });
}
