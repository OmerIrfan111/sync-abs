from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.app_setting import AppSetting

KEY_ENABLED = "auto_order_enabled"
KEY_MAX_VALUE = "auto_order_max_order_value"
KEY_MIN_PROFIT = "auto_order_min_profit"


@dataclass
class AutoOrderConfig:
    enabled: bool
    max_order_value: Decimal
    min_profit: Decimal


def _get(db: Session, key: str) -> Optional[str]:
    row = db.query(AppSetting).filter(AppSetting.key == key).first()
    return row.value if row else None


def _put(db: Session, key: str, value: str) -> None:
    row = db.query(AppSetting).filter(AppSetting.key == key).first()
    if row:
        row.value = value
    else:
        db.add(AppSetting(key=key, value=value))


def get_auto_order_config(db: Session) -> AutoOrderConfig:
    """What staff saved in the app wins; otherwise the deployment default
    (AUTO_ORDER_* env vars, which default to OFF)."""
    enabled = _get(db, KEY_ENABLED)
    max_value = _get(db, KEY_MAX_VALUE)
    min_profit = _get(db, KEY_MIN_PROFIT)
    return AutoOrderConfig(
        enabled=(enabled == "true") if enabled is not None else bool(settings.AUTO_ORDER_ENABLED),
        max_order_value=Decimal(max_value) if max_value is not None else Decimal(settings.AUTO_ORDER_MAX_ORDER_VALUE),
        min_profit=Decimal(min_profit) if min_profit is not None else Decimal(settings.AUTO_ORDER_MIN_PROFIT),
    )


def set_auto_order_config(
    db: Session,
    enabled: Optional[bool] = None,
    max_order_value: Optional[Decimal] = None,
    min_profit: Optional[Decimal] = None,
) -> AutoOrderConfig:
    if enabled is not None:
        _put(db, KEY_ENABLED, "true" if enabled else "false")
    if max_order_value is not None:
        _put(db, KEY_MAX_VALUE, str(max_order_value))
    if min_profit is not None:
        _put(db, KEY_MIN_PROFIT, str(min_profit))
    db.commit()
    return get_auto_order_config(db)


KEY_BACKUP_AT = "last_backup_at"
KEY_BACKUP_STATUS = "last_backup_status"
KEY_BACKUP_DETAIL = "last_backup_detail"


def record_backup(db: Session, status: str, detail: str, at: Optional[str] = None) -> None:
    """Called by the backup job so the app can show when it last ran."""
    from datetime import datetime, timezone
    _put(db, KEY_BACKUP_AT, at or datetime.now(timezone.utc).isoformat())
    _put(db, KEY_BACKUP_STATUS, status)
    _put(db, KEY_BACKUP_DETAIL, detail[:500])
    db.commit()


def get_backup_status(db: Session) -> dict:
    return {
        "last_backup_at": _get(db, KEY_BACKUP_AT),
        "status": _get(db, KEY_BACKUP_STATUS),
        "detail": _get(db, KEY_BACKUP_DETAIL),
    }


KEY_FREIGHT_PER_LB = "dandh_freight_per_lb"
KEY_FREIGHT_MINIMUM = "dandh_freight_minimum"


@dataclass
class FreightConfig:
    per_lb: Optional[Decimal]
    minimum: Decimal


def get_freight_config(db: Session) -> FreightConfig:
    per_lb = _get(db, KEY_FREIGHT_PER_LB)
    return FreightConfig(
        per_lb=Decimal(per_lb) if per_lb else None,
        minimum=Decimal(_get(db, KEY_FREIGHT_MINIMUM) or "0"),
    )


def set_freight_config(db: Session, per_lb: Optional[Decimal], minimum: Optional[Decimal]) -> FreightConfig:
    _put(db, KEY_FREIGHT_PER_LB, str(per_lb) if per_lb else "")
    _put(db, KEY_FREIGHT_MINIMUM, str(minimum or 0))
    db.commit()
    return get_freight_config(db)
