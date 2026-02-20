"""Agent identity management and signing helpers."""

from __future__ import annotations

import base64
from pathlib import Path

import nacl.encoding
import nacl.signing

from ..config import AgentConfig


def ensure_agent_keys(config: AgentConfig, overwrite: bool = False) -> None:
    """Generate and persist an Ed25519 keypair if missing."""

    priv_path = Path(config.key_path)
    pub_path = Path(config.pubkey_path)
    priv_path.parent.mkdir(parents=True, exist_ok=True)

    if priv_path.exists() and not overwrite:
        return

    signing_key = nacl.signing.SigningKey.generate()
    verify_key = signing_key.verify_key

    priv_path.write_bytes(signing_key.encode())
    pub_path.write_bytes(verify_key.encode())


def load_signing_key(config: AgentConfig) -> nacl.signing.SigningKey:
    return nacl.signing.SigningKey(Path(config.key_path).read_bytes())


def load_verify_key(config: AgentConfig) -> nacl.signing.VerifyKey:
    return nacl.signing.VerifyKey(Path(config.pubkey_path).read_bytes())


def sign_payload(config: AgentConfig, payload: bytes) -> str:
    key = load_signing_key(config)
    signed = key.sign(payload)
    return base64.b64encode(signed).decode()


def verify_payload(public_key_bytes: bytes, signed: str, expected_payload: bytes | None = None) -> bytes:
    verify_key = nacl.signing.VerifyKey(public_key_bytes)
    signed_bytes = base64.b64decode(signed.encode())
    verified = verify_key.verify(signed_bytes)
    if expected_payload is not None and verified != expected_payload:
        raise ValueError("payload mismatch")
    return verified
