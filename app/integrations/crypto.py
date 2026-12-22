"""Encryption at rest for OAuth credentials (Fernet: AES-128-CBC + HMAC-SHA256).

``GOOGLE_TOKEN_ENCRYPTION_KEY`` holds one or more comma-separated Fernet keys. The first key
encrypts; every key can decrypt, so a key is rotated by prepending a new one, re-encrypting
(``CredentialCipher.rotate``) and later removing the old key.
"""

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.core.config import Settings
from app.integrations.errors import IntegrationError, IntegrationNotConfiguredError


class CredentialDecryptionError(IntegrationError):
    """Ciphertext could not be decrypted with any configured key (wrong/rotated-out key or
    tampering). The stored credential is unusable; the user must reconnect."""

    code = "credential_decryption_failed"


class CredentialCipher:
    def __init__(self, keys: list[str]) -> None:
        if not keys:
            raise ValueError("At least one encryption key is required")
        try:
            self._fernet = MultiFernet([Fernet(k.encode()) for k in keys])
        except (ValueError, TypeError):
            raise ValueError("Invalid Fernet key") from None

    @classmethod
    def from_settings(cls, settings: Settings) -> "CredentialCipher":
        """Raises IntegrationNotConfiguredError when the key is missing or invalid (never
        reveals the key)."""
        keys = settings.google_encryption_keys
        if not keys:
            raise IntegrationNotConfiguredError(
                "Credential encryption is not configured.",
                details={"missing": ["GOOGLE_TOKEN_ENCRYPTION_KEY"]},
            )
        try:
            return cls(keys)
        except ValueError:
            raise IntegrationNotConfiguredError(
                "Credential encryption key is invalid.",
                details={"invalid": ["GOOGLE_TOKEN_ENCRYPTION_KEY"]},
            ) from None

    @staticmethod
    def is_configured(settings: Settings) -> bool:
        try:
            CredentialCipher.from_settings(settings)
        except IntegrationNotConfiguredError:
            return False
        return True

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode()).decode()
        except (InvalidToken, ValueError):
            raise CredentialDecryptionError(
                "Stored credentials could not be decrypted; reconnect the integration."
            ) from None

    def rotate(self, ciphertext: str) -> str:
        """Re-encrypt with the primary key."""
        try:
            return self._fernet.rotate(ciphertext.encode()).decode()
        except (InvalidToken, ValueError):
            raise CredentialDecryptionError(
                "Stored credentials could not be decrypted; reconnect the integration."
            ) from None
