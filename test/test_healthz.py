import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import cps
if not cps.cli_param.gd_path:
    cps.cli_param.gd_path = "/tmp/test_gd.db"

from flask import Flask, json
from cps.web import web


class TestHealthzEndpoint(unittest.TestCase):

    def setUp(self):
        self.app = Flask(__name__)
        self.app.config["SECRET_KEY"] = "test-healthz-secret"
        self.app.register_blueprint(web)
        self.client = self.app.test_client()

    def test_healthz_returns_200_and_json(self):
        response = self.client.get('/healthz')
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertEqual(data.get("status"), "healthy")
        self.assertEqual(data.get("service"), "calibre-web")

    def test_healthz_unconfigured_db_not_redirected(self):
        from cps.admin import before_request
        from flask import request as flask_request

        mock_attrs = {
            'db_configured': False,
            'config_public_reg': False,
            'config_anonbrowse': False,
            'config_uploading': False,
            'config_theme': 0,
            'config_authors_max': 10,
        }
        with self.app.test_request_context('/healthz'):
            self.assertEqual(flask_request.endpoint, 'web.healthz')
            with patch.multiple(cps.config, **mock_attrs, create=True):
                result = before_request()
                self.assertIsNone(result, "/healthz must not be redirected when DB is unconfigured")


class TestEnvironmentNamespaceResolution(unittest.TestCase):

    def setUp(self):
        from cps.config_sql import ConfigSQL
        self.config = ConfigSQL()

    def test_port_precedence(self):
        with patch.dict(os.environ, {"CALIBRE_PORT": "9001", "PORT": "9002"}):
            self.assertEqual(self.config.get_config_port(), 9001)

        with patch.dict(os.environ, {"PORT": "9002"}, clear=True):
            self.assertEqual(self.config.get_config_port(), 9002)

        with patch.dict(os.environ, {"CALIBRE_WEB_PORT": "9003"}, clear=True):
            self.assertEqual(self.config.get_config_port(), 9003)

    def test_backbone_env_precedence(self):
        self.assertFalse(hasattr(self.config, "get_backbone_jwt_secret"))

        with patch.dict(os.environ, {
            "CALIBRE_BACKBONE_ENABLED": "true",
            "CALIBRE_BACKBONE_URL": "http://calibre-auth:8080",
            "CALIBRE_BACKBONE_INTERNAL_URL": "http://internal-auth:8080",
            "CALIBRE_BACKBONE_JWKS_URL": "http://backend:8080/.well-known/jwks.json",
            "CALIBRE_BACKBONE_JWT_ISSUER": "https://auth.thehashcode.org",
            "CALIBRE_BACKBONE_JWT_AUDIENCE": "calibre-web",
            "CALIBRE_BACKBONE_AUTO_REGISTER": "true"
        }, clear=True):
            self.assertTrue(self.config.is_backbone_enabled())
            self.assertEqual(self.config.get_backbone_url(), "http://calibre-auth:8080")
            self.assertEqual(self.config.get_backbone_internal_url(), "http://internal-auth:8080")
            self.assertEqual(self.config.get_backbone_jwks_url(), "http://backend:8080/.well-known/jwks.json")
            self.assertEqual(self.config.get_backbone_jwt_issuer(), "https://auth.thehashcode.org")
            self.assertEqual(self.config.get_backbone_jwt_audience(), "calibre-web")
            self.assertTrue(self.config.is_backbone_auto_register())

        # Fallback: derive JWKS URL from BACKBONE_INTERNAL_URL and use defaults for issuer/audience
        with patch.dict(os.environ, {
            "BACKBONE_ENABLED": "true",
            "BACKBONE_URL": "http://generic-auth:8080",
            "BACKBONE_INTERNAL_URL": "http://generic-internal:8080",
            "BACKBONE_AUTO_REGISTER": "false"
        }, clear=True):
            self.assertTrue(self.config.is_backbone_enabled())
            self.assertEqual(self.config.get_backbone_url(), "http://generic-auth:8080")
            self.assertEqual(self.config.get_backbone_internal_url(), "http://generic-internal:8080")
            self.assertEqual(self.config.get_backbone_jwks_url(), "http://generic-internal:8080/.well-known/jwks.json")
            self.assertEqual(self.config.get_backbone_jwt_issuer(), "https://auth.thehashcode.org")
            self.assertEqual(self.config.get_backbone_jwt_audience(), "calibre-web")
            self.assertFalse(self.config.is_backbone_auto_register())

    def test_backbone_auto_register_db_precedence(self):
        # Loaded app.db setting must override stale env var
        with patch.dict(os.environ, {"CALIBRE_BACKBONE_AUTO_REGISTER": "false"}, clear=True):
            self.config.config_backbone_auto_register = True
            self.assertTrue(self.config.is_backbone_auto_register())

        with patch.dict(os.environ, {"CALIBRE_BACKBONE_AUTO_REGISTER": "true"}, clear=True):
            self.config.config_backbone_auto_register = False
            self.assertFalse(self.config.is_backbone_auto_register())

        # Empty env var with unloaded DB config defaults to True
        from cps.config_sql import ConfigSQL
        fresh = ConfigSQL()
        with patch.dict(os.environ, {"CALIBRE_BACKBONE_AUTO_REGISTER": "  "}, clear=True):
            self.assertTrue(fresh.is_backbone_auto_register())


class TestPersistentLibraryRelocation(unittest.TestCase):

    def setUp(self):
        import shutil
        import tempfile
        self.shutil = shutil
        self.tmp = tempfile.mkdtemp(prefix="cw_persist_")
        self.app_dir = os.path.join(self.tmp, "app")
        self.app_lib = os.path.join(self.app_dir, "library")
        self.books_dir = os.path.join(self.tmp, "books")
        self.config_dir = os.path.join(self.tmp, "config")
        os.makedirs(self.app_lib, exist_ok=True)
        os.makedirs(self.books_dir, exist_ok=True)
        os.makedirs(self.config_dir, exist_ok=True)
        self.seed_db = os.path.join(self.app_lib, "metadata.db")
        with open(self.seed_db, "wb") as handle:
            handle.write(b"SEED_METADATA_DB")

    def tearDown(self):
        self.shutil.rmtree(self.tmp, ignore_errors=True)

    def test_relocates_ephemeral_app_library_to_mounted_books_and_seeds_db(self):
        from cps.config_sql import _Settings, ensure_persistent_calibre_dir
        settings = _Settings()
        settings.config_calibre_dir = self.app_lib
        mounts = {"/", self.books_dir, self.config_dir}
        with patch.dict(os.environ, {}, clear=True):
            changed = ensure_persistent_calibre_dir(
                settings,
                mountpoints=mounts,
                books_dir=self.books_dir,
                config_dir=self.config_dir,
                base_dir=self.app_dir,
                seed_db_path=self.seed_db,
            )
        self.assertTrue(changed)
        self.assertEqual(settings.config_calibre_dir, self.books_dir)
        self.assertTrue(os.path.isfile(os.path.join(self.books_dir, "metadata.db")))

    def test_preserves_existing_metadata_db_on_mounted_books(self):
        from cps.config_sql import _Settings, ensure_persistent_calibre_dir
        existing_db = os.path.join(self.books_dir, "metadata.db")
        with open(existing_db, "wb") as handle:
            handle.write(b"EXISTING_LIBRARY_WITH_BOOKS")
        settings = _Settings()
        settings.config_calibre_dir = self.app_lib
        mounts = {"/", self.books_dir, self.config_dir}
        with patch.dict(os.environ, {}, clear=True):
            changed = ensure_persistent_calibre_dir(
                settings,
                mountpoints=mounts,
                books_dir=self.books_dir,
                config_dir=self.config_dir,
                base_dir=self.app_dir,
                seed_db_path=self.seed_db,
            )
        self.assertTrue(changed)
        self.assertEqual(settings.config_calibre_dir, self.books_dir)
        with open(existing_db, "rb") as handle:
            self.assertEqual(handle.read(), b"EXISTING_LIBRARY_WITH_BOOKS")

    def test_falls_back_to_mounted_config_library_when_books_is_unmounted(self):
        from cps.config_sql import _Settings, ensure_persistent_calibre_dir
        settings = _Settings()
        settings.config_calibre_dir = self.app_lib
        # Only /config is mounted; /books sits on the same ephemeral root as /app
        mounts = {"/", self.config_dir}
        with patch.dict(os.environ, {}, clear=True):
            changed = ensure_persistent_calibre_dir(
                settings,
                mountpoints=mounts,
                books_dir=self.books_dir,
                config_dir=self.config_dir,
                base_dir=self.app_dir,
                seed_db_path=self.seed_db,
            )
        expected = os.path.join(self.config_dir, "library")
        self.assertTrue(changed)
        self.assertEqual(settings.config_calibre_dir, expected)
        self.assertTrue(os.path.isfile(os.path.join(expected, "metadata.db")))

    def test_noop_outside_mounted_container_or_when_already_persistent(self):
        from cps.config_sql import _Settings, ensure_persistent_calibre_dir
        # 1. Local dev / bare metal: everything shares one mountpoint -> untouched
        settings = _Settings()
        settings.config_calibre_dir = self.app_lib
        with patch.dict(os.environ, {}, clear=True):
            changed = ensure_persistent_calibre_dir(
                settings,
                mountpoints={"/"},
                books_dir=self.books_dir,
                config_dir=self.config_dir,
                base_dir=self.app_dir,
                seed_db_path=self.seed_db,
            )
        self.assertFalse(changed)
        self.assertEqual(settings.config_calibre_dir, self.app_lib)

        # 2. Already on a custom mounted volume -> untouched
        nas_dir = os.path.join(self.tmp, "nas_books")
        os.makedirs(nas_dir, exist_ok=True)
        with open(os.path.join(nas_dir, "metadata.db"), "wb") as handle:
            handle.write(b"NAS_DB")
        settings.config_calibre_dir = nas_dir
        with patch.dict(os.environ, {}, clear=True):
            changed2 = ensure_persistent_calibre_dir(
                settings,
                mountpoints={"/", self.books_dir, self.config_dir, nas_dir},
                books_dir=self.books_dir,
                config_dir=self.config_dir,
                base_dir=self.app_dir,
                seed_db_path=self.seed_db,
            )
        self.assertFalse(changed2)
        self.assertEqual(settings.config_calibre_dir, nas_dir)


if __name__ == '__main__':
    unittest.main()
