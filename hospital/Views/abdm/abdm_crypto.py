import base64
import os
from datetime import datetime, timedelta, timezone
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


def _xor_bytes(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b))


def _decode_x25519_public_key(key_value: str) -> x25519.X25519PublicKey:
    """Decode base64-encoded raw (32-byte) or X.509/SPKI DER X25519 public key."""
    raw = base64.b64decode(key_value)
    if len(raw) == 32:
        return x25519.X25519PublicKey.from_public_bytes(raw)
    loaded = serialization.load_der_public_key(raw)
    if not isinstance(loaded, x25519.X25519PublicKey):
        raise ValueError("Unsupported public key type; expected X25519")
    return loaded


def encrypt_fhir_bundle(plain_text: str, requester_key_material: dict) -> dict:
    """
    Encrypt FHIR JSON payload using ABDM Fidelius spec (X25519 ECDH + HKDF-SHA256 + AES-GCM).
    Returns dict with 'encrypted_data' (base64) and 'key_material' for HIP response.
    """
    hiu_pub_b64 = requester_key_material["dhPublicKey"]["keyValue"]
    hiu_nonce_b64 = requester_key_material["nonce"]
    hiu_nonce = base64.b64decode(hiu_nonce_b64)

    hiu_public_key = _decode_x25519_public_key(hiu_pub_b64)

    hip_private_key = x25519.X25519PrivateKey.generate()
    hip_public_bytes = hip_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    hip_nonce = os.urandom(32)

    shared_secret = hip_private_key.exchange(hiu_public_key)
    salt = _xor_bytes(hip_nonce, hiu_nonce)

    # ABDM Fidelius derives 32-byte AES key via HKDF-SHA256 using XOR(nonces)[:20] or full salt
    derived_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt[:20],
        info=b"",
    ).derive(shared_secret)

    iv = salt[-12:]
    aesgcm = AESGCM(derived_key)
    ciphertext = aesgcm.encrypt(iv, plain_text.encode("utf-8"), None)

    expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    return {
        "encrypted_data": base64.b64encode(ciphertext).decode("utf-8"),
        "key_material": {
            "cryptoAlg": requester_key_material.get("cryptoAlg", "ECDH"),
            "curve": requester_key_material.get("curve", "Curve25519"),
            "dhPublicKey": {
                "expiry": expiry,
                "parameters": requester_key_material.get("dhPublicKey", {}).get("parameters", "Curve25519/32byte random key"),
                "keyValue": base64.b64encode(hip_public_bytes).decode("utf-8"),
            },
            "nonce": base64.b64encode(hip_nonce).decode("utf-8"),
        },
    }


def generate_hiu_key_material() -> dict:
    """Generate an ephemeral X25519 keypair and nonce for HIU health-info request."""
    hiu_private_key = x25519.X25519PrivateKey.generate()
    hiu_private_bytes = hiu_private_key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    hiu_public_bytes = hiu_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    hiu_nonce = os.urandom(32)
    nonce_b64 = base64.b64encode(hiu_nonce).decode("utf-8")
    expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    return {
        "private_key_b64": base64.b64encode(hiu_private_bytes).decode("utf-8"),
        "nonce_b64": nonce_b64,
        "key_material": {
            "cryptoAlg": "ECDH",
            "curve": "Curve25519",
            "dhPublicKey": {
                "expiry": expiry,
                "parameters": "Curve25519/32byte random key",
                "keyValue": base64.b64encode(hiu_public_bytes).decode("utf-8"),
            },
            "nonce": nonce_b64,
        },
    }


def decrypt_fhir_bundle(
    encrypted_b64: str,
    sender_key_material: dict,
    hiu_private_key_b64: str,
    hiu_nonce_b64: str,
) -> str:
    """Decrypt HIP-encrypted FHIR payload using ABDM Fidelius spec (X25519 + HKDF-SHA256 + AES-GCM)."""
    hiu_priv = x25519.X25519PrivateKey.from_private_bytes(base64.b64decode(hiu_private_key_b64))
    hiu_nonce = base64.b64decode(hiu_nonce_b64)

    hip_pub = _decode_x25519_public_key(sender_key_material["dhPublicKey"]["keyValue"])
    hip_nonce = base64.b64decode(sender_key_material["nonce"])

    shared_secret = hiu_priv.exchange(hip_pub)
    salt = _xor_bytes(hip_nonce, hiu_nonce)

    derived_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt[:20],
        info=b"",
    ).derive(shared_secret)

    iv = salt[-12:]
    aesgcm = AESGCM(derived_key)
    plaintext = aesgcm.decrypt(iv, base64.b64decode(encrypted_b64), None)
    return plaintext.decode("utf-8")
