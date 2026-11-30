"""Isola os testes: banco e attackers.log em pasta temporária, sem rede real."""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp(prefix="cryptopix_tests_")
os.chdir(_TMP)  # attackers.log de teste nasce aqui, nunca no projeto
os.environ["DATABASE_PATH"] = os.path.join(_TMP, "test.db")
os.environ.pop("CRYPTOPIX_SECRET_KEY", None)
os.environ.pop("ENABLE_API_DOCS", None)
sys.path.insert(0, ROOT)
