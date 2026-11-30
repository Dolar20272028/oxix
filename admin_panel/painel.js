// Painel de confirmações — todo dado vindo do servidor é inserido com
// textContent (nunca innerHTML), para impedir XSS a partir do banco.
(function () {
    'use strict';
    const $ = (id) => document.getElementById(id);
    const KEY = 'cryptopix_admin_token';
    let filtro = 'aguardando';
    let currentId = null;

    const LABEL = {
        CONFIRMADO_PELO_CLIENTE: ['Confirmou recebimento', 'b-ok'],
        PIX_NAO_RECEBIDO: ['Não recebeu', 'b-bad'],
        null: ['Aguardando cliente', 'b-wait'],
    };

    function fmtDate(iso) {
        if (!iso) return '—';
        const d = new Date(iso);
        return isNaN(d) ? '—' : d.toLocaleString('pt-BR');
    }
    function brl(v) { return 'R$ ' + Number(v).toLocaleString('pt-BR', { minimumFractionDigits: 2 }); }
    function el(tag, text, cls) {
        const e = document.createElement(tag);
        if (text !== undefined && text !== null) e.textContent = String(text);
        if (cls) e.className = cls;
        return e;
    }
    function showMsg(text) { $('msg').textContent = text; $('msg').classList.toggle('hidden', !text); }

    async function api(path, opts = {}) {
        const token = sessionStorage.getItem(KEY);
        if (!token) throw new Error('Informe o token administrativo.');
        const res = await fetch('/admin' + path, {
            ...opts,
            headers: { 'Content-Type': 'application/json', 'X-Admin-Token': token, ...(opts.headers || {}) },
        });
        const data = await res.json().catch(() => ({}));
        if (res.status === 403 || res.status === 429) { sessionStorage.removeItem(KEY); syncLogin(); }
        if (!res.ok) throw new Error(data.detail || ('Erro ' + res.status));
        return data;
    }

    function syncLogin() {
        const logged = !!sessionStorage.getItem(KEY);
        $('token').classList.toggle('hidden', logged);
        $('loginForm').querySelector('button[type=submit]').classList.toggle('hidden', logged);
        $('logout').classList.toggle('hidden', !logged);
    }

    async function loadList() {
        showMsg('');
        const tbody = $('rows');
        tbody.replaceChildren();
        try {
            const rows = await api('/client-confirmations?filtro=' + encodeURIComponent(filtro));
            $('empty').classList.toggle('hidden', rows.length > 0);
            for (const r of rows) {
                const tr = document.createElement('tr');
                tr.append(el('td', r.order_id, 'mono'));
                tr.append(el('td', r.amount_usdt + ' USDT · ' + brl(r.brl_value)));
                tr.append(el('td', fmtDate(r.pix_paid_at)));
                const [txt, cls] = LABEL[r.client_status] || LABEL[null];
                const td = document.createElement('td'); td.append(el('span', txt, 'badge ' + cls)); tr.append(td);
                tr.append(el('td', fmtDate(r.client_status_at)));
                tr.append(el('td', r.eventos));
                tr.addEventListener('click', () => openDetail(r.order_id));
                tbody.append(tr);
            }
        } catch (e) { showMsg(e.message); }
    }

    async function openDetail(id) {
        currentId = id;
        try {
            const d = await api('/orders/' + encodeURIComponent(id));
            const o = d.order;
            $('dId').textContent = o.id;
            const info = $('dInfo'); info.replaceChildren();
            const fields = [
                ['Status operacional', o.status],
                ['Resposta do cliente', (LABEL[o.client_status] || LABEL[null])[0]],
                ['Data/hora da resposta', fmtDate(o.client_status_at ? new Date(o.client_status_at * 1000).toISOString() : null)],
                ['Valor', o.amount_usdt + ' USDT · ' + brl(o.brl_server)],
                ['Chave PIX', o.pix_key],
                ['Rede / TXID', (o.network || '—') + ' / ' + (o.txid || '—')],
                ['Comprovante PIX (E2E)', o.pix_e2e_id || '—'],
                ['PIX registrado em', fmtDate(o.pix_paid_at ? new Date(o.pix_paid_at * 1000).toISOString() : null)],
            ];
            for (const [k, v] of fields) { info.append(el('dt', k)); info.append(el('dd', v)); }
            const cl = $('dClient'); cl.replaceChildren();
            if (!d.client_events.length) cl.append(el('li', 'Sem registros.'));
            for (const ev of d.client_events) {
                const li = document.createElement('li');
                li.append(el('span', fmtDate(ev.ts_iso), 'when'));
                li.append(el('strong', ev.kind + ' (' + ev.actor + (ev.lang ? ', ' + ev.lang : '') + ')'));
                li.append(el('div', ev.detail));
                cl.append(li);
            }
            const ops = $('dOps'); ops.replaceChildren();
            for (const ev of d.events) {
                const li = document.createElement('li');
                li.append(el('span', fmtDate(new Date(ev.ts * 1000).toISOString()), 'when'));
                li.append(el('strong', (ev.from_status || '—') + ' → ' + ev.to_status));
                li.append(el('div', ev.detail));
                ops.append(li);
            }
            $('detail').classList.remove('hidden');
            $('detail').scrollIntoView({ behavior: 'smooth' });
        } catch (e) { showMsg(e.message); }
    }

    $('loginForm').addEventListener('submit', (ev) => {
        ev.preventDefault();
        sessionStorage.setItem(KEY, $('token').value);
        $('token').value = '';
        syncLogin(); loadList();
    });
    $('logout').addEventListener('click', () => {
        sessionStorage.removeItem(KEY); syncLogin();
        $('rows').replaceChildren(); $('detail').classList.add('hidden');
    });
    $('tabs').addEventListener('click', (ev) => {
        const b = ev.target.closest('button[data-filtro]');
        if (!b) return;
        document.querySelectorAll('.tab').forEach((t) => t.classList.toggle('active', t === b));
        filtro = b.dataset.filtro;
        loadList();
    });
    $('closeDetail').addEventListener('click', () => $('detail').classList.add('hidden'));
    $('noteForm').addEventListener('submit', async (ev) => {
        ev.preventDefault();
        if (!currentId) return;
        try {
            await api('/orders/' + encodeURIComponent(currentId) + '/support-note', {
                method: 'POST', body: JSON.stringify({ note: $('note').value }),
            });
            $('note').value = '';
            openDetail(currentId); loadList();
        } catch (e) { showMsg(e.message); }
    });

    syncLogin();
    if (sessionStorage.getItem(KEY)) loadList();
})();
