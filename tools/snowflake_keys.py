"""Create the two Snowflake key pairs (loader and reader) in config/. Private keys never leave this machine.

Usage: python tools/snowflake_keys.py
Writes config/snowflake_{loader,reader}.p8 (private, git-ignored) and .pub (public, to paste into 01_setup.sql).
Refuses to overwrite existing keys.
"""
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

CONFIG = Path(__file__).resolve().parents[1] / "config"


def make(name):
    priv, pub = CONFIG / f"snowflake_{name}.p8", CONFIG / f"snowflake_{name}.pub"
    if priv.exists():
        print(f"{priv.name} already exists, kept")
        return
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    pub.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo))
    print(f"wrote {priv.name} (keep private) and {pub.name} (paste into Snowflake)")


if __name__ == "__main__":
    for n in ("loader", "reader"):
        make(n)
