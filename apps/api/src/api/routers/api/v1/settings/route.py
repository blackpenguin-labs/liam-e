"""Sectioned settings contract; UI swipe settings remain on their existing route."""
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from db.accessors import user_preference
from api.errors import refuse
from api.llm import model_recipient
from api.routers.api.v1.preferences.route import PrivatePreferenceRoute

router = APIRouter(route_class=PrivatePreferenceRoute)


class ModelRecipientOut(BaseModel):
    """Who receives preference data: Mistral (``origin`` set when ``MISTRAL_BASE_URL`` points
    elsewhere than the public API), or the OpenAI-compatible server at ``origin``. ``id``
    is the opaque value an enable request sends back to say which recipient the owner was shown."""
    id: str
    provider: Literal['mistral', 'openai_compatible']
    origin: str | None = None


class PersonalizationOut(BaseModel):
    """``use_preferences`` and ``suggest_preferences`` are on only while they were turned on for
    ``recipient``. ``use_needs_consent`` / ``suggest_needs_consent`` say that switch is stored on for
    another recipient and must be turned on again before anything goes to ``recipient``."""
    use_preferences: bool
    suggest_preferences: bool
    version: int
    recipient: ModelRecipientOut
    use_needs_consent: bool
    suggest_needs_consent: bool


class SettingsOut(BaseModel):
    personalization: PersonalizationOut


class PersonalizationUpdate(BaseModel):
    """Turning a switch on needs ``recipient``: the ``recipient.id`` the browser showed."""
    model_config = ConfigDict(extra='forbid')
    expected_version: int = Field(ge=1)
    use_preferences: bool | None = None
    suggest_preferences: bool | None = None
    recipient: str | None = Field(default=None, max_length=300)

    @model_validator(mode='after')
    def changes(self):
        fields = self.model_fields_set - {'expected_version', 'recipient'}
        if not fields or any(getattr(self, key) is None for key in fields):
            raise ValueError('preference_invalid')
        return self


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    personalization: PersonalizationUpdate


def output(row):
    current = model_recipient()
    provider, _, origin = current.partition(':')
    # The recipient columns are the grants; the legacy flags only mirror Mistral grants.
    use = row.preferences_recipient is not None and row.preferences_recipient == current
    suggest = row.suggestion_recipient is not None and row.suggestion_recipient == current
    return SettingsOut(personalization=PersonalizationOut(
        use_preferences=use, suggest_preferences=suggest, version=row.version,
        recipient=ModelRecipientOut(id=current, provider=provider, origin=origin or None),
        use_needs_consent=row.preferences_recipient is not None and not use,
        suggest_needs_consent=row.suggestion_recipient is not None and not suggest))


@router.get('', operation_id='settings_get')
async def get_settings() -> SettingsOut:
    return output(await user_preference.settings())


@router.patch('', operation_id='settings_update')
async def update_settings(body: SettingsUpdate) -> SettingsOut:
    changes = body.personalization.model_dump(exclude_unset=True)
    shown = changes.pop('recipient', None)
    current = model_recipient()
    if True in (changes.get('use_preferences'), changes.get('suggest_preferences')):
        # Consent covers only the recipient the owner was shown, and only a named one.
        if current.endswith(':'):
            setting = 'MISTRAL_BASE_URL' if current.startswith('mistral') else 'LLM_BASE_URL'
            raise HTTPException(status_code=409, detail={
                'code': 'preference_recipient_unknown', 'setting': setting,
                'message': f'Der Modellserver ist nicht richtig eingestellt. Prüfe {setting} und lade die Seite neu.'})
        if shown != current:
            raise refuse(409, 'preference_recipient_changed', 'Der Modellanbieter hat sich geändert. Lade die Seite neu und prüfe, wohin die Daten gehen.')
    return output(await user_preference.update_settings(recipient=current, **changes))
