POOLBRAIN_ALERT_TYPES = {
    "waterlevellow": ("WaterLevelLow", "water_level_low"),
    "noaccess": ("NoAccess", "no_access"),
    "dogout": ("DogOut", "dog_out"),
}

# PoolBrain's non-dismissed alert list also returns the status Confirm.
POOLBRAIN_ACTIVE_ALERT_STATUSES = frozenset({"open", "confirm"})

POOLBRAIN_ALERT_SMS_TYPES = {
    f"{kind}_sms": alert_type for alert_type, kind in POOLBRAIN_ALERT_TYPES.values()
}
POOLBRAIN_ALERT_EMAIL_KINDS = tuple(
    f"{kind}_email" for _, kind in POOLBRAIN_ALERT_TYPES.values()
)
