from copy import deepcopy


REASONING_KEYS = ("thinking", "reasoning_effort", "enable_thinking", "reasoning", "thinking_budget")

PROFILES = {
    "none": (),
    "fixed": (),
    "deepseek": ("off", "low", "high", "max"),
    "effort": ("low", "medium", "high"),
    "qwen": ("off", "on"),
    "anthropic": ("off", "budget"),
    "ollama": ("off", "on"),
}


def available_profiles(provider: str) -> list[str]:
    adapters = {
        "deepseek": ["deepseek"], "openai": ["effort"], "qwen": ["qwen"],
        "openai_compatible": ["effort", "deepseek", "qwen"],
        "anthropic": ["anthropic"], "ollama": ["ollama"],
    }
    return ["none", "fixed", *adapters.get(provider, [])]


def default_profile(provider: str, model: str) -> str:
    if provider == "deepseek":
        if model in {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro"}:
            return "deepseek"
        if model == "deepseek-reasoner":
            return "fixed"
    if provider == "openai" and model in {"o3", "o3-mini", "o4-mini", "gpt-5"}:
        return "effort"
    if provider == "qwen" and model in {"qwen3-32b", "qwen3-235b-a22b"}:
        return "qwen"
    if provider == "anthropic" and model.startswith(("claude-sonnet-4-", "claude-3-7-sonnet-")):
        return "anthropic"
    return "none"


def profile_for(provider: str, model: str, options: dict) -> str:
    overrides = options.get("reasoning_profiles", {})
    if not isinstance(overrides, dict):
        raise ValueError("invalid_reasoning_profiles")
    profile = overrides.get(model, default_profile(provider, model))
    if profile not in available_profiles(provider):
        raise ValueError("invalid_reasoning_profile")
    return profile


def resolve_reasoning(provider: str, model: str, options: dict, choice: str | None, budget: int | None) -> dict:
    profile = profile_for(provider, model, options)
    if choice is not None and choice not in PROFILES[profile]:
        raise ValueError("unsupported_reasoning")
    if (choice == "budget") != (budget is not None):
        raise ValueError("invalid_thinking_budget")
    overrides = {"generation": {}, "extra_body": {}, "langchain": {}}
    for group, values in overrides.items():
        source = options.get(group) or {}
        if not isinstance(source, dict):
            raise ValueError("invalid_provider_options")
        for key in REASONING_KEYS:
            if choice is None and key in source:
                values[key] = deepcopy(source[key])
            elif choice is None and group == "generation" and key in options:
                values[key] = deepcopy(options[key])
    generation = overrides["generation"]
    extra = overrides["extra_body"]
    if choice is not None:
        if profile == "deepseek":
            extra["thinking"] = {"type": "disabled" if choice == "off" else "enabled"}
            if choice != "off":
                generation["reasoning_effort"] = choice
        elif profile == "effort":
            generation["reasoning_effort"] = choice
        elif profile == "qwen":
            extra["enable_thinking"] = choice == "on"
        elif profile == "ollama":
            generation["reasoning"] = choice == "on"
        elif profile == "anthropic":
            generation["thinking"] = {"type": "disabled"}
            if budget is not None:
                if not 1024 <= budget <= 7168:
                    raise ValueError("invalid_thinking_budget")
                generation["thinking"] = {"type": "enabled", "budget_tokens": budget}
                limits = [8192]
                for group in (options, options.get("generation") or {}, options.get("langchain") or {}):
                    for key in ("max_tokens", "max_tokens_to_sample"):
                        if key in group:
                            if type(group[key]) is not int or group[key] <= budget:
                                raise ValueError("invalid_thinking_budget")
                            limits.append(group[key])
                generation["max_tokens"] = min(limits)
    return {"provider": provider, "profile": profile, "options": overrides}


def apply_reasoning(provider: str, options: dict, resolved: dict) -> dict:
    if provider != resolved["provider"]:
        raise ValueError("reasoning_provider_changed")
    result = deepcopy(options)
    result.pop("reasoning_profiles", None)
    for group in [result, *(result.get(name) or {} for name in resolved["options"])]:
        if "max_tokens" in resolved["options"]["generation"]:
            group.pop("max_tokens", None)
            group.pop("max_tokens_to_sample", None)
        for key in REASONING_KEYS:
            group.pop(key, None)
    for name, values in resolved["options"].items():
        if values:
            result[name] = {**(result.get(name) or {}), **values}
    return result