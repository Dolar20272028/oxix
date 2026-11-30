"""Testes da etapa de publicação: Telegram, banco não persistente, site e Pages."""
import os
import re
import logging
from unittest import mock

import main
import notify
from test_security import _reset, client, admin, ORIGIN, CPF_OK, fake_chain, TX1  # noqa: F401
from test_client_confirmation import create, to_paid, cli

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    return open(os.path.join(ROOT, *p), encoding="utf-8").read()


# ---------------- Telegram ----------------
def test_telegram_desligado_sem_configuracao(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    with mock.patch.object(notify.requests, "post") as post:
        create()
        assert post.call_count == 0 and notify.send("x") is False


def _capture(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:fake")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    sent = []
    monkeypatch.setattr(notify, "send", lambda text, background=True: sent.append(text) or True)
    return sent


def test_telegram_notifica_eventos_sem_chave_pix_completa(monkeypatch):
    sent = _capture(monkeypatch)
    oid, tk = create()
    to_paid(oid)
    cli("POST", oid, "/not-received", tk, {"lang": "pt"})
    cli("POST", oid, "/confirm-received", tk, {})
    joined = "\n".join(sent)
    for trecho in ("Novo pedido", "Depósito detectado", "Depósito CONFIRMADO", "PIX registrado como pago",
                   "NÃO RECEBEU", "confirmou que RECEBEU"):
        assert trecho in joined, trecho
    assert "52998224725" not in joined and "529.982.247-25" not in joined
    assert oid in joined


def test_telegram_falha_nao_derruba_api_nem_vaza_token(monkeypatch, caplog):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999:SEGREDO-NAO-PODE-VAZAR")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    with mock.patch.object(notify.requests, "post", side_effect=ConnectionError("rede")):
        notify.send("teste", background=False)
        main.request_history.clear()
        r = client.post("/api/v1/exec_9z", json={"amount": 15, "pix_key": CPF_OK}, headers=ORIGIN)
    assert r.status_code == 200
    assert "SEGREDO-NAO-PODE-VAZAR" not in caplog.text


def test_telegram_envio_real_usa_api_oficial(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    with mock.patch.object(notify.requests, "post", return_value=mock.Mock(status_code=200)) as post:
        assert notify.send("olá", background=False) is True
    url, kw = post.call_args[0][0], post.call_args[1]
    assert url == "https://api.telegram.org/bot123:abc/sendMessage"
    assert kw["json"]["chat_id"] == "-100" and kw["json"]["text"] == "olá" and kw["timeout"] == 10


# ---------------- banco não persistente ----------------
def test_sem_banco_persistente_log_preserva_chave_para_pagamento(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(main, "DB_PERSISTENT", False)
    create(amount=16)
    assert any("NOVO PEDIDO" in r.message and "52998224725" in r.message for r in caplog.records)


def test_com_banco_persistente_log_mascarado(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(main, "DB_PERSISTENT", True)
    create(amount=17)
    linhas = [r.message for r in caplog.records if "NOVO PEDIDO" in r.message]
    assert linhas and "52998224725" not in linhas[0] and "***" in linhas[0]


# ---------------- site ----------------
def test_trc20_desativado_e_carteiras_preservadas():
    html = read("site", "index.html")
    assert "selectNetwork('TRC20')" not in html and 'id="btnTRC20" disabled' in html
    assert "if (network === 'TRC20') { return; }" in html
    block = re.search(r"const wallets = \{.*?\};", html, re.S).group(0)
    assert block.count("'TRC20':") == 1 and block.count("'ERC20':") == 1 and block.count("'BEP20':") == 1


def test_site_compativel_com_api_antiga_e_nova():
    html = read("site", "index.html")
    assert "if (!execResponse.ok)" in html and "if (execData.order_id)" in html
    assert "typeof execData.brl_value === 'number'" in html


def test_raiz_e_site_identicos_durante_transicao():
    """Enquanto o GitHub Pages publica a raiz, a raiz deve ser cópia exata de site/."""
    for f in ("index.html", "pedido.html", "CNAME"):
        if os.path.exists(os.path.join(ROOT, f)):
            assert read(f) == read("site", f), f


def test_jekyll_esconde_backend_na_publicacao_atual():
    cfg = read("_config.yml")
    for item in ("main.py", "admin.py", "projeto_full.txt", "attackers.log", "requirements.txt",
                 "tests", "admin_panel", "site", "chain.py", "pix.py", "notify.py", "state_machine.py",
                 "database.py", "client_confirmation.py", "rate_limit.py"):
        assert f"- {item}" in cfg, item
    publicaveis = {"index.html", "pedido.html", "banner.jpg", "CNAME", "assets", "_config.yml", "site"}
    na_raiz = {f for f in os.listdir(ROOT) if not f.startswith(".") and f != "__pycache__"}
    for f in na_raiz - publicaveis:
        assert f"- {f}" in cfg, f"{f} ficaria público no GitHub Pages"
