"""Modo manutenção: bloqueia pedidos e depósitos novos, preserva tudo o que existe."""
import os

import maintenance
from database import get_db
from test_security import (  # noqa: F401  (_reset é fixture autouse)
    _reset, client, admin, new_order, fake_chain, ORIGIN, CPF_OK, TX1,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _count_orders():
    with get_db() as conn:
        return conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]


def test_desligado_por_padrao(monkeypatch):
    monkeypatch.delenv("MAINTENANCE_MODE", raising=False)
    assert maintenance.enabled() is False
    assert client.get("/health").json() == {"status": "online", "maintenance": False}
    assert new_order()["order_id"]


def test_bloqueia_novo_pedido_sem_exibir_carteira(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_MODE", "1")
    antes = _count_orders()
    r = client.post("/api/v1/exec_9z", json={"amount": 15, "pix_key": CPF_OK}, headers=ORIGIN)
    assert r.status_code == 503 and r.headers["Retry-After"] == "3600"
    d = r.json()
    assert d["maintenance"] is True and "EM MANUTENÇÃO" in d["error"] and "em até 1 hora" in d["error"]
    assert "order_id" not in d and "wallet" not in d and "order_token" not in d
    assert _count_orders() == antes
    assert r.headers.get("access-control-allow-origin") == "https://cryptopix.io"  # site consegue ler a resposta


def test_health_informa_manutencao(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_MODE", "1")
    assert client.get("/health").json() == {"status": "online", "maintenance": True}


def test_bloqueia_registro_de_deposito(monkeypatch):
    oid = new_order()["order_id"]
    monkeypatch.setenv("MAINTENANCE_MODE", "1")
    with fake_chain() as rpc:
        r = admin("POST", f"/admin/orders/{oid}/deposit", json={"network": "ERC20", "txid": TX1})
    assert r.status_code == 503 and "manutenção" in r.json()["detail"]
    assert rpc.call_count == 0
    assert admin("GET", f"/admin/orders/{oid}").json()["order"]["status"] == "AGUARDANDO_DEPOSITO"


def test_preserva_pedidos_existentes(monkeypatch):
    d = new_order()
    oid, tok = d["order_id"], d["order_token"]
    monkeypatch.setenv("MAINTENANCE_MODE", "1")
    r = client.get(f"/api/v1/orders/{oid}", headers={"X-Order-Token": tok, **ORIGIN})
    assert r.status_code == 200 and r.json()["order_id"] == oid  # cliente acompanha o pedido
    assert admin("GET", "/admin/orders").status_code == 200 and _count_orders() == 1
    monkeypatch.setenv("MAINTENANCE_MODE", "0")
    assert maintenance.enabled() is False


def test_tela_de_manutencao_no_site():
    for nome in ("site/index.html", "index.html"):
        html = open(os.path.join(ROOT, nome), encoding="utf-8").read()
        for trecho in ("CRYPTOPIX EM MANUTENÇÃO",
                       "Estamos realizando uma manutenção programada para melhorias e atualizações de segurança.",
                       "Nossa plataforma ficará temporariamente indisponível.",
                       "Previsão de retorno: em até 1 hora.",
                       "Agradecemos a compreensão. Em breve estaremos de volta!"):
            assert trecho in html, (nome, trecho)
        assert 'id="maintenanceScreen" class="hidden' in html          # escondida por padrão
        assert "if (execData.maintenance === true) { showMaintenance(); return; }" in html
        assert "d.maintenance === true" in html
    assert open(os.path.join(ROOT, "index.html"), "rb").read() == open(os.path.join(ROOT, "site/index.html"), "rb").read()
