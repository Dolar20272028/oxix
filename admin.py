"""Endpoints administrativos (uso exclusivo do operador).

Segurança:
- Token obrigatório no cabeçalho X-Admin-Token, comparado em tempo constante.
- Sem CRYPTOPIX_SECRET_KEY configurada (ou com menos de 32 caracteres) o
  painel inteiro responde 503: nunca existe senha padrão.
- Força bruta: 5 tokens errados em 15 min bloqueiam o IP (429).
- Chave PIX sempre mascarada, exceto com reveal_pix=true (fica registrado).
- Nenhum endpoint movimenta fundos nem faz pagamentos.
"""
import hmac
import os
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Header, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import state_machine as sm
import client_confirmation as cc
import notify
import maintenance
from database import get_db
from rate_limit import is_rate_limited, record_attempt

logger = logging.getLogger("CryptoPix_Admin")
router = APIRouter(prefix="/admin")


def _ip(request: Request) -> str:
    return getattr(request.state, "client_ip", None) or (request.client.host if request.client else "unknown")


def verify_token(request: Request, x_admin_token: Optional[str] = Header(None)):
    secret = os.getenv("CRYPTOPIX_SECRET_KEY")
    if not secret or len(secret) < 32:
        raise HTTPException(status_code=503, detail="Painel administrativo desabilitado")
    ip = _ip(request)
    if is_rate_limited(ip):
        raise HTTPException(status_code=429, detail="Muitas tentativas. Aguarde.")
    if not x_admin_token or not hmac.compare_digest(x_admin_token.encode(), secret.encode()):
        record_attempt(ip)
        logger.warning(f"ADMIN: token inválido de {ip}")
        raise HTTPException(status_code=403, detail="Token Inválido")
    return True


def _run(fn, *args):
    try:
        return fn(*args)
    except sm.OrderError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))


def _public(order: dict, reveal_pix: bool = False) -> dict:
    o = dict(order)
    o.pop("order_token_hash", None)  # nunca sai da API
    o.pop("order_token", None)
    if not reveal_pix:
        o["pix_key"] = o["pix_key_masked"]
    o["amount_usdt"] = o.pop("amount_usdt_micro") / 1e6
    o["brl_server"] = o.pop("brl_cents_server") / 100
    bc = o.pop("brl_cents_client")
    o["brl_client_informado"] = None if bc is None else bc / 100
    o["client_price"] = o.pop("quote_price_micro") / 1e6
    dm = o.pop("deposit_amount_micro")
    o["deposit_amount_usdt"] = None if dm is None else dm / 1e6
    return o


class DepositBody(BaseModel):
    network: str = Field(min_length=5, max_length=5)
    txid: str = Field(min_length=64, max_length=66)


class PaidBody(BaseModel):
    pix_e2e_id: str = Field(min_length=32, max_length=32)


class CancelBody(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


auth = [Depends(verify_token)]


@router.get("/stats", dependencies=auth)
def get_stats():
    return sm.stats()


@router.get("/orders", dependencies=auth)
def list_orders(status: Optional[str] = None, limit: int = 50):
    limit = max(1, min(limit, 200))
    if status and status not in sm.ALL_STATUSES:
        raise HTTPException(status_code=422, detail="status inválido")
    with get_db() as conn:
        if status:
            rows = conn.execute("SELECT * FROM orders WHERE status = ? ORDER BY created_at DESC LIMIT ?", (status, limit))
        else:
            rows = conn.execute("SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (limit,))
        return [_public(dict(r)) for r in rows]


@router.get("/orders/{order_id}", dependencies=auth)
def get_order(order_id: str, request: Request, reveal_pix: bool = False):
    order = _run(sm.get_order, order_id)
    if reveal_pix:
        logger.warning(f"ADMIN: chave PIX completa exibida para o pedido {order_id} (ip {_ip(request)})")
    return {
        "order": _public(order, reveal_pix),
        "events": _run(sm.list_events, order_id),            # trilha bancária/operacional
        "client_events": _run(cc.list_events, order_id),     # cliente + atendimento
    }


@router.post("/orders/{order_id}/deposit", dependencies=auth)
def detect_deposit(order_id: str, body: DepositBody):
    if maintenance.enabled():
        raise HTTPException(status_code=503, detail="Modo manutenção: registro de novos depósitos bloqueado")
    o = _run(sm.detect_deposit, order_id, body.network, body.txid)
    notify.send(f"🔎 Depósito detectado ({o['network']}, {o['confirmations']} conf.)\n" + notify.order_line(o))
    return _public(o)


@router.post("/orders/{order_id}/confirm-deposit", dependencies=auth)
def confirm_deposit(order_id: str):
    o = _run(sm.confirm_deposit, order_id)
    notify.send("💰 Depósito CONFIRMADO na blockchain — liberar PIX\n" + notify.order_line(o))
    return _public(o)


@router.post("/orders/{order_id}/queue-pix", dependencies=auth)
def queue_pix(order_id: str):
    return _public(_run(sm.queue_pix, order_id))


@router.post("/orders/{order_id}/mark-paid", dependencies=auth)
def mark_paid(order_id: str, body: PaidBody):
    o = _run(sm.mark_pix_paid, order_id, body.pix_e2e_id)
    notify.send("📤 PIX registrado como pago (aguardando confirmação do cliente)\n" + notify.order_line(o))
    return _public(o)


@router.post("/orders/{order_id}/cancel", dependencies=auth)
def cancel(order_id: str, body: CancelBody):
    return _public(_run(sm.cancel_order, order_id, body.reason))


# ---------------- Confirmações do cliente e atendimento ----------------
class NoteBody(BaseModel):
    note: str = Field(min_length=3, max_length=1000)


@router.get("/client-confirmations", dependencies=auth)
def client_confirmations(filtro: str = "aguardando", limit: int = 100):
    """filtro: aguardando (PIX pago, cliente ainda não respondeu),
    confirmados (cliente confirmou), nao_recebidos (cliente reclamou)."""
    return _run(cc.list_by_client_status, filtro, limit)


@router.post("/orders/{order_id}/support-note", dependencies=auth)
def support_note(order_id: str, body: NoteBody):
    return _run(cc.add_support_note, order_id, body.note)


# Página do painel: o HTML/JS são estáticos e públicos (não contêm dados nem
# segredos). Todos os DADOS exigem o token, digitado pelo operador e guardado
# apenas na aba (sessionStorage). Mesma origem da API: não depende de CORS.
_PANEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "admin_panel")
_PANEL_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Robots-Tag": "noindex, nofollow",
}


@router.get("/painel", include_in_schema=False)
def panel_page():
    return FileResponse(os.path.join(_PANEL_DIR, "painel.html"), media_type="text/html", headers=_PANEL_HEADERS)


@router.get("/painel.js", include_in_schema=False)
def panel_js():
    return FileResponse(os.path.join(_PANEL_DIR, "painel.js"), media_type="application/javascript", headers=_PANEL_HEADERS)


@router.get("/painel.css", include_in_schema=False)
def panel_css():
    return FileResponse(os.path.join(_PANEL_DIR, "painel.css"), media_type="text/css", headers=_PANEL_HEADERS)
