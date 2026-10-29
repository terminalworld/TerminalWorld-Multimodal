# Loaded by every Python process of the Mistral agent image. The guard is a
# no-op unless TW_MM_EGRESS_MODEL_HOST is set, which only vibe-acp gets.
try:
    import tw_mm_egress_guard  # noqa: F401
except Exception:  # pragma: no cover - never break interpreter start-up
    pass
