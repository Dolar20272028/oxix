import time
import sqlite3
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import main
import chain
import rate_limit
import state_machine as sm
from database import get_db
from pix import validate_pix_key, InvalidPixKey, mask_pix_key

SECRET = "t" * 40
WALLET = "0x" + "1" * 40          # carteira FICTÍCIA só para testes
CUSTOMER = "0x" + "2" * 40
CPF_OK = "529.982.247-25"
CNPJ_OK = "11.222.333/0001-81"
ORIGIN = {"Origin": "https://cryptopix.io"}

client = TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    main.request_history.clear()
    rate_limit.attempts.clear()
    main._price_cache.update(value=5.40, ts=time.time() + 10_000)  # cotação fixa de teste
    monkeypatch.setattr(main.requests, "get", mock.Mock(side_effect=AssertionError("sem rede nos testes")))
    monkeypatch.setenv("CRYPTOPIX_SECRET_KEY", SECRET)
    monkeypatch.setenv("DEPOSIT_WALLET_ERC20", WALLET)
    with get_db() as conn:  # pedidos de um teste não interferem no outro
        conn.execute("DROP TRIGGER IF EXISTS orders_no_delete")
        conn.execute("DROP TRIGGER IF EXISTS order_events_no_delete")
        conn.execute("DROP TRIGGER IF EXISTS client_events_no_delete")
        conn.execute("DELETE FROM client_events")
        conn.execute("DELETE FROM order_events")
        conn.execute("DELETE FROM orders")
    main.init_db()
    yield


def admin(method, path, **kw):
    main.request_history.clear()
    return client.request(method, path, headers={"X-Admin-Token": SECRET}, **kw)


def new_order(amount=12.01, pix=CPF_OK, brl=None):
    main.request_history.clear()
    r = client.post("/api/v1/exec_9z", json={"amount": amount, "pix_key": pix, "brl_value": brl}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    return r.json()


# ---------- blockchain simulada ----------
def fake_chain(amount_micro=12_010_000, to=WALLET, token=None, status="0x1", chain_id=1,
               block_time=None, confirmations=20, sender=CUSTOMER):
    token = token or chain.NETWORKS["ERC20"]["token"]
    block_time = int(time.time()) + 60 if block_time is None else block_time
    block = 1_000
    receipt = {
        "status": status, "blockNumber": hex(block),
        "logs": [{"address": token, "data": hex(amount_micro),
                  "topics": [chain.TRANSFER_TOPIC, "0x" + "0" * 24 + sender[2:], "0x" + "0" * 24 + to[2:]]}],
    }

    def rpc(network, method, params):
        return {"eth_chainId": hex(chain_id), "eth_getTransactionReceipt": receipt,
                "eth_getBlockByNumber": {"timestamp": hex(block_time)},
                "eth_blockNumber": hex(block + confirmations - 1)}[method]
    return mock.patch.object(chain, "_rpc", side_effect=rpc)


TX1 = "0x" + "a" * 64
TX2 = "0x" + "b" * 64


# ================= ETAPA 1: API =================
@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
def test_documentacao_desligada(path):
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("amount", [-500, 0, 0.5, 10_000.01, 1e9, 12.0000001])
def test_exec_rejeita_valores_fora_do_limite(amount):
    r = client.post("/api/v1/exec_9z", json={"amount": amount, "pix_key": CPF_OK})
    assert r.status_code == 422


@pytest.mark.parametrize("raw", [b'{"amount":NaN,"pix_key":"x"}', b'{"amount":Infinity,"pix_key":"x"}',
                                 b'{"amount":-Infinity,"pix_key":"x"}', b'{"amount":"abc","pix_key":"x"}',
                                 b'{"amount":10,"pix_key":"' + CPF_OK.encode() + b'","brl_value":NaN}'])
def test_exec_rejeita_nan_infinito_e_lixo(raw):
    r = client.post("/api/v1/exec_9z", content=raw, headers={"content-type": "application/json"})
    assert r.status_code == 422
    assert "NaN" not in r.text and "Infinity" not in r.text  # entrada não é refletida


@pytest.mark.parametrize("valor", ["nan", "inf", "-inf", "-1", "0", "0.5", "10001", "abc"])
def test_calc_rejeita_valores_invalidos(valor):
    assert client.get(f"/api/v1/calc_7x?valor={valor}").status_code in (400, 422)


def test_calc_normal():
    r = client.get("/api/v1/calc_7x?valor=100", headers=ORIGIN)
    assert r.status_code == 200 and r.json()["result"] == 504.9


@pytest.mark.parametrize("bad", ["abc", "12345678900", "111.111.111-11", "11.111.111/1111-11", "a@b",
                                 "x\nINFO:fake", "+1 555 1234", "+55 00 99999-9999", "A" * 200, "  ", "a b@c.com"])
def test_chaves_pix_invalidas(bad):
    with pytest.raises(InvalidPixKey):
        validate_pix_key(bad)
    r = client.post("/api/v1/exec_9z", json={"amount": 10, "pix_key": bad})
    assert r.status_code == 422


@pytest.mark.parametrize("good,kind", [(CPF_OK, "CPF"), (CNPJ_OK, "CNPJ"), ("Cliente@Exemplo.com", "EMAIL"),
                                       ("+55 (11) 98765-4321", "PHONE"), ("11987654321", "PHONE"),
                                       ("123e4567-e89b-42d3-a456-426614174000", "EVP")])
def test_chaves_pix_validas(good, kind):
    assert validate_pix_key(good)[0] == kind


def test_mascara_nunca_expoe_chave_completa():
    for raw in (CPF_OK, CNPJ_OK, "cliente@exemplo.com", "+5511987654321"):
        kind, key = validate_pix_key(raw)
        masked = mask_pix_key(kind, key)
        assert key not in masked and "*" in masked


def test_valor_do_navegador_ignorado_e_alerta(caplog, monkeypatch):
    monkeypatch.setattr(main, "DB_PERSISTENT", True)  # com banco persistente o log é mascarado
    o = new_order(amount=10, brl=50_000)
    assert o["brl_value"] == 50.49  # 10 x 5.40 x 0.935, calculado no servidor
    assert any("ALERTA PEDIDO" in r.message for r in caplog.records)
    assert not any(CPF_OK.replace(".", "").replace("-", "") in r.message for r in caplog.records)  # log mascarado
    with get_db() as conn:
        row = conn.execute("SELECT brl_cents_server, brl_cents_client FROM orders").fetchone()
    assert row["brl_cents_server"] == 5049 and row["brl_cents_client"] == 5_000_000


def test_cors():
    pre = client.options("/api/v1/exec_9z", headers={**ORIGIN, "Access-Control-Request-Method": "POST",
                                                   "Access-Control-Request-Headers": "content-type"})
    assert pre.headers.get("access-control-allow-origin") == "https://cryptopix.io"
    evil = client.options("/api/v1/exec_9z", headers={"Origin": "https://evil.com", "Access-Control-Request-Method": "POST"})
    assert evil.headers.get("access-control-allow-origin") is None
    tok = client.options("/admin/stats", headers={**ORIGIN, "Access-Control-Request-Method": "GET",
                                               "Access-Control-Request-Headers": "x-admin-token"})
    assert tok.status_code == 400  # navegador não pode enviar o token admin


def test_rate_limit():
    codes = [client.get("/health").status_code for _ in range(25)]
    assert codes.count(429) == 5


# ================= ADMIN =================
def test_admin_sem_segredo_desligado(monkeypatch):
    monkeypatch.delenv("CRYPTOPIX_SECRET_KEY")
    assert client.get("/admin/stats", headers={"X-Admin-Token": "default_secret"}).status_code == 503
    monkeypatch.setenv("CRYPTOPIX_SECRET_KEY", "curta")
    assert client.get("/admin/stats", headers={"X-Admin-Token": "curta"}).status_code == 503


@pytest.mark.parametrize("path,method", [("/admin/stats", "GET"), ("/admin/orders", "GET"), ("/admin/orders/X", "GET"),
                                         ("/admin/orders/X/deposit", "POST"), ("/admin/orders/X/confirm-deposit", "POST"),
                                         ("/admin/orders/X/queue-pix", "POST"), ("/admin/orders/X/mark-paid", "POST"),
                                         ("/admin/orders/X/cancel", "POST")])
def test_admin_exige_token(path, method):
    assert client.request(method, path).status_code == 403
    rate_limit.attempts.clear()
    assert client.request(method, path, headers={"X-Admin-Token": "errado"}).status_code == 403


def test_admin_forca_bruta_bloqueada():
    codes = [client.get("/admin/stats", headers={"X-Admin-Token": f"chute{i}"}).status_code for i in range(7)]
    assert codes[:5] == [403] * 5 and codes[5:] == [429, 429]
    assert client.get("/admin/stats", headers={"X-Admin-Token": SECRET}).status_code == 429  # IP bloqueado


def test_admin_token_correto_e_pix_mascarado():
    o = new_order()
    r = admin("GET", f"/admin/orders/{o['order_id']}")
    assert r.status_code == 200 and "52998224725" not in r.text
    assert admin("GET", f"/admin/orders/{o['order_id']}?reveal_pix=true").json()["order"]["pix_key"] == "52998224725"


def test_honeypot_admin_continua_404():
    assert client.get("/admin").status_code == 404


# ================= ETAPA 3: PEDIDOS =================
def test_pedido_tem_id_unico_e_status_inicial():
    a, b = new_order(amount=12.01), new_order(amount=13)
    assert a["order_id"] != b["order_id"] and len(a["order_id"]) == 32
    assert sm.get_order(a["order_id"])["status"] == sm.AGUARDANDO_DEPOSITO


def test_pedido_duplicado_reutilizado():
    assert new_order()["order_id"] == new_order()["order_id"]
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


def test_limite_de_pedidos_abertos_por_chave():
    for amt in (10, 11, 12):
        new_order(amount=amt)
    main.request_history.clear()
    r = client.post("/api/v1/exec_9z", json={"amount": 14, "pix_key": CPF_OK})
    assert r.status_code == 429


def test_fluxo_completo_com_confirmacao_real():
    oid = new_order()["order_id"]
    with fake_chain(confirmations=3):
        r = admin("POST", f"/admin/orders/{oid}/deposit", json={"network": "ERC20", "txid": TX1})
        assert r.status_code == 200 and r.json()["status"] == sm.DEPOSITO_DETECTADO
        assert r.json()["from_address"] == CUSTOMER and r.json()["to_address"] == WALLET
        assert admin("POST", f"/admin/orders/{oid}/confirm-deposit").status_code == 425  # 3/12 confirmações
        assert admin("POST", f"/admin/orders/{oid}/mark-paid", json={"pix_e2e_id": "E" + "1" * 31}).status_code == 409
    with fake_chain(confirmations=12):
        assert admin("POST", f"/admin/orders/{oid}/confirm-deposit").json()["status"] == sm.DEPOSITO_CONFIRMADO
    assert admin("POST", f"/admin/orders/{oid}/mark-paid", json={"pix_e2e_id": "E" + "1" * 31}).status_code == 409
    assert admin("POST", f"/admin/orders/{oid}/queue-pix").json()["status"] == sm.AGUARDANDO_PIX
    assert admin("POST", f"/admin/orders/{oid}/mark-paid", json={"pix_e2e_id": "invalido" * 4}).status_code == 422
    e2e = "E12345678202611281824abcdefghijk"
    r = admin("POST", f"/admin/orders/{oid}/mark-paid", json={"pix_e2e_id": e2e})
    assert r.status_code == 200 and r.json()["status"] == sm.PIX_PAGO
    # estado final: nada mais muda
    assert admin("POST", f"/admin/orders/{oid}/cancel", json={"reason": "teste"}).status_code == 409
    assert admin("POST", f"/admin/orders/{oid}/mark-paid", json={"pix_e2e_id": e2e}).status_code == 409
    events = admin("GET", f"/admin/orders/{oid}").json()["events"]
    assert [e["to_status"] for e in events] == [sm.AGUARDANDO_DEPOSITO, sm.DEPOSITO_DETECTADO,
                                                 sm.DEPOSITO_CONFIRMADO, sm.AGUARDANDO_PIX, sm.PIX_PAGO]


def test_txid_repetido_bloqueado():
    a, b = new_order(amount=12.01)["order_id"], new_order(amount=12.01, pix="cliente@exemplo.com")["order_id"]
    with fake_chain():
        assert admin("POST", f"/admin/orders/{a}/deposit", json={"network": "ERC20", "txid": TX1}).status_code == 200
        r = admin("POST", f"/admin/orders/{b}/deposit", json={"network": "ERC20", "txid": TX1.upper().replace("0X", "0x")})
        assert r.status_code == 409 and "já está associado" in r.json()["detail"]
    with get_db() as conn, pytest.raises(sqlite3.IntegrityError):  # proteção também no banco
        conn.execute("UPDATE orders SET txid = ? WHERE id = ?", (TX1, b))


def test_comprovante_pix_reutilizado_bloqueado():
    ids = []
    for amt, tx in ((12.01, TX1), (13, TX2)):
        oid = new_order(amount=amt)["order_id"]
        with fake_chain(amount_micro=sm.usdt_to_micro(amt), confirmations=12):
            admin("POST", f"/admin/orders/{oid}/deposit", json={"network": "ERC20", "txid": tx})
            admin("POST", f"/admin/orders/{oid}/confirm-deposit")
        admin("POST", f"/admin/orders/{oid}/queue-pix")
        ids.append(oid)
    e2e = "E12345678202611281824abcdefghijk"
    assert admin("POST", f"/admin/orders/{ids[0]}/mark-paid", json={"pix_e2e_id": e2e}).status_code == 200
    assert admin("POST", f"/admin/orders/{ids[1]}/mark-paid", json={"pix_e2e_id": e2e}).status_code == 409


@pytest.mark.parametrize("kwargs,motivo", [
    ({"amount_micro": 12_000_000}, "valor diferente"),
    ({"to": "0x" + "9" * 40}, "carteira errada"),
    ({"token": "0x" + "f" * 40}, "token falso"),
    ({"status": "0x0"}, "transação falhou"),
    ({"chain_id": 11155111}, "testnet"),
    ({"block_time": 1}, "depósito antes do pedido"),
    ({"block_time": int(time.time()) + 3 * 86400}, "fora da janela"),
])
def test_deposito_rejeitado(kwargs, motivo):
    oid = new_order()["order_id"]
    with fake_chain(**kwargs):
        r = admin("POST", f"/admin/orders/{oid}/deposit", json={"network": "ERC20", "txid": TX1})
    assert r.status_code == 422, motivo
    assert sm.get_order(oid)["status"] == sm.AGUARDANDO_DEPOSITO and sm.get_order(oid)["txid"] is None


def test_deposito_sem_carteira_configurada_falha_fechado(monkeypatch):
    monkeypatch.delenv("DEPOSIT_WALLET_ERC20")
    oid = new_order()["order_id"]
    with fake_chain():
        r = admin("POST", f"/admin/orders/{oid}/deposit", json={"network": "ERC20", "txid": TX1})
    assert r.status_code == 422 and "não configurada" in r.json()["detail"]


def test_trc20_nao_confirma_automaticamente():
    oid = new_order()["order_id"]
    r = admin("POST", f"/admin/orders/{oid}/deposit", json={"network": "TRC20", "txid": "a" * 64})
    assert r.status_code == 422


@pytest.mark.parametrize("txid", ["123", "0x" + "z" * 64, "' OR 1=1--" + "a" * 60])
def test_txid_invalido(txid):
    oid = new_order()["order_id"]
    r = admin("POST", f"/admin/orders/{oid}/deposit", json={"network": "ERC20", "txid": txid.ljust(64, "a")[:66]})
    assert r.status_code == 422


def test_nao_pula_etapas():
    oid = new_order()["order_id"]
    for path in ("confirm-deposit", "queue-pix"):
        assert admin("POST", f"/admin/orders/{oid}/{path}").status_code == 409
    assert admin("POST", f"/admin/orders/{oid}/mark-paid", json={"pix_e2e_id": "E12345678202611281824abcdefghijk"}).status_code == 409
    assert sm.get_order(oid)["status"] == sm.AGUARDANDO_DEPOSITO


def test_cancelamento():
    oid = new_order()["order_id"]
    assert admin("POST", f"/admin/orders/{oid}/cancel", json={"reason": "cliente desistiu"}).json()["status"] == sm.CANCELADO
    with fake_chain():
        assert admin("POST", f"/admin/orders/{oid}/deposit", json={"network": "ERC20", "txid": TX1}).status_code == 409


def test_auditoria_imutavel_e_pedidos_nao_apagaveis():
    oid = new_order()["order_id"]
    with get_db() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE order_events SET detail = 'x'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM order_events")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM orders WHERE id = ?", (oid,))


def test_bep20_converte_18_casas():
    oid = new_order()["order_id"]
    with mock.patch.dict("os.environ", {"DEPOSIT_WALLET_BEP20": WALLET}), \
         fake_chain(amount_micro=12_010_000 * 10**12, token=chain.NETWORKS["BEP20"]["token"], chain_id=56):
        r = admin("POST", f"/admin/orders/{oid}/deposit", json={"network": "BEP20", "txid": TX1})
    assert r.status_code == 200 and r.json()["deposit_amount_usdt"] == 12.01


def test_camada_transicoes_bloqueia_sozinha():
    oid = new_order()["order_id"]
    with get_db() as conn:
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()
        with pytest.raises(sm.OrderError):
            sm._set_status(conn, row, sm.PIX_PAGO, "teste", "pular etapas")


def test_camada_defesa_bloqueia_pago_sem_confirmacao_mesmo_com_status_forjado():
    """Mesmo que alguém force o status AGUARDANDO_PIX direto no banco,
    o sistema não aceita marcar como pago sem depósito confirmado."""
    oid = new_order()["order_id"]
    with get_db() as conn:
        conn.execute("UPDATE orders SET status = ? WHERE id = ?", (sm.AGUARDANDO_PIX, oid))
    r = admin("POST", f"/admin/orders/{oid}/mark-paid", json={"pix_e2e_id": "E12345678202611281824abcdefghijk"})
    assert r.status_code == 409 and sm.get_order(oid)["status"] == sm.AGUARDANDO_PIX
    with get_db() as conn:  # depósito registrado mas com poucas confirmações
        conn.execute("UPDATE orders SET network='ERC20', txid=?, deposit_amount_micro=amount_usdt_micro, confirmations=2 WHERE id=?", (TX1, oid))
    assert admin("POST", f"/admin/orders/{oid}/mark-paid", json={"pix_e2e_id": "E12345678202611281824abcdefghijk"}).status_code == 409
