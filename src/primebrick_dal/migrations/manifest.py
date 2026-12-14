"""Patch provenance: db-meta/MANIFEST.json + db-meta/keys.json — faithful
port of dal-pg manifest.ts.

MANIFEST.json:
  { version, key_id, issued_at, patches: { "<patch_name>": "<sha256>" }, signature }
  signature = ed25519 over the canonical JSON of everything except `signature`.

Threat model (verbatim from the reference): a .sql file dropped on disk by an
exploit is refused — it is not in the manifest; a tampered patch fails sha; a
rewritten manifest fails the signature; forging a signature needs the private
key, which never lives on a runtime machine.
"""

import base64
import json
import os
from dataclasses import dataclass

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PrivateFormat,
    PublicFormat,
    NoEncryption,
    load_der_private_key,
    load_der_public_key,
)

MANIFEST_FILENAME = "MANIFEST.json"
KEYS_FILENAME = "keys.json"


class ManifestError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class TrustedKey:
    key_id: str
    algo: str
    public_key: str  # base64 SPKI
    trust: str  # "release" | "dev"


def canonical_json(value) -> str:
    """Stable JSON: object keys sorted recursively so signatures are
    deterministic — byte-identical to the reference canonicalJson:
    compact separators, unicode raw (never ascii-escaped)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)  # standards-exempt: ext-json — MANIFEST signature canonicalization: a byte-exact contract with the TS reference canonicalJson, not application wire traffic


def load_keyring(keys_path: str) -> list[TrustedKey]:
    if not os.path.exists(keys_path):
        return []
    with open(keys_path, encoding="utf-8") as f:
        raw = json.load(f)  # standards-exempt: ext-json — local signed-artifact file read, never application wire traffic
    if not isinstance(raw, list):
        raise ManifestError("keys_invalid", f"{keys_path}: expected a JSON array")
    return [
        TrustedKey(
            key_id=k["key_id"],
            algo=k.get("algo", "ed25519"),
            public_key=k["public_key"],
            trust=k["trust"],
        )
        for k in raw
    ]


def load_manifest(manifest_path: str):
    if not os.path.exists(manifest_path):
        return None
    with open(manifest_path, encoding="utf-8") as f:
        return json.load(f)  # standards-exempt: ext-json — local signed-artifact file read, never application wire traffic


def verify_manifest(manifest: dict, keyring: list[TrustedKey], allowed_trust) -> TrustedKey:
    """Verify manifest signature against the keyring (filtered by trust)."""
    unsigned = {k: v for k, v in manifest.items() if k != "signature"}
    key = next(
        (k for k in keyring if k.key_id == manifest.get("key_id") and k.trust in allowed_trust),
        None,
    )
    if key is None:
        raise ManifestError(
            "manifest_untrusted_key",
            f"MANIFEST signed by '{manifest.get('key_id')}' — not in trusted keyring (allowed trust: {','.join(allowed_trust)})",
        )
    pub = load_der_public_key(base64.b64decode(key.public_key))
    assert isinstance(pub, Ed25519PublicKey)
    try:
        pub.verify(
            base64.b64decode(manifest["signature"]),
            canonical_json(unsigned).encode("utf-8"),
        )
    except Exception:
        raise ManifestError("manifest_bad_signature", "MANIFEST.json signature verification failed")
    return key


def sign_manifest(manifest: dict, private_key_b64: str) -> dict:
    """Sign a manifest body with a DER-PKCS8-base64 private key — the fixture
    scaffolding mirror of the reference signManifest."""
    priv = load_der_private_key(base64.b64decode(private_key_b64), password=None)
    assert isinstance(priv, Ed25519PrivateKey)
    signature = priv.sign(canonical_json(manifest).encode("utf-8"))
    return {**manifest, "signature": base64.b64encode(signature).decode("ascii")}


def generate_keypair() -> dict:
    """Throwaway ed25519 keypair in the fixture encoding (DER SPKI / PKCS8,
    base64) — scaffolding, never part of outcomes."""
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    return {
        "pub": base64.b64encode(pub.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).decode("ascii"),
        "priv": base64.b64encode(priv.private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())).decode("ascii"),
    }


def manifest_paths(db_meta_dir: str) -> dict:
    return {
        "manifest_path": os.path.join(db_meta_dir, MANIFEST_FILENAME),
        "keys_path": os.path.join(db_meta_dir, KEYS_FILENAME),
    }
