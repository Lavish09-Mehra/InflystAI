from abc import ABC, abstractmethod


class LLMProviderError(Exception):
    """Raised when the LLM provider is unreachable, rejects the request, or returns bad data."""


class LLMProvider(ABC):
    @abstractmethod
    def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 800,
        temperature: float = 0.2,
    ) -> str:
        """Generate a text response from the model.

        - system_prompt: instructions that define the model's role and output format.
        - user_prompt: the bounded evidence package / question.
        - Returns the assistant's text content.
        - Raises LLMProviderError on network, auth, quota, or malformed-response errors.
        """

    @property
    @abstractmethod
    def model_name(self) -> str:
        """Return the model identifier used for analysis records."""
