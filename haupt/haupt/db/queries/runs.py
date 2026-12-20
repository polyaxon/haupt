STATUS_UPDATE_COLUMNS_ONLY = [
    "id",
    "status",
    "status_conditions",
    "started_at",
    "updated_at",
    "finished_at",
    "duration",
    "wait_time",
    "meta_info",
]
STATUS_UPDATE_COLUMNS_DEFER = [
    "original",
    "cloning_kind",
    "description",
    "inputs",
    "outputs",
    "params",
    "tags",
    "live_state",
    "readme",
    "content",
    "raw_content",
    "pending",
    "controller",
    "state",
]
DEFAULT_COLUMNS_DEFER = ["description", "readme", "content", "raw_content"]
