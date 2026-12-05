"""Тесты авторизации (mcp_server/auth.py) и отказа старта при небезопасной конфигурации.

Запуск из python-services: python -m unittest tests.test_auth
"""
import os
import subprocess
import sys
import unittest

PYTHON_SERVICES = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PYTHON_SERVICES)

try:
    from common import auth
    import mcp_server.main  # noqa: F401  (проверка, что модуль импортируется в тестовом окружении)
except ImportError:  # нет зависимостей mcp_server
    auth = None


@unittest.skipIf(auth is None, "зависимости mcp_server не установлены")
class LoadAuthConfigTest(unittest.TestCase):
    def test_default_is_none_on_localhost(self):
        cfg = auth.load_auth_config({})
        self.assertEqual(cfg.mode, "none")
        self.assertFalse(cfg.enabled)

    def test_wildcard_bind_with_none_refuses_to_start(self):
        for bind in ("0.0.0.0", "::", "[::]"):
            with self.assertRaises(auth.AuthConfigError) as ctx:
                auth.load_auth_config({"AUTH_MODE": "none", "BIND_ADDRESS": bind})
            self.assertIn("AUTH_MODE", str(ctx.exception))

    def test_wildcard_bind_without_auth_mode_refuses_to_start(self):
        with self.assertRaises(auth.AuthConfigError):
            auth.load_auth_config({"BIND_ADDRESS": "0.0.0.0"})

    def test_wildcard_bind_with_token_ok(self):
        cfg = auth.load_auth_config({"AUTH_MODE": "token", "BIND_ADDRESS": "0.0.0.0", "ACCESS_TOKENS": "a:t1"})
        self.assertTrue(cfg.enabled)

    def test_token_mode_requires_tokens(self):
        with self.assertRaises(auth.AuthConfigError):
            auth.load_auth_config({"AUTH_MODE": "token"})

    def test_unknown_mode(self):
        with self.assertRaises(auth.AuthConfigError):
            auth.load_auth_config({"AUTH_MODE": "oauth"})

    def test_authenticate_returns_name_and_rejects_others(self):
        cfg = auth.load_auth_config({"AUTH_MODE": "token", "ACCESS_TOKENS": "ivanov:aaa, petrov:bbb"})
        self.assertEqual(cfg.authenticate("aaa"), "ivanov")
        self.assertEqual(cfg.authenticate("bbb"), "petrov")
        self.assertIsNone(cfg.authenticate("ccc"))
        self.assertIsNone(cfg.authenticate(""))

    def test_tokens_are_not_stored_in_plain_text(self):
        cfg = auth.load_auth_config({"AUTH_MODE": "token", "ACCESS_TOKENS": "ivanov:secret-value"})
        self.assertNotIn(b"secret-value", b"".join(cfg.token_hashes.values()))

    def test_token_may_contain_colon(self):
        cfg = auth.load_auth_config({"AUTH_MODE": "token", "ACCESS_TOKENS": "ivanov:a:b"})
        self.assertEqual(cfg.authenticate("a:b"), "ivanov")

    def test_malformed_access_tokens(self):
        for raw in ("ivanov", ":token", "ivanov:", "a:1,a:2", "a:same,b:same"):
            with self.assertRaises(auth.AuthConfigError, msg=raw):
                auth.parse_access_tokens(raw)

    def test_docs_example_tokens_refuse_to_start(self):
        for example in auth.DOCS_EXAMPLE_TOKENS:
            with self.assertRaises(auth.AuthConfigError, msg=example) as ctx:
                auth.load_auth_config({"AUTH_MODE": "token", "ACCESS_TOKENS": f"ivanov:{example}"})
            self.assertIn("ivanov", str(ctx.exception))
            self.assertIn("openssl rand -hex 32", str(ctx.exception))
            self.assertNotIn(example, str(ctx.exception))

    def test_docs_example_token_among_valid_ones_is_found(self):
        with self.assertRaises(auth.AuthConfigError) as ctx:
            auth.load_auth_config({"AUTH_MODE": "token", "ACCESS_TOKENS": "ivanov:aaa, petrov:ВАШ_ТОКЕН_2"})
        self.assertIn("petrov", str(ctx.exception))
        self.assertNotIn("ivanov", str(ctx.exception))

    def test_docs_example_token_allowed_without_token_mode(self):
        cfg = auth.load_auth_config({"AUTH_MODE": "none", "ACCESS_TOKENS": "ivanov:ВАШ_ТОКЕН_1"})
        self.assertFalse(cfg.enabled)


@unittest.skipIf(auth is None, "зависимости mcp_server не установлены")
class StartupRefusalTest(unittest.TestCase):
    """Реальный импорт сервиса в отдельном процессе: при 0.0.0.0 + none он падает до открытия порта."""

    def _import_main(self, **env):
        full_env = {k: v for k, v in os.environ.items() if k not in ("AUTH_MODE", "BIND_ADDRESS", "ACCESS_TOKENS")}
        full_env.update(env)
        return subprocess.run(
            [sys.executable, "-c", "import mcp_server.main"],
            cwd=PYTHON_SERVICES, env=full_env, capture_output=True, text=True, timeout=60,
        )

    def test_main_refuses_wildcard_bind_without_auth(self):
        proc = self._import_main(BIND_ADDRESS="0.0.0.0", AUTH_MODE="none")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("AUTH_MODE=none", proc.stderr)

    def test_main_starts_with_wildcard_bind_and_token(self):
        proc = self._import_main(BIND_ADDRESS="0.0.0.0", AUTH_MODE="token", ACCESS_TOKENS="a:t1")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_main_refuses_docs_example_token(self):
        proc = self._import_main(AUTH_MODE="token", ACCESS_TOKENS="ivanov:ВАШ_ТОКЕН_1")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("взят из примера в README", proc.stderr)
        self.assertNotIn("ВАШ_ТОКЕН_1", proc.stderr)


if __name__ == "__main__":
    unittest.main()
