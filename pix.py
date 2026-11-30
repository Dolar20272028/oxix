"""Validação e mascaramento de chaves PIX.

Tipos aceitos (padrão do Banco Central):
- CPF   : 11 dígitos com dígitos verificadores válidos
- CNPJ  : 14 dígitos com dígitos verificadores válidos
- EMAIL : até 77 caracteres
- PHONE : +55 + DDD + número (10 ou 11 dígitos após o +55)
- EVP   : chave aleatória (UUID)

Ambiguidade conhecida: 11 dígitos sem "+" são tratados como CPF quando o
CPF é válido; caso contrário, como celular (DDD + 9 + 8 dígitos).
"""
import re

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,63}\.[A-Za-z]{2,24}$")
EVP_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
VALID_DDD = {
    11, 12, 13, 14, 15, 16, 17, 18, 19, 21, 22, 24, 27, 28, 31, 32, 33, 34, 35, 37, 38,
    41, 42, 43, 44, 45, 46, 47, 48, 49, 51, 53, 54, 55, 61, 62, 63, 64, 65, 66, 67, 68,
    69, 71, 73, 74, 75, 77, 79, 81, 82, 83, 84, 85, 86, 87, 88, 89, 91, 92, 93, 94, 95,
    96, 97, 98, 99,
}


class InvalidPixKey(ValueError):
    pass


def _cpf_ok(d: str) -> bool:
    if len(d) != 11 or d == d[0] * 11:
        return False
    for n in (9, 10):
        s = sum(int(d[i]) * (n + 1 - i) for i in range(n))
        if (s * 10 % 11) % 10 != int(d[n]):
            return False
    return True


def _cnpj_ok(d: str) -> bool:
    if len(d) != 14 or d == d[0] * 14:
        return False
    for n in (12, 13):
        w = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2][13 - n:]
        s = sum(int(d[i]) * w[i] for i in range(n))
        r = s % 11
        if (0 if r < 2 else 11 - r) != int(d[n]):
            return False
    return True


def _phone_ok(national: str) -> bool:
    if len(national) not in (10, 11) or int(national[:2]) not in VALID_DDD:
        return False
    if len(national) == 11 and national[2] != "9":
        return False
    return True


def validate_pix_key(raw: str):
    """Retorna (tipo, chave_normalizada) ou levanta InvalidPixKey."""
    if not isinstance(raw, str):
        raise InvalidPixKey("chave PIX inválida")
    key = raw.strip()
    if not key or len(key) > 77 or any(not ch.isprintable() for ch in key):
        raise InvalidPixKey("chave PIX inválida")

    if "@" in key:
        if EMAIL_RE.match(key) and ".." not in key:
            return "EMAIL", key.lower()
        raise InvalidPixKey("e-mail inválido")

    if EVP_RE.match(key.lower()):
        return "EVP", key.lower()

    if key.startswith("+"):
        digits = re.sub(r"[\s().\-]", "", key[1:])
        if digits.isdigit() and digits.startswith("55") and _phone_ok(digits[2:]):
            return "PHONE", "+" + digits
        raise InvalidPixKey("telefone inválido")

    if not re.fullmatch(r"[0-9\s().\-/]+", key):
        raise InvalidPixKey("chave PIX inválida")
    digits = re.sub(r"\D", "", key)
    if len(digits) == 11 and _cpf_ok(digits):
        return "CPF", digits
    if len(digits) == 14 and _cnpj_ok(digits):
        return "CNPJ", digits
    if _phone_ok(digits):
        return "PHONE", "+55" + digits
    raise InvalidPixKey("chave PIX inválida")


def mask_pix_key(kind: str, key: str) -> str:
    """Versão segura para logs/telas: nunca mostra a chave completa."""
    if kind == "CPF":
        return f"***.{key[3:6]}.***-**"
    if kind == "CNPJ":
        return f"**.{key[2:5]}.***/****-**"
    if kind == "EMAIL":
        user, _, dom = key.partition("@")
        return f"{user[:2]}***@{dom}"
    if kind == "PHONE":
        return f"{key[:5]}*****{key[-2:]}"
    if kind == "EVP":
        return f"{key[:4]}****-****-****-****-********{key[-4:]}"
    return "***"
