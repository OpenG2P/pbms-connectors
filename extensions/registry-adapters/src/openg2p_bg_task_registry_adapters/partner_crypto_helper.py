"""DCI envelope sign and verify through fastapi-common partner crypto.

The host process registers its Settings before the adapters run. With
``crypto_backend=partner-mgmt``, fastapi-common signs with the local PKCS#12
key and verifies partner signatures with keys from Partner Management.
The DCI signature is a detached JWS over the raw ``{header, message}``.
"""

import asyncio
import os
import threading
from typing import Any, Dict, Optional

from openg2p_fastapi_common.context import component_registry, config_registry
from openg2p_fastapi_common.service import BaseService

SIGNATURE_DISABLED_MARKER = "signature_validation_disabled"

_LOOP = None
_LOOP_LOCK = threading.Lock()


class PartnerCryptoError(RuntimeError):
    pass


def partner_reference_id(sender_id: str) -> str:
    """Map a DCI sender_id to the Partner Management partner id.

    Same convention as Registry and Bridge: ``PARTNER_<SENDER>``, upper-cased,
    ``-`` and spaces replaced with ``_``.
    """
    raw = (sender_id or "").strip()
    normalised = raw.replace("-", "_").replace(" ", "_").upper()
    if normalised.startswith("PARTNER_"):
        return normalised
    return f"PARTNER_{normalised}" if normalised else ""


def partner_id() -> str:
    config = _registered_config()
    configured = getattr(config, "partner_id", None) if config is not None else None
    value = configured or _env(
        "BG_TASK_CELERY_WORKERS_PARTNER_ID",
        "STAFF_PORTAL_API_PARTNER_ID",
    )
    return (value or "PBMS").strip() or "PBMS"


def dci_receiver_id() -> str:
    return (os.environ.get("PBMS_DCI_RECEIVER_ID") or "REGISTRY").strip() or "REGISTRY"


class PartnerCryptoHelper(BaseService):
    """Signs and verifies the DCI envelope signature.

    Backend-agnostic: the crypto helper is selected by ``crypto_backend``
    (``partner-mgmt`` by default). Registry adapters are synchronous, so the
    public methods run the fastapi-common coroutine on a private loop.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # Import after the host Settings is registered. PyJWTCryptoHelper reads
        # the signing key from that Settings object at import.
        from openg2p_fastapi_common.crypto import CryptoFactory

        config = _registered_config()
        backend = getattr(config, "crypto_backend", None) if config is not None else None
        self.crypto_helper = CryptoFactory.build(backend=backend)

    def generate_signature(self, header, message) -> str:
        signature_payload: Dict[str, Any] = {
            "header": _as_dict(header),
            "message": _as_dict(message),
        }
        try:
            signature = _run(
                self.crypto_helper.create_jwt_token(
                    payload=signature_payload,
                    include_payload=False,
                    include_certificate=False,
                    include_cert_hash=False,
                    km_app_id=signature_payload["header"].get("sender_id"),
                    km_ref_id=signature_payload["header"].get("receiver_id"),
                )
            )
        except Exception as exc:
            raise PartnerCryptoError(f"Could not sign DCI search: {exc}") from exc
        if not signature:
            raise PartnerCryptoError("DCI search signature is empty")
        return signature

    def validate_signature(
        self,
        signature: str,
        raw_header: Dict[str, Any],
        raw_message: Dict[str, Any],
    ) -> bool:
        """Verify the DCI envelope over the raw ``{header, message}``.

        Reparsed models would reserialise through pydantic and diverge from
        the bytes the partner signed.
        """
        if not signature or signature == SIGNATURE_DISABLED_MARKER:
            raise PartnerCryptoError("DCI response signature is missing")
        signature_payload: Dict[str, Any] = {
            "header": raw_header,
            "message": raw_message,
        }
        return self.validate_detached_signature(
            signature,
            signature_payload,
            partner_reference_id((raw_header or {}).get("sender_id", "")),
            km_app_id=(raw_header or {}).get("receiver_id"),
        )

    def validate_detached_signature(
        self,
        signature: str,
        signature_payload: Any,
        partner_reference: str,
        km_app_id: Optional[str] = None,
    ) -> bool:
        try:
            signature_valid = _run(
                self.crypto_helper.verify_jwt(
                    orig_jwt=signature,
                    payload=signature_payload,
                    km_app_id=km_app_id,
                    km_ref_id=partner_reference,
                )
            )
        except Exception as exc:
            raise PartnerCryptoError(
                f"DCI response signature rejected: {exc}"
            ) from exc
        if not signature_valid:
            raise PartnerCryptoError(
                f"DCI response signature did not verify for {partner_reference}"
            )
        return True


def get_partner_crypto_helper() -> PartnerCryptoHelper:
    helper = PartnerCryptoHelper.get_component()
    if helper is None:
        helper = PartnerCryptoHelper()
    return helper


def reset_crypto() -> None:
    from openg2p_fastapi_common.crypto import CryptoHelper

    component_registry[:] = [
        component
        for component in component_registry
        if not isinstance(component, (PartnerCryptoHelper, CryptoHelper))
    ]


def _as_dict(value) -> Dict[str, Any]:
    if hasattr(value, "model_dump"):
        return value.model_dump(by_alias=True)
    return value or {}


def _registered_config():
    configs = config_registry.get() or []
    return configs[0] if configs else None


def _env(*names: str) -> str:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return ""


def _run(coro):
    """Run a fastapi-common coroutine from sync adapter code.

    Staff API calls DCI search from a running event loop, so the coroutine
    always runs on a private loop thread. PartnerMgmtKeyStore locks stay on
    that loop.
    """
    loop = _crypto_loop()
    return asyncio.run_coroutine_threadsafe(coro, loop).result()


def _crypto_loop():
    global _LOOP
    with _LOOP_LOCK:
        if _LOOP is None:
            _LOOP = asyncio.new_event_loop()
            thread = threading.Thread(
                target=_LOOP.run_forever, name="pbms-crypto", daemon=True
            )
            thread.start()
        return _LOOP
