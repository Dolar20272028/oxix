import os
import re
import sqlite3
import tempfile
import threading

import pytest

import main
import database
import state_machine as sm
import client_confirmation as cc
from database import get_db
from test_security import (  # noqa: F401  (_reset é fixture autouse)
    _reset, client, admin, fake_chain, ORIGIN, CPF_OK, TX1, TX2, SECRET,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
E2E = "E12345678202611281824abcdefghijk"
E2E_2 = "E12345678202611281824abcdefghijz"


def create(amount=12.01, pix=CPF_OK):
    main.request_history.clear()
    r = client.post("/api/v1/exec_9z", json={"amount": amount, "pix_key": pix}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    d = r.json()
    return d["order_id"], d.get("order_token")


def to_paid(oid, amount_micro=12_010_000, tx=TX1, e2e=E2E):
    with fake_chain(amount_micro=amount_micro, confirmations=12):
        assert admin("POST", f"/admin/orders/{oid}/deposit", json={"network": "ERC20", "txid": tx}).status_code == 200
        assert admin("POST", f"/admin/orders/{oid}/confirm-deposit").status_code == 200
    assert admin("POST", f"/admin/orders/{oid}/queue-pix").status_code == 200
    assert admin("POST", f"/admin/orders/{oid}/mark-paid", json={"pix_e2e_id": e2e}).status_code == 200


def cli(method, oid, path="", token=None, json=None):
    main.request_history.clear()
    headers = {**ORIGIN}
    if token is not None:
        headers["X-Order-Token"] = token
    return client.request(method, f"/api/v1/orders/{oid}{path}", headers=headers, json=json)


def client_events(oid):
    with get_db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM client_events WHERE order_id = ? ORDER BY id", (oid,))]


def op_events_count(oid):
    with get_db() as conn:
        return conn.execute("SELECT COUNT(*) FROM order_events WHERE order_id = ?", (oid,)).fetchone()[0]


# ---------------- 1. confirmação positiva ----------------
def test_confirmacao_positiva():
    oid, tk = create()
    to_paid(oid)
    ops_before = op_events_count(oid)
    r = cli("POST", oid, "/confirm-received", tk, {"lang": "pt"})
    assert r.status_code == 200
    d = r.json()
    assert d["client_status"] == cc.CONFIRMADO_PELO_CLIENTE and d["client_status_at"]
    assert d["status"] == sm.PIX_PAGO                       # confirmação bancária intacta
    assert op_events_count(oid) == ops_before                # trilha operacional não muda
    ev = client_events(oid)
    assert len(ev) == 1 and ev[0]["kind"] == cc.CONFIRMADO_PELO_CLIENTE and ev[0]["actor"] == "cliente" and ev[0]["ts"] > 0


def test_confirmacao_antes_do_pix_registrado_e_recusada():
    oid, tk = create()
    for _ in range(2):
        assert cli("POST", oid, "/confirm-received", tk, {}).status_code == 409
    with fake_chain(confirmations=12):
        admin("POST", f"/admin/orders/{oid}/deposit", json={"network": "ERC20", "txid": TX1})
        admin("POST", f"/admin/orders/{oid}/confirm-deposit")
    admin("POST", f"/admin/orders/{oid}/queue-pix")
    assert cli("POST", oid, "/confirm-received", tk, {}).status_code == 409  # AGUARDANDO_PIX ainda não é pago
    o = sm.get_order(oid)
    assert o["status"] == sm.AGUARDANDO_PIX and o["client_status"] is None and client_events(oid) == []


# ---------------- 2. não recebimento ----------------
def test_reclamacao_nao_recebimento():
    oid, tk = create()
    to_paid(oid)
    r = cli("POST", oid, "/not-received", tk, {"lang": "pt"})
    assert r.status_code == 200
    d = r.json()
    assert d["already_reported"] is False and d["order"]["client_status"] == cc.PIX_NAO_RECEBIDO
    assert d["order_id"] == oid and d["amount_usdt"] == 12.01 and d["brl_value"] == 60.64
    assert d["created_at"] and d["reported_at"]
    assert sm.get_order(oid)["status"] == sm.PIX_PAGO        # não desfaz o pagamento registrado
    assert [e["kind"] for e in client_events(oid)] == [cc.PIX_NAO_RECEBIDO]


def test_reclamacao_repetida_nao_duplica_evento_mas_reabre_chat():
    oid, tk = create()
    cli("POST", oid, "/not-received", tk, {})
    r = cli("POST", oid, "/not-received", tk, {})
    assert r.status_code == 200 and r.json()["already_reported"] is True and r.json()["chat_url"]
    assert len(client_events(oid)) == 1


def test_reclamacao_possivel_antes_do_pagamento_sem_mudar_status():
    oid, tk = create()
    assert cli("POST", oid, "/not-received", tk, {}).status_code == 200
    assert sm.get_order(oid)["status"] == sm.AGUARDANDO_DEPOSITO


def test_depois_de_resolvido_cliente_pode_confirmar():
    oid, tk = create()
    cli("POST", oid, "/not-received", tk, {})
    to_paid(oid)
    r = cli("POST", oid, "/confirm-received", tk, {})
    assert r.status_code == 200 and r.json()["client_status"] == cc.CONFIRMADO_PELO_CLIENTE
    assert [e["kind"] for e in client_events(oid)] == [cc.PIX_NAO_RECEBIDO, cc.CONFIRMADO_PELO_CLIENTE]


def test_apos_confirmar_nao_pode_reclamar():
    oid, tk = create()
    to_paid(oid)
    cli("POST", oid, "/confirm-received", tk, {})
    assert cli("POST", oid, "/not-received", tk, {}).status_code == 409
    assert len(client_events(oid)) == 1


# ---------------- 3. pedido inexistente / de outro cliente ----------------
@pytest.mark.parametrize("oid", ["F" * 32, "abc", "0" * 31, "../admin/stats", "X" * 32])
def test_pedido_inexistente(oid):
    for method, path in (("GET", ""), ("POST", "/confirm-received"), ("POST", "/not-received")):
        r = cli(method, oid, path, "t" * 43, {} if method == "POST" else None)
        assert r.status_code == 404


def test_pedido_de_outro_cliente():
    a, tka = create(amount=12.01)
    b, tkb = create(amount=13, pix="cliente@exemplo.com")
    to_paid(b, amount_micro=13_000_000, tx=TX2, e2e=E2E_2)
    for tok in (tka, None, "", "x" * 43, tkb[:-1] + ("A" if tkb[-1] != "A" else "B")):
        for method, path in (("GET", ""), ("POST", "/confirm-received"), ("POST", "/not-received")):
            r = cli(method, b, path, tok, {} if method == "POST" else None)
            assert r.status_code == 404, (tok, path)
            assert "cliente@" not in r.text
    assert sm.get_order(b)["client_status"] is None and client_events(b) == []
    assert cli("GET", b, "", tkb).status_code == 200  # o dono continua com acesso


def test_resposta_igual_para_inexistente_e_token_errado():
    oid, _ = create()
    r1, r2 = cli("GET", "F" * 32, "", "x" * 43), cli("GET", oid, "", "x" * 43)
    assert r1.status_code == r2.status_code == 404 and r1.json() == r2.json()  # não revela se o ID existe


def test_token_so_na_criacao_e_nunca_salvo_em_claro():
    oid, tk = create()
    oid2, tk2 = create()  # mesmo valor e chave: pedido reaproveitado
    assert oid2 == oid and tk2 is None  # quem sabe CPF + valor de outra pessoa não obtém o token dela
    with get_db() as conn:
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()
    assert tk not in [str(v) for v in dict(row).values()] and len(row["order_token_hash"]) == 64
    r = admin("GET", f"/admin/orders/{oid}")
    assert "order_token" not in r.text and tk not in r.text


# ---------------- 4. duplicidade ----------------
def test_confirmacao_duplicada():
    oid, tk = create()
    to_paid(oid)
    assert cli("POST", oid, "/confirm-received", tk, {}).status_code == 200
    r = cli("POST", oid, "/confirm-received", tk, {})
    assert r.status_code == 409
    assert len(client_events(oid)) == 1


def test_confirmacao_duplicada_concorrente():
    oid, tk = create()
    to_paid(oid)
    results = []

    def go():
        try:
            results.append(cc.confirm_received(oid, tk, "pt")["client_status"])
        except sm.OrderError as e:
            results.append(e.status_code)
    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count(cc.CONFIRMADO_PELO_CLIENTE) == 1 and results.count(409) == 7
    assert len(client_events(oid)) == 1


# ---------------- 5. manipulação ----------------
def test_cliente_nao_consegue_forjar_status_pelo_corpo():
    oid, tk = create()
    r = cli("POST", oid, "/not-received", tk, {"lang": "pt", "status": "PIX_PAGO", "client_status": "CONFIRMADO_PELO_CLIENTE"})
    assert r.status_code == 200
    o = sm.get_order(oid)
    assert o["status"] == sm.AGUARDANDO_DEPOSITO and o["client_status"] == cc.PIX_NAO_RECEBIDO


def test_confirmacao_do_cliente_nao_altera_confirmacao_bancaria():
    oid, tk = create()
    to_paid(oid)
    before = {k: v for k, v in sm.get_order(oid).items() if not k.startswith("client_") and k != "updated_at"}
    cli("POST", oid, "/confirm-received", tk, {})
    after = {k: v for k, v in sm.get_order(oid).items() if not k.startswith("client_") and k != "updated_at"}
    assert before == after


def test_cliente_nao_acessa_rotas_admin_com_token_do_pedido():
    oid, tk = create()
    main.request_history.clear()
    r = client.post(f"/admin/orders/{oid}/cancel", headers={"X-Order-Token": tk, "X-Admin-Token": tk}, json={"reason": "golpe"})
    assert r.status_code == 403 and sm.get_order(oid)["status"] == sm.AGUARDANDO_DEPOSITO


def test_idioma_invalido_vira_portugues():
    oid, tk = create()
    r = cli("POST", oid, "/not-received", tk, {"lang": "xx"})
    assert r.status_code == 200 and r.json()["lang"] == "pt"


# ---------------- 6. chat de atendimento ----------------
@pytest.mark.parametrize("lang,trecho", [("pt", "Não recebi meu PIX"), ("en", "I did not receive"), ("es", "No recibí")])
def test_chat_de_atendimento_tres_idiomas(lang, trecho):
    oid, tk = create()
    d = cli("POST", oid, "/not-received", tk, {"lang": lang}).json()
    assert d["chat_url"] == "https://t.me/CryptoPix_Suporte"
    assert trecho in d["chat_message"] and oid in d["chat_message"] and "12.01" in d["chat_message"]
    assert re.search(r"\d{2}/\d{2}/\d{4} \d{2}:\d{2}", d["chat_message"])  # data e horário
    assert client_events(oid)[0]["lang"] == lang


def test_pagina_do_pedido_abre_chat_e_tem_textos_obrigatorios():
    html = open(os.path.join(ROOT, "site", "pedido.html"), encoding="utf-8").read()
    assert "CONFIRMO QUE RECEBI MEU PIX" in html
    assert "NÃO RECEBI — FALAR COM SUPORTE" in html
    assert "Obrigado por confirmar! Sua operação foi concluída. A CryptoPix agradece pela confiança." in html
    assert "window.open(" in html and "chat.location.href = r.data.chat_url" in html and "chat.opener = null" in html
    assert not re.search(r"\.(innerHTML|outerHTML)\s*=|insertAdjacentHTML|document\.write", html)  # sem XSS
    assert "X-Order-Token" in html and "history.replaceState" in html
    for lang in ("pt:", "en:", "es:"):
        assert lang in html
    idx = open(os.path.join(ROOT, "site", "index.html"), encoding="utf-8").read()
    assert "pedido.html?id=" in idx and "order_token" in idx


# ---------------- 7. banco de dados / auditoria ----------------
def test_eventos_do_cliente_imutaveis():
    oid, tk = create()
    cli("POST", oid, "/not-received", tk, {})
    with get_db() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE client_events SET kind = 'CONFIRMADO_PELO_CLIENTE'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM client_events")


def test_painel_listas_e_historico():
    a, tka = create(amount=12.01)
    b, tkb = create(amount=13, pix="cliente@exemplo.com")
    c, _ = create(amount=14, pix="+5511987654321")
    to_paid(a)
    to_paid(b, amount_micro=13_000_000, tx=TX2, e2e=E2E_2)
    to_paid(c, amount_micro=14_000_000, tx="0x" + "c" * 64, e2e="E12345678202611281824abcdefghijy")
    cli("POST", a, "/confirm-received", tka, {})
    cli("POST", b, "/not-received", tkb, {"lang": "es"})
    get = lambda f: admin("GET", f"/admin/client-confirmations?filtro={f}").json()
    assert [r["order_id"] for r in get("aguardando")] == [c]
    conf, nao = get("confirmados"), get("nao_recebidos")
    assert [r["order_id"] for r in conf] == [a] and conf[0]["client_status_at"] and conf[0]["pix_paid_at"]
    assert [r["order_id"] for r in nao] == [b] and nao[0]["client_status_at"]
    assert admin("GET", "/admin/client-confirmations?filtro=xpto").status_code == 422
    r = admin("POST", f"/admin/orders/{b}/support-note", json={"note": "Cliente contatado; comprovante enviado."})
    assert r.status_code == 200 and [e["kind"] for e in r.json()] == [cc.PIX_NAO_RECEBIDO, "NOTA_SUPORTE"]
    hist = admin("GET", f"/admin/orders/{b}").json()["client_events"]
    assert hist[1]["actor"] == "suporte" and hist[1]["ts_iso"]
    assert "52998224725" not in str(get("confirmados"))  # chave PIX mascarada nas listas


def test_painel_exige_token():
    for path in ("/admin/client-confirmations", "/admin/orders/" + "F" * 32 + "/support-note"):
        main.request_history.clear()
        method = "POST" if "note" in path else "GET"
        assert client.request(method, path, json={"note": "abc"}).status_code == 403


def test_pagina_do_painel_segura():
    r = client.get("/admin/painel")
    assert r.status_code == 200 and "script-src 'self'" in r.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    js = client.get("/admin/painel.js")
    assert js.status_code == 200 and not re.search(r"\.(innerHTML|outerHTML)\s*=|insertAdjacentHTML|document\.write", js.text)
    assert "sessionStorage" in js.text and "localStorage" not in js.text  # token admin some ao fechar a aba
    assert SECRET not in r.text + js.text


def test_cors_libera_token_do_pedido_mas_nao_o_admin():
    ok = client.options(f"/api/v1/orders/{'F' * 32}/confirm-received", headers={
        **ORIGIN, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type,x-order-token"})
    assert ok.status_code == 200
    bad = client.options("/admin/client-confirmations", headers={
        **ORIGIN, "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "x-admin-token"})
    assert bad.status_code == 400


# ---------------- 8. compatibilidade com pedidos antigos ----------------
OLD_SCHEMA = """
CREATE TABLE orders (
    id TEXT PRIMARY KEY, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, status TEXT NOT NULL,
    amount_usdt_micro INTEGER NOT NULL, quote_price_micro INTEGER NOT NULL, brl_cents_server INTEGER NOT NULL,
    brl_cents_client INTEGER, pix_key_type TEXT NOT NULL, pix_key TEXT NOT NULL, pix_key_masked TEXT NOT NULL,
    network TEXT, txid TEXT UNIQUE, from_address TEXT, to_address TEXT, deposit_amount_micro INTEGER,
    deposit_block INTEGER, deposit_block_time INTEGER, confirmations INTEGER, pix_e2e_id TEXT UNIQUE, cancel_reason TEXT);
CREATE TABLE order_events (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL, ts INTEGER NOT NULL,
    from_status TEXT, to_status TEXT NOT NULL, actor TEXT NOT NULL, detail TEXT);
"""


def test_compatibilidade_com_banco_e_pedidos_antigos(monkeypatch):
    path = os.path.join(tempfile.mkdtemp(prefix="cryptopix_legacy_"), "legacy.db")
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    legacy_open, legacy_paid = "A" * 32, "B" * 32
    for oid, st, e2e in ((legacy_open, sm.AGUARDANDO_DEPOSITO, None), (legacy_paid, sm.PIX_PAGO, E2E)):
        conn.execute("INSERT INTO orders(id, created_at, updated_at, status, amount_usdt_micro, quote_price_micro, "
                     "brl_cents_server, pix_key_type, pix_key, pix_key_masked, pix_e2e_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (oid, 1_764_000_000, 1_764_000_000, st, 12_010_000, 5_193_000, 6237, "CPF", "52998224725",
                      "***.982.***-**", e2e))
    conn.commit()
    conn.close()

    monkeypatch.setenv("DATABASE_PATH", path)
    database.init_db()          # migração em banco antigo
    database.init_db()          # idempotente: rodar de novo não quebra
    with get_db() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(orders)")}
        assert {"order_token_hash", "client_status", "client_status_at", "pix_paid_at"} <= cols
        assert c.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 2  # nada perdido

    # admin continua lendo e operando pedidos antigos
    r = admin("GET", f"/admin/orders/{legacy_paid}")
    assert r.status_code == 200 and r.json()["order"]["client_status"] is None
    assert [x["order_id"] for x in admin("GET", "/admin/client-confirmations?filtro=aguardando").json()] == [legacy_paid]
    assert admin("POST", f"/admin/orders/{legacy_open}/cancel", json={"reason": "pedido antigo"}).status_code == 200
    # cliente sem token (pedido antigo) é atendido pelo suporte; a API não abre exceção
    for tok in ("x" * 43, None):
        assert cli("POST", legacy_paid, "/confirm-received", tok, {}).status_code == 404
    # suporte registra o atendimento normalmente
    assert admin("POST", f"/admin/orders/{legacy_paid}/support-note", json={"note": "Cliente confirmou por telefone."}).status_code == 200
    # pedidos novos funcionam no banco migrado
    oid, tk = create(amount=20)
    assert tk and cli("GET", oid, "", tk).status_code == 200
