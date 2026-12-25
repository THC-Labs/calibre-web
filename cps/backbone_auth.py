# -*- coding: utf-8 -*-

#  This file is part of Calibre-Web (https://github.com/janeczku/calibre-web)
#  Integration with THC Labs Backbone Discord Authentication.
#
#  This program is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with this program. If not, see <http://www.gnu.org/licenses/>.

import base64
import hmac
import re
import secrets
import threading
from typing import Optional, Tuple, Dict, Any
from urllib.parse import urlencode, urlparse, urlunparse

import jwt
from jwt import PyJWKClient
from jwt.exceptions import PyJWKClientError, PyJWTError
import requests
from flask import Blueprint, request, session, redirect, url_for, flash
from flask_babel import gettext as _
from werkzeug.security import generate_password_hash
from sqlalchemy.sql.expression import func

from . import logger, config, ub, constants
from .cw_login import login_user, current_user
from .usermanagement import user_login_required
from .redirect import get_redirect_location
from .string_helper import strip_whitespaces

log = logger.create()

backbone_auth = Blueprint('backbone_auth', __name__)

ALLOWED_JWT_ALGORITHMS = ["RS256"]
DEFAULT_JWT_ISSUER = "https://auth.thehashcode.org"
DEFAULT_JWT_AUDIENCE = "calibre-web"
REQUIRED_GUILD_ROLE = "ROLE_THC_MEMBER"
JWKS_CACHE_LIFESPAN_SECONDS = 300
JWKS_FETCH_TIMEOUT_SECONDS = 5

_jwk_clients_lock = threading.Lock()
_jwk_clients: Dict[str, PyJWKClient] = {}


def _get_jwk_client(jwks_url: str) -> PyJWKClient:
    """Return a cached, thread-safe PyJWKClient for the given JWKS URL."""
    with _jwk_clients_lock:
        client = _jwk_clients.get(jwks_url)
        if client is None:
            client = PyJWKClient(
                jwks_url,
                cache_jwk_set=True,
                lifespan=JWKS_CACHE_LIFESPAN_SECONDS,
                timeout=JWKS_FETCH_TIMEOUT_SECONDS,
            )
            _jwk_clients[jwks_url] = client
        return client


def clear_jwk_client_cache() -> None:
    """Clear cached PyJWKClient instances (useful in tests)."""
    with _jwk_clients_lock:
        _jwk_clients.clear()


def decode_base64url(s: str) -> bytes:
    """Safely decode a base64url-encoded string with padding correction."""
    rem = len(s) % 4
    if rem > 0:
        s += '=' * (4 - rem)
    return base64.urlsafe_b64decode(s.encode('ascii'))


def encode_base64url(data: bytes) -> str:
    """Encode bytes to a base64url string without trailing padding."""
    return base64.urlsafe_b64encode(data).decode('ascii').rstrip('=')


def verify_backbone_jwt(
    token: str,
    jwks_url: Optional[str] = None,
    issuer: str = DEFAULT_JWT_ISSUER,
    audience: str = DEFAULT_JWT_AUDIENCE,
    leeway: int = 30,
    expected_guild_id: Optional[str] = None,
    jwk_client: Optional[PyJWKClient] = None,
) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
    """
    Verify and decode a JSON Web Token issued by THC Labs Backbone (RS256 via JWKS).

    Enforces:
    - alg == "RS256" and non-empty kid header
    - RS256 signature verified against the public key from JWKS
    - Required registered claims: exp, sub, iss, aud
    - iss == issuer, aud == audience
    - Guild membership claims: guildMember is True, ROLE_THC_MEMBER in roles,
      non-empty discordId, and optional guildId match when expected_guild_id is set.

    :return: (is_valid, payload_dict, error_message)
    """
    if not token or not isinstance(token, str):
        return False, None, "Token must be a non-empty string"

    if not issuer or not isinstance(issuer, str) or not issuer.strip():
        return False, None, "JWT issuer is not configured"

    if not audience or not isinstance(audience, str) or not audience.strip():
        return False, None, "JWT audience is not configured"

    if jwk_client is None:
        if not jwks_url or not isinstance(jwks_url, str) or not jwks_url.strip():
            return False, None, "Backbone JWKS URL is not configured"
        jwk_client = _get_jwk_client(jwks_url.strip())

    # Pre-validate JWT header before fetching/resolving JWKS keys
    try:
        header = jwt.get_unverified_header(token)
    except PyJWTError as e:
        return False, None, f"Invalid JWT header: {e}"

    alg = header.get("alg")
    if alg not in ALLOWED_JWT_ALGORITHMS:
        return False, None, f"Unsupported JWT algorithm: {alg} (expected RS256)"

    kid = header.get("kid")
    if not isinstance(kid, str) or not kid.strip():
        return False, None, "JWT header missing required kid"

    # Resolve RSA public signing key from JWKS
    try:
        signing_key = jwk_client.get_signing_key_from_jwt(token)
    except (PyJWKClientError, PyJWTError) as e:
        return False, None, f"Failed to resolve JWT signing key: {e}"

    # Verify RS256 signature and required registered claims
    try:
        payload = jwt.decode(
            token,
            signing_key.key,
            algorithms=ALLOWED_JWT_ALGORITHMS,
            issuer=issuer.strip(),
            audience=audience.strip(),
            leeway=leeway,
            options={
                "require": ["exp", "sub", "iss", "aud"],
                "verify_signature": True,
                "verify_exp": True,
                "verify_iss": True,
                "verify_aud": True,
            },
        )
    except jwt.ExpiredSignatureError:
        return False, None, "JWT token has expired"
    except jwt.InvalidIssuerError:
        return False, None, "Invalid JWT issuer (iss)"
    except jwt.InvalidAudienceError:
        return False, None, "Invalid JWT audience (aud)"
    except jwt.MissingRequiredClaimError as e:
        return False, None, f"JWT missing required claim: {e.claim}"
    except jwt.InvalidSignatureError:
        return False, None, "Invalid JWT signature"
    except PyJWTError as e:
        return False, None, f"JWT verification failed: {e}"

    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        return False, None, "JWT missing required subject (sub) claim"

    # Enforce THC guild membership claims
    if payload.get("guildMember") is not True:
        return False, None, "THC guild membership required (guildMember must be true)"

    roles = payload.get("roles")
    if not isinstance(roles, list) or REQUIRED_GUILD_ROLE not in roles:
        return False, None, f"THC guild membership role required ({REQUIRED_GUILD_ROLE})"

    discord_id = payload.get("discordId")
    if not isinstance(discord_id, str) or not discord_id.strip():
        return False, None, "JWT missing required discordId claim"

    if expected_guild_id and expected_guild_id.strip():
        token_guild_id = payload.get("guildId")
        if not isinstance(token_guild_id, str) or token_guild_id.strip() != expected_guild_id.strip():
            return False, None, "JWT guildId does not match configured THC guild"

    return True, payload, None


def exchange_code_for_jwt(
    backbone_url: str,
    code: str,
    redirect_uri: Optional[str] = None,
    timeout: Tuple[float, float] = (5.0, 10.0)
) -> Tuple[Optional[str], Optional[str]]:
    """
    Exchange a single-use authorization code for a JWT via Backbone POST /auth/token?code={code}.

    :param backbone_url: Base URL of the backbone server
    :param code: One-time authorization code received in callback
    :param redirect_uri: Optional callback URI to enforce code-to-redirect binding
    :param timeout: (connect_timeout, read_timeout)
    :return: (jwt_token, error_message)
    """
    token_endpoint = f"{backbone_url.rstrip('/')}/auth/token"
    params = {"code": code}
    if redirect_uri:
        params["redirect_uri"] = redirect_uri
    try:
        response = requests.post(token_endpoint, params=params, timeout=timeout)
        if response.status_code == 200:
            data = response.json()
            jwt_token = data.get("token")
            if jwt_token:
                return jwt_token, None
            return None, "Backbone response missing 'token' field"
        else:
            try:
                err_data = response.json()
                err_msg = err_data.get("error", f"HTTP {response.status_code}")
            except Exception:
                err_msg = f"HTTP {response.status_code} ({response.text[:100]})"
            return None, err_msg
    except requests.exceptions.RequestException as e:
        log.error("Network error exchanging token with Backbone at %s: %s", token_endpoint, e)
        return None, f"Network error connecting to Backbone: {e}"


def _is_authenticated_non_anonymous() -> bool:
    return bool(
        current_user
        and getattr(current_user, "is_authenticated", False)
        and not getattr(current_user, "is_anonymous", False)
    )


@backbone_auth.route('/login/thc')
def login():
    """Initiates the Discord authentication flow via THC Labs Backbone."""
    if not config.is_backbone_enabled():
        flash(_("THC Backbone authentication is not enabled"), category="error")
        return redirect(url_for('web.login'))

    if _is_authenticated_non_anonymous():
        wants_link = str(request.args.get('link', '')).lower() in ('1', 'true', 'yes')
        already_linked = hasattr(current_user, 'has_backbone_link') and current_user.has_backbone_link()
        if already_linked and not wants_link:
            return redirect(url_for('web.index'))

    # Store redirect target if provided
    next_url = request.args.get('next')
    if next_url:
        session['thc_backbone_next'] = next_url

    # Generate state token for CSRF protection
    state = secrets.token_urlsafe(32)
    session['thc_backbone_state'] = state

    backbone_url = config.get_backbone_url()

    # Determine scheme, respecting reverse proxy headers (e.g. Cloudflare)
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip()
    scheme = forwarded_proto or request.scheme
    raw_callback = url_for('backbone_auth.callback', _external=True, _scheme=scheme)

    # Normalize path to /auth/callback to match Backbone's authorized-redirect-uris
    parsed = urlparse(raw_callback)
    callback_url = urlunparse((parsed.scheme, parsed.netloc, '/auth/callback', '', '', ''))

    params = {
        'client_id': config.get_backbone_jwt_audience(),
        'redirect_uri': callback_url,
        'state': state
    }
    authorization_url = f"{backbone_url}/oauth2/authorization/discord?{urlencode(params)}"
    log.debug("Redirecting to Backbone authorization endpoint: %s", authorization_url)
    return redirect(authorization_url)


@backbone_auth.route('/login/thc/callback')
@backbone_auth.route('/auth/callback')
def callback():
    """
    Callback endpoint invoked by Backbone after Discord OAuth authorization.
    Backbone redirects to: {frontend-url}/auth/callback?code={code}&state={state}
    """
    if not config.is_backbone_enabled():
        flash(_("THC Backbone authentication is not enabled"), category="error")
        return redirect(url_for('web.login'))

    # Verify CSRF state token if present
    client_state = request.args.get('state')
    expected_state = session.pop('thc_backbone_state', None)
    if client_state and expected_state and not hmac.compare_digest(client_state, expected_state):
        log.warning("State mismatch in Backbone callback: expected %s, got %s", expected_state, client_state)
        flash(_("Authentication state verification failed"), category="error")
        return redirect(url_for('web.login'))

    code = request.args.get('code')
    if not code:
        err = request.args.get('error', _("Authorization code missing"))
        log.warning("Backbone callback reached without code parameter: %s", err)
        flash(_("Authentication failed: %(error)s", error=err), category="error")
        return redirect(url_for('web.login'))

    backbone_internal_url = config.get_backbone_internal_url()
    jwks_url = config.get_backbone_jwks_url()
    jwt_issuer = config.get_backbone_jwt_issuer()
    jwt_audience = config.get_backbone_jwt_audience()
    expected_guild_id = config.get_backbone_discord_guild_id()

    # Step 1: Exchange code for JWT
    jwt_token, err = exchange_code_for_jwt(backbone_internal_url, code)
    if not jwt_token:
        log.error("Failed to exchange code with Backbone: %s", err)
        flash(_("Could not complete Discord authentication: %(error)s", error=err), category="error")
        return redirect(url_for('web.login'))

    # Step 2: Cryptographically verify RS256 JWT via JWKS and enforce iss/aud/guild claims
    valid, payload, err = verify_backbone_jwt(
        jwt_token,
        jwks_url=jwks_url,
        issuer=jwt_issuer,
        audience=jwt_audience,
        expected_guild_id=expected_guild_id or None,
    )
    if not valid or payload is None:
        log.error("Backbone JWT verification rejected: %s", err)
        flash(_("Security verification failed: %(error)s", error=err), category="error")
        return redirect(url_for('web.login'))

    sub = payload.get("sub")
    discord_id = str(payload.get("discordId") or "")
    username = payload.get("username")

    log.info("Backbone authentication validated for user '%s' (Discord ID: %s, Sub: %s)", username, discord_id, sub)

    # Identifier used to match identity link (prefer discord_id, fallback to sub UUID)
    provider_user_id = discord_id if discord_id else sub

    # Step 3A: User is already logged into Calibre-Web -> Account Linking Flow
    if _is_authenticated_non_anonymous():
        existing_link = ub.session.query(ub.OAuth).filter_by(
            provider=constants.PROVIDER_THC_BACKBONE,
            provider_user_id=provider_user_id
        ).first()

        if existing_link and existing_link.user_id != current_user.id:
            flash(_("This Discord account is already linked to another Calibre-Web user"), category="error")
            log.warning("User %s attempted to link Discord identity %s already owned by %s",
                        current_user.id, provider_user_id, existing_link.user_id)
            return redirect(url_for('web.profile'))

        if existing_link and existing_link.user_id == current_user.id:
            existing_link.token = jwt_token
            ub.session.commit()
            flash(_("Your Discord account is already linked"), category="info")
            return redirect(url_for('web.profile'))

        new_link = ub.OAuth(
            provider=constants.PROVIDER_THC_BACKBONE,
            provider_user_id=provider_user_id,
            token=jwt_token,
            user_id=current_user.id
        )
        ub.session.add(new_link)
        try:
            ub.session.commit()
            flash(_("Successfully linked Discord account!"), category="success")
            log.info("User %s linked Discord identity %s", current_user.name, provider_user_id)
        except Exception as e:
            ub.session.rollback()
            log.error_or_exception(e)
            flash(_("Database error linking account: %(error)s", error=e), category="error")
        return redirect(url_for('web.profile'))

    # Step 3B: User is unauthenticated -> Login or Auto-Register Flow
    oauth_entry = ub.session.query(ub.OAuth).filter_by(
        provider=constants.PROVIDER_THC_BACKBONE,
        provider_user_id=provider_user_id
    ).first()

    if oauth_entry and oauth_entry.user:
        oauth_entry.token = jwt_token
        # Backfill unique placeholder email if user currently has an empty email
        if not oauth_entry.user.email:
            clean_uid = re.sub(r'[^a-zA-Z0-9]', '', str(provider_user_id)) or "user"
            placeholder = f"discord_{clean_uid}@thehashcode.org"
            if not ub.session.query(ub.User).filter(func.lower(ub.User.email) == placeholder.lower()).first():
                oauth_entry.user.email = placeholder[:120]
        ub.session.commit()
        login_user(oauth_entry.user, remember=True)
        flash(_("Welcome back, %(name)s!", name=oauth_entry.user.name), category="success")
        log.info("User '%s' logged in via THC Backbone Discord", oauth_entry.user.name)
        next_loc = session.pop('thc_backbone_next', None)
        return redirect(get_redirect_location(next_loc, "web.index"))

    # Identity not linked yet: check if auto-registration is permitted
    if not config.is_backbone_auto_register():
        flash(_("No Calibre-Web account is linked to this Discord profile and auto-registration is disabled."),
              category="error")
        log.warning("Discord user '%s' (%s) denied login: not linked and auto-register disabled", username, provider_user_id)
        return redirect(url_for('web.login'))

    clean_uid = re.sub(r'[^a-zA-Z0-9]', '', str(provider_user_id)) or "user"

    # Determine unique local username
    raw_name = strip_whitespaces(username or f"discord_{clean_uid[:8]}")
    candidate_name = raw_name

    counter = 1
    while ub.session.query(ub.User).filter(func.lower(ub.User.name) == candidate_name.lower()).first():
        if counter == 1:
            candidate_name = f"{raw_name}_thc"
        else:
            candidate_name = f"{raw_name}_{clean_uid[-4:]}_{counter}"
        counter += 1

    candidate_name = candidate_name[:64]

    # Determine unique local email (ub.User.email has a UNIQUE constraint)
    candidate_email = payload.get("email")
    if candidate_email:
        candidate_email = candidate_email.strip()
        if ub.session.query(ub.User).filter(func.lower(ub.User.email) == candidate_email.lower()).first():
            candidate_email = None

    if not candidate_email:
        candidate_email = f"discord_{clean_uid}@thehashcode.org"
        counter = 1
        while ub.session.query(ub.User).filter(func.lower(ub.User.email) == candidate_email.lower()).first():
            candidate_email = f"discord_{clean_uid}_{counter}@thehashcode.org"
            counter += 1

    new_user = ub.User()
    new_user.name = candidate_name
    new_user.email = candidate_email[:120]
    new_user.password = generate_password_hash(secrets.token_urlsafe(32))
    default_role = getattr(config, 'config_default_role', None)
    if not default_role:
        default_role = constants.DEFAULT_USER_ROLES
    new_user.role = default_role
    new_user.locale = getattr(config, 'config_default_locale', 'en')
    new_user.sidebar_view = getattr(config, 'config_default_show', constants.ADMIN_USER_SIDEBAR)
    new_user.allowed_tags = getattr(config, 'config_allowed_tags', "")
    new_user.denied_tags = getattr(config, 'config_denied_tags', "")
    new_user.allowed_column_value = getattr(config, 'config_allowed_column_value', "")
    new_user.denied_column_value = getattr(config, 'config_denied_column_value', "")

    try:
        ub.session.add(new_user)
        ub.session.flush()

        oauth_entry = ub.OAuth(
            provider=constants.PROVIDER_THC_BACKBONE,
            provider_user_id=provider_user_id,
            token=jwt_token,
            user_id=new_user.id
        )
        ub.session.add(oauth_entry)
        ub.session.commit()
        log.info("Auto-registered new user '%s' linked to Discord ID %s", new_user.name, provider_user_id)
    except Exception as e:
        ub.session.rollback()
        log.error_or_exception(e)
        flash(_("An error occurred while creating your account. Please try again later."), category="error")
        return redirect(url_for('web.login'))

    login_user(new_user, remember=True)
    flash(_("Welcome to Calibre-Web, %(name)s!", name=new_user.name), category="success")
    next_loc = session.pop('thc_backbone_next', None)
    return redirect(get_redirect_location(next_loc, "web.index"))


@backbone_auth.route('/unlink/thc')
@user_login_required
def unlink():
    """Unlinks the current user's Discord identity from their Calibre-Web account."""
    query = ub.session.query(ub.OAuth).filter_by(
        provider=constants.PROVIDER_THC_BACKBONE,
        user_id=current_user.id
    )
    entry = query.first()
    if entry:
        try:
            ub.session.delete(entry)
            ub.session.commit()
            flash(_("Unlinked Discord account successfully"), category="success")
            log.info("User '%s' unlinked their Discord account", current_user.name)
        except Exception as e:
            ub.session.rollback()
            log.error_or_exception(e)
            flash(_("Failed to unlink Discord account: %(error)s", error=e), category="error")
    else:
        flash(_("No Discord account linked to your profile"), category="info")
    return redirect(url_for('web.profile'))
