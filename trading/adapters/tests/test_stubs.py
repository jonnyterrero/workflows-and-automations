"""Adapter constructors expose the correct Venue enums."""

from __future__ import annotations

import base64

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from trading_core.models import Venue

from trading_adapters.base import AdapterError
from trading_adapters.okx_us import OKXUSAdapter
from trading_adapters.polymarket_us import PolymarketUSAdapter
from trading_adapters.public import PublicAdapter


def test_venues() -> None:
    assert OKXUSAdapter.venue == Venue.OKX_US
    assert PolymarketUSAdapter.venue == Venue.POLYMARKET_US
    assert PublicAdapter.venue == Venue.PUBLIC


def test_okx_requires_credentials() -> None:
    with pytest.raises(AdapterError, match="credentials missing"):
        OKXUSAdapter(api_key="", secret_key="", passphrase="")


def test_polymarket_requires_credentials() -> None:
    with pytest.raises(AdapterError, match="credentials missing"):
        PolymarketUSAdapter(key_id="", secret_key="")


def test_public_requires_credentials() -> None:
    with pytest.raises(AdapterError, match="credentials missing"):
        PublicAdapter(api_token="")


def test_polymarket_and_public_construct_with_test_creds() -> None:
    from cryptography.hazmat.primitives import serialization

    raw = Ed25519PrivateKey.generate().private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    secret = base64.b64encode(raw).decode()
    pm = PolymarketUSAdapter(key_id="kid", secret_key=secret, allow_live=False)
    assert pm.venue == Venue.POLYMARKET_US
    pub = PublicAdapter(api_token="tok", access_token="bearer", allow_live=False)
    assert pub.venue == Venue.PUBLIC
    assert pub.account_id == "5OH85517"
