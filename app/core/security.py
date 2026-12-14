import base64
import hashlib

import bcrypt
from cryptography.fernet import Fernet


class CryptoService:
    """SMTP 密码的对称加密（Fernet，可逆）"""

    def __init__(self, secret_key: str):
        key = hashlib.sha256(secret_key.encode()).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(key))

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        return self._fernet.decrypt(ciphertext.encode()).decode()


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    if not password or len(password.encode()) > 72:
        return False
    return bcrypt.checkpw(password.encode(), hashed.encode())


def validate_admin_password(password: str) -> None:
    if not isinstance(password, str) or len(password.strip()) < 12 or len(password.encode()) > 72:
        raise ValueError("管理员密码至少 12 个字符，UTF-8 编码后不超过 72 字节")
