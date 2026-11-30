"""Persistência dos pedidos (SQLite).

ATENÇÃO (produção): o disco do Render é apagado a cada deploy/reinício.
Para não perder pedidos, aponte DATABASE_PATH para um Persistent Disk do
Render (ex.: /var/data/cryptopix.db) ou migre para PostgreSQL. Toda a
lógica de acesso está concentrada aqui e em state_machine.py para facilitar
essa migração.

Valores em USDT são guardados como INTEIROS em micro-USDT (6 casas), para
comparação exata com a blockchain (sem erros de ponto flutuante). Valores em
BRL são guardados em centavos.
"""
import os
import sqlite3
from contextlib import contextmanager


def db_path():
    return os.getenv("DATABASE_PATH", "cryptopix.db")


SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id                    TEXT PRIMARY KEY,
    created_at            INTEGER NOT NULL,           -- epoch (s, UTC)
    updated_at            INTEGER NOT NULL,
    status                TEXT NOT NULL,
    amount_usdt_micro     INTEGER NOT NULL CHECK (amount_usdt_micro > 0),
    quote_price_micro     INTEGER NOT NULL CHECK (quote_price_micro > 0), -- BRL por USDT x 1e6
    brl_cents_server      INTEGER NOT NULL CHECK (brl_cents_server > 0),  -- calculado no backend
    brl_cents_client      INTEGER,                   -- só para auditoria; nunca usado para pagar
    pix_key_type          TEXT NOT NULL,
    pix_key               TEXT NOT NULL,
    pix_key_masked        TEXT NOT NULL,
    network               TEXT,                      -- ERC20 / BEP20 / TRC20
    txid                  TEXT UNIQUE,               -- um depósito só pode pertencer a UM pedido
    from_address          TEXT,
    to_address            TEXT,
    deposit_amount_micro  INTEGER,
    deposit_block         INTEGER,
    deposit_block_time    INTEGER,
    confirmations         INTEGER,
    pix_e2e_id            TEXT UNIQUE,               -- comprovante do PIX (EndToEndId)
    cancel_reason         TEXT
);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);

CREATE TABLE IF NOT EXISTS order_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    TEXT NOT NULL REFERENCES orders(id),
    ts          INTEGER NOT NULL,
    from_status TEXT,
    to_status   TEXT NOT NULL,
    actor       TEXT NOT NULL,
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_order ON order_events(order_id);

-- Trilha de auditoria imutável: eventos não podem ser alterados nem apagados.
CREATE TRIGGER IF NOT EXISTS order_events_no_update BEFORE UPDATE ON order_events
BEGIN SELECT RAISE(ABORT, 'order_events e somente-insercao'); END;
CREATE TRIGGER IF NOT EXISTS order_events_no_delete BEFORE DELETE ON order_events
BEGIN SELECT RAISE(ABORT, 'order_events e somente-insercao'); END;
-- Pedidos não podem ser apagados (apenas cancelados).
CREATE TRIGGER IF NOT EXISTS orders_no_delete BEFORE DELETE ON orders
BEGIN SELECT RAISE(ABORT, 'pedidos nao podem ser apagados; use CANCELADO'); END;

-- Eventos do CLIENTE e do SUPORTE (separados da confirmação bancária).
CREATE TABLE IF NOT EXISTS client_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id  TEXT NOT NULL REFERENCES orders(id),
    ts        INTEGER NOT NULL,
    kind      TEXT NOT NULL,     -- CONFIRMADO_PELO_CLIENTE / PIX_NAO_RECEBIDO / NOTA_SUPORTE
    actor     TEXT NOT NULL,     -- cliente / suporte
    lang      TEXT,
    detail    TEXT
);
CREATE INDEX IF NOT EXISTS idx_client_events_order ON client_events(order_id);
CREATE TRIGGER IF NOT EXISTS client_events_no_update BEFORE UPDATE ON client_events
BEGIN SELECT RAISE(ABORT, 'client_events e somente-insercao'); END;
CREATE TRIGGER IF NOT EXISTS client_events_no_delete BEFORE DELETE ON client_events
BEGIN SELECT RAISE(ABORT, 'client_events e somente-insercao'); END;
"""

# Colunas acrescentadas depois da versão inicial. Bancos antigos recebem as
# colunas com valor NULL: pedidos antigos continuam funcionando no painel,
# mas sem token de cliente (o cliente é atendido pelo suporte).
MIGRATIONS = {
    "order_token_hash": "TEXT",   # SHA-256 do token de acesso do cliente (o token nunca é salvo)
    "pix_paid_at": "INTEGER",     # quando o operador registrou o PIX
    "client_status": "TEXT",      # NULL / CONFIRMADO_PELO_CLIENTE / PIX_NAO_RECEBIDO
    "client_status_at": "INTEGER",
}


@contextmanager
def get_db():
    conn = sqlite3.connect(db_path(), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    try:
        yield conn
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        existing = {r["name"] for r in conn.execute("PRAGMA table_info(orders)")}
        for col, typ in MIGRATIONS.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE orders ADD COLUMN {col} {typ}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_client_status ON orders(client_status)")
