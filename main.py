import os
import time
import math
import hmac
import logging
from decimal import Decimal
from fastapi import FastAPI, Request, HTTPException, Header
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
import requests
from collections import defaultdict
from typing import Optional

import state_machine as sm
import client_confirmation as cc
import notify
import maintenance
from database import init_db
from pix import validate_pix_key, InvalidPixKey

# --- CONFIGURAÇÃO DE LOGS ---
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("CryptoPix_Bunker")

attack_logger = logging.getLogger("AttackLogger")
handler = logging.FileHandler("attackers.log")
handler.setFormatter(logging.Formatter('%(asctime)s - IP: %(client_ip)s - Agent: %(user_agent)s - Path: %(path)s'))
attack_logger.addHandler(handler)
attack_logger.setLevel(logging.INFO)


def safe_log(value, max_len=200):
    """Neutraliza quebras de linha/caracteres de controle para impedir
    a forja de linhas falsas nos logs (log injection)."""
    text = str(value)
    text = "".join(ch if ch.isprintable() else f"\\x{ord(ch):02x}" for ch in text)
    if len(text) > max_len:
        text = text[:max_len] + "...[truncado]"
    return text


# Documentação automática DESLIGADA em produção (/docs, /redoc, /openapi.json).
# Para uso local apenas: ENABLE_API_DOCS=1
_docs = os.getenv("ENABLE_API_DOCS", "0") == "1"
app = FastAPI(
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
)

init_db()

# DATABASE_PERSISTENT=1 só deve ser definido quando DATABASE_PATH aponta para
# um disco persistente (ex.: Render Persistent Disk em /var/data).
DB_PERSISTENT = os.getenv("DATABASE_PERSISTENT", "0") == "1"
if not DB_PERSISTENT:
    logger.warning("BANCO NÃO PERSISTENTE: pedidos no banco podem se perder em reinícios/deploys. "
                   "Configure um Persistent Disk e DATABASE_PATH/DATABASE_PERSISTENT=1.")
if not notify.enabled():
    logger.warning("Notificações Telegram desligadas (TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID não configurados).")
if maintenance.enabled():
    logger.warning("MODO MANUTENÇÃO ATIVO: novos pedidos e depósitos bloqueados (MAINTENANCE_MODE).")


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    # Não devolve a entrada do usuário na resposta (evita refletir dados e
    # erro 500 ao tentar serializar NaN/Infinity).
    campos = sorted({str(e.get("loc", ["", "?"])[-1]) for e in exc.errors()})
    return JSONResponse(status_code=422, content={"error": "Dados inválidos", "campos": campos})


# CORS restrito às origens do site. Pode ser sobrescrito pela variável
# ALLOWED_ORIGINS (lista separada por vírgula).
DEFAULT_ORIGINS = "https://cryptopix.io,https://www.cryptopix.io,https://dolar20272028.github.io"
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-Order-Token"],  # X-Admin-Token NÃO é liberado para navegadores
)

request_history = defaultdict(list)
RATE_LIMIT = 20
TIME_WINDOW = 60
_last_cleanup = 0.0

# --- CLOUDFLARE ---
# CF_ORIGIN_SECRET: segredo que o Cloudflare injeta no cabeçalho X-Origin-Secret
# (regra "Transform Rules > Modify Request Header"). Só quando ele confere é que
# confiamos no CF-Connecting-IP (senão qualquer um poderia forjar o IP).
# REQUIRE_CLOUDFLARE=1: recusa requisições que não vieram pelo Cloudflare
# (bloqueia quem acessa direto o *.onrender.com e pula o WAF).
CF_ORIGIN_SECRET = os.getenv("CF_ORIGIN_SECRET", "")
REQUIRE_CLOUDFLARE = os.getenv("REQUIRE_CLOUDFLARE", "0") == "1" and len(CF_ORIGIN_SECRET) >= 32
OPEN_PATHS = {"/health"}  # health check do Render não passa pelo Cloudflare


def came_from_cloudflare(request: Request) -> bool:
    if len(CF_ORIGIN_SECRET) < 32:
        return False
    sent = request.headers.get("x-origin-secret", "")
    return hmac.compare_digest(sent.encode(), CF_ORIGIN_SECRET.encode())


def get_client_ip(request: Request) -> str:
    if came_from_cloudflare(request):
        cf_ip = request.headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            return cf_ip[:64]
    return request.client.host if request.client else "unknown"


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    global _last_cleanup
    if REQUIRE_CLOUDFLARE and request.url.path not in OPEN_PATHS and not came_from_cloudflare(request):
        return JSONResponse(status_code=403, content={"detail": "Forbidden"})
    client_ip = get_client_ip(request)
    request.state.client_ip = client_ip
    now = time.time()

    # Limpeza periódica para o dicionário não crescer indefinidamente
    if now - _last_cleanup > TIME_WINDOW:
        for ip in list(request_history.keys()):
            if not request_history[ip] or now - request_history[ip][-1] >= TIME_WINDOW:
                del request_history[ip]
        _last_cleanup = now

    request_history[client_ip] = [t for t in request_history[client_ip] if now - t < TIME_WINDOW]
    if len(request_history[client_ip]) >= RATE_LIMIT:
        return JSONResponse(status_code=429, content={"detail": "Too many requests. Slow down."})
    request_history[client_ip].append(now)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    return response


# --- CONFIGURAÇÕES DE NEGÓCIO ---
PROFIT_MARGIN = Decimal("0.065")  # 6.5% de lucro real
MIN_LIMIT = float(os.getenv("MIN_LIMIT_USDT", "1"))       # mínimo por operação
MAX_LIMIT = float(os.getenv("MAX_LIMIT_USDT", "10000"))   # Trava de 10k USDT
PRICE_CACHE_TTL = 60        # segundos: evita estourar o limite da CoinGecko
PRICE_MAX_STALE = 600       # segundos: idade máxima de uma cotação de reserva
PRICE_MIN, PRICE_MAX = 1.0, 50.0  # sanidade: cotação USDT/BRL fora disso é rejeitada
BRL_MISMATCH_TOLERANCE = Decimal("0.01")  # 1%


def _amount_ok(v: float) -> bool:
    if v is None or not math.isfinite(v):
        return False
    if Decimal(str(v)).as_tuple().exponent < -6:  # USDT tem no máximo 6 casas
        return False
    return MIN_LIMIT <= v <= MAX_LIMIT


# Modelos para as rotas de execução
class TransactionRequest(BaseModel):
    amount: float
    pix_key: str = Field(min_length=1, max_length=140)
    # Valor informado pelo navegador. NÃO é confiável: serve só para conferência.
    brl_value: Optional[float] = None

    @field_validator("amount")
    @classmethod
    def amount_valid(cls, v):
        if not _amount_ok(v):
            raise ValueError("valor fora dos limites")
        return v

    @field_validator("brl_value")
    @classmethod
    def brl_finite(cls, v):
        if v is not None and (not math.isfinite(v) or v < 0 or v > 10_000_000):
            raise ValueError("valor BRL inválido")
        return v

    @field_validator("pix_key")
    @classmethod
    def pix_valid(cls, v):
        try:
            validate_pix_key(v)
        except InvalidPixKey as e:
            raise ValueError(str(e))
        return v


_price_cache = {"value": None, "ts": 0.0}


class PriceUnavailable(Exception):
    pass


def get_usdt_price():
    """Retorna a cotação USDT/BRL. Usa cache curto; se a CoinGecko falhar,
    usa a última cotação válida por até PRICE_MAX_STALE segundos. Nunca
    usa um preço fixo no código (um preço fixo desatualizado gera prejuízo)."""
    now = time.time()
    if _price_cache["value"] is not None and now - _price_cache["ts"] < PRICE_CACHE_TTL:
        return _price_cache["value"]
    try:
        url = "https://api.coingecko.com/api/v3/simple/price?ids=tether&vs_currencies=brl"
        response = requests.get(url, timeout=5)
        price = float(response.json()['tether']['brl'])
        if not math.isfinite(price) or not (PRICE_MIN <= price <= PRICE_MAX):
            raise ValueError(f"cotação fora da faixa esperada: {price}")
        _price_cache["value"], _price_cache["ts"] = price, now
        return price
    except Exception as e:
        logger.error(f"Erro na cotação: {safe_log(e)}")
        if _price_cache["value"] is not None and now - _price_cache["ts"] < PRICE_MAX_STALE:
            return _price_cache["value"]
        raise PriceUnavailable()


def price_unavailable_response():
    return JSONResponse(status_code=503, content={"error": "Cotação indisponível no momento. Tente novamente em instantes."})


# ROTA DE STATUS
@app.get("/check_status")
def check_status():
    try:
        price = get_usdt_price()
    except PriceUnavailable:
        price = None
    return {
        "status": "online",
        "maintenance": maintenance.enabled(),
        "current_price": price,
        "timestamp": time.time()
    }


# ROTA DE CÁLCULO BLINDADA
@app.get("/api/v1/calc_7x")
def simulate(valor: Optional[float] = None, amount: Optional[float] = None):
    final_amount = valor if valor is not None else amount

    if final_amount is None or not math.isfinite(final_amount) or final_amount <= 0:
        return JSONResponse(status_code=400, content={"error": "Valor inválido"})
    if final_amount > MAX_LIMIT:
        return JSONResponse(status_code=400, content={"error": f"Limite máximo de {MAX_LIMIT} USDT por operação."})
    if final_amount < MIN_LIMIT:
        return JSONResponse(status_code=400, content={"error": f"Valor mínimo de {MIN_LIMIT} USDT por operação."})
    if not _amount_ok(final_amount):
        return JSONResponse(status_code=400, content={"error": "Valor inválido"})

    try:
        market_price = get_usdt_price()
    except PriceUnavailable:
        return price_unavailable_response()
    price_micro, cents = sm.quote_brl(sm.usdt_to_micro(final_amount), market_price, PROFIT_MARGIN)

    return {
        "status": "success",
        "market_price": round(market_price, 2),
        "client_price": round(price_micro / 1e6, 2),
        "result": cents / 100,
        "margin": "6.5%"
    }


@app.post("/api/v1/exec_9z")
def create_transaction(data: TransactionRequest):
    if maintenance.enabled():  # nenhum pedido novo, nenhuma carteira exibida
        return maintenance.blocked_response()
    # O valor em BRL é SEMPRE calculado no servidor. O valor enviado pelo
    # navegador pode ser forjado e nunca é usado para decidir quanto pagar.
    try:
        market_price = get_usdt_price()
    except PriceUnavailable:
        return price_unavailable_response()

    pix_type, pix_key = validate_pix_key(data.pix_key)
    amount_micro = sm.usdt_to_micro(data.amount)
    price_micro, cents = sm.quote_brl(amount_micro, market_price, PROFIT_MARGIN)
    client_cents = None if data.brl_value is None else int((Decimal(str(data.brl_value)) * 100).to_integral_value())

    try:
        order, created = sm.create_order(amount_micro, pix_type, pix_key, price_micro, cents, client_cents)
    except sm.OrderError as e:
        return JSONResponse(status_code=e.status_code, content={"error": str(e)})

    if created:
        # Com banco persistente, o log mostra a chave mascarada (LGPD). Sem banco
        # persistente, o log é a única cópia que sobrevive a um reinício: mantém
        # a chave completa para o operador não perder o dado de pagamento.
        pix_log = order["pix_key_masked"] if DB_PERSISTENT else safe_log(pix_key, 80)
        logger.info(
            f"NOVO PEDIDO {order['id']}: {amount_micro / 1e6:.6f} USDT | VALOR BRL (servidor): R$ {cents / 100:.2f} "
            f"| cotação: {market_price} | PIX ({pix_type}): {pix_log}"
        )
        notify.send("🆕 Novo pedido\n" + notify.order_line(order))
        if client_cents is not None and abs(client_cents - cents) > max(1, int(cents * BRL_MISMATCH_TOLERANCE)):
            logger.warning(
                f"ALERTA PEDIDO {order['id']}: valor BRL enviado pelo navegador (R$ {client_cents / 100:.2f}) "
                f"difere do calculado no servidor (R$ {cents / 100:.2f}). NÃO pague pelo valor do navegador."
            )
    else:
        logger.info(f"PEDIDO REPETIDO {order['id']}: mesmo valor e chave PIX em aberto; reutilizado")

    resp = {
        "status": "pending",
        "order_id": order["id"],
        "amount_usdt": order["amount_usdt_micro"] / 1e6,
        "brl_value": order["brl_cents_server"] / 100,
        "message": "Pedido registrado. Aguardando depósito de USDT.",
        "wallet": "T3kS...XyZ123"
    }
    # O token de acesso do cliente só é entregue NA CRIAÇÃO. Um pedido repetido
    # não devolve o token (senão quem soubesse a chave PIX e o valor de outra
    # pessoa conseguiria acessar o pedido dela).
    if created:
        resp["order_token"] = order["order_token"]
    return resp


# --- ÁREA DO CLIENTE: confirmação de recebimento do PIX ---
class ClientActionBody(BaseModel):
    lang: str = Field(default="pt", max_length=5)


def _client_call(fn, *args):
    try:
        return fn(*args)
    except sm.OrderError as e:
        return JSONResponse(status_code=e.status_code, content={"error": str(e)})


@app.get("/api/v1/orders/{order_id}")
def client_order(order_id: str, x_order_token: Optional[str] = Header(None)):
    return _client_call(cc.client_get, order_id, x_order_token)


@app.post("/api/v1/orders/{order_id}/confirm-received")
def client_confirm(order_id: str, body: ClientActionBody, x_order_token: Optional[str] = Header(None)):
    result = _client_call(cc.confirm_received, order_id, x_order_token, body.lang)
    if isinstance(result, dict):
        logger.info(f"CLIENTE CONFIRMOU RECEBIMENTO do pedido {order_id}")
        notify.send(f"✅ Cliente confirmou que RECEBEU o PIX\nPedido {order_id}\n"
                    f"Valor: {result['amount_usdt']:.2f} USDT (R$ {result['brl_value']:.2f})")
    return result


@app.post("/api/v1/orders/{order_id}/not-received")
def client_not_received(order_id: str, body: ClientActionBody, x_order_token: Optional[str] = Header(None)):
    result = _client_call(cc.report_not_received, order_id, x_order_token, body.lang)
    if isinstance(result, dict) and not result.get("already_reported"):
        logger.warning(f"RECLAMAÇÃO: cliente informou PIX NÃO RECEBIDO no pedido {order_id}")
        notify.send(f"🚨 Cliente informou que NÃO RECEBEU o PIX\nPedido {order_id}\n"
                    f"Valor: {result['amount_usdt']:.2f} USDT (R$ {result['brl_value']:.2f})\n"
                    f"Status operacional: {result['order']['status']} | idioma: {result['lang']}")
    return result


# Painel administrativo protegido por token (ver admin.py)
from admin import router as admin_router  # noqa: E402
app.include_router(admin_router)


@app.get("/admin")
async def admin_honeypot(request: Request):
    client_ip = getattr(request.state, "client_ip", None) or get_client_ip(request)
    user_agent = safe_log(request.headers.get("user-agent", "Unknown"))
    path = safe_log(request.url.path)
    attack_logger.info("", extra={"client_ip": client_ip, "user_agent": user_agent, "path": path})
    raise HTTPException(status_code=404, detail="Page not found")


@app.get("/health")
async def health():
    return {"status": "online", "maintenance": maintenance.enabled()}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8000)))
