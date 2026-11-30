"""Confirmação de recebimento do PIX pelo CLIENTE.

É um fluxo SEPARADO da confirmação bancária (state_machine.ALLOWED):
o cliente nunca altera o campo `status`; só altera `client_status`.

    (nenhum)          --> CONFIRMADO_PELO_CLIENTE   (só se status == PIX_PAGO)
    (nenhum)          --> PIX_NAO_RECEBIDO          (qualquer status)
    PIX_NAO_RECEBIDO  --> CONFIRMADO_PELO_CLIENTE   (após o suporte resolver)
    CONFIRMADO_PELO_CLIENTE --> (final; duplicata recusada)

Logo, "confirmei que recebi" nunca transforma um pedido em pago, e "não
recebi" nunca desfaz um pagamento registrado: são declarações do cliente,
gravadas com data/hora na trilha imutável `client_events`.

Acesso do cliente: cada pedido tem um token aleatório entregue UMA vez na
criação (só o hash SHA-256 fica no banco). Pedido inexistente, token errado
e pedido antigo sem token recebem a MESMA resposta (404).
"""
import hmac
import os
import re
import time

from database import get_db
from state_machine import OrderError, PIX_PAGO, _get, _now, _token_hash

CONFIRMADO_PELO_CLIENTE = "CONFIRMADO_PELO_CLIENTE"
PIX_NAO_RECEBIDO = "PIX_NAO_RECEBIDO"
CLIENT_ALLOWED = {
    None: {CONFIRMADO_PELO_CLIENTE, PIX_NAO_RECEBIDO},
    PIX_NAO_RECEBIDO: {CONFIRMADO_PELO_CLIENTE},
    CONFIRMADO_PELO_CLIENTE: set(),
}
LANGS = {"pt", "en", "es"}
ORDER_ID_RE = re.compile(r"^[0-9A-F]{32}$")
SUPPORT_CHAT_URL = os.getenv("SUPPORT_CHAT_URL", "https://t.me/CryptoPix_Suporte")

SUPPORT_TEXT = {
    "pt": "Olá! Não recebi meu PIX.\nPedido: {id}\nValor: {usdt} USDT (R$ {brl})\nData do pedido: {data} (UTC)",
    "en": "Hello! I did not receive my PIX payment.\nOrder: {id}\nAmount: {usdt} USDT (BRL {brl})\nOrder date: {data} (UTC)",
    "es": "¡Hola! No recibí mi PIX.\nPedido: {id}\nMonto: {usdt} USDT (R$ {brl})\nFecha del pedido: {data} (UTC)",
}


def _lang(lang):
    return lang if lang in LANGS else "pt"


def _iso(ts):
    return None if ts is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _client_event(conn, order_id, kind, actor, lang=None, detail=None):
    conn.execute(
        "INSERT INTO client_events(order_id, ts, kind, actor, lang, detail) VALUES (?,?,?,?,?,?)",
        (order_id, _now(), kind, actor, lang, (detail or "")[:1000]),
    )


def _authorized_order(conn, order_id, token):
    if not isinstance(order_id, str) or not ORDER_ID_RE.match(order_id):
        raise OrderError("pedido não encontrado", 404)
    if not isinstance(token, str) or not 20 <= len(token) <= 200:
        raise OrderError("pedido não encontrado", 404)
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    expected = row["order_token_hash"] if row else None
    if not expected or not hmac.compare_digest(_token_hash(token), expected):
        raise OrderError("pedido não encontrado", 404)
    return row


def client_view(row) -> dict:
    """Visão do CLIENTE: sem chave PIX completa, sem dados internos."""
    st, cs = row["status"], row["client_status"]
    return {
        "order_id": row["id"],
        "status": st,
        "client_status": cs,
        "client_status_at": _iso(row["client_status_at"]),
        "amount_usdt": row["amount_usdt_micro"] / 1e6,
        "brl_value": row["brl_cents_server"] / 100,
        "pix_key_masked": row["pix_key_masked"],
        "created_at": _iso(row["created_at"]),
        "pix_paid_at": _iso(row["pix_paid_at"]),
        "can_confirm": st == PIX_PAGO and cs != CONFIRMADO_PELO_CLIENTE,
        "can_report": cs not in (CONFIRMADO_PELO_CLIENTE, PIX_NAO_RECEBIDO),
    }


def client_get(order_id, token):
    with get_db() as conn:
        return client_view(_authorized_order(conn, order_id, token))


def _transition(conn, row, new, lang, detail):
    old = row["client_status"]
    if old == new:
        raise OrderError("já registrado anteriormente", 409)
    if new not in CLIENT_ALLOWED.get(old, set()):
        raise OrderError("não é possível alterar esta confirmação", 409)
    now = _now()
    cur = conn.execute(
        "UPDATE orders SET client_status = ?, client_status_at = ?, updated_at = ? "
        "WHERE id = ? AND client_status IS ?",
        (new, now, now, row["id"], old),
    )
    if cur.rowcount != 1:  # requisição concorrente (ex.: duplo clique)
        raise OrderError("já registrado anteriormente", 409)
    _client_event(conn, row["id"], new, "cliente", lang, detail)


def confirm_received(order_id, token, lang="pt"):
    lang = _lang(lang)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = _authorized_order(conn, order_id, token)
            if row["status"] != PIX_PAGO:
                raise OrderError("o pagamento PIX ainda não foi registrado para este pedido", 409)
            _transition(conn, row, CONFIRMADO_PELO_CLIENTE, lang,
                        f"cliente confirmou recebimento (PIX registrado em {_iso(row['pix_paid_at'])})")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return client_view(_get(conn, order_id))


def support_info(row, lang):
    lang = _lang(lang)
    data = time.strftime("%d/%m/%Y %H:%M", time.gmtime(row["created_at"]))
    msg = SUPPORT_TEXT[lang].format(
        id=row["id"], usdt=f"{row['amount_usdt_micro'] / 1e6:.2f}",
        brl=f"{row['brl_cents_server'] / 100:.2f}", data=data)
    return {
        "order_id": row["id"],
        "amount_usdt": row["amount_usdt_micro"] / 1e6,
        "brl_value": row["brl_cents_server"] / 100,
        "created_at": _iso(row["created_at"]),
        "reported_at": _iso(row["client_status_at"]),
        "lang": lang,
        "chat_url": SUPPORT_CHAT_URL,
        "chat_message": msg,
    }


def report_not_received(order_id, token, lang="pt"):
    """Registra a reclamação. Repetir não gera novo evento, mas devolve os
    dados do atendimento para reabrir o chat."""
    lang = _lang(lang)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = _authorized_order(conn, order_id, token)
            if row["client_status"] == CONFIRMADO_PELO_CLIENTE:
                raise OrderError("recebimento já confirmado pelo cliente", 409)
            already = row["client_status"] == PIX_NAO_RECEBIDO
            if not already:
                _transition(conn, row, PIX_NAO_RECEBIDO, lang,
                            f"cliente informou que NÃO recebeu o PIX (status operacional: {row['status']})")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        row = _get(conn, order_id)
        return {**support_info(row, lang), "already_reported": already, "order": client_view(row)}


# ---------------- uso do suporte / painel ----------------
def add_support_note(order_id, note, actor="suporte"):
    note = (note or "").strip()
    if not 3 <= len(note) <= 1000:
        raise OrderError("nota deve ter de 3 a 1000 caracteres", 422)
    with get_db() as conn:
        _get(conn, order_id)
        _client_event(conn, order_id, "NOTA_SUPORTE", actor, None, note)
    return list_events(order_id)


def list_events(order_id):
    with get_db() as conn:
        _get(conn, order_id)
        return [{**dict(r), "ts_iso": _iso(r["ts"])} for r in conn.execute(
            "SELECT ts, kind, actor, lang, detail FROM client_events WHERE order_id = ? ORDER BY id", (order_id,))]


FILTERS = {
    "aguardando": ("o.status = ? AND o.client_status IS NULL", (PIX_PAGO,)),
    "confirmados": ("o.client_status = ?", (CONFIRMADO_PELO_CLIENTE,)),
    "nao_recebidos": ("o.client_status = ?", (PIX_NAO_RECEBIDO,)),
}


def list_by_client_status(filtro, limit=100):
    if filtro not in FILTERS:
        raise OrderError("filtro inválido (aguardando, confirmados, nao_recebidos)", 422)
    where, params = FILTERS[filtro]
    with get_db() as conn:
        rows = conn.execute(
            "SELECT o.id, o.status, o.client_status, o.client_status_at, o.pix_paid_at, o.created_at, "
            "o.amount_usdt_micro, o.brl_cents_server, o.pix_key_masked, o.pix_e2e_id, "
            "(SELECT COUNT(*) FROM client_events e WHERE e.order_id = o.id) AS eventos "
            f"FROM orders o WHERE {where} "
            "ORDER BY COALESCE(o.client_status_at, o.pix_paid_at, o.created_at) DESC LIMIT ?",
            (*params, max(1, min(int(limit), 500))),
        ).fetchall()
    return [{
        "order_id": r["id"], "status": r["status"], "client_status": r["client_status"],
        "client_status_at": _iso(r["client_status_at"]), "pix_paid_at": _iso(r["pix_paid_at"]),
        "created_at": _iso(r["created_at"]), "amount_usdt": r["amount_usdt_micro"] / 1e6,
        "brl_value": r["brl_cents_server"] / 100, "pix_key_masked": r["pix_key_masked"],
        "pix_e2e_id": r["pix_e2e_id"], "eventos": r["eventos"],
    } for r in rows]
