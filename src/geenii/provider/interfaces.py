import abc
from typing import Any

from geenii import config
from geenii.datamodels import (
    AIModelInfo,
    AudioSpeechGenerationApiResponse,
    AudioTranscriptionApiResponse,
    AudioTranslationApiResponse,
    ChatCompletionRequest,
    ChatCompletionResponse,
    CompletionResponse,
    ImageGenerationApiResponse,
    AIProviderInfo,
)


class AIProvider(abc.ABC):
    """Abstract base class for AI providers."""

    def __init__(self, name: str):
        self.name = name

    def __str__(self):
        return self.name

    def __repr__(self):
        return f"AIProvider(name={self.name})"

    def get_setting(self, key: str, default: Any = None) -> Any:
        """The value of KEY in this provider's config from the user settings (set up in the UI,
        see config.get_provider_config), or DEFAULT (e.g. from an env var) if it isn't set there."""
        value = (config.get_provider_config(self.name) or {}).get(key)
        return default if value is None or value == "" else value

    @abc.abstractmethod
    def is_configured(self) -> bool:
        """Return True if this AI provider is properly configured and ready to use"""

    @abc.abstractmethod
    def info(self) -> AIProviderInfo:
        """Return the self-description of the provider"""

    @abc.abstractmethod
    def get_capabilities(self) -> list[str]:
        """Return a list of capabilities provided by this AI provider"""

    @abc.abstractmethod
    def get_models(self) -> list[AIModelInfo]:
        """Return a list of models available in this AI provider"""


class AICompletionProvider(abc.ABC):
    """Abstract base class for AI completion providers.
    This class defines the interface for AI completion providers, which can be used to
    get completions based on a given prompt.
    """

    @abc.abstractmethod
    def generate_completion(self, model: str, prompt: str, **kwargs) -> CompletionResponse:
        """Get an AI completion for the given prompt"""


class AIChatCompletionProvider(abc.ABC):
    """Abstract base class for AI chat completion and tool calling providers.
    This class defines the interface for AI tool calling providers, which can be used to
    get tool call completions based on a prompt and a list of tools.
    """

    @abc.abstractmethod
    def generate_chat_completion(self, request: ChatCompletionRequest, tool_registry=None) -> ChatCompletionResponse:
        """Get an AI chat completion with tooling support for the given prompt and tools"""


class AIImageGeneratorProvider(abc.ABC):
    """Abstract base class for AI image generation providers.
    This class defines the interface for AI image generation providers, which can be used to
    generate images based on a given prompt.
    """

    @abc.abstractmethod
    def generate_image(self, model: str, prompt: str, **kwargs) -> ImageGenerationApiResponse:
        """Generate an image based on the given prompt"""


class AISpeechGeneratorProvider(abc.ABC):
    """Abstract base class for AI text-to-speech providers.
    This class defines the interface for AI text-to-speech providers, which can be used to
    convert text into speech.
    """

    @abc.abstractmethod
    def generate_speech(self, model: str, text: str, **kwargs) -> AudioSpeechGenerationApiResponse:
        """Convert the given text into speech"""


class AIAudioTranscriptionProvider(abc.ABC):
    """Abstract base class for AI speech-to-text providers.
    This class defines the interface for AI speech-to-text providers, which can be used to
    convert speech into text.
    """

    @abc.abstractmethod
    def generate_audio_transcription(self, model: str, audio: bytes | str, **kwargs) -> AudioTranscriptionApiResponse:
        """Convert the given audio into text"""


class AIAudioTranslationProvider(abc.ABC):
    """Abstract base class for AI audio translation providers.
    This class defines the interface for AI audio translation providers, which can be used to
    translate audio from one language to another.
    """

    @abc.abstractmethod
    def generate_audio_translation(
        self, model: str, audio: bytes | str, target_language: str, **kwargs
    ) -> AudioTranslationApiResponse:
        """Translate the given audio into the target language"""


# class AITextTranslationProvider(abc.ABC):
#     """Abstract base class for AI text translation providers.
#     This class defines the interface for AI text translation providers, which can be used to
#     translate text from one language to another.
#     """
#     @abc.abstractmethod
#     def generate_text_translation(self, text: str, target_language: str, **kwargs):
#         """Translate the given text into the target language"""
#         pass
