"""Validated call settings captured when the plugin is loaded."""

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)


class SettingsGroup(BaseModel):
    model_config = ConfigDict(frozen=True, allow_inf_nan=False)


class ModelSettings(SettingsGroup):
    llm: str | None = None
    summary: str | None = None
    stt: str | None = None
    tts: str | None = None

    @field_validator("*")
    @classmethod
    def check_reference(cls, value):
        if value is None or not value.strip():
            return None
        reference = value.strip()
        provider, separator, model = reference.partition(":")
        if not separator or not provider.strip() or not model.strip():
            raise ValueError("Model selection must use provider_id:model_id")
        return reference


class RingbackSettings(SettingsGroup):
    enabled: StrictBool = True
    audio_path: str | None = None

    @field_validator("audio_path")
    @classmethod
    def check_audio_path(cls, value):
        if value is None or not value.strip():
            return None
        if "\x00" in value:
            raise ValueError("Ringback audio path must not contain null bytes")
        return value.strip()


class SilenceSettings(SettingsGroup):
    enabled: StrictBool = True
    timeout: float = Field(default=30, ge=0.1, le=3600, strict=True)
    max_prompts: StrictInt = Field(default=1, ge=1, le=10)


class HistorySettings(SettingsGroup):
    enabled: StrictBool = True
    message_limit: StrictInt = Field(default=100, ge=1, le=200)
    input_chars: StrictInt = Field(default=24000, ge=1000, le=100000)
    summary_target_chars: StrictInt = Field(default=1200, ge=100, le=8000)
    summary_max_chars: StrictInt = Field(default=4000, ge=100, le=16000)

    @model_validator(mode="after")
    def check_summary_budget(self):
        if self.summary_target_chars > self.summary_max_chars:
            raise ValueError("summary_target_chars must not exceed summary_max_chars")
        return self


class ConversationSettings(SettingsGroup):
    max_turns: StrictInt = Field(default=12, ge=1, le=100)
    context_chars: StrictInt = Field(default=48000, ge=1000, le=200000)
    max_steps: StrictInt = Field(default=4, ge=1, le=12)
    tools_per_step: StrictInt = Field(default=2, ge=1, le=8)


class TaskSettings(SettingsGroup):
    enabled: StrictBool = True
    timeout: float = Field(default=600, ge=0.1, le=3600, strict=True)
    max_pending: StrictInt = Field(default=8, ge=1, le=32)
    max_total: StrictInt = Field(default=32, ge=1, le=128)
    max_progress: StrictInt = Field(default=16, ge=1, le=100)

    @model_validator(mode="after")
    def check_pending_budget(self):
        if self.max_pending > self.max_total:
            raise ValueError("max_pending must not exceed max_total")
        return self


class TimeoutSettings(SettingsGroup):
    summary: float = Field(default=40, ge=0.1, le=300, strict=True)
    preparation: float = Field(default=55, ge=0.1, le=600, strict=True)
    turn: float = Field(default=100, ge=0.1, le=600, strict=True)
    stt: float = Field(default=30, ge=0.1, le=300, strict=True)
    tts: float = Field(default=40, ge=0.1, le=300, strict=True)
    reconnect: float = Field(default=30, ge=0, le=300, strict=True)


class CallSettings(SettingsGroup):
    system_prompt: str | None = None
    models: ModelSettings = Field(default_factory=ModelSettings)
    ringback: RingbackSettings = Field(default_factory=RingbackSettings)
    silence: SilenceSettings = Field(default_factory=SilenceSettings)
    history: HistorySettings = Field(default_factory=HistorySettings)
    conversation: ConversationSettings = Field(default_factory=ConversationSettings)
    tasks: TaskSettings = Field(default_factory=TaskSettings)
    timeouts: TimeoutSettings = Field(default_factory=TimeoutSettings)

    def get_model(self, ctx, kind, *, session=None):
        reference = getattr(self.models, kind)
        model_type = "llm" if kind in {"llm", "summary"} else kind
        if not reference:
            if model_type == "llm":
                return ctx.get_default_llm_client(session=session)
            return getattr(ctx.provider_mgr, f"get_default_{model_type}")()
        provider, _separator, model = reference.partition(":")
        client = ctx.provider_mgr.get_model_client(provider, model, model_type)
        if client is None:
            raise ValueError(f"Configured {kind} model is unavailable: {reference}")
        return client
