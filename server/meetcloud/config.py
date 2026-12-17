from dataclasses import dataclass, field, fields

REQUIRED = (
    "BASE_URL", "DB_PATH", "DATA_KEY", "LINK_KEY", "RESEND_API_KEY",
    "S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY",
    "STT_URL", "STT_MODEL", "STT_API_KEY", "TMP_DIR",
)
_TRUE = {"1", "true", "yes", "on"}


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
    MAIL_FROM: str = "Meet <meet@rocketcode.sh>"
    S3_REGION: str = "us-east-1"
    S3_ADDRESSING: str = "path"
    SECURE_COOKIES: bool = True

    @classmethod
    def from_env(cls, env):
        values = {}
        for name in REQUIRED:
            if not (env.get(name) or "").strip():
                raise SystemExit(f"variável de ambiente obrigatória ausente: {name}")
            values[name] = env[name].strip()
        for field in fields(cls):
            if field.name in values or field.name not in env or field.name == "SECURE_COOKIES":
                continue
            values[field.name] = env[field.name]
        if "SECURE_COOKIES" in env:
            values["SECURE_COOKIES"] = env["SECURE_COOKIES"].strip().lower() in _TRUE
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
