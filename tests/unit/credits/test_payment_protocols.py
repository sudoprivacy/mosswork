"""Provider API contracts with generated merchant keys and in-process HTTP transports."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qs, urlencode

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from octop.infra.errors import MossworkError
from octop.infra.payments.merchant import METHODS


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.mark.parametrize("method", list(METHODS))
def test_checkout_callback_query_close_refund_protocol(method, signing_key):
    config = {
        "public_base": "https://billing.test.invalid",
        "app_id": "app",
        "mchid": "m",
        "merchant_serial": "1",
        "platform_serial": "platform",
        "seller_id": "seller",
        "api_key": "fixture",
        "account_id": "account",
        "client_id": "client",
        "webhook_secret": "fixture-hook",
        "api_v3_key": "12345678901234567890123456789012",
        "private_key": signing_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
        "public_key": signing_key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode(),
    }

    def sign(raw):
        return base64.b64encode(signing_key.sign(raw, padding.PKCS1v15(), hashes.SHA256())).decode()

    def wechat_headers(raw):
        stamp = str(int(time.time()))
        return {
            "wechatpay-timestamp": stamp,
            "wechatpay-serial": "platform",
            "wechatpay-nonce": "random",
            "wechatpay-signature": sign(stamp.encode() + b"\nrandom\n" + raw + b"\n"),
        }

    order = {
        "order_no": "order1",
        "principal_micro_cny": 12_340_000,
        "payment_ref": "txn",
        "checkout_id": "checkout",
    }
    tx = {
        "mchid": "m",
        "appid": "app",
        "out_trade_no": "order1",
        "transaction_id": "txn",
        "amount": {"currency": "CNY", "total": 1234},
        "trade_state": "SUCCESS",
    }
    pi = {
        "id": "txn",
        "amount": 12.34,
        "currency": "CNY",
        "merchant_order_id": "order1",
        "status": "SUCCEEDED",
    }
    session = {
        "id": "checkout",
        "client_reference_id": "order1",
        "currency": "cny",
        "payment_status": "paid",
        "status": "complete",
        "amount_total": 1234,
        "payment_intent": "txn",
    }
    requests = []

    def transport(req):
        requests.append(req)
        path = req.url.path
        if method == "stripe":
            assert req.headers["Authorization"] == "Bearer fixture"
            if path == "/v1/refunds":
                assert parse_qs(req.content.decode())["amount"] == ["100"]
                value = {"id": "refund", "status": "succeeded"}
            elif path.endswith("/expire"):
                value = {"id": "checkout", "status": "expired"}
            elif req.method == "POST":
                assert parse_qs(req.content.decode())["line_items[0][price_data][unit_amount]"] == [
                    "1234"
                ]
                value = {"url": "https://checkout.test.invalid", "id": "checkout"}
            else:
                value = session
            return httpx.Response(200, json=value)
        if method == "airwallex":
            if path.endswith("/authentication/login"):
                assert req.headers["x-client-id"] == "client"
                value = {"token": "fixture-token"}
            else:
                assert req.headers["Authorization"] == "Bearer fixture-token"
                if path.endswith("/refunds/create"):
                    assert json.loads(req.content)["amount"] == 1
                    value = {"id": "refund", "status": "SETTLED"}
                elif path.endswith("/checkout_sessions/create"):
                    assert (
                        json.loads(req.content)["payment_intent_data"]["merchant_order_id"]
                        == "order1"
                    )
                    value = {"url": "https://checkout.test.invalid", "id": "checkout"}
                elif path.endswith("/cancel"):
                    value = {"status": "CANCELLED"}
                elif "/payment_intents/" in path:
                    value = pi
                else:
                    value = {"status": "COMPLETED", "payment_intent_id": "txn"}
            return httpx.Response(200, json=value)
        if method.startswith("alipay"):
            fields = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            sig = base64.b64decode(fields.pop("sign"))
            signing_key.public_key().verify(
                sig,
                "&".join(k + "=" + v for k, v in sorted(fields.items())).encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            value = {
                "code": "10000",
                "out_trade_no": "order1",
                "trade_no": "txn",
                "total_amount": "12.34",
                "trade_status": "TRADE_SUCCESS",
            }
            raw = json.dumps(value, separators=(",", ":"))
            name = fields["method"].replace(".", "_") + "_response"
            return httpx.Response(
                200,
                content=(
                    "{"
                    + json.dumps(name)
                    + ":"
                    + raw
                    + ',"sign":'
                    + json.dumps(sign(raw.encode()))
                    + "}"
                ).encode(),
            )
        assert req.headers["authorization"].startswith("WECHATPAY2-SHA256-RSA2048 ")
        if path.endswith("/close"):
            raw = b""
        elif "/refund/" in path:
            raw = json.dumps({"status": "SUCCESS", "refund_id": "refund"}).encode()
        elif req.method == "GET":
            raw = json.dumps(tx).encode()
        else:
            assert json.loads(req.content)["amount"]["total"] == 1234
            raw = json.dumps(
                {"h5_url": "https://checkout.test.invalid", "code_url": "weixin://wxpay/test"}
            ).encode()
        return httpx.Response(200, content=raw, headers=wechat_headers(raw))

    adapter = METHODS[method](method, config, httpx.MockTransport(transport))
    intent = adapter.create_payment(order, return_url="", client_ip="192.0.2.10")
    assert intent.code_url
    if method == "stripe":
        body = json.dumps(
            {"id": "evt", "type": "checkout.session.completed", "data": {"object": session}}
        ).encode()
        stamp = str(int(time.time()))
        sig = hmac.new(b"fixture-hook", stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        hdr = {"stripe-signature": f"t={stamp},v1={sig}"}
    elif method == "airwallex":
        body = json.dumps(
            {
                "id": "evt",
                "name": "payment_intent.succeeded",
                "account_id": "account",
                "data": {"object": pi},
            }
        ).encode()
        stamp = str(int(time.time() * 1000))
        hdr = {
            "x-timestamp": stamp,
            "x-signature": hmac.new(
                b"fixture-hook", stamp.encode() + body, hashlib.sha256
            ).hexdigest(),
        }
    elif method.startswith("alipay"):
        fields = {
            "app_id": "app",
            "seller_id": "seller",
            "notify_id": "evt",
            "total_amount": "12.34",
            "out_trade_no": "order1",
            "trade_no": "txn",
            "trade_status": "TRADE_SUCCESS",
        }
        signature = sign("&".join(k + "=" + v for k, v in sorted(fields.items())).encode())
        body = urlencode({**fields, "sign_type": "RSA2", "sign": signature}).encode()
        hdr = {}
    else:
        nonce = "0123456789ab"
        aad = "transaction"
        cipher = AESGCM(config["api_v3_key"].encode()).encrypt(
            nonce.encode(), json.dumps(tx).encode(), aad.encode()
        )
        body = json.dumps(
            {
                "id": "evt",
                "event_type": "TRANSACTION.SUCCESS",
                "resource": {
                    "algorithm": "AEAD_AES_256_GCM",
                    "nonce": nonce,
                    "associated_data": aad,
                    "ciphertext": base64.b64encode(cipher).decode(),
                },
            }
        ).encode()
        hdr = wechat_headers(body)
    event = adapter.parse_webhook(hdr, body, secret=b"")
    assert (event.paid, event.order_no, event.amount_micro_cny, event.currency) == (
        True,
        "order1",
        12_340_000,
        "CNY",
    )
    with pytest.raises(MossworkError):
        adapter.parse_webhook(
            hdr,
            body.replace(b"12.34", b"15.34") if method.startswith("alipay") else body + b" ",
            secret=b"",
        )
    status = adapter.query(order)
    assert status.paid and status.amount_micro_cny == 12_340_000
    adapter.close(order)
    assert adapter.refund(order, 1_000_000, "refund")
    assert requests
