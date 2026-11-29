import os
import time
import math
import hmac
import uuid
import logging
from fastapi import FastAPI, Request, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
import requests
from collections import defaultdict
from typing import Optional

# --- CONFIGURAÇÃO DE LOGS ---
logging.basicConfig(level=logging.INFO)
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


app = FastAPI()


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    # Não devolve a entrada do usuário na resposta (evita refletir dados e
    # erro 500 ao tentar serializar NaN/Infinity).
    campos = sorted({str(e.get("loc", ["", "?"])[-1]) for e in exc.errors()})
    return JSONResponse(status_code=422, content={"error": "Dados inválidos", "campos": campos})

# CORS restrito às origens do site. Pode ser sobrescrito pela variável
# ALLOWED_ORIGINS (lista separada por vírgula).
DEFAULT_ORIGINS = "https://cryptopix.io,https://www.cryptopix.io,https://dolar20272028.github.io"
# (a API em api.cryptopix.io é chamada A PARTIR do site; não precisa estar aqui)
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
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
PROFIT_MARGIN = 0.065  # 6.5% de lucro real
MAX_LIMIT = 10000.0    # Trava de 10k USDT
PRICE_CACHE_TTL = 60        # segundos: evita estourar o limite da CoinGecko
PRICE_MAX_STALE = 600       # segundos: idade máxima de uma cotação de reserva
PRICE_MIN, PRICE_MAX = 1.0, 50.0  # sanidade: cotação USDT/BRL fora disso é rejeitada
BRL_MISMATCH_TOLERANCE = 0.01     # 1%


# Modelos para as rotas de execução
class TransactionRequest(BaseModel):
    amount: float = Field(gt=0, le=MAX_LIMIT)
    pix_key: str = Field(min_length=1, max_length=140)
    # Valor informado pelo navegador. NÃO é confiável: serve só para conferência.
    brl_value: Optional[float] = None

    @field_validator("amount", "brl_value")
    @classmethod
    def must_be_finite(cls, v):
        if v is not None and not math.isfinite(v):
            raise ValueError("valor deve ser um número finito")
        return v

    @field_validator("pix_key")
    @classmethod
    def clean_pix_key(cls, v):
        v = v.strip()
        if not v or any(not ch.isprintable() for ch in v):
            raise ValueError("chave PIX inválida")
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
async def check_status():
    try:
        price = get_usdt_price()
    except PriceUnavailable:
        price = None
    return {
        "status": "online",
        "current_price": price,
        "timestamp": time.time()
    }


# ROTA DE CÁLCULO BLINDADA
@app.get("/api/v1/calc_7x")
async def simulate(valor: Optional[float] = None, amount: Optional[float] = None):
    final_amount = valor if valor is not None else amount

    if final_amount is None or not math.isfinite(final_amount) or final_amount <= 0:
        return JSONResponse(status_code=400, content={"error": "Valor inválido"})

    if final_amount > MAX_LIMIT:
        return JSONResponse(status_code=400, content={"error": f"Limite máximo de {MAX_LIMIT} USDT por operação."})

    try:
        market_price = get_usdt_price()
    except PriceUnavailable:
        return price_unavailable_response()
    client_price = market_price * (1 - PROFIT_MARGIN)
    total_brl = final_amount * client_price

    return {
        "status": "success",
        "market_price": round(market_price, 2),
        "client_price": round(client_price, 2),
        "result": round(total_brl, 2),
        "margin": "6.5%"
    }


@app.post("/api/v1/exec_9z")
async def create_transaction(data: TransactionRequest):
    # O valor em BRL é SEMPRE recalculado no servidor. O valor enviado pelo
    # navegador pode ser forjado por qualquer pessoa e nunca deve ser usado
    # para decidir quanto pagar via PIX.
    try:
        market_price = get_usdt_price()
    except PriceUnavailable:
        return price_unavailable_response()
    server_brl = round(data.amount * market_price * (1 - PROFIT_MARGIN), 2)
    order_id = uuid.uuid4().hex[:12].upper()

    divergente = (
        data.brl_value is not None
        and abs(data.brl_value - server_brl) > max(0.01, server_brl * BRL_MISMATCH_TOLERANCE)
    )

    logger.info(
        f"NOVO PEDIDO {order_id}: {data.amount} USDT | VALOR BRL (servidor): R$ {server_brl} "
        f"| cotação: {market_price} | PIX: {safe_log(data.pix_key, 140)}"
    )
    if divergente:
        logger.warning(
            f"ALERTA PEDIDO {order_id}: valor BRL enviado pelo navegador (R$ {data.brl_value}) "
            f"difere do calculado no servidor (R$ {server_brl}). NÃO pague pelo valor do navegador."
        )

    return {
        "status": "pending",
        "order_id": order_id,
        "brl_value": server_brl,
        "message": "Pedido registrado. Aguardando depósito de USDT.",
        "wallet": "T3kS...XyZ123"
    }


@app.get("/admin")
async def admin_honeypot(request: Request):
    client_ip = getattr(request.state, "client_ip", None) or get_client_ip(request)
    user_agent = safe_log(request.headers.get("user-agent", "Unknown"))
    path = safe_log(request.url.path)
    attack_logger.info("", extra={"client_ip": client_ip, "user_agent": user_agent, "path": path})
    raise HTTPException(status_code=404, detail="Page not found")


@app.get("/health")
async def health():
    return {"status": "online"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8000)))
