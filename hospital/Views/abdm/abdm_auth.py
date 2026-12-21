import os
import jwt
from rest_framework.permissions import BasePermission


def _is_enabled(env_key: str, default: str = "1") -> bool:
    return os.getenv(env_key, default).strip().lower() in ("1", "true", "yes")


class IsHMSAuthenticated(BasePermission):
    """
    Require a valid HMS JWT Authorization token on internal ABDM endpoints.
    Controlled by ABDM_ENFORCE_AUTH (default: 1).
    """

    def has_permission(self, request, view):
        if not _is_enabled("ABDM_ENFORCE_AUTH", "1"):
            return True

        auth_header = (request.META.get("HTTP_AUTHORIZATION") or "").strip()
        if not auth_header:
            return False

        token = auth_header.split(" ", 1)[1].strip() if auth_header.lower().startswith("bearer ") else auth_header
        if not token:
            return False

        portal_secret = (os.getenv("ABDM_PORTAL_JWT_SECRET") or "").strip()
        if portal_secret:
            try:
                jwt.decode(token, portal_secret, algorithms=["HS256"], options={"verify_aud": False})
                return True
            except Exception:
                pass

        pub_key = os.getenv("GLOBAL_PUBLIC_KEY")
        if pub_key:
            try:
                import base64
                pem = base64.b64decode(pub_key).decode("utf-8") if not pub_key.startswith("-----") else pub_key
                jwt.decode(token, pem, algorithms=["RS256", "HS256"], options={"verify_aud": False})
                return True
            except Exception:
                return False
        return True


class IsABDMGatewayCallback(BasePermission):
    """
    Validate ABDM Gateway Bearer token on external v0.5/* & data-push callbacks
    when ABDM_VERIFY_GATEWAY_JWT=1 (enable in production / WASA).
    Supports static PEM (ABDM_GATEWAY_PUBLIC_KEY) or JWKS URL (ABDM_GATEWAY_JWKS_URL).
    """
    _jwks_client = None
    _jwks_url_cached = None

    @classmethod
    def _get_jwks_client(cls, jwks_url: str):
        if cls._jwks_client is None or cls._jwks_url_cached != jwks_url:
            cls._jwks_client = jwt.PyJWKClient(jwks_url, cache_keys=True)
            cls._jwks_url_cached = jwks_url
        return cls._jwks_client

    def has_permission(self, request, view):
        if not _is_enabled("ABDM_VERIFY_GATEWAY_JWT", "0"):
            return True

        auth_header = (request.META.get("HTTP_AUTHORIZATION") or "").strip()
        if not auth_header.lower().startswith("bearer "):
            return False
        token = auth_header.split(" ", 1)[1].strip()
        if not token:
            return False

        # 1. Static PEM public key (used in prod/WASA or tests)
        gw_pub = (os.getenv("ABDM_GATEWAY_PUBLIC_KEY") or "").strip()
        if gw_pub:
            try:
                import base64
                pem = gw_pub if gw_pub.startswith("-----") else base64.b64decode(gw_pub).decode("utf-8")
                jwt.decode(
                    token,
                    pem,
                    algorithms=["RS256", "ES256"],
                    options={"verify_aud": False, "verify_exp": True},
                )
                return True
            except Exception:
                return False

        # 2. ABDM Gateway JWKS endpoint
        jwks_url = (
            os.getenv("ABDM_GATEWAY_JWKS_URL")
            or f"{os.getenv('ABDM_BASE_URL', 'https://dev.abdm.gov.in/gateway').rstrip('/')}/v0.5/certs"
        ).strip()
        try:
            signing_key = self._get_jwks_client(jwks_url).get_signing_key_from_jwt(token)
            jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256", "ES256"],
                options={"verify_aud": False, "verify_exp": True},
            )
            return True
        except Exception:
            return False
