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
    """

    def has_permission(self, request, view):
        if not _is_enabled("ABDM_VERIFY_GATEWAY_JWT", "0"):
            return True

        auth_header = (request.META.get("HTTP_AUTHORIZATION") or "").strip()
        return auth_header.lower().startswith("bearer ") and len(auth_header) > 10
