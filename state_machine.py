"""Ciclo de vida dos pedidos.

    AGUARDANDO_DEPOSITO --(TXID verificado on-chain)--> DEPOSITO_DETECTADO
    DEPOSITO_DETECTADO  --(confirmações mínimas)------> DEPOSITO_CONFIRMADO
    DEPOSITO_CONFIRMADO --(operador libera)-----------> AGUARDANDO_PIX
    AGUARDANDO_PIX      --(comprovante PIX E2E)-------> PIX_PAGO
    AGUARDANDO_DEPOSITO / DEPOSITO_DETECTADO ---------> CANCELADO

Garantias:
- Nenhuma transição fora da tabela ALLOWED é possível.
- Um TXID só pode pertencer a um pedido (UNIQUE no banco + checagem).
- O depósito NÃO é associado só pelo valor: exige TXID verificado na
  blockchain, carteira de destino correta, token oficial, rede, valor exato
  e transação POSTERIOR à criação do pedido (dentro da janela de validade).
- PIX_PAGO exige depósito confirmado com confirmações mínimas registradas e
  um EndToEndId de PIX válido e único. O sistema NÃO faz pagamentos: apenas
  registra o pagamento que o operador já fez.
- Toda mudança gera um evento imutável em order_events.
"""
import os
import re
import hmac
import time
import uuid
import hashlib
import secrets
import sqlite3
from decimal import Decimal, ROUND_HALF_UP

import chain
from database import get_db
from pix import mask_pix_key

AGUARDANDO_DEPOSITO = "AGUARDANDO_DEPOSITO"
DEPOSITO_DETECTADO = "DEPOSITO_DETECTADO"
DEPOSITO_CONFIRMADO = "DEPOSITO_CONFIRMADO"
AGUARDANDO_PIX = "AGUARDANDO_PIX"
PIX_PAGO = "PIX_PAGO"
CANCELADO = "CANCELADO"
ALL_STATUSES = [AGUARDANDO_DEPOSITO, DEPOSITO_DETECTADO, DEPOSITO_CONFIRMADO, AGUARDANDO_PIX, PIX_PAGO, CANCELADO]

ALLOWED = {
    AGUARDANDO_DEPOSITO: {DEPOSITO_DETECTADO, CANCELADO},
    DEPOSITO_DETECTADO: {DEPOSITO_CONFIRMADO, CANCELADO},
    DEPOSITO_CONFIRMADO: {AGUARDANDO_PIX},
    AGUARDANDO_PIX: {PIX_PAGO},
    PIX_PAGO: set(),
    CANCELADO: set(),
}

# EndToEndId do PIX: "E" + ISPB (8 dígitos) + AAAAMMDDHHMM (12 dígitos) + 11 alfanuméricos
E2E_RE = re.compile(r"^E\d{8}\d{12}[A-Za-z0-9]{11}$")

DUPLICATE_WINDOW = int(os.getenv("ORDER_DUPLICATE_WINDOW_SECONDS", "600"))
DEPOSIT_WINDOW = int(os.getenv("ORDER_DEPOSIT_WINDOW_SECONDS", str(24 * 3600)))
MAX_OPEN_ORDERS_PER_PIX = int(os.getenv("MAX_OPEN_ORDERS_PER_PIX", "3"))


class OrderError(Exception):
    def __init__(self, message, status_code=409):
        super().__init__(message)
        self.status_code = status_code


def usdt_to_micro(amount) -> int:
    return int((Decimal(str(amount)) * 1_000_000).to_integral_value(rounding=ROUND_HALF_UP))


def quote_brl(amount_micro: int, market_price: float, margin: Decimal):
    """Cálculo oficial (backend). Retorna (preço_cliente_micro, centavos)."""
    client_price = (Decimal(str(market_price)) * (Decimal(1) - margin))
    client_price_micro = int((client_price * 1_000_000).to_integral_value(rounding=ROUND_HALF_UP))
    brl = (Decimal(amount_micro) / Decimal(1_000_000)) * client_price
    cents = int((brl * 100).to_integral_value(rounding=ROUND_HALF_UP))
    return client_price_micro, cents


def _now():
    return int(time.time())


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _event(conn, order_id, from_status, to_status, actor, detail=None):
    conn.execute(
        "INSERT INTO order_events(order_id, ts, from_status, to_status, actor, detail) VALUES (?,?,?,?,?,?)",
        (order_id, _now(), from_status, to_status, actor, (detail or "")[:500]),
    )


def _get(conn, order_id):
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        raise OrderError("pedido não encontrado", 404)
    return row


def _set_status(conn, row, new_status, actor, detail, **fields):
    old = row["status"]
    if new_status not in ALLOWED[old]:
        raise OrderError(f"transição não permitida: {old} -> {new_status}")
    cols = ", ".join(f"{k} = ?" for k in fields)
    sql = f"UPDATE orders SET status = ?, updated_at = ?{', ' + cols if cols else ''} WHERE id = ? AND status = ?"
    cur = conn.execute(sql, (new_status, _now(), *fields.values(), row["id"], old))
    if cur.rowcount != 1:  # alguém mudou o pedido em paralelo
        raise OrderError("pedido alterado por outra operação; tente novamente")
    _event(conn, row["id"], old, new_status, actor, detail)


def create_order(amount_micro, pix_type, pix_key, price_micro_client, brl_cents, brl_cents_client=None):
    """Cria o pedido ou devolve o pedido idêntico em aberto (anti-duplicação)."""
    now = _now()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            dup = conn.execute(
                "SELECT * FROM orders WHERE status = ? AND pix_key = ? AND amount_usdt_micro = ? AND created_at >= ? "
                "ORDER BY created_at DESC LIMIT 1",
                (AGUARDANDO_DEPOSITO, pix_key, amount_micro, now - DUPLICATE_WINDOW),
            ).fetchone()
            if dup:
                conn.execute("COMMIT")
                return dict(dup), False
            open_count = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE status = ? AND pix_key = ? AND created_at >= ?",
                (AGUARDANDO_DEPOSITO, pix_key, now - DEPOSIT_WINDOW),
            ).fetchone()[0]
            if open_count >= MAX_OPEN_ORDERS_PER_PIX:
                raise OrderError("muitos pedidos em aberto para esta chave PIX", 429)
            order_id = uuid.uuid4().hex.upper()
            token = secrets.token_urlsafe(32)  # entregue UMA vez ao cliente; só o hash é salvo
            conn.execute(
                "INSERT INTO orders(id, created_at, updated_at, status, amount_usdt_micro, quote_price_micro, "
                "brl_cents_server, brl_cents_client, pix_key_type, pix_key, pix_key_masked, order_token_hash) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (order_id, now, now, AGUARDANDO_DEPOSITO, amount_micro, price_micro_client, brl_cents,
                 brl_cents_client, pix_type, pix_key, mask_pix_key(pix_type, pix_key), _token_hash(token)),
            )
            _event(conn, order_id, None, AGUARDANDO_DEPOSITO, "cliente", "pedido criado")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        order = dict(_get_readonly(order_id))
        order["order_token"] = token
        return order, True


def _get_readonly(order_id):
    with get_db() as conn:
        return _get(conn, order_id)


def get_order(order_id):
    return dict(_get_readonly(order_id))


def list_events(order_id):
    with get_db() as conn:
        _get(conn, order_id)
        return [dict(r) for r in conn.execute(
            "SELECT ts, from_status, to_status, actor, detail FROM order_events WHERE order_id = ? ORDER BY id",
            (order_id,))]


def _check_deposit_matches(order, info: "chain.DepositInfo"):
    if info.amount_micro != order["amount_usdt_micro"]:
        raise OrderError(
            f"valor depositado ({info.amount_micro / 1e6:.6f}) diferente do pedido "
            f"({order['amount_usdt_micro'] / 1e6:.6f}); exige análise manual", 422)
    if info.block_time < order["created_at"]:
        raise OrderError("depósito feito ANTES da criação do pedido; não pode ser associado a ele", 422)
    if info.block_time > order["created_at"] + DEPOSIT_WINDOW:
        raise OrderError("depósito fora da janela de validade do pedido", 422)


def detect_deposit(order_id, network, txid, actor="admin"):
    """Associa um TXID ao pedido após verificação na blockchain."""
    network = (network or "").upper()
    if network not in chain.SUPPORTED_NETWORKS:
        raise OrderError("rede não suportada", 422)
    try:
        txid = chain.normalize_txid(network, txid)
    except chain.DepositRejected as e:
        raise OrderError(str(e), 422)

    with get_db() as conn:
        order = _get(conn, order_id)
        if order["status"] != AGUARDANDO_DEPOSITO:
            raise OrderError(f"pedido não está aguardando depósito (status {order['status']})")
        other = conn.execute("SELECT id FROM orders WHERE txid = ?", (txid,)).fetchone()
        if other:
            raise OrderError(f"este TXID já está associado ao pedido {other['id']}")

    try:
        info = chain.verify_deposit(network, txid)
    except chain.DepositRejected as e:
        raise OrderError(f"depósito rejeitado: {e}", 422)
    _check_deposit_matches(order, info)

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            order = _get(conn, order_id)
            _set_status(
                conn, order, DEPOSITO_DETECTADO, actor,
                f"{network} txid={txid} de={info.from_address} valor={info.amount_micro / 1e6:.6f} conf={info.confirmations}",
                network=network, txid=txid, from_address=info.from_address, to_address=info.to_address,
                deposit_amount_micro=info.amount_micro, deposit_block=info.block_number,
                deposit_block_time=info.block_time, confirmations=info.confirmations,
            )
            conn.execute("COMMIT")
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK")
            raise OrderError("este TXID já está associado a outro pedido")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return get_order(order_id)


def confirm_deposit(order_id, actor="admin"):
    """Reverifica o MESMO TXID na blockchain e exige confirmações mínimas."""
    order = get_order(order_id)
    if order["status"] != DEPOSITO_DETECTADO:
        raise OrderError(f"pedido não está com depósito detectado (status {order['status']})")
    try:
        info = chain.verify_deposit(order["network"], order["txid"])
        needed = chain.min_confirmations(order["network"])
    except chain.DepositRejected as e:
        raise OrderError(f"confirmação rejeitada: {e}", 422)
    _check_deposit_matches(order, info)
    if info.from_address != order["from_address"] or info.to_address != order["to_address"]:
        raise OrderError("dados on-chain divergem do registro; exige análise manual", 422)
    if info.confirmations < needed:
        raise OrderError(f"confirmações insuficientes: {info.confirmations}/{needed}", 425)

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = _get(conn, order_id)
            _set_status(conn, row, DEPOSITO_CONFIRMADO, actor, f"confirmações={info.confirmations}",
                        confirmations=info.confirmations)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return get_order(order_id)


def queue_pix(order_id, actor="admin"):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = _get(conn, order_id)
            _set_status(conn, row, AGUARDANDO_PIX, actor, "liberado para pagamento PIX")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return get_order(order_id)


def mark_pix_paid(order_id, e2e_id, actor="admin"):
    e2e_id = (e2e_id or "").strip()
    if not E2E_RE.match(e2e_id):
        raise OrderError("EndToEndId do PIX inválido (formato E + 31 caracteres)", 422)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = _get(conn, order_id)
            # Defesa em profundidade: nunca marcar pago sem depósito confirmado de verdade.
            if (
                row["status"] != AGUARDANDO_PIX or not row["txid"] or not row["deposit_amount_micro"]
                or row["deposit_amount_micro"] != row["amount_usdt_micro"]
                or row["network"] not in chain.NETWORKS
                or (row["confirmations"] or 0) < chain.min_confirmations(row["network"])
            ):
                raise OrderError("pedido sem depósito confirmado; não pode ser marcado como pago")
            _set_status(conn, row, PIX_PAGO, actor, f"PIX E2E={e2e_id}", pix_e2e_id=e2e_id, pix_paid_at=_now())
            conn.execute("COMMIT")
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK")
            raise OrderError("este comprovante PIX já foi usado em outro pedido")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return get_order(order_id)


def cancel_order(order_id, reason, actor="admin"):
    reason = (reason or "").strip()
    if not 3 <= len(reason) <= 300:
        raise OrderError("informe o motivo do cancelamento (3 a 300 caracteres)", 422)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = _get(conn, order_id)
            _set_status(conn, row, CANCELADO, actor, reason, cancel_reason=reason)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return get_order(order_id)


def stats():
    with get_db() as conn:
        rows = conn.execute("SELECT status, COUNT(*) c FROM orders GROUP BY status").fetchall()
    out = {s: 0 for s in ALL_STATUSES}
    out.update({r["status"]: r["c"] for r in rows})
    return out
