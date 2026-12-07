import base64
from dataclasses import replace

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.utils.crypto import salted_hmac

from .identity import ServiceError
from .models import ModelCredential


def cipher():
    derived = salted_hmac(
        "enterprise.expert-model-key", "v1", secret=settings.SECRET_KEY, algorithm="sha256"
    )
    return Fernet(base64.urlsafe_b64encode(derived.digest()))


def bind_model_key(agent, ref, key, endpoint):
    provider = ref.split("/", 1)[0]
    record, _ = ModelCredential.objects.update_or_create(
        agent=agent,
        provider=provider,
        endpoint=endpoint,
        defaults={"ciphertext": cipher().encrypt(key.encode()).decode()},
    )
    return record.pk


def apply_model_key(agent_id, credential_id, provider):
    record = ModelCredential.objects.filter(
        pk=credential_id, agent_id=agent_id, provider=provider.id, endpoint=provider.base_url
    ).first()
    if not record:
        raise ServiceError("供应商地址或专家凭证已变更，请在 Enterprise 重新绑定密钥并发布。", 409)
    try:
        key = cipher().decrypt(record.ciphertext.encode()).decode()
    except InvalidToken:
        raise ServiceError("专家凭证无法解密，请在 Enterprise 重新配置。", 409) from None
    return replace(
        provider,
        api_key=key,
        headers={
            k: v
            for k, v in provider.headers.items()
            if k.lower() not in {"authorization", "x-api-key", "api-key"}
        },
    )
