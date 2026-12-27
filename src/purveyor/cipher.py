"""
Encryption of secrets in the database.
"""

import hashlib
import hmac

from cryptography.fernet import Fernet, InvalidToken

from purveyor.errors import PurveyorError


class UnreadableSecretError(PurveyorError):
    """
    A stored secret was encrypted with a key that is no longer in use.
    """


class Cipher:
    """
    Encrypt and decrypt with a key that is kept outside the database.
    """

    def __init__(self, key: str) -> None:
        """
        Use *key*, as :meth:`new_key` returns it.

        Raise ValueError if it is something else.
        """
        self._fernet = Fernet(key)
        self._key = key.encode()

    @staticmethod
    def new_key() -> str:
        """
        Return a random key.
        """
        return Fernet.generate_key().decode()

    def encrypt(self, text: str) -> str:
        """
        Return *text* in encrypted form.
        """
        return self._fernet.encrypt(text.encode()).decode()

    def decrypt(self, secret: str) -> str:
        """
        Return the text behind *secret*.
        """
        try:
            return self._fernet.decrypt(secret).decode()
        except InvalidToken as error:
            raise UnreadableSecretError(
                "the stored access token can't be decrypted; enter it again"
            ) from error

    def derived(self, purpose: str) -> str:
        """
        Return a secret for *purpose*, always the same one for this key.
        """
        return hmac.new(self._key, purpose.encode(), hashlib.sha256).hexdigest()
