"""Model selection and the owner binding for the audio capabilities.

Whether audio is on is not configured here: the owner turns voice mode, dictation and read-aloud on
in the app's settings, backed by the device check's stored results (``audio_settings``, #228).
"""

from env._base import BaseEnv


class Env(BaseEnv):
    audio_stt_model: str = "voxtral-mini-transcribe-3"
    audio_tts_model: str = "voxtral-mini-tts-3-0"
    # Per deployment. The bound user, tenant and browser origin are supplied by the operator.
    audio_studio_owner: str | None = None


env = Env()
