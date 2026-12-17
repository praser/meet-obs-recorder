from dataclasses import dataclass, field, fields

import pipeline  # host/pipeline.py (no sys.path via meetcloud/__init__.py)
from cryptography.fernet import Fernet

REQUIRED = (
    "BASE_URL", "DB_PATH", "DATA_KEY", "LINK_KEY", "RESEND_API_KEY",
    "S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY",
    "STT_URL", "STT_MODEL", "STT_API_KEY", "TMP_DIR",
)
_BOOLS = ("SECURE_COOKIES", "MAIL_DRY_RUN", "ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS")
_TRUE = {"1", "true", "yes", "on"}
MIN_LINK_KEY = 32


def _check_keys(values):
    """DATA_KEY must be a Fernet key and LINK_KEY long enough; errors name the variable, never the value."""
    try:
        Fernet(values["DATA_KEY"])
    except Exception:
        raise SystemExit("DATA_KEY inválida: use uma chave Fernet (32 bytes em base64 url-safe)") from None
    if len(values["LINK_KEY"]) < MIN_LINK_KEY:
        raise SystemExit(f"LINK_KEY curta demais: use ao menos {MIN_LINK_KEY} caracteres") from None


@dataclass(frozen=True)
class Settings:
    BASE_URL: str
    DB_PATH: str
    DATA_KEY: str = field(repr=False)
    LINK_KEY: str = field(repr=False)
    RESEND_API_KEY: str = field(repr=False)
    S3_ENDPOINT: str
    S3_BUCKET: str
    S3_ACCESS_KEY_ID: str
    S3_SECRET_ACCESS_KEY: str = field(repr=False)
    STT_URL: str
    STT_MODEL: str
    STT_API_KEY: str = field(repr=False)
    TMP_DIR: str
    STT_HEADERS: dict = field(default_factory=dict, repr=False)
    MAIL_FROM: str = "Meet <meet@rocketcode.sh>"
    S3_REGION: str = "us-east-1"
    S3_ADDRESSING: str = "path"
    SECURE_COOKIES: bool = True
    MAIL_DRY_RUN: bool = False
    ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS: bool = False

    @classmethod
    def from_env(cls, env):
        values = {}
        for name in REQUIRED:
            if not (env.get(name) or "").strip():
                raise SystemExit(f"variável de ambiente obrigatória ausente: {name}")
            values[name] = env[name].strip()
        _check_keys(values)
        for field in fields(cls):
            if field.name in values or field.name not in env or field.name in _BOOLS or field.name == "STT_HEADERS":
                continue
            values[field.name] = env[field.name]
        try:
            values["STT_HEADERS"] = pipeline.parse_headers(env.get("STT_HEADERS"))
        except ValueError as error:
            raise SystemExit(f"STT_HEADERS inválido: {error}") from None
        for name in _BOOLS:
            if name in env:
                values[name] = env[name].strip().lower() in _TRUE
        if values.get("MAIL_DRY_RUN") and values["BASE_URL"].lower().startswith("https://"):
            raise SystemExit("MAIL_DRY_RUN não pode ser usado com BASE_URL https:// (só para testes locais)")
        if values.get("ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS") and values["BASE_URL"].lower().startswith("https://"):
            raise SystemExit("ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS não pode ser usado com BASE_URL https:// (só para testes locais)")
        return cls(**values)

    @property
    def storage(self):
        """The service bucket in the `storage` format used by s3.py."""
        return {
            "endpoint": self.S3_ENDPOINT,
            "bucket": self.S3_BUCKET,
            "access_key_id": self.S3_ACCESS_KEY_ID,
            "secret_access_key": self.S3_SECRET_ACCESS_KEY,
            "region": self.S3_REGION,
            "addressing": self.S3_ADDRESSING,
            "prefix": "",
        }
