"""Modo manutenção da CryptoPix.

Liga/desliga SOMENTE pela variável de ambiente no Render (sem novo deploy):
    MAINTENANCE_MODE=1   -> manutenção ativa
    (apagar ou =0)       -> operação normal

Enquanto ativo:
  - BLOQUEIA criação de novos pedidos (/api/v1/exec_9z) — nenhuma carteira
    de depósito é exibida ao cliente;
  - BLOQUEIA registro de novos depósitos pelo admin;
  - NÃO apaga nem altera nada: pedidos existentes, dados de clientes,
    acompanhamento (pedido.html), confirmação do cliente e o painel admin
    continuam funcionando normalmente.
"""
import os

from fastapi.responses import JSONResponse

TITLE = "🔧 CRYPTOPIX EM MANUTENÇÃO"
MESSAGE = ("Estamos realizando uma manutenção programada para melhorias e atualizações de segurança. "
           "Nossa plataforma ficará temporariamente indisponível. "
           "Previsão de retorno: em até 1 hora. "
           "Agradecemos a compreensão. Em breve estaremos de volta!")


def enabled() -> bool:
    return os.getenv("MAINTENANCE_MODE", "").strip().lower() in {"1", "true", "on", "sim"}


def blocked_response() -> JSONResponse:
    return JSONResponse(status_code=503, headers={"Retry-After": "3600"},
                        content={"maintenance": True, "error": f"{TITLE}\n\n{MESSAGE}"})
