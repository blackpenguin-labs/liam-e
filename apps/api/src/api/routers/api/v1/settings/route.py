"""Sectioned settings contract; UI swipe settings remain on their existing route."""
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, model_validator
from db.accessors import user_preference
from api.llm import model_recipient
from api.routers.api.v1.preferences.route import PrivatePreferenceRoute

router = APIRouter(route_class=PrivatePreferenceRoute)


class ModelRecipientOut(BaseModel):
    """Who receives preference data: Mistral, or the OpenAI-compatible server at ``origin``."""
    provider: Literal['mistral', 'openai_compatible']
    origin: str | None = None


class PersonalizationOut(BaseModel):
    """``use_preferences`` and ``suggest_preferences`` are on only while they were turned on for
    ``recipient``; ``recipient_changed`` says an opt-in is stored for another recipient and needs to
    be turned on again before anything goes to ``recipient``."""
    use_preferences: bool
    suggest_preferences: bool
    version: int
    recipient: ModelRecipientOut
    recipient_changed: bool


class SettingsOut(BaseModel):
    personalization: PersonalizationOut


class PersonalizationUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_version: int = Field(ge=1)
    use_preferences: bool | None = None
    suggest_preferences: bool | None = None

    @model_validator(mode='after')
    def changes(self):
        fields = self.model_fields_set - {'expected_version'}
        if not fields or any(getattr(self, key) is None for key in fields):
            raise ValueError('preference_invalid')
        return self


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    personalization: PersonalizationUpdate


def output(row):
    current = model_recipient()
    provider, _, origin = current.partition(':')
    use = row.use_preferences and row.preferences_recipient == current
    suggest = row.suggest_preferences and row.suggestion_recipient == current
    return SettingsOut(personalization=PersonalizationOut(
        use_preferences=use, suggest_preferences=suggest, version=row.version,
        recipient=ModelRecipientOut(provider=provider, origin=origin or None),
        recipient_changed=(row.use_preferences and not use) or (row.suggest_preferences and not suggest)))


@router.get('', operation_id='settings_get')
async def get_settings() -> SettingsOut:
    return output(await user_preference.settings())


@router.patch('', operation_id='settings_update')
async def update_settings(body: SettingsUpdate) -> SettingsOut:
    return output(await user_preference.update_settings(
        recipient=model_recipient(), **body.personalization.model_dump(exclude_unset=True)))
