"""Pluggable AI providers. Add a new provider by subclassing BaseProvider and registering it."""


def get_provider(settings, name=None):
    name = name or settings.get("general", {}).get("default_ai_provider", "gemini")
    if name == "gemini":
        from .gemini_provider import DEFAULT_MODEL, GeminiProvider
        ai = settings.get("ai", {})
        # optional settings ai.gemini_fallback_models: edit-plan models tried if the main one
        # stays unavailable (defaults to gemini_provider.PLAN_FALLBACK_MODELS)
        return GeminiProvider(ai.get("gemini_model", DEFAULT_MODEL),
                              ai.get("gemini_fallback_models"))
    raise ValueError(f"unknown AI provider: {name}")


def get_vision_provider(settings, main=None):
    """Who tags the clips and notes what is seen when: the main provider (`main` if it is already
    there), or a model on this computer (settings ai.vision = "local"). When the local one is missing
    this raises: footage kept on the computer is never sent out instead."""
    ai = settings.get("ai", {})
    if ai.get("vision") == "local":
        from .local_provider import DEFAULT_MODEL, LocalVision
        return LocalVision(ai.get("local_vision_model") or DEFAULT_MODEL)
    return main or get_provider(settings)
