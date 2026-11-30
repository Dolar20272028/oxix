"""Notificações para a equipe via Telegram (bot JÁ existente da CryptoPix).

Configuração (variáveis de ambiente no Render — nunca no código):
    TELEGRAM_BOT_TOKEN  token do bot (BotFather)
    TELEGRAM_CHAT_ID    chat/grupo da equipe que recebe os alertas

Sem essas variáveis, as notificações ficam DESLIGADAS (nenhum erro).
O envio é em segundo plano e nunca atrasa nem derruba a API.
As mensagens nunca contêm a chave PIX completa nem segredos.
"""
import os
import logging
import threading

import requests

logger = logging.getLogger("CryptoPix_Notify")


def enabled() -> bool:
    return bool(os.getenv("TELEGRAM_BOT_TOKEN")) and bool(os.getenv("TELEGRAM_CHAT_ID"))


def _send(text: str):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text[:3500], "disable_web_page_preview": True},
            timeout=10,
        )
        if r.status_code != 200:
            logger.error(f"Telegram respondeu HTTP {r.status_code}")
    except Exception as e:  # nunca registra o token
        logger.error(f"Falha ao enviar notificação Telegram: {type(e).__name__}")


def send(text: str, background: bool = True) -> bool:
    if not enabled():
        return False
    if background:
        threading.Thread(target=_send, args=(text,), daemon=True).start()
    else:
        _send(text)
    return True


def order_line(order: dict) -> str:
    return (f"Pedido {order['id']}\n"
            f"Valor: {order['amount_usdt_micro'] / 1e6:.2f} USDT (R$ {order['brl_cents_server'] / 100:.2f})\n"
            f"PIX: {order['pix_key_masked']}")
