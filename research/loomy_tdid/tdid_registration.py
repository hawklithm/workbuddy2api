"""Connect observed device identity, collected fields and registration assembly."""

from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from pathlib import Path

try:
    from .tdid_codec import (build_observed_payload, build_observed_registration_request,
                             load_or_create_observed_uuid)
except ImportError:
    from tdid_codec import (build_observed_payload, build_observed_registration_request,
                            load_or_create_observed_uuid)


@dataclass(frozen=True, repr=False)
class PreparedRegistration:
    """Sensitive payload and request; intentionally omit values from repr."""
    payload: dict
    request: dict


def prepare_observed_registration(*, channel: str, storage: MutableMapping[str, str],
                                  random_value: Callable[[], float], timestamp_ms: int,
                                  sdk_path: Path, device_fields: dict, sdk_info: dict,
                                  product_info: dict, client_info: dict, statistics_info: dict,
                                  extra_ids: dict, flags: int, require_type: int) -> PreparedRegistration:
    """Prepare from caller-supplied sections; never sends a registration request."""
    if not isinstance(device_fields, dict):
        raise ValueError('device fields must be an object')
    seed = load_or_create_observed_uuid(storage, channel, random_value)
    if '1' in device_fields and device_fields['1'] != seed:
        raise ValueError('device identity does not match the stored seed')
    fields = {'1': seed, **device_fields}
    payload = build_observed_payload(timestamp_ms=timestamp_ms, sdk_info=sdk_info, device_obj=fields,
                                     product_info=product_info, client_info=client_info,
                                     statistics_info=statistics_info, extra_ids=extra_ids,
                                     flags=flags, require_type=require_type)
    request = build_observed_registration_request(payload=payload, uuid_seed=seed, channel=channel,
                                                  sdk_path=sdk_path)
    return PreparedRegistration(payload=payload, request=request)
