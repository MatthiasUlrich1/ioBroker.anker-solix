#!/usr/bin/env python3
"""Bridge between ioBroker adapter and Anker Solix API (same library as HA integration)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import sys
from pathlib import Path
from typing import Any

from aiohttp import ClientSession

# solixapi is vendored from https://github.com/thomluther/ha-anker-solix
sys.path.insert(0, str(Path(__file__).parent))

from entity_groups import (
    GROUP_ENERGY_DETAIL,
    GROUP_ENERGY_STATISTICS,
    GROUP_ENERGY_STATISTICS_MONTH,
    GROUP_ENERGY_STATISTICS_WEEK,
    GROUP_ENERGY_STATISTICS_YEAR,
    enabled_entity_groups,
)
from combiner_soc import enrich_combiner_soc
from energy_statistics import (
    build_site_combiner_device_present,
    build_site_has_combiner,
    device_exposes_energy_statistics,
)
from entities import (  # noqa: E402
    COMBINER,
    SOLARBANK,
    controls_for_type,
    enrich_combiner_station_fields,
    extract_entities,
    max_total_ac_output_options,
    parse_usage_mode_set_value,
    should_include_device,
    usage_mode_name,
    writable_controls_for_device,
)
from ha_api_client import (  # noqa: E402
    DEFAULT_DELAY_TIME,
    DEFAULT_EXCLUDE_CATEGORIES,
    IoBrokerAnkerApiClient,
)
from solixapi.export import AnkerSolixApiExport  # noqa: E402
from solixapi import errors  # noqa: E402
from solixapi.api import AnkerSolixApi  # noqa: E402
from datetime import datetime

from solixapi.apitypes import (  # noqa: E402
    ApiCategories,
    SolixDeviceType,
    SolixParmType,
    Solarbank2Timeslot,
    SolarbankRatePlan,
    SolarbankUsageMode,
)
from solixapi.mqtt_factory import SolixMqttDeviceFactory  # noqa: E402
from solixapi.mqttcmdmap import SolixMqttCommands  # noqa: E402

_LOGGER = logging.getLogger("anker-solix-bridge")

DEFAULT_EXCLUDE = DEFAULT_EXCLUDE_CATEGORIES


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return str(value)


def device_info(ctx_id: str, data: dict) -> dict[str, str | int]:
    dev_type = str(data.get("type") or data.get("device_type") or "unknown").lower()
    name = (
        data.get("device_name")
        or data.get("site_name")
        or data.get("alias")
        or ctx_id
    )
    generation = data.get("generation")
    return {
        "id": ctx_id,
        "type": dev_type,
        "name": str(name),
        "site_id": str(data.get("site_id") or ""),
        "model": str(
            data.get("model")
            or data.get("device_pn")
            or data.get("product_code")
            or ""
        ),
        "device_pn": str(data.get("device_pn") or data.get("product_code") or ""),
        "station_sn": str(data.get("station_sn") or ""),
        "generation": int(generation) if generation is not None else 0,
    }


def _is_captcha_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "100032" in text or "captcha" in text


def _auth_error_message(
    api: AnkerSolixApi, country: str, email: str, *, captcha: bool = False
) -> str:
    if captcha:
        return (
            "Anker cloud requires captcha verification for API login (100032). "
            "Log in with the official Anker/Solix app on the same network, wait a few minutes, "
            "then restart the adapter. Avoid VPN on the ioBroker host. "
            "If Home Assistant (ha-anker-solix) works on the same account, copy its login cache "
            f"file to this instance authcache folder as {email}.json "
            "(HA path: custom_components/anker_solix/solixapi/authcache/ or integration storage). "
            f"Country in config must match the account ({country})."
        )
    resp = getattr(api.apisession, "_login_response", None) or {}
    detail = resp.get("msg") or resp.get("message") or ""
    base = "Authentication failed"
    if detail:
        base = f"{base}: {detail}"
    return (
        f"{base} (country={country}). "
        "Check Anker app e-mail/password and country code in adapter config."
    )


def _purge_invalid_auth_cache(api: AnkerSolixApi) -> None:
    """Remove login cache if it cannot yield a valid session (forces clean re-login)."""
    auth_path = Path(getattr(api.apisession, "_authFile", "") or "")
    if not auth_path.is_file():
        return
    try:
        data = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    if data.get("user_id") and data.get("auth_token"):
        return
    with contextlib.suppress(OSError):
        auth_path.unlink()
    _LOGGER.warning("Removed invalid Anker login cache: %s", auth_path)


async def _get_api(config: dict) -> tuple[AnkerSolixApi, ClientSession]:
    email = str(config.get("username") or "").strip()
    password = str(config.get("password") or "")
    country = (config.get("country") or "DE").upper()
    if not email or not password:
        raise errors.InvalidCredentialsError("Username or password empty in adapter config")

    cache_dir = Path(config.get("cacheDir") or Path(__file__).parent / "authcache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    session = ClientSession()
    api = AnkerSolixApi(email, password, country, session, _LOGGER)
    api.apisession._authFile = str(cache_dir / f"{email}.json")
    api.apisession.requestDelay(float(config.get("requestDelay") or DEFAULT_DELAY_TIME))

    _purge_invalid_auth_cache(api)
    try:
        if not await api.async_authenticate():
            if not await api.async_authenticate(restart=True):
                raise errors.InvalidCredentialsError(
                    _auth_error_message(api, country, email)
                )
    except errors.CaptchaRequiredError:
        raise errors.CaptchaRequiredError(
            _auth_error_message(api, country, email, captcha=True)
        ) from None
    except errors.AnkerSolixError as exc:
        if _is_captcha_error(exc):
            raise errors.CaptchaRequiredError(
                _auth_error_message(api, country, email, captcha=True)
            ) from exc
        raise
    return api, session


def _control_context(api: AnkerSolixApi, device_id: str) -> tuple[str, str, str, dict]:
    """Resolve site_id, station/control SN, and device cache entry (HA multisystem logic)."""
    device = api.devices.get(device_id) or api.sites.get(device_id) or {}
    site_id = str(device.get("site_id") or device_id)
    dev_type = str(device.get("type") or "").lower()
    station_sn = str(device.get("station_sn") or "")
    if dev_type == COMBINER or dev_type == SolixDeviceType.COMBINER_BOX.value:
        control_sn = device_id
    elif station_sn:
        control_sn = station_sn
    else:
        control_sn = device_id
    return site_id, control_sn, device_id, device


def _seed_device_context(api: AnkerSolixApi, device_id: str, config: dict) -> None:
    """Populate API device cache from adapter poll context (avoids extra site refresh on set)."""
    meta = config.get("deviceContext") or {}
    if not meta:
        return
    dev_type = str(meta.get("type") or "").lower()
    entry = {
        "device_sn": device_id,
        "type": dev_type,
        "site_id": meta.get("site_id") or "",
        "device_pn": meta.get("device_pn") or "",
        "product_code": meta.get("device_pn") or "",
        "station_sn": meta.get("station_sn") or "",
        "generation": int(meta.get("generation") or 0),
        "mqtt_supported": True,
    }
    if dev_type == COMBINER:
        cached = api.devices.get(device_id) or {}
        for key in ("all_power_limit", "max_load_total", "power_limit_option"):
            if key in cached:
                entry[key] = cached[key]
    api.devices[device_id] = {**(api.devices.get(device_id) or {}), **entry}
    site_id = entry.get("site_id")
    if site_id and site_id not in api.sites:
        api.sites[site_id] = {"site_id": site_id}


async def _ensure_mqtt(api: AnkerSolixApi) -> bool:
    try:
        session = await api.startMqttSession()
        return session is not None and session.is_connected()
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("MQTT session unavailable for control: %s", exc)
        return False


def _mqtt_command_reject_reason(
    api: AnkerSolixApi,
    device_sn: str,
    cmd: str,
    ha_client: IoBrokerAnkerApiClient | None,
    *,
    require_live_data: bool = False,
) -> str | None:
    """Return a short reason when MQTT command cannot be sent, else None."""
    dev = api.devices.get(device_sn) or {}
    if dev.get("is_passive"):
        return (
            "charger is passive/local (Anker app: cloud control active, device online)"
        )
    if not dev.get("mqtt_supported") and not dev.get("mqtt_data"):
        return "no MQTT data for device (enable MQTT in adapter, wait for poll)"
    mdev = (ha_client.get_mqtt_device(device_sn) if ha_client else None) or (
        SolixMqttDeviceFactory(api, device_sn).create_device()
    )
    if not mdev:
        return "MQTT device unknown (model not in map or SN missing in account)"
    if cmd not in (mdev.controls or {}):
        return f"command not supported for model {mdev.pn}"
    if mdev.is_passive():
        return "charger is in passive/local mode (MQTT control blocked)"
    if not api.mqttsession or not api.mqttsession.is_connected():
        return "MQTT session not connected"
    if require_live_data and not mdev.mqttdata and not mdev.is_subscribed():
        return "no live MQTT status from charger yet (device offline or not subscribed)"
    return None


async def _mqtt_command(
    api: AnkerSolixApi,
    device_sn: str,
    cmd: str,
    value: int,
    parm: str,
    ha_client: IoBrokerAnkerApiClient | None = None,
    parm_map: dict[str, Any] | None = None,
) -> bool:
    mdev = (ha_client.get_mqtt_device(device_sn) if ha_client else None) or (
        SolixMqttDeviceFactory(api, device_sn).create_device()
    )
    if not mdev or cmd not in (mdev.controls or {}):
        return False
    if mdev.is_passive():
        return False
    if ha_client:
        if not api.mqttsession or not api.mqttsession.is_connected():
            await ha_client.check_mqtt_session()
    elif not await _ensure_mqtt(api):
        return False
    resp = await mdev.run_command(
        cmd=cmd,
        value=value,
        parm=parm,
        parm_map=parm_map,
    )
    # None = validation/publish failed; {} = success without mock state fields (e.g. EV mode)
    return resp is not None


# Combiner parallel max load via MQTT (discrete steps only; arbitrary watts need schedule API).
_DEFAULT_PARALLEL_MQTT_OPTIONS = [1200, 2400, 3600, 4800]

# Min interval between EV mode MQTT commands (avoid broker / device spam).
_EV_CHARGER_MODE_MIN_SEC = 12.0
_ev_charger_mode_last: dict[str, float] = {}


def _schedule_device_candidates(
    api: AnkerSolixApi, site_id: str, device_id: str, device: dict
) -> list[str]:
    """Device SNs to try for param_type 6 (manual preset); combiner first, then main solarbank."""
    seen: set[str] = set()
    order: list[str] = []

    def add(sn: str | None) -> None:
        if sn and sn not in seen:
            seen.add(sn)
            order.append(sn)

    add(device_id)
    dev_type = str(device.get("type") or "").lower()
    if dev_type == COMBINER or dev_type == SolixDeviceType.COMBINER_BOX.value:
        station_sn = str(device.get("station_sn") or "")
        add(station_sn if station_sn else None)
        for sn, dev in api.devices.items():
            if (dev.get("site_id") or "") != site_id:
                continue
            if str(dev.get("type") or "").lower() != SOLARBANK:
                continue
            if int(dev.get("generation") or 0) < 2:
                continue
            sb_station = str(dev.get("station_sn") or "")
            if not sb_station or sb_station == sn:
                add(sn)
    return order


async def _ensure_device_schedule(
    api: AnkerSolixApi, site_id: str, device_sn: str
) -> None:
    """Load schedule into API cache before set_sb2_home_load (avoids invalid param_data / 10004)."""
    dev = api.devices.get(device_sn) or {}
    if dev.get("schedule"):
        return
    try:
        await api.get_device_parm(
            siteId=site_id,
            paramType=SolixParmType.SOLARBANK_2_SCHEDULE.value,
            deviceSn=device_sn,
        )
    except errors.RequestError:
        pass
    if not (api.devices.get(device_sn) or {}).get("schedule"):
        # get_device_home_load is SB1-only; SB2+/SB3 use get_device_parm (param 2) above
        if int((api.devices.get(device_sn) or {}).get("generation") or 0) < 2:
            with contextlib.suppress(errors.RequestError):
                await api.get_device_load(siteId=site_id, deviceSn=device_sn)


def _parallel_mqtt_options(api: AnkerSolixApi, control_sn: str, device: dict) -> list[int]:
    dev = api.devices.get(control_sn) or device
    raw = dev.get("max_load_parallel_options")
    if isinstance(raw, list) and raw:
        opts = sorted({int(x) for x in raw if str(x).isdigit()})
        if opts:
            return opts
    return list(_DEFAULT_PARALLEL_MQTT_OPTIONS)


async def _set_ac_output_via_schedule(
    api: AnkerSolixApi,
    site_id: str,
    device_id: str,
    device: dict,
    limit: int,
    *,
    with_manual_mode: bool = True,
) -> bool:
    """Manual schedule export (param_type 6) — arbitrary W without MQTT (AnkerSolix2 / set_output_power)."""
    for sn in _schedule_device_candidates(api, site_id, device_id, device):
        await _ensure_device_schedule(api, site_id, sn)
        cached = (api.devices.get(sn) or {}).get("schedule") or {}
        has_plan = bool(
            cached.get(SolarbankRatePlan.manual) or cached.get("custom_rate_plan")
        )
        kwargs: dict[str, Any] = {"siteId": site_id, "deviceSn": sn}
        if with_manual_mode:
            kwargs["usage_mode"] = SolarbankUsageMode.manual.value
        if not has_plan:
            kwargs["set_slot"] = Solarbank2Timeslot(
                start_time=datetime.strptime("00:00", "%H:%M"),
                end_time=datetime.strptime("23:59", "%H:%M"),
                appliance_load=limit,
            )
        else:
            kwargs["preset"] = limit
        try:
            resp = await api.set_sb2_home_load(**kwargs)
            if isinstance(resp, dict):
                _LOGGER.info(
                    "ac_output_limit %sW via schedule API (device_sn=%s)",
                    limit,
                    sn,
                )
                return True
        except errors.ItemNotFoundError:
            continue
        _LOGGER.debug(
            "set_sb2_home_load preset=%sW rejected for device_sn=%s",
            limit,
            sn,
        )
    return False


def _stamp_max_total_ac_output_cache(
    api: AnkerSolixApi,
    site_id: str,
    device_id: str,
    device: dict,
    limit: int,
    ha_client: IoBrokerAnkerApiClient | None = None,
) -> list[str]:
    """Persist MQTT-applied grid max AC in bridge cache (cloud all_power_limit may differ)."""
    from max_total_ac_cache import stamp_max_total_ac_for_site  # noqa: PLC0415

    sns = stamp_max_total_ac_for_site(api, site_id, device_id, device, limit)
    if ha_client:
        ha_client.record_max_total_ac_applied(sns, limit)
    return sns


async def _refresh_max_load_mqtt_status(
    api: AnkerSolixApi,
    ha_client: IoBrokerAnkerApiClient | None,
    device_sns: list[str],
) -> None:
    """Ask devices for fresh MQTT status after max-load change."""
    if not ha_client:
        return
    for sn in device_sns:
        mdev = ha_client.get_mqtt_device(sn)
        if not mdev:
            continue
        with contextlib.suppress(Exception):
            await mdev.status_request()
    with contextlib.suppress(Exception):
        api.update_device_mqtt()
    if ha_client:
        ha_client.reapply_max_total_ac_stamps()


async def _mqtt_max_load_parallel(
    api: AnkerSolixApi,
    site_id: str,
    limit: int,
    primary_sn: str,
    ha_client: IoBrokerAnkerApiClient | None = None,
) -> bool:
    """HA max_load_total: parallel max load on combiner or any site solarbank."""
    if await _mqtt_command(
        api,
        primary_sn,
        SolixMqttCommands.sb_max_load_parallel,
        limit,
        "set_max_load",
        ha_client=ha_client,
    ):
        return True
    for sn, dev in api.devices.items():
        if (dev.get("site_id") or "") != site_id:
            continue
        if str(dev.get("type") or "").lower() != SOLARBANK:
            continue
        if sn == primary_sn:
            continue
        if await _mqtt_command(
            api,
            sn,
            SolixMqttCommands.sb_max_load_parallel,
            limit,
            "set_max_load",
            ha_client=ha_client,
        ):
            return True
    return False


async def _api_set_ac_output_only(
    api: AnkerSolixApi,
    site_id: str,
    device_sn: str,
    limit: int,
    device: dict,
) -> bool:
    """Apply AC output limit without follow-up get_power_limit (avoids 10004 on some sites)."""
    dev = api.devices.get(device_sn, {}) | device
    dev_type = str(dev.get("type") or "").lower()
    use_parm = (
        dev_type in (COMBINER, SolixDeviceType.COMBINER_BOX.value)
        or dev.get("station_sn")
        or int(dev.get("generation") or 0) >= 3
    )
    try:
        if use_parm:
            resp = await api.set_device_parm(
                siteId=site_id,
                paramType=SolixParmType.SOLARBANK_POWER_LIMIT.value,
                paramData={
                    "power_limit": {"limit": limit, "limit_real": limit},
                },
                deviceSn=device_sn,
            )
            return isinstance(resp, dict)
        resp = await api.set_device_attributes(
            deviceSn=device_sn,
            attributes={"power_limit": limit},
        )
        return isinstance(resp, dict)
    except errors.ItemNotFoundError:
        return False


async def _set_ac_output_limit(
    api: AnkerSolixApi,
    site_id: str,
    control_sn: str,
    device_id: str,
    device: dict,
    limit: int,
    ha_client: IoBrokerAnkerApiClient | None = None,
    api_only: bool = False,
) -> Any:
    """Set AC export/output limit via schedule API (arbitrary W). Never uses MQTT max total AC."""
    dev_type = str(device.get("type") or "").lower()
    station_sn = device.get("station_sn")
    generation = int(device.get("generation") or 0)
    multisystem = dev_type == COMBINER or "all_power_limit" in device
    use_schedule_api = (
        multisystem or bool(station_sn) or generation >= 3
    )
    schedule_ok = False

    if use_schedule_api and not api_only:
        schedule_ok = await _set_ac_output_via_schedule(
            api, site_id, device_id, device, limit, with_manual_mode=True
        )

    api_ok = False
    if not schedule_ok and not api_only:
        api_sn = (
            control_sn
            if multisystem or station_sn or generation >= 3
            else device_id
        )
        api_ok = await _api_set_ac_output_only(api, site_id, api_sn, limit, device)

    if api_only and api_ok:
        return {"api": True, "curtailment_api_only": True}
    if schedule_ok:
        return {"schedule": True, "preset": limit, "api": api_ok}
    if api_ok:
        return {"api": True}
    hint = (
        "schedule/API failed for ac_output_limit"
        if use_schedule_api
        else "ac_output_limit rejected (check device online)"
    )
    raise RuntimeError(hint)


async def _api_set_ac_input_only(
    api: AnkerSolixApi,
    device_sn: str,
    limit: int,
) -> bool:
    """Set AC charge limit via device attributes only (no get_power_limit refresh)."""
    try:
        resp = await api.set_device_attributes(
            deviceSn=device_sn,
            attributes={"ac_power_limit": limit},
        )
        return isinstance(resp, dict)
    except errors.ItemNotFoundError:
        return False


async def _set_ac_charge_limit(
    api: AnkerSolixApi,
    site_id: str,
    device_id: str,
    limit: int,
    ha_client: IoBrokerAnkerApiClient | None = None,
) -> Any:
    """HA preset_ac_input_limit: sb_ac_input_limit (SB2/3) or ac_charge_limit MQTT, then API."""
    device = api.devices.get(device_id) or {}
    if str(device.get("type") or "").lower() == COMBINER:
        try:
            resp = await api.set_power_limit(
                siteId=site_id,
                deviceSn=device_id,
                ac_input=limit,
            )
            if resp is not False:
                return resp
        except errors.ItemNotFoundError:
            pass
    mqtt_cmds = (
        (SolixMqttCommands.sb_ac_input_limit, "set_ac_input_limit"),
        (SolixMqttCommands.ac_charge_limit, "set_ac_input_limit"),
    )
    for cmd, parm in mqtt_cmds:
        if await _mqtt_command(
            api, device_id, cmd, limit, parm, ha_client=ha_client
        ):
            await _api_set_ac_input_only(api, device_id, limit)
            return {"mqtt": True, "cmd": cmd}
    # PPS (C300X etc.) only honour the MQTT command. Cloud attribute writes
    # can return OK while the power station stays unchanged.
    if str(device.get("type") or "").lower() in {"pps", "solarbank_pps"}:
        raise RuntimeError(
            "ac_input_limit rejected (MQTT control failed; ensure MQTT is on and device is online)"
        )
    api_ok = await _api_set_ac_input_only(api, device_id, limit)
    if api_ok:
        return {"api": True}
    try:
        resp = await api.set_power_limit(
            siteId=site_id,
            deviceSn=device_id,
            ac_input=limit,
        )
        if resp is not False:
            return resp
    except errors.ItemNotFoundError:
        pass
    raise RuntimeError(
        "ac_charge_limit rejected (MQTT/API failed; ensure MQTT is on and device is online)"
    )


async def _set_ev_charger_mode(
    api: AnkerSolixApi,
    device_id: str,
    value: Any,
    ha_client: IoBrokerAnkerApiClient | None = None,
) -> dict[str, Any]:
    """HA-aligned EV charge mode (MQTT ev_charger_mode_select only, no cloud schedule API)."""
    import time

    from ev_charger_mode import parse_ev_charger_mode_set  # noqa: PLC0415

    now = time.monotonic()
    last = _ev_charger_mode_last.get(device_id, 0.0)
    if now - last < _EV_CHARGER_MODE_MIN_SEC:
        wait = int(_EV_CHARGER_MODE_MIN_SEC - (now - last) + 0.5)
        raise RuntimeError(
            f"ev_charger_mode: please wait {wait}s before the next command (MQTT rate limit)"
        )
    mode_val = parse_ev_charger_mode_set(value)
    reject = _mqtt_command_reject_reason(
        api,
        device_id,
        SolixMqttCommands.ev_charger_mode_select,
        ha_client,
        require_live_data=True,
    )
    if reject:
        raise RuntimeError(f"ev_charger_mode rejected: {reject}")
    if not await _mqtt_command(
        api,
        device_id,
        SolixMqttCommands.ev_charger_mode_select,
        mode_val,
        "set_ev_charger_mode",
        ha_client=ha_client,
    ):
        reject = _mqtt_command_reject_reason(
            api,
            device_id,
            SolixMqttCommands.ev_charger_mode_select,
            ha_client,
            require_live_data=True,
        )
        raise RuntimeError(
            f"ev_charger_mode rejected: {reject or 'MQTT publish failed (see log)'}"
        )
    _ev_charger_mode_last[device_id] = now
    with contextlib.suppress(Exception):
        await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.realtime_trigger,
            1,
            "set_realtime_trigger",
            ha_client=ha_client,
        )
    return {"mqtt": True, "ev_charger_mode": str(value)}


async def _set_ev_charger_schedule_control(
    api: AnkerSolixApi,
    device_id: str,
    control: str,
    value: Any,
    ha_client: IoBrokerAnkerApiClient | None = None,
    config: dict | None = None,
) -> dict[str, Any]:
    """HA-aligned EV schedule/automation via MQTT (A5191)."""
    from ev_charger_schedule import (  # noqa: PLC0415
        _TIME_CONTROLS,
        _WEEKEND_MODE_CONTROL,
        ev_charger_control_writable,
        parse_ev_charger_control_set,
    )

    device = api.devices.get(device_id) or {}
    mdev = (ha_client.get_mqtt_device(device_id) if ha_client else None) or (
        SolixMqttDeviceFactory(api, device_id).create_device()
    )
    if not ev_charger_control_writable(control, device, config, mdev):
        raise RuntimeError(
            f"{control} rejected (enable MQTT, device online, feature supported)"
        )

    if control in _TIME_CONTROLS or control == _WEEKEND_MODE_CONTROL:
        if not mdev or not hasattr(mdev, "set_ev_charger_schedule"):
            raise RuntimeError(f"{control} rejected: MQTT schedule not supported")
        kwargs: dict[str, Any] = {}
        if control in _TIME_CONTROLS:
            kwargs[_TIME_CONTROLS[control]] = str(
                parse_ev_charger_control_set(control, value, device)[2]
            )
        else:
            _, _, mode_name = parse_ev_charger_control_set(control, value, device)
            kwargs["weekend_mode"] = mode_name
        if await mdev.set_ev_charger_schedule(**kwargs) is None:
            raise RuntimeError(f"{control} rejected: MQTT schedule update failed")
    else:
        from ev_charger_comfort import (  # noqa: PLC0415
            build_ev_light_off_schedule_parm_map,
            is_ev_light_off_schedule_command,
        )
        from ev_charger_load import (  # noqa: PLC0415
            build_ev_load_balancing_parm_map,
            is_ev_load_balancing_command,
        )
        from ev_charger_power import (  # noqa: PLC0415
            build_ev_solar_charging_parm_map,
            is_ev_solar_charging_command,
        )

        cmd, parm, mqtt_val = parse_ev_charger_control_set(control, value, device)
        reject = _mqtt_command_reject_reason(api, device_id, cmd, ha_client)
        if reject:
            raise RuntimeError(f"{control} rejected: {reject}")
        multi_parm = (
            is_ev_solar_charging_command(cmd)
            or is_ev_load_balancing_command(cmd)
            or is_ev_light_off_schedule_command(cmd)
        )
        if multi_parm and mdev:
            if is_ev_solar_charging_command(cmd):
                parm_map = build_ev_solar_charging_parm_map(parm, mqtt_val, device, mdev)
            elif is_ev_load_balancing_command(cmd):
                parm_map = build_ev_load_balancing_parm_map(parm, mqtt_val, device, mdev)
            else:
                parm_map = build_ev_light_off_schedule_parm_map(
                    parm, mqtt_val, device, mdev
                )
            if ha_client:
                if not api.mqttsession or not api.mqttsession.is_connected():
                    await ha_client.check_mqtt_session()
            elif not await _ensure_mqtt(api):
                raise RuntimeError(f"{control} requires an active MQTT session")
            ok = (await mdev.run_command(cmd=cmd, parm_map=parm_map)) is not None
        else:
            ok = await _mqtt_command(
                api, device_id, cmd, mqtt_val, parm, ha_client=ha_client
            )
        if not ok:
            reject = _mqtt_command_reject_reason(api, device_id, cmd, ha_client)
            raise RuntimeError(
                f"{control} rejected: {reject or 'MQTT publish failed (see log)'}"
            )

    with contextlib.suppress(Exception):
        await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.realtime_trigger,
            1,
            "set_realtime_trigger",
            ha_client=ha_client,
        )
    return {"mqtt": True, control: str(value)}


async def _set_preset_usage_mode(
    api: AnkerSolixApi,
    site_id: str,
    device_id: str,
    device: dict,
    value: Any,
) -> Any:
    """HA preset_usage_mode via set_sb2_home_load (combiner or main solarbank)."""
    mode_name = parse_usage_mode_set_value(value)
    usage_mode = getattr(SolarbankUsageMode, mode_name, None)
    if usage_mode is None:
        raise ValueError(f"Unsupported usage mode: {mode_name}")
    options = api.solarbank_usage_mode_options(deviceSn=device_id)
    if mode_name not in options and mode_name != SolarbankUsageMode.manual.name:
        raise ValueError(
            f"Usage mode '{mode_name}' not available for this system (options: {sorted(options)})"
        )
    if usage_mode == SolarbankUsageMode.backup:
        return await api.set_sb2_ac_charge(
            siteId=site_id,
            deviceSn=device_id,
            backup_switch=True,
        )
    current = usage_mode_name(device.get("preset_usage_mode")) or usage_mode_name(
        (device.get("schedule") or {}).get("mode_type")
    )
    if current == SolarbankUsageMode.backup.name:
        await api.set_sb2_ac_charge(
            siteId=site_id,
            deviceSn=device_id,
            backup_switch=False,
            test_schedule=device.get("schedule") or {},
        )
    return await api.set_sb2_home_load(
        siteId=site_id,
        deviceSn=device_id,
        usage_mode=usage_mode.value,
    )


async def _set_station_soc_limit(
    api: AnkerSolixApi,
    site_id: str,
    device_sn: str,
    control: str,
    value: int,
) -> bool | dict:
    """Set station-wide upper/lower SOC limit via parameter type 18."""

    if control not in ("charge_upper_limit", "discharge_lower_limit"):
        raise ValueError(f"Unsupported SOC limit control: {control}")

    if value < 0 or value > 100:
        raise ValueError(f"{control} must be between 0 and 100")

    current = await api.get_device_parm(
        siteId=site_id,
        paramType=SolixParmType.SOLARBANK_STATION.value,
        deviceSn=device_sn or None,
    )

    param_data = (current or {}).get("param_data") or {}

    if not isinstance(param_data, dict) or not param_data:
        raise RuntimeError("Could not load station parameter block (param_type 18)")

    try:
        current_upper = int(param_data.get("charge_upper_limit"))
    except (TypeError, ValueError):
        current_upper = None

    try:
        current_lower = int(param_data.get("discharge_lower_limit"))
    except (TypeError, ValueError):
        current_lower = None

    if control == "charge_upper_limit":
        if current_lower is not None and value <= current_lower:
            raise ValueError(
                f"charge_upper_limit ({value}) must be greater than "
                f"discharge_lower_limit ({current_lower})"
            )
    else:
        if current_upper is not None and value >= current_upper:
            raise ValueError(
                f"discharge_lower_limit ({value}) must be lower than "
                f"charge_upper_limit ({current_upper})"
            )

    new_param_data = dict(param_data)
    new_param_data[control] = value

    result = await api.set_device_parm(
        siteId=site_id,
        paramData=new_param_data,
        paramType=SolixParmType.SOLARBANK_STATION.value,
        deviceSn=device_sn or None,
    )

    if result is False:
        raise RuntimeError(f"{control} was rejected by station parameter API")

    refreshed = await api.get_device_parm(
        siteId=site_id,
        paramType=SolixParmType.SOLARBANK_STATION.value,
        deviceSn=device_sn or None,
    )

    refreshed_data = (refreshed or {}).get("param_data") or {}
    actual = refreshed_data.get(control)

    if actual is not None and str(actual) != str(value):
        raise RuntimeError(
            f"{control} requested {value}, but cloud reports {actual}"
        )

    return refreshed if isinstance(refreshed, dict) else {"ok": True}


async def _set_min_soc(
    api: AnkerSolixApi,
    site_id: str,
    control_sn: str,
    device_id: str,
    device: dict,
    soc: int,
) -> bool | dict:
    dev_type = str(device.get("type") or "").lower()
    station_sn = device.get("station_sn")
    if dev_type == COMBINER or station_sn:
        return await api.set_station_parm(
            siteId=site_id,
            deviceSn=control_sn,
            socReserve=soc,
        )
    cutoff_data = device.get("power_cutoff_data") or []
    set_id = next(
        (
            item.get("id")
            for item in cutoff_data
            if str(item.get("soc") or item.get("output_cutoff_data") or "") == str(soc)
        ),
        None,
    )
    if set_id is None and cutoff_data:
        set_id = cutoff_data[0].get("id")
    if set_id is None:
        return False
    return await api.set_power_cutoff(deviceSn=device_id, setId=int(set_id))


async def apply_control(
    api: AnkerSolixApi,
    device_id: str,
    control: str,
    value: Any,
    ha_client: IoBrokerAnkerApiClient | None = None,
    config: dict | None = None,
) -> None:
    config = config or {}
    site_id, control_sn, device_id, device = _control_context(api, device_id)
    dev_type = str(device.get("type") or "").lower()

    if control == "allow_grid_export":
        # Station/combiner + all related devices via set_power_limit (HA switch.py)
        result = await api.set_power_limit(
            siteId=site_id,
            deviceSn=device_id,
            grid_export=bool(value),
        )
    elif control == "preset_allow_export":
        result = await api.set_home_load(
            siteId=site_id,
            deviceSn=device_id,
            export=bool(value),
        )
    elif control == "preset_charge_priority":
        # Solarbank 1 schedule only (MI80 / charge priority % in active timeslot)
        if not (dev_type == SOLARBANK and int(device.get("generation") or 0) < 2):
            raise ValueError(
                "preset_charge_priority is only supported for Solarbank 1 (E1600)"
            )
        charge_prio = int(value)
        if charge_prio < 0 or charge_prio > 100:
            raise ValueError("preset_charge_priority must be between 0 and 100")
        result = await api.set_home_load(
            siteId=site_id,
            deviceSn=device_id,
            charge_prio=charge_prio,
        )
    elif control == "preset_discharge_priority":
        # Solarbank 1 schedule only (priority_discharge_switch / "discharge from battery")
        if not (dev_type == SOLARBANK and int(device.get("generation") or 0) < 2):
            raise ValueError(
                "preset_discharge_priority is only supported for Solarbank 1 (E1600)"
            )
        result = await api.set_home_load(
            siteId=site_id,
            deviceSn=device_id,
            discharge_prio=1 if bool(value) else 0,
        )
    elif control == "set_output_power":
        load = int(value)
        if dev_type == SOLARBANK and int(device.get("generation") or 0) < 2:
            result = await api.set_home_load(
                siteId=site_id,
                deviceSn=device_id,
                preset=load,
            )
        else:
            result = await api.set_sb2_home_load(
                siteId=site_id,
                deviceSn=device_id,
                preset=load,
            )
    elif control == "ac_output_limit":
        result = await _set_ac_output_limit(
            api,
            site_id,
            control_sn,
            device_id,
            device,
            int(value),
            ha_client=ha_client,
            api_only=bool(config.get("acOutputApiOnly")),
        )
    elif control == "max_total_ac_output":
        limit = int(value)
        multisystem = dev_type == COMBINER or "all_power_limit" in device
        if multisystem:
            opts = _parallel_mqtt_options(api, control_sn, device)
            if limit not in opts:
                raise ValueError(f"max_total_ac_output must be one of {opts}")
            mqtt_ok = await _mqtt_max_load_parallel(
                api, site_id, limit, control_sn, ha_client=ha_client
            )
            if not mqtt_ok:
                raise RuntimeError(
                    "max_total_ac_output rejected (enable MQTT in adapter settings)"
                )
            stamped = _stamp_max_total_ac_output_cache(
                api, site_id, device_id, device, limit, ha_client=ha_client
            )
            await _refresh_max_load_mqtt_status(api, ha_client, stamped)
            _LOGGER.info(
                "max_total_ac_output %sW applied via MQTT (cloud all_power_limit may still show app limit)",
                limit,
            )
            result = {"mqtt": True, "max_total_ac_output": limit}
        elif dev_type == SOLARBANK:
            opts = max_total_ac_output_options(device, SOLARBANK, api, device_id)
            if limit not in opts:
                raise ValueError(f"max_total_ac_output must be one of {opts}")
            mqtt_ok = await _mqtt_command(
                api,
                device_id,
                SolixMqttCommands.sb_max_load,
                limit,
                "set_max_load",
                ha_client=ha_client,
            )
            if not mqtt_ok:
                raise RuntimeError(
                    "max_total_ac_output rejected (enable MQTT in adapter settings)"
                )
            stamped = _stamp_max_total_ac_output_cache(
                api, site_id, device_id, device, limit, ha_client=ha_client
            )
            await _refresh_max_load_mqtt_status(api, ha_client, stamped)
            _LOGGER.info("max_total_ac_output %sW applied via MQTT on solarbank", limit)
            result = {"mqtt": True, "max_total_ac_output": limit}
        else:
            raise ValueError("max_total_ac_output not supported for this device type")
    elif control == "pv_input_limit":
        result = await api.set_power_limit(
            siteId=site_id,
            deviceSn=device_id,
            pv_input=int(value),
        )
    elif control == "ac_charge_limit":
        result = await _set_ac_charge_limit(
            api,
            site_id,
            device_id,
            int(value),
            ha_client=ha_client,
        )
    elif control == "ac_input_limit":
        # PPS AC (re)charge limit (A1722/A1723 etc.); reuses sb_ac_input_limit/ac_charge_limit
        # MQTT commands, then API, via the same helper as the solarbank ac_charge_limit control.
        result = await _set_ac_charge_limit(
            api,
            site_id,
            device_id,
            int(value),
            ha_client=ha_client,
        )
    elif control == "preset_usage_mode":
        result = await _set_preset_usage_mode(
            api, site_id, device_id, device, value
        )
    elif control == "ev_charger_mode":
        if not config.get("mqttUsage"):
            raise RuntimeError("ev_charger_mode requires MQTT enabled in adapter settings")
        if ha_client:
            await ha_client.check_mqtt_session()
        elif not await _ensure_mqtt(api):
            raise RuntimeError("ev_charger_mode requires an active MQTT session")
        result = await _set_ev_charger_mode(
            api, device_id, value, ha_client=ha_client
        )
    elif control.startswith("ev_charger_") and control != "ev_charger_mode":
        if not config.get("mqttUsage"):
            raise RuntimeError(f"{control} requires MQTT enabled in adapter settings")
        if ha_client:
            await ha_client.check_mqtt_session()
        elif not await _ensure_mqtt(api):
            raise RuntimeError(f"{control} requires an active MQTT session")
        result = await _set_ev_charger_schedule_control(
            api, device_id, control, value, ha_client=ha_client, config=config
        )
    elif control == "ac_fast_charge_switch":
        enabled = bool(value)
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.ac_fast_charge_switch,
            1 if enabled else 0,
            "set_ac_fast_charge_switch",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError("ac_fast_charge_switch rejected (MQTT control failed)")
    elif control == "ac_output_power_switch":
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.ac_output_switch,
            1 if bool(value) else 0,
            "set_ac_output_switch",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError("ac_output_power_switch rejected (MQTT control failed)")
    elif control == "dc_output_power_switch":
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.dc_output_switch,
            1 if bool(value) else 0,
            "set_dc_output_switch",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError("dc_output_power_switch rejected (MQTT control failed)")
    elif control in ("light_mode", "light_mode_select"):
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.light_mode_select,
            value,
            "set_light_mode",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError(f"{control} rejected (MQTT control failed)")
    elif control == "display_switch":
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.display_switch,
            1 if bool(value) else 0,
            "set_display_switch",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError("display_switch rejected (MQTT control failed)")
    elif control in ("display_mode", "display_mode_select"):
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.display_mode_select,
            value,
            "set_display_mode",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError(f"{control} rejected (MQTT control failed)")
    elif control == "display_timeout_seconds":
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.display_timeout_seconds,
            int(value),
            "set_display_timeout_sec",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError("display_timeout_seconds rejected (MQTT control failed)")
    elif control == "device_timeout_minutes":
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.device_timeout_minutes,
            int(value),
            "set_device_timeout_min",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError("device_timeout_minutes rejected (MQTT control failed)")
    elif control == "ac_output_timeout_seconds":
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.ac_output_timeout_seconds,
            int(value),
            "set_ac_output_timeout_seconds",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError("ac_output_timeout_seconds rejected (MQTT control failed)")
    elif control == "dc_output_timeout_seconds":
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.dc_output_timeout_seconds,
            int(value),
            "set_dc_output_timeout_seconds",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError("dc_output_timeout_seconds rejected (MQTT control failed)")
    elif control in ("dc_12v_output_mode", "dc_12v_output_mode_select"):
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.dc_12v_output_mode_select,
            value,
            "set_dc_12v_output_mode",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError(f"{control} rejected (MQTT control failed)")
    elif control in ("ac_output_mode", "ac_output_mode_select"):
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.ac_output_mode_select,
            value,
            "set_ac_output_mode",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError(f"{control} rejected (MQTT control failed)")
    elif control == "port_memory_switch":
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.port_memory_switch,
            1 if bool(value) else 0,
            "set_port_memory_switch",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError("port_memory_switch rejected (MQTT control failed)")
    elif control in ("temp_unit_fahrenheit", "temp_unit_switch"):
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.temp_unit_switch,
            1 if bool(value) else 0,
            "set_temp_unit_fahrenheit",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError(f"{control} rejected (MQTT control failed)")
    elif control in ("charge_upper_limit", "discharge_lower_limit"):
        result = await _set_station_soc_limit(
            api,
            site_id,
            control_sn or device_id,
            control,
            int(value),
        )
    elif control == "min_soc":
        result = await _set_min_soc(
            api, site_id, control_sn, device_id, device, int(value)
        )
    elif control == "pps_max_soc":
        # PPS SOC loading limits (A1783/AS220 etc.); max_soc options typically 80/85/90/95/100 %
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.soc_limits,
            int(value),
            "set_max_soc",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError("pps_max_soc rejected (MQTT control failed)")
    elif control == "pps_min_soc":
        # PPS SOC loading limits (A1783/AS220 etc.); min_soc options typically 1/5/10/15/20 %
        mqtt_ok = await _mqtt_command(
            api,
            device_id,
            SolixMqttCommands.soc_limits,
            int(value),
            "set_min_soc",
            ha_client=ha_client,
        )
        if mqtt_ok:
            result = {"mqtt": True}
        else:
            raise RuntimeError("pps_min_soc rejected (MQTT control failed)")
    elif control == "grid_export_limit":
        limit = int(value)
        if limit < 100 or limit > 100000:
            raise ValueError("grid_export_limit must be between 100 and 100000 W")
        result = await api.set_station_parm(
            siteId=site_id,
            deviceSn=control_sn,
            gridExportLimit=limit,
        )
    else:
        raise ValueError(f"Unsupported control: {control}")

    if result is False:
        raise RuntimeError(f"Control '{control}' was rejected by the API")


def build_device_list(api: AnkerSolixApi, caches: dict) -> dict:
    sites: list[dict] = []
    devices: list[dict] = []
    for site_id, site in (api.sites or {}).items():
        if isinstance(site, dict):
            sites.append(
                {
                    "id": str(site_id),
                    "name": str(site.get("site_name") or site_id),
                }
            )
    for ctx_id, ctx_data in caches.items():
        if not isinstance(ctx_data, dict):
            continue
        info = device_info(str(ctx_id), ctx_data)
        if info["type"] in ("site", "system") and ctx_id not in [s["id"] for s in sites]:
            sites.append({"id": info["id"], "name": info["name"]})
        if info["type"] not in ("site", "system", "unknown"):
            devices.append(info)
    return {"sites": sites, "devices": devices}


async def run_list_devices_with_client(
    client: IoBrokerAnkerApiClient, config: dict
) -> dict:
    exclude = set(config.get("exclude") or DEFAULT_EXCLUDE)
    await client.api.update_sites(exclude=exclude)
    await client.api.update_device_details(exclude=exclude)
    caches = client.api.getCaches()
    listing = build_device_list(client.api, caches)
    return {"ok": True, **listing, "nickname": client.api.apisession.nickname}


async def run_list_devices(config: dict) -> dict:
    session = ClientSession()
    client = IoBrokerAnkerApiClient(config, session, _LOGGER)
    try:
        await client.authenticate()
        return await run_list_devices_with_client(client, config)
    finally:
        await session.close()


async def run_service_with_client(
    client: IoBrokerAnkerApiClient, config: dict
) -> dict:
    service = str(config.get("service") or "")
    params = config.get("params") or {}
    device_id = str(params.get("deviceId") or config.get("selectedDeviceId") or "")
    site_id = str(params.get("siteId") or config.get("selectedSiteId") or "")

    api = client.api
    await api.update_sites(exclude=set(DEFAULT_EXCLUDE))
    await api.update_device_details(exclude=set(DEFAULT_EXCLUDE))

    if service == "get_schedule":
        device = api.devices.get(device_id) or {}
        site_id = site_id or device.get("site_id") or ""
        schedule = device.get("schedule")
        if not schedule and site_id and device_id:
            if int(device.get("generation") or 0) >= 2:
                with contextlib.suppress(errors.RequestError):
                    data = await api.get_device_parm(
                        siteId=site_id,
                        paramType=SolixParmType.SOLARBANK_2_SCHEDULE.value,
                        deviceSn=device_id,
                    )
                    schedule = (data or {}).get("param_data") or schedule
            else:
                with contextlib.suppress(errors.RequestError):
                    schedule = await api.get_device_load(
                        siteId=site_id, deviceSn=device_id
                    )
        return {"ok": True, "schedule": _json_safe(schedule or {})}

    if service == "clear_schedule":
        device = api.devices.get(device_id) or {}
        site_id = site_id or device.get("site_id") or ""
        result = await api.set_home_load(
            siteId=site_id,
            deviceSn=device_id,
            export=False,
            preset=0,
        )
        return {"ok": bool(result), "result": _json_safe(result or {})}

    if service == "export_systems":
        export_dir = Path(config.get("cacheDir") or ".") / "exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        exporter = AnkerSolixApiExport(api, _LOGGER)
        ok = await exporter.export_data(
            export_path=str(export_dir.parent),
            export_folder=export_dir.name,
            randomized=True,
            mqttdata=bool(params.get("includeMqtt", True)),
            zipped=True,
        )
        zip_path = getattr(exporter, "zipfilename", None) or str(export_dir)
        return {"ok": bool(ok), "path": str(zip_path)}

    if service == "get_system_info":
        site = api.sites.get(site_id) or {}
        return {
            "ok": True,
            "system": _json_safe(
                {
                    "site": site,
                    "devices": {
                        k: v
                        for k, v in api.devices.items()
                        if (v.get("site_id") or "") == site_id or not site_id
                    },
                }
            ),
        }

    raise ValueError(f"Unknown service: {service}")


async def run_service(config: dict) -> dict:
    session = ClientSession()
    client = IoBrokerAnkerApiClient(config, session, _LOGGER)
    try:
        await client.authenticate()
        return await run_service_with_client(client, config)
    finally:
        await session.close()


def _enrich_cache_entry(
    client: IoBrokerAnkerApiClient,
    ctx_id: str,
    ctx_data: dict,
    info: dict,
    *,
    site_has_combiner: bool,
    combiner_device_present: bool,
    enable_stats: bool,
) -> dict:
    """Attach site-level energy_details only to the statistics holder device(s)."""
    site_id = str(ctx_data.get("site_id") or "")
    if info["type"] in ("site", "system") and not site_id:
        site_id = str(ctx_id)
    if site_id and info["type"] in ("site", "system"):
        site = client.api.sites.get(site_id) or {}
        stats = site.get("statistics")
        if stats is not None:
            ctx_data = {**ctx_data, "statistics": stats}
        sb_info = site.get("solarbank_info")
        if isinstance(sb_info, dict):
            ctx_data = {**ctx_data, "solarbank_info": sb_info, "site_id": site_id}
    if not site_id:
        return ctx_data
    if not device_exposes_energy_statistics(
        str(info.get("type") or ""),
        site_has_combiner,
        enable_stats=enable_stats,
        combiner_device_present=combiner_device_present,
    ):
        return ctx_data
    site = client.api.sites.get(site_id) or {}
    energy = site.get("energy_details")
    if energy and not ctx_data.get("energy_details"):
        return {**ctx_data, "energy_details": energy}
    return ctx_data


def _enable_stats_from_config(config: dict) -> bool:
    """Whether any energy-statistics entity group is enabled in adapter config."""
    enabled = enabled_entity_groups(config)
    return (
        GROUP_ENERGY_STATISTICS in enabled
        or GROUP_ENERGY_DETAIL in enabled
        or GROUP_ENERGY_STATISTICS_WEEK in enabled
        or GROUP_ENERGY_STATISTICS_MONTH in enabled
        or GROUP_ENERGY_STATISTICS_YEAR in enabled
    )


def _build_device_entry(
    client: IoBrokerAnkerApiClient,
    config: dict,
    ctx_id: str,
    ctx_data: dict,
    *,
    site_has_combiner: dict[str, bool],
    combiner_device_present: dict[str, bool],
    enable_stats: bool,
) -> dict | None:
    """Build one BridgeDevice entry from a single cache entry.

    Shared by the full poll loop (_devices_from_caches) and the single-device
    MQTT push path (build_mqtt_device_event). Returns None when the device
    should be skipped (excluded, or no entities/writable/solarbank_info).
    """
    if not isinstance(ctx_data, dict):
        return None
    info = device_info(str(ctx_id), ctx_data)
    if not should_include_device(str(ctx_id), ctx_data, info, config):
        return None
    site_id = str(info.get("site_id") or "")
    if info["type"] in ("site", "system") and not site_id:
        site_id = str(ctx_id)
    combiner_site = site_has_combiner.get(site_id, False)
    combiner_present = combiner_device_present.get(site_id, False)
    ctx_data = _enrich_cache_entry(
        client,
        str(ctx_id),
        ctx_data,
        info,
        site_has_combiner=combiner_site,
        combiner_device_present=combiner_present,
        enable_stats=enable_stats,
    )
    if info["type"] == "combiner_box":
        ctx_data = enrich_combiner_soc(client.api, str(ctx_id), ctx_data)
        ctx_data = enrich_combiner_station_fields(client.api, str(ctx_id), ctx_data)
    elif info["type"] == "solarbank":
        from battery_power_pick import enrich_solarbank_scene  # noqa: PLC0415

        ctx_data = enrich_solarbank_scene(client.api, str(ctx_id), ctx_data)

        # Station SOC limits are returned by detail polls. Reuse the
        # device/site cache when they are absent from the current poll.
        site_id_soc = str(info.get("site_id") or "")
        api_dev = client.api.devices.get(str(ctx_id)) or {}
        api_site = client.api.sites.get(site_id_soc) or {}
        station_settings = (
            (api_site.get("site_details") or {}).get("station_settings") or {}
        )

        for soc_key in (
            "charge_upper_limit",
            "discharge_lower_limit",
        ):
            if ctx_data.get(soc_key) in (None, ""):
                soc_value = api_dev.get(soc_key)
                if soc_value in (None, ""):
                    soc_value = station_settings.get(soc_key)
                if soc_value not in (None, ""):
                    ctx_data = {**ctx_data, soc_key: soc_value}

    entities = extract_entities(ctx_data, config)
    writable = writable_controls_for_device(ctx_data, info["type"], config)
    solarbank_info = None
    if info["type"] in ("system", "site"):
        from solarbank_info import extract_solarbank_info  # noqa: PLC0415

        solarbank_info = extract_solarbank_info(
            {**ctx_data, "site_id": site_id}, client.api, config
        )
    if not entities and not writable and not solarbank_info:
        return None
    usage_opts = sorted(
        client.api.solarbank_usage_mode_options(deviceSn=str(ctx_id))
    )
    ev_mode_opts: list[str] = []
    if str(info.get("type") or "") == "ev_charger":
        from ev_charger_mode import (  # noqa: PLC0415
            ev_charger_action_options,
            is_ev_charger_action_mode,
        )

        mdev = (
            client.get_mqtt_device(str(ctx_id))
            if client._mqtt_usage
            else None
        )
        if mdev and hasattr(mdev, "ev_charger_mode_options"):
            ev_mode_opts = sorted(
                m for m in mdev.ev_charger_mode_options() if is_ev_charger_action_mode(m)
            )
        else:
            ev_mode_opts = ev_charger_action_options(ctx_data)
    max_ac_opts = max_total_ac_output_options(
        ctx_data, str(info.get("type") or ""), client.api, str(ctx_id)
    )
    has_statistics = device_exposes_energy_statistics(
        str(info.get("type") or ""),
        combiner_site,
        enable_stats=enable_stats,
        combiner_device_present=combiner_present,
    )
    return {
        "info": info,
        "entities": _json_safe(entities),
        "writable": writable,
        "usage_mode_options": usage_opts,
        "ev_charger_mode_options": ev_mode_opts,
        "max_total_ac_output_options": max_ac_opts,
        "hasStatistics": has_statistics,
        "solarbankInfo": solarbank_info,
    }


def _devices_from_caches(
    client: IoBrokerAnkerApiClient, config: dict, caches: dict
) -> list[dict]:
    devices: list[dict] = []
    site_has_combiner = build_site_has_combiner(caches)
    combiner_device_present = build_site_combiner_device_present(caches)
    enable_stats = _enable_stats_from_config(config)
    for ctx_id, ctx_data in caches.items():
        entry = _build_device_entry(
            client,
            config,
            str(ctx_id),
            ctx_data,
            site_has_combiner=site_has_combiner,
            combiner_device_present=combiner_device_present,
            enable_stats=enable_stats,
        )
        if entry is not None:
            devices.append(entry)
    return devices


def build_mqtt_device_event(
    client: IoBrokerAnkerApiClient, config: dict, device_sn: str
) -> dict | None:
    """Build a single BridgeDevice entry for an MQTT-pushed device update.

    Looks up the current API caches (already updated by update_device_mqtt)
    and reuses the same per-device build logic as the full poll, so the
    stdout event has the identical shape as a poll's "devices" entries.
    Returns None when the device is unknown or should be skipped.
    """
    caches = client.api.getCaches()
    ctx_data = caches.get(device_sn)
    if not isinstance(ctx_data, dict):
        return None
    site_has_combiner = build_site_has_combiner(caches)
    combiner_device_present = build_site_combiner_device_present(caches)
    enable_stats = _enable_stats_from_config(config)
    return _build_device_entry(
        client,
        config,
        device_sn,
        ctx_data,
        site_has_combiner=site_has_combiner,
        combiner_device_present=combiner_device_present,
        enable_stats=enable_stats,
    )


async def run_poll_with_client(
    client: IoBrokerAnkerApiClient, config: dict
) -> dict:
    poll_result = await client.async_get_data()
    caches = poll_result["caches"]
    devices = _devices_from_caches(client, config, caches)
    return {
        "ok": True,
        "nickname": client.api.apisession.nickname or config.get("username"),
        "devices": devices,
        "refreshDetails": poll_result.get("refreshDetails", False),
        "intervalcount": poll_result.get("intervalcount"),
        "deviceintervals": poll_result.get("deviceintervals"),
        "periodEnergyUpdated": poll_result.get("periodEnergyUpdated") or [],
        "dailyEnergyFetched": bool(poll_result.get("dailyEnergyFetched")),
        "dailyEnergyHasValues": bool(poll_result.get("dailyEnergyHasValues")),
        "persistent": True,
    }


async def run_poll(config: dict) -> dict:
    session = ClientSession()
    client = IoBrokerAnkerApiClient(config, session, _LOGGER)
    try:
        await client.authenticate()
        return await run_poll_with_client(client, config)
    finally:
        await session.close()


async def run_set_with_client(client: IoBrokerAnkerApiClient, config: dict) -> dict:
    device_id = str(config["deviceId"])
    _seed_device_context(client.api, device_id, config)
    site_id, _, _, device = _control_context(client.api, device_id)
    if site_id and site_id not in client.api.sites:
        await client.api.update_sites(exclude=set(config.get("exclude") or DEFAULT_EXCLUDE))
    control = str(config.get("control") or "")
    if control in ("ac_output_limit", "preset_usage_mode", "set_output_power"):
        for sn in _schedule_device_candidates(client.api, site_id, device_id, device):
            await _ensure_device_schedule(client.api, site_id, sn)
    if client._mqtt_usage:
        await client.check_mqtt_session()
    await apply_control(
        client.api,
        device_id,
        str(config["control"]),
        config["value"],
        ha_client=client,
        config=config,
    )
    return {"ok": True, "persistent": True}


async def run_set(config: dict) -> dict:
    session = ClientSession()
    client = IoBrokerAnkerApiClient(config, session, _LOGGER)
    try:
        await client.authenticate()
        return await run_set_with_client(client, config)
    finally:
        await session.close()


async def run_login_with_client(
    client: IoBrokerAnkerApiClient, config: dict
) -> dict:
    nickname = client.api.apisession.nickname or config.get("username")
    return {"ok": True, "nickname": nickname, "persistent": True}


async def run_login(config: dict) -> dict:
    session = ClientSession()
    client = IoBrokerAnkerApiClient(config, session, _LOGGER)
    try:
        await client.authenticate()
        return await run_login_with_client(client, config)
    finally:
        await session.close()


async def run_serve() -> None:
    """Read JSON lines from stdin, keep API/MQTT session alive (HA-style)."""
    from bridge_runtime import BridgeRuntime  # noqa: PLC0415

    runtime = BridgeRuntime()
    loop = asyncio.get_running_loop()
    _LOGGER.info("Bridge daemon ready (persistent HA session)")
    print(json.dumps({"ok": True, "ready": True}), flush=True)

    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        req_id = None
        try:
            request = json.loads(line)
            req_id = request.get("id")
            payload = await runtime.dispatch(request)
            payload["id"] = req_id
            print(json.dumps(payload, ensure_ascii=False), flush=True)
        except Exception as exc:  # noqa: BLE001
            err = {
                "id": req_id,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
            print(json.dumps(err, ensure_ascii=False), flush=True)

    await runtime.close()


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=["poll", "login", "set", "list_devices", "service", "serve"],
    )
    parser.add_argument("config_file", nargs="?", default="-")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING)

    if args.action == "serve":
        await run_serve()
        return 0

    if args.config_file == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(args.config_file).read_text(encoding="utf-8-sig")

    config = json.loads(raw or "{}")
    try:
        if args.action == "login":
            payload = await run_login(config)
        elif args.action == "set":
            payload = await run_set(config)
        elif args.action == "list_devices":
            payload = await run_list_devices(config)
        elif args.action == "service":
            payload = await run_service(config)
        else:
            payload = await run_poll(config)
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                },
                ensure_ascii=False,
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
