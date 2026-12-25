import json
import time
import unittest
from unittest.mock import patch, MagicMock
from urllib.parse import urlparse, parse_qs

import jwt
from jwt import PyJWKClient
from jwt.algorithms import RSAAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from cps.backbone_auth import (  # noqa: E402
    DEFAULT_JWT_AUDIENCE,
    DEFAULT_JWT_ISSUER,
    REQUIRED_GUILD_ROLE,
    clear_jwk_client_cache,
    encode_base64url,
    verify_backbone_jwt,
    exchange_code_for_jwt,
)


def generate_rsa_keypair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private_key, private_key.public_key()


def public_key_to_jwk(public_key, kid: str) -> dict:
    jwk = json.loads(RSAAlgorithm.to_jwk(public_key))
    jwk["use"] = "sig"
    jwk["alg"] = "RS256"
    jwk["kid"] = kid
    return jwk


def make_in_memory_jwk_client(jwks_dict: dict) -> PyJWKClient:
    client = PyJWKClient("http://backend:8080/.well-known/jwks.json", cache_jwk_set=True, lifespan=300)
    client.fetch_data = MagicMock(return_value=jwks_dict)
    return client


def create_rs256_jwt(private_key, payload_data: dict, kid: str = "test-kid-1") -> str:
    headers = {"kid": kid} if kid is not None else {}
    return jwt.encode(payload_data, private_key, algorithm="RS256", headers=headers)


class TestBackboneJwtVerification(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.private_key, cls.public_key = generate_rsa_keypair()
        cls.rotated_private_key, cls.rotated_public_key = generate_rsa_keypair()
        cls.foreign_private_key, cls.foreign_public_key = generate_rsa_keypair()

    def setUp(self):
        clear_jwk_client_cache()
        self.kid = "test-kid-1"
        self.rotated_kid = "test-kid-2"
        self.jwks_url = "http://backend:8080/.well-known/jwks.json"
        self.jwks = {
            "keys": [
                public_key_to_jwk(self.public_key, self.kid),
                public_key_to_jwk(self.rotated_public_key, self.rotated_kid),
            ]
        }
        self.jwk_client = make_in_memory_jwk_client(self.jwks)
        self.user_uuid = "e8913926-2819-4a92-9694-54129df27e28"
        self.discord_id = "987654321012345678"
        self.guild_id = "111222333444555666"
        self.username = "test_discord_user"

    def _valid_payload(self, **overrides):
        now = int(time.time())
        payload = {
            "iss": DEFAULT_JWT_ISSUER,
            "aud": DEFAULT_JWT_AUDIENCE,
            "sub": self.user_uuid,
            "discordId": self.discord_id,
            "username": self.username,
            "guildId": self.guild_id,
            "guildMember": True,
            "roles": [REQUIRED_GUILD_ROLE],
            "iat": now,
            "exp": now + 3600,
        }
        payload.update(overrides)
        return payload

    def test_valid_rs256_jwt_verification(self):
        token = create_rs256_jwt(self.private_key, self._valid_payload(), kid=self.kid)

        valid, claims, error = verify_backbone_jwt(
            token,
            jwks_url=self.jwks_url,
            issuer=DEFAULT_JWT_ISSUER,
            audience=DEFAULT_JWT_AUDIENCE,
            expected_guild_id=self.guild_id,
            jwk_client=self.jwk_client,
        )
        self.assertTrue(valid, f"Verification failed with error: {error}")
        self.assertIsNone(error)
        self.assertIsNotNone(claims)
        self.assertEqual(claims["sub"], self.user_uuid)
        self.assertEqual(claims["discordId"], self.discord_id)
        self.assertEqual(claims["username"], self.username)
        self.assertEqual(claims["aud"], DEFAULT_JWT_AUDIENCE)
        self.assertEqual(claims["iss"], DEFAULT_JWT_ISSUER)

    def test_rotated_key_in_jwks_is_accepted(self):
        token = create_rs256_jwt(self.rotated_private_key, self._valid_payload(), kid=self.rotated_kid)

        valid, claims, error = verify_backbone_jwt(
            token,
            jwks_url=self.jwks_url,
            jwk_client=self.jwk_client,
        )
        self.assertTrue(valid, f"Rotated key verification failed: {error}")
        self.assertEqual(claims["sub"], self.user_uuid)

    def test_invalid_signature_rejected(self):
        # Signed with foreign RSA private key but claiming known kid
        token = create_rs256_jwt(self.foreign_private_key, self._valid_payload(), kid=self.kid)

        valid, claims, error = verify_backbone_jwt(token, jwk_client=self.jwk_client)
        self.assertFalse(valid)
        self.assertIsNone(claims)
        self.assertIn("Invalid JWT signature", error)

    def test_unknown_kid_rejected(self):
        token = create_rs256_jwt(self.private_key, self._valid_payload(), kid="unknown-kid")

        valid, claims, error = verify_backbone_jwt(token, jwk_client=self.jwk_client)
        self.assertFalse(valid)
        self.assertIsNone(claims)
        self.assertIn("signing key", error)

    def test_missing_kid_rejected(self):
        token = create_rs256_jwt(self.private_key, self._valid_payload(), kid=None)

        valid, claims, error = verify_backbone_jwt(token, jwk_client=self.jwk_client)
        self.assertFalse(valid)
        self.assertIn("kid", error)

    def test_wrong_issuer_rejected(self):
        token = create_rs256_jwt(
            self.private_key,
            self._valid_payload(iss="https://evil.example.org"),
            kid=self.kid,
        )

        valid, claims, error = verify_backbone_jwt(token, jwk_client=self.jwk_client)
        self.assertFalse(valid)
        self.assertIn("issuer", error)

    def test_wrong_audience_rejected(self):
        for other_aud in ("thc-anime", "back-bone"):
            token = create_rs256_jwt(
                self.private_key,
                self._valid_payload(aud=other_aud),
                kid=self.kid,
            )
            valid, claims, error = verify_backbone_jwt(token, jwk_client=self.jwk_client)
            self.assertFalse(valid, f"Token with aud={other_aud} must be rejected")
            self.assertIn("audience", error)

    def test_expired_jwt_rejected(self):
        now = int(time.time())
        token = create_rs256_jwt(
            self.private_key,
            self._valid_payload(iat=now - 7200, exp=now - 3600),
            kid=self.kid,
        )

        valid, claims, error = verify_backbone_jwt(token, jwk_client=self.jwk_client)
        self.assertFalse(valid)
        self.assertIsNone(claims)
        self.assertIn("expired", error)

    def test_missing_exp_rejected(self):
        payload = self._valid_payload()
        del payload["exp"]
        token = create_rs256_jwt(self.private_key, payload, kid=self.kid)

        valid, claims, error = verify_backbone_jwt(token, jwk_client=self.jwk_client)
        self.assertFalse(valid)
        self.assertIn("exp", error)

    def test_malformed_token_rejected(self):
        valid, claims, error = verify_backbone_jwt("not-a-token", jwk_client=self.jwk_client)
        self.assertFalse(valid)
        self.assertIn("Invalid JWT header", error)

        valid, claims, error = verify_backbone_jwt("", jwk_client=self.jwk_client)
        self.assertFalse(valid)

    def test_hs256_algorithm_confusion_rejected(self):
        # Craft raw HS256 token signed with public key PEM bytes
        pub_pem = self.public_key.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        header_b64 = encode_base64url(json.dumps({"alg": "HS256", "typ": "JWT", "kid": self.kid}).encode())
        payload_b64 = encode_base64url(json.dumps(self._valid_payload()).encode())
        import hashlib, hmac as std_hmac
        sig = std_hmac.new(pub_pem, f"{header_b64}.{payload_b64}".encode(), hashlib.sha256).digest()
        forged = f"{header_b64}.{payload_b64}.{encode_base64url(sig)}"

        valid, claims, error = verify_backbone_jwt(forged, jwk_client=self.jwk_client)
        self.assertFalse(valid)
        self.assertIn("Unsupported JWT algorithm: HS256", error)

    def test_alg_none_rejected(self):
        header_b64 = encode_base64url(json.dumps({"alg": "none", "typ": "JWT", "kid": self.kid}).encode())
        payload_b64 = encode_base64url(json.dumps(self._valid_payload()).encode())
        token = f"{header_b64}.{payload_b64}."

        valid, claims, error = verify_backbone_jwt(token, jwk_client=self.jwk_client)
        self.assertFalse(valid)
        self.assertIn("Unsupported JWT algorithm", error)

    def test_missing_sub_rejected(self):
        payload = self._valid_payload()
        del payload["sub"]
        token = create_rs256_jwt(self.private_key, payload, kid=self.kid)

        valid, claims, error = verify_backbone_jwt(token, jwk_client=self.jwk_client)
        self.assertFalse(valid)
        self.assertIn("sub", error)

    def test_non_guild_member_or_local_user_rejected(self):
        local_token = create_rs256_jwt(
            self.private_key,
            self._valid_payload(guildMember=False, roles=["ROLE_LOCAL_USER"], discordId=None),
            kid=self.kid,
        )
        valid, claims, error = verify_backbone_jwt(local_token, jwk_client=self.jwk_client)
        self.assertFalse(valid)
        self.assertIn("guildMember", error)

        # Truthy string "true" must not bypass strict boolean check
        str_bool_token = create_rs256_jwt(
            self.private_key,
            self._valid_payload(guildMember="true"),
            kid=self.kid,
        )
        valid, claims, error = verify_backbone_jwt(str_bool_token, jwk_client=self.jwk_client)
        self.assertFalse(valid)
        self.assertIn("guildMember", error)

    def test_missing_thc_member_role_rejected(self):
        token = create_rs256_jwt(
            self.private_key,
            self._valid_payload(roles=["ROLE_LOCAL_USER"]),
            kid=self.kid,
        )
        valid, claims, error = verify_backbone_jwt(token, jwk_client=self.jwk_client)
        self.assertFalse(valid)
        self.assertIn(REQUIRED_GUILD_ROLE, error)

    def test_guild_id_mismatch_rejected_when_configured(self):
        token = create_rs256_jwt(
            self.private_key,
            self._valid_payload(guildId="999999999"),
            kid=self.kid,
        )
        valid, claims, error = verify_backbone_jwt(
            token,
            expected_guild_id=self.guild_id,
            jwk_client=self.jwk_client,
        )
        self.assertFalse(valid)
        self.assertIn("guildId", error)

    def test_missing_jwks_url_fails_closed(self):
        token = create_rs256_jwt(self.private_key, self._valid_payload(), kid=self.kid)
        valid, claims, error = verify_backbone_jwt(token, jwks_url="")
        self.assertFalse(valid)
        self.assertIn("JWKS URL", error)


class TestBackboneTokenExchange(unittest.TestCase):

    @patch("requests.post")
    def test_successful_token_exchange(self, mock_post):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"token": "jwt.sample.token"}
        mock_post.return_value = mock_response

        token, error = exchange_code_for_jwt("http://localhost:8080", "valid_code_123")
        self.assertEqual(token, "jwt.sample.token")
        self.assertIsNone(error)
        mock_post.assert_called_once_with(
            "http://localhost:8080/auth/token",
            params={"code": "valid_code_123"},
            timeout=(5.0, 10.0),
        )

    @patch("requests.post")
    def test_expired_code_exchange(self, mock_post):
        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.json.return_value = {"error": "Invalid or expired code"}
        mock_post.return_value = mock_response

        token, error = exchange_code_for_jwt("http://localhost:8080", "expired_code_999")
        self.assertIsNone(token)
        self.assertEqual(error, "Invalid or expired code")

    @patch("requests.post")
    def test_network_failure_exchange(self, mock_post):
        import requests
        mock_post.side_effect = requests.exceptions.ConnectionError("Connection refused")

        token, error = exchange_code_for_jwt("http://localhost:8080", "code_abc")
        self.assertIsNone(token)
        self.assertIn("Network error connecting to Backbone", error)


class TestBackboneAuthRoutes(unittest.TestCase):

    def setUp(self):
        from flask import Flask
        from flask_babel import Babel
        from cps.cw_login import LoginManager
        from cps.backbone_auth import backbone_auth
        self.app = Flask(__name__)
        self.app.config["SECRET_KEY"] = "unit-test-secret"
        self.babel = Babel(self.app)
        self.login_manager = LoginManager()
        self.login_manager.init_app(self.app)

        @self.login_manager.user_loader
        def load_user(user_id, random=None, session_key=None):
            return None

        import cps
        cps.config.config_allow_reverse_proxy_header_login = False
        self.app.register_blueprint(backbone_auth)

        # Register dummy web endpoints to satisfy redirects
        from flask import Blueprint
        web_bp = Blueprint('web', __name__)

        @web_bp.route('/login')
        def login():
            return "login_page"

        @web_bp.route('/')
        def index():
            return "index_page"

        @web_bp.route('/me')
        def profile():
            return "profile_page"

        self.app.register_blueprint(web_bp)

        self.client = self.app.test_client()

    @patch("cps.config.is_backbone_enabled", return_value=False)
    def test_login_disabled_redirects_to_login(self, mock_enabled):
        response = self.client.get('/login/thc')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login', response.headers['Location'])

    @patch("cps.config.get_backbone_url", return_value="http://localhost:8080")
    @patch("cps.config.is_backbone_enabled", return_value=True)
    def test_login_enabled_redirects_to_backbone(self, mock_enabled, mock_url):
        with self.client as client:
            response = client.get('/login/thc?next=%2Fcatalog')
            self.assertEqual(response.status_code, 302)

            # Verify session was populated
            from flask import session
            self.assertIn('thc_backbone_state', session)
            state = session['thc_backbone_state']
            self.assertEqual(session.get('thc_backbone_next'), '/catalog')

            # Verify redirect location and query parameters
            parsed = urlparse(response.headers['Location'])
            base_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
            self.assertEqual(base_url, 'http://localhost:8080/oauth2/authorization/discord')

            params = parse_qs(parsed.query)
            self.assertEqual(params.get('client_id'), ['calibre-web'])
            self.assertEqual(params.get('redirect_uri'), ['http://localhost/auth/callback'])
            self.assertEqual(params.get('state'), [state])

    @patch("cps.config.get_backbone_url", return_value="https://auth.thehashcode.org")
    @patch("cps.config.is_backbone_enabled", return_value=True)
    def test_login_with_forwarded_proto_https(self, mock_enabled, mock_url):
        with self.client as client:
            response = client.get(
                '/login/thc',
                headers={'X-Forwarded-Proto': 'https', 'Host': 'ebooks.thehashcode.org'}
            )
            self.assertEqual(response.status_code, 302)
            parsed = urlparse(response.headers['Location'])
            expected_base = 'https://auth.thehashcode.org/oauth2/authorization/discord'
            self.assertEqual(f"{parsed.scheme}://{parsed.netloc}{parsed.path}", expected_base)
            params = parse_qs(parsed.query)
            self.assertEqual(params.get('redirect_uri'), ['https://ebooks.thehashcode.org/auth/callback'])

    @patch("cps.config.is_backbone_enabled", return_value=True)
    def test_callback_state_mismatch_redirects_to_login(self, mock_enabled):
        with self.client as client:
            with client.session_transaction() as sess:
                sess['thc_backbone_state'] = 'correct_state'
            response = client.get('/auth/callback?code=valid_code&state=wrong_state')
            self.assertEqual(response.status_code, 302)
            self.assertIn('/login', response.headers['Location'])

    @patch("cps.config.is_backbone_enabled", return_value=True)
    def test_callback_missing_code_redirects_to_login(self, mock_enabled):
        response = self.client.get('/auth/callback')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login', response.headers['Location'])

    @patch("cps.backbone_auth.exchange_code_for_jwt", return_value=(None, "Code expired"))
    @patch("cps.config.is_backbone_enabled", return_value=True)
    def test_callback_exchange_failure_redirects_to_login(self, mock_enabled, mock_exchange):
        response = self.client.get('/auth/callback?code=expired_123')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login', response.headers['Location'])

    @patch("cps.backbone_auth.verify_backbone_jwt", return_value=(False, None, "Bad signature"))
    @patch("cps.backbone_auth.exchange_code_for_jwt", return_value=("fake_jwt", None))
    @patch("cps.config.is_backbone_enabled", return_value=True)
    def test_callback_jwt_invalid_redirects_to_login(self, mock_enabled, mock_exchange, mock_verify):
        response = self.client.get('/auth/callback?code=valid_code')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login', response.headers['Location'])

    @patch("cps.backbone_auth.login_user")
    @patch("cps.ub.session")
    @patch("cps.config.is_backbone_auto_register", return_value=True)
    @patch("cps.backbone_auth.verify_backbone_jwt")
    @patch("cps.backbone_auth.exchange_code_for_jwt", return_value=("valid_jwt", None))
    @patch("cps.config.is_backbone_enabled", return_value=True)
    def test_callback_success_auto_register_new_user(
        self, mock_enabled, mock_exchange, mock_verify,
        mock_auto_reg, mock_session, mock_login
    ):
        mock_verify.return_value = (True, {
            "sub": "user-uuid-1234",
            "discordId": "555666777",
            "username": "new_discord_hero"
        }, None)

        # Mock no existing OAuth link and no existing username/email collision
        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.filter_by.return_value.first.return_value = None
        mock_query.filter.return_value.first.return_value = None

        response = self.client.get('/auth/callback?code=auth_code_xyz')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/', response.headers['Location'])
        self.assertTrue(mock_session.add.called)
        self.assertTrue(mock_session.commit.called)
        self.assertTrue(mock_login.called)

        # Verify the auto-registered user received default permissions (upload, download, viewer, passwd)
        from cps import constants, ub
        added_entities = [call[0][0] for call in mock_session.add.call_args_list]
        created_user = next((e for e in added_entities if isinstance(e, ub.User)), None)
        self.assertIsNotNone(created_user)
        self.assertEqual(created_user.role, constants.DEFAULT_USER_ROLES)
        self.assertTrue(created_user.role_upload())
        self.assertTrue(created_user.role_download())
        self.assertTrue(created_user.role_viewer())
        self.assertTrue(created_user.role_passwd())
        self.assertFalse(created_user.role_admin())
        self.assertFalse(created_user.role_edit())
        self.assertFalse(created_user.role_delete_books())
        self.assertFalse(created_user.role_edit_shelfs())

    @patch("cps.backbone_auth.login_user")
    @patch("cps.ub.session")
    @patch("cps.backbone_auth.verify_backbone_jwt")
    @patch("cps.backbone_auth.exchange_code_for_jwt", return_value=("valid_jwt", None))
    @patch("cps.config.is_backbone_enabled", return_value=True)
    def test_callback_success_existing_linked_user(
        self, mock_enabled, mock_exchange, mock_verify,
        mock_session, mock_login
    ):
        mock_verify.return_value = (True, {
            "sub": "user-uuid-1234",
            "discordId": "555666777",
            "username": "existing_user"
        }, None)

        existing_user = MagicMock()
        existing_user.name = "existing_user"
        existing_user.email = ""

        oauth_entry = MagicMock()
        oauth_entry.user = existing_user

        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.filter_by.return_value.first.return_value = oauth_entry
        mock_query.filter.return_value.first.return_value = None

        response = self.client.get('/auth/callback?code=auth_code_xyz')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/', response.headers['Location'])
        self.assertTrue(mock_login.called)
        self.assertEqual(oauth_entry.token, "valid_jwt")
        # Empty email should be backfilled with placeholder
        self.assertEqual(existing_user.email, "discord_555666777@thehashcode.org")

    @patch("cps.backbone_auth.current_user")
    @patch("cps.ub.session")
    def test_unlink_success(self, mock_session, mock_current_user):
        self.app.config["LOGIN_DISABLED"] = True
        mock_current_user.is_authenticated = True
        mock_current_user.id = 42
        mock_current_user.name = "test_user"

        oauth_entry = MagicMock()
        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.filter_by.return_value.first.return_value = oauth_entry

        response = self.client.get('/unlink/thc')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/me', response.headers['Location'])
        self.assertTrue(mock_session.delete.called)
        self.assertTrue(mock_session.commit.called)

    @patch("cps.backbone_auth.current_user")
    @patch("cps.ub.session")
    def test_unlink_no_link(self, mock_session, mock_current_user):
        self.app.config["LOGIN_DISABLED"] = True
        mock_current_user.is_authenticated = True
        mock_current_user.id = 42
        mock_current_user.name = "test_user"

        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.filter_by.return_value.first.return_value = None

        response = self.client.get('/unlink/thc')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/me', response.headers['Location'])
        self.assertFalse(mock_session.delete.called)

    def test_unconfigured_db_before_request_permits_backbone_auth(self):
        import cps
        if not cps.cli_param.gd_path:
            cps.cli_param.gd_path = "/tmp/test_gd.db"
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
        with self.app.test_request_context('/login/thc'):
            self.assertEqual(flask_request.endpoint, 'backbone_auth.login')
            with patch.multiple(cps.config, **mock_attrs, create=True):
                result = before_request()
                self.assertIsNone(result, "backbone_auth.login should not be redirected when db is unconfigured")

        with self.app.test_request_context('/auth/callback'):
            self.assertEqual(flask_request.endpoint, 'backbone_auth.callback')
            with patch.multiple(cps.config, **mock_attrs, create=True):
                result = before_request()
                self.assertIsNone(result, "backbone_auth.callback should not be redirected when db is unconfigured")

    def test_default_user_roles_flags(self):
        from cps import constants, ub
        dummy_user = ub.User()
        dummy_user.role = constants.DEFAULT_USER_ROLES

        self.assertEqual(constants.DEFAULT_USER_ROLES, 278)
        self.assertTrue(dummy_user.role_upload())
        self.assertTrue(dummy_user.role_download())
        self.assertTrue(dummy_user.role_viewer())
        self.assertTrue(dummy_user.role_passwd())

        self.assertFalse(dummy_user.role_admin())
        self.assertFalse(dummy_user.role_edit())
        self.assertFalse(dummy_user.role_delete_books())
        self.assertFalse(dummy_user.role_edit_shelfs())
        self.assertFalse(dummy_user.role_anonymous())

    def test_migrate_default_user_roles(self):
        from cps import constants, ub
        mock_session = MagicMock()

        user_zero = ub.User()
        user_zero.name = "carlos.rojo"
        user_zero.role = 0

        guest_user = ub.User()
        guest_user.name = "Guest"
        guest_user.role = constants.ROLE_ANONYMOUS

        admin_user = ub.User()
        admin_user.name = "admin"
        admin_user.role = constants.ADMIN_USER_ROLES

        mock_session.query.return_value.filter.return_value.all.return_value = [user_zero]

        ub.migrate_default_user_roles(mock_session)

        self.assertEqual(user_zero.role, constants.DEFAULT_USER_ROLES)
        self.assertEqual(guest_user.role, constants.ROLE_ANONYMOUS)
        self.assertEqual(admin_user.role, constants.ADMIN_USER_ROLES)
        self.assertTrue(mock_session.commit.called)

    @patch("cps.backbone_auth.login_user")
    @patch("cps.ub.session")
    @patch("cps.config.is_backbone_auto_register", return_value=True)
    @patch("cps.backbone_auth.verify_backbone_jwt")
    @patch("cps.backbone_auth.exchange_code_for_jwt", return_value=("valid_jwt", None))
    @patch("cps.config.is_backbone_enabled", return_value=True)
    def test_callback_auto_register_email_and_username_collision(
        self, mock_enabled, mock_exchange, mock_verify,
        mock_auto_reg, mock_session, mock_login
    ):
        mock_verify.return_value = (True, {
            "sub": "user-uuid-8888",
            "discordId": "999000111",
            "username": "existing_hero"
        }, None)

        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.filter_by.return_value.first.return_value = None

        collision_user = MagicMock()
        mock_query.filter.return_value.first.side_effect = [
            collision_user,  # username "existing_hero" exists
            None,            # username "existing_hero_thc" available
            None             # email "discord_999000111@thehashcode.org" available
        ]

        response = self.client.get('/auth/callback?code=auth_code_xyz')
        self.assertEqual(response.status_code, 302)
        from cps import ub
        added_entities = [call[0][0] for call in mock_session.add.call_args_list]
        created_user = next((e for e in added_entities if isinstance(e, ub.User)), None)
        self.assertIsNotNone(created_user)
        self.assertEqual(created_user.name, "existing_hero_thc")
        self.assertEqual(created_user.email, "discord_999000111@thehashcode.org")

    @patch("cps.backbone_auth.current_user", new_callable=MagicMock)
    @patch("cps.config.get_backbone_url", return_value="http://localhost:8080")
    @patch("cps.config.is_backbone_enabled", return_value=True)
    def test_login_authenticated_linking_and_guest_isolation(self, mock_enabled, mock_url, mock_current_user):
        # Unlinked authenticated user can initiate Discord linking flow
        mock_current_user.is_authenticated = True
        mock_current_user.is_anonymous = False
        mock_current_user.has_backbone_link.return_value = False
        resp = self.client.get('/login/thc')
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/oauth2/authorization/discord', resp.headers['Location'])

        # Already linked user is redirected home without ?link=1
        mock_current_user.has_backbone_link.return_value = True
        resp = self.client.get('/login/thc')
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(urlparse(resp.headers['Location']).path, '/')

        # Already linked user can still explicitly pass ?link=1
        resp = self.client.get('/login/thc?link=1')
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/oauth2/authorization/discord', resp.headers['Location'])

        # Anonymous Guest (is_authenticated=True, is_anonymous=True) goes to Backbone login
        mock_current_user.is_anonymous = True
        resp = self.client.get('/login/thc')
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/oauth2/authorization/discord', resp.headers['Location'])

    @patch("cps.backbone_auth.login_user")
    @patch("cps.backbone_auth.current_user", new_callable=MagicMock)
    @patch("cps.ub.session")
    @patch("cps.config.is_backbone_auto_register", return_value=True)
    @patch("cps.backbone_auth.verify_backbone_jwt")
    @patch("cps.backbone_auth.exchange_code_for_jwt", return_value=("valid_jwt", None))
    @patch("cps.config.is_backbone_enabled", return_value=True)
    def test_callback_guest_user_does_not_link_to_guest(
        self, mock_enabled, mock_exchange, mock_verify,
        mock_auto_reg, mock_session, mock_current_user, mock_login
    ):
        mock_current_user.is_authenticated = True
        mock_current_user.is_anonymous = True
        mock_current_user.id = 2

        mock_verify.return_value = (True, {
            "sub": "user-uuid-guest-test",
            "discordId": "777888999",
            "username": "guest_tester"
        }, None)

        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.filter_by.return_value.first.return_value = None
        mock_query.filter.return_value.first.return_value = None

        response = self.client.get('/auth/callback?code=auth_code_guest')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/', response.headers['Location'])
        from cps import ub
        added_entities = [call[0][0] for call in mock_session.add.call_args_list]
        created_user = next((e for e in added_entities if isinstance(e, ub.User)), None)
        self.assertIsNotNone(created_user)
        self.assertEqual(created_user.name, "guest_tester")
        self.assertTrue(mock_login.called)


if __name__ == '__main__':
    unittest.main()
