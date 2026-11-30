"""Verificação de depósitos USDT diretamente na blockchain (somente leitura).

Nada aqui movimenta fundos: apenas consulta nós públicos via JSON-RPC.

Regras de "falha fechada": qualquer dúvida => DepositRejected. Um depósito só
é aceito se TODOS os itens conferem:
  - transação existe e foi executada com sucesso;
  - o nó consultado está na rede certa (chainId), evitando testnets/nós falsos;
  - há transferência do contrato OFICIAL do USDT naquela rede;
  - o destino é a carteira da CryptoPix configurada na variável de ambiente
    (DEPOSIT_WALLET_ERC20 / DEPOSIT_WALLET_BEP20) — nunca vem do cliente;
  - número de confirmações (apenas quando exigido).

TRC20 ainda NÃO é verificado automaticamente: pedidos TRC20 não podem ser
confirmados pelo sistema até um verificador TRON ser implementado e testado.
"""
import os
import re
from dataclasses import dataclass

import requests

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

NETWORKS = {
    "ERC20": {
        "rpc_env": "ETH_RPC_URL",
        "rpc_default": "https://ethereum-rpc.publicnode.com",
        "chain_id": 1,
        "token": "0xdac17f958d2ee523a2206206994597c13d831ec7",  # Tether USD (oficial)
        "decimals": 6,
        "min_confirmations": 12,
        "wallet_env": "DEPOSIT_WALLET_ERC20",
    },
    "BEP20": {
        "rpc_env": "BSC_RPC_URL",
        "rpc_default": "https://bsc-rpc.publicnode.com",
        "chain_id": 56,
        "token": "0x55d398326f99059ff775485246999027b3197955",  # Binance-Peg BSC-USD (oficial)
        "decimals": 18,
        "min_confirmations": 15,
        "wallet_env": "DEPOSIT_WALLET_BEP20",
    },
}
SUPPORTED_NETWORKS = set(NETWORKS) | {"TRC20"}

EVM_TXID_RE = re.compile(r"^0x[0-9a-f]{64}$")
TRON_TXID_RE = re.compile(r"^[0-9a-f]{64}$")
EVM_ADDR_RE = re.compile(r"^0x[0-9a-f]{40}$")


class DepositRejected(Exception):
    pass


@dataclass
class DepositInfo:
    network: str
    txid: str
    from_address: str
    to_address: str
    amount_micro: int
    block_number: int
    block_time: int
    confirmations: int


def normalize_txid(network: str, txid: str) -> str:
    t = (txid or "").strip().lower()
    if network in NETWORKS:
        if not EVM_TXID_RE.match(t):
            raise DepositRejected("TXID inválido para rede EVM (esperado 0x + 64 hex)")
        return t
    if network == "TRC20":
        t = t[2:] if t.startswith("0x") else t
        if not TRON_TXID_RE.match(t):
            raise DepositRejected("TXID inválido para TRC20 (esperado 64 hex)")
        return t
    raise DepositRejected("rede não suportada")


def min_confirmations(network: str) -> int:
    cfg = NETWORKS.get(network)
    if not cfg:
        raise DepositRejected("rede não suportada")
    return int(os.getenv(f"MIN_CONFIRMATIONS_{network}", cfg["min_confirmations"]))


def deposit_wallet(network: str) -> str:
    cfg = NETWORKS[network]
    w = os.getenv(cfg["wallet_env"], "").strip().lower()
    if not EVM_ADDR_RE.match(w):
        raise DepositRejected(f"carteira de depósito {network} não configurada ({cfg['wallet_env']})")
    return w


def _rpc(network: str, method: str, params: list):
    cfg = NETWORKS[network]
    url = os.getenv(cfg["rpc_env"], cfg["rpc_default"])
    r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=15)
    data = r.json()
    if "error" in data:
        raise DepositRejected(f"erro do nó RPC: {str(data['error'])[:120]}")
    return data.get("result")


def verify_deposit(network: str, txid: str) -> DepositInfo:
    if network == "TRC20":
        raise DepositRejected("verificação automática TRC20 ainda não implementada; confirmação bloqueada")
    if network not in NETWORKS:
        raise DepositRejected("rede não suportada")
    cfg = NETWORKS[network]
    txid = normalize_txid(network, txid)
    wallet = deposit_wallet(network)

    try:
        chain_id = int(_rpc(network, "eth_chainId", []), 16)
        if chain_id != cfg["chain_id"]:
            raise DepositRejected(f"nó RPC na rede errada (chainId {chain_id})")
        receipt = _rpc(network, "eth_getTransactionReceipt", [txid])
        if not receipt:
            raise DepositRejected("transação não encontrada ou ainda não minerada")
        if receipt.get("status") != "0x1":
            raise DepositRejected("transação falhou na blockchain")
        block_number = int(receipt["blockNumber"], 16)
        block = _rpc(network, "eth_getBlockByNumber", [receipt["blockNumber"], False])
        head = int(_rpc(network, "eth_blockNumber", []), 16)
    except DepositRejected:
        raise
    except Exception as e:
        raise DepositRejected(f"falha ao consultar a blockchain: {type(e).__name__}")

    total_raw, senders = 0, set()
    for lg in receipt.get("logs") or []:
        topics = [t.lower() for t in lg.get("topics") or []]
        if (
            (lg.get("address") or "").lower() == cfg["token"]
            and len(topics) == 3
            and topics[0] == TRANSFER_TOPIC
            and "0x" + topics[2][-40:] == wallet
        ):
            total_raw += int(lg.get("data") or "0x0", 16)
            senders.add("0x" + topics[1][-40:])

    if total_raw <= 0:
        raise DepositRejected("nenhuma transferência de USDT oficial para a carteira da CryptoPix nesta transação")
    if len(senders) != 1:
        raise DepositRejected("transação com múltiplos remetentes; exige análise manual")
    scale = 10 ** (cfg["decimals"] - 6)
    if total_raw % scale:
        raise DepositRejected("valor com precisão acima de 6 casas; exige análise manual")

    return DepositInfo(
        network=network,
        txid=txid,
        from_address=senders.pop(),
        to_address=wallet,
        amount_micro=total_raw // scale,
        block_number=block_number,
        block_time=int(block["timestamp"], 16),
        confirmations=max(0, head - block_number + 1),
    )
