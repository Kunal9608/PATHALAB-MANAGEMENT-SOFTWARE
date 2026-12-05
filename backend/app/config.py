"""
Akriti Lab — Application Settings
Loads all configuration from environment variables / .env file.
"""
from pydantic_settings import BaseSettings
from pydantic import field_validator, model_validator
from typing import List, Set, ClassVar, Optional
from pathlib import Path
import os

ROOT_DIR = Path(__file__).resolve().parents[2]
ROOT_ENV_FILE = str(ROOT_DIR / ".env")


class Settings(BaseSettings):
    # Database
    DATABASE_URL: str = "postgresql+psycopg2://postgres:postgres@localhost:5432/akriti_lab"
    DB_PROVIDER: str = "auto"  # auto | supabase | aiven | voroa | render | local | custom
    DB_POOLER_MODE: str = "auto"  # auto | direct | session | transaction
    DB_SSL_MODE: str = ""  # Optional override: require | verify-full | prefer | disable
    DB_POOL_SIZE: Optional[int] = None
    DB_MAX_OVERFLOW: Optional[int] = None
    DB_POOL_TIMEOUT: Optional[int] = None
    DB_POOL_RECYCLE: int = 300
    DB_STATEMENT_TIMEOUT_MS: int = 15000
    DB_LOCK_TIMEOUT_MS: int = 5000
    DB_IDLE_IN_TX_TIMEOUT_MS: int = 30000

    # High-Throughput Concurrency & Scaling Controls
    ANYIO_THREADPOOL_TOKENS: int = 128
    CASHFREE_MAX_INFLIGHT: int = 512
    BG_WORKER_CONCURRENCY: int = 4
    AUTH_SESSION_CACHE_TTL_SECONDS: int = 15
    PAYMENT_ORDER_RATE_LIMIT: str = "1200/minute"
    PAYMENT_STATUS_RATE_LIMIT: str = "2400/minute"
    PAYMENT_ADMIN_RATE_LIMIT: str = "300/minute"
    CORP_LINK_RATE_LIMIT: str = "600/minute"

    @field_validator("DATABASE_URL", mode="after")
    @classmethod
    def normalize_database_url(cls, v: str) -> str:
        if v:
            v = v.strip()
            if v.startswith("DATABASE_URL="):
                v = v[len("DATABASE_URL="):].strip()
            if v.startswith("postgres://"):
                v = v.replace("postgres://", "postgresql+psycopg2://", 1)
            elif v.startswith("postgresql://") and not v.startswith("postgresql+"):
                v = v.replace("postgresql://", "postgresql+psycopg2://", 1)
        return v

    @model_validator(mode="after")
    def apply_database_ssl_mode(self):
        v = self.DATABASE_URL
        if v and not v.startswith("sqlite") and "sslmode=" not in v:
            ssl_mode = (self.DB_SSL_MODE or "").strip()
            if ssl_mode:
                separator = "&" if "?" in v else "?"
                self.DATABASE_URL = f"{v}{separator}sslmode={ssl_mode}"
            else:
                provider = (self.DB_PROVIDER or "auto").strip().lower()
                cloud_markers = ("supabase", "aivencloud", "getvoroa", "render.com", "neon.tech")
                if provider in ("supabase", "aiven", "voroa", "render") or any(m in v for m in cloud_markers):
                    separator = "&" if "?" in v else "?"
                    self.DATABASE_URL = f"{v}{separator}sslmode=require"
        return self

    # Redis
    REDIS_URL: str = "redis://localhost:6379/0"
    REDIS_ENABLED: bool = True
    REDIS_DEFAULT_TTL: int = 300
    REDIS_NEGATIVE_TTL: int = 60
    REDIS_FINANCE_TTL: int = 60
    REDIS_MAX_CONNECTIONS: int = 512
    SCALE_L1_TTL_SECONDS: float = 2.0
    REDIS_SSL_VERIFY: bool = True
    REDIS_SSL_CA_CERTS: Optional[str] = None

    @field_validator("REDIS_URL", mode="after")
    @classmethod
    def normalize_redis_url(cls, v: str) -> str:
        if v and "localhost" in v and (os.path.exists("/.dockerenv") or os.getenv("RUNNING_IN_DOCKER")):
            import socket
            try:
                socket.gethostbyname("redis")
                return v.replace("localhost", "redis")
            except Exception:
                pass
        return v

    # Cryptographic Peppers & Keys
    PASSWORD_PEPPER: str = ""
    AADHAAR_PEPPER: str = ""
    JWT_SECRET_KEY: str = "change-this-secret"
    JWT_ACCESS_EXPIRE_MINUTES: int = 15
    JWT_REFRESH_EXPIRE_DAYS: int = 7
    JWT_REFRESH_EXPIRE_HOURS: int = 168
    JWT_ALGORITHM: str = "HS256"

    INSECURE_JWT_PLACEHOLDERS: ClassVar[Set[str]] = {
        "change-this-secret",
        "secret",
        "jwt-secret",
        "your-secret-key",
        "your-secret",
        "generate_your_64_char_secure_random_string_here",
        "generate_your_32_char_secure_random_string_here",
        "password",
        "admin",
        "12345678",
        "default",
    }

    @model_validator(mode="after")
    def validate_jwt_and_auth_settings(self):
        # Sync refresh token expiry hours
        if self.JWT_REFRESH_EXPIRE_DAYS:
            self.JWT_REFRESH_EXPIRE_HOURS = self.JWT_REFRESH_EXPIRE_DAYS * 24

        # Validate JWT signing algorithm (strictly allow secure symmetric algorithms)
        allowed_algorithms = {"HS256", "HS384", "HS512"}
        algo = (self.JWT_ALGORITHM or "").strip().upper()
        if not algo or algo not in allowed_algorithms:
            raise ValueError(
                f"Invalid or insecure JWT_ALGORITHM '{self.JWT_ALGORITHM}'. "
                f"Allowed symmetric algorithms: {', '.join(sorted(allowed_algorithms))}."
            )

        # Validate JWT signing secret key
        key = (self.JWT_SECRET_KEY or "").strip()
        if not key:
            raise ValueError("JWT_SECRET_KEY must not be empty.")

        key_lower = key.lower()
        is_placeholder = key_lower in self.INSECURE_JWT_PLACEHOLDERS

        if self.is_production:
            if is_placeholder:
                raise ValueError(
                    "JWT_SECRET_KEY is using an insecure default or placeholder value in production. "
                    "Production requires an explicitly configured, cryptographically secure random secret."
                )
            if len(key) < 32:
                raise ValueError(
                    f"JWT_SECRET_KEY is too short ({len(key)} characters) for production. "
                    "Cryptographic signing with HMAC-SHA256 requires at least 32 characters (256 bits)."
                )
            if len(set(key)) < 10:
                raise ValueError(
                    "JWT_SECRET_KEY has insufficient character diversity / entropy. "
                    "Repetitive or predictable strings cannot be used as production secrets. "
                    "Generate a cryptographically secure random key using a CSPRNG."
                )

            # Validate PASSWORD_PEPPER in production
            pw_pepper = (self.PASSWORD_PEPPER or "").strip()
            if not pw_pepper:
                raise ValueError(
                    "PASSWORD_PEPPER must be configured in production. "
                    "Production requires a dedicated 32+ character cryptographically secure pepper."
                )
            if pw_pepper.lower() in self.INSECURE_JWT_PLACEHOLDERS or len(pw_pepper) < 32 or len(set(pw_pepper)) < 8:
                raise ValueError(
                    f"PASSWORD_PEPPER is using an insecure placeholder, too short ({len(pw_pepper)} chars), or lacks entropy in production. "
                    "Production requires at least 32 high-entropy random characters."
                )

            # Validate AADHAAR_PEPPER in production
            aadhaar_pep = (self.AADHAAR_PEPPER or "").strip()
            if not aadhaar_pep:
                raise ValueError(
                    "AADHAAR_PEPPER must be configured in production. "
                    "Keyed HMAC protection for sensitive Aadhaar IDs requires a dedicated 32+ character pepper."
                )
            if aadhaar_pep.lower() in self.INSECURE_JWT_PLACEHOLDERS or len(aadhaar_pep) < 32 or len(set(aadhaar_pep)) < 8:
                raise ValueError(
                    f"AADHAAR_PEPPER is using an insecure placeholder, too short ({len(aadhaar_pep)} chars), or lacks entropy in production."
                )
            if aadhaar_pep == pw_pepper:
                raise ValueError(
                    "AADHAAR_PEPPER must not be identical to PASSWORD_PEPPER. "
                    "Cryptographic domain separation requires distinct peppers."
                )

            # Validate reCAPTCHA keys in production
            if self.ENABLE_RECAPTCHA:
                if self.RECAPTCHA_SECRET_KEY in {
                    "6LeIxAcTAAAAAGG-vFI1TnFTxWGRtAUMuO_FnD4Q",
                    "6LeIxAcTAAAAAGG-vFI1TnRWxMZNFuojJ4WifJWe",
                }:
                    raise ValueError("Cannot use Google reCAPTCHA public test secret key in production.")

            # Validate WhatsApp service token in production
            if self.WHATSAPP_ENABLED:
                wa_token = (self.WHATSAPP_SERVICE_TOKEN or "").strip()
                if not wa_token or wa_token == "pathlab_wa_sec_token_9f83a21b47c0e6" or wa_token.lower() in self.INSECURE_JWT_PLACEHOLDERS:
                    raise ValueError(
                        "WHATSAPP_SERVICE_TOKEN is missing or using an insecure default placeholder in production. "
                        "Configure a unique, high-entropy secret token for WhatsApp service authentication."
                    )
                if len(wa_token) < 16:
                    raise ValueError(
                        f"WHATSAPP_SERVICE_TOKEN is too short ({len(wa_token)} chars) for production. Minimum 16 characters required."
                    )

            # Validate Redis TLS verification in production
            if self.REDIS_URL.startswith("rediss://"):
                if not self.REDIS_SSL_VERIFY:
                    raise ValueError(
                        "REDIS_SSL_VERIFY cannot be False in production for rediss:// connections. "
                        "TLS certificate verification is required to prevent man-in-the-middle attacks."
                    )

        return self

    # Email
    MAIL_USERNAME: str = ""
    MAIL_PASSWORD: str = ""
    MAIL_FROM: str = "accounts@akritidc.in"
    MAIL_FROM_NAME: str = "PATHLAB"
    MAIL_PORT: int = 587
    MAIL_SERVER: str = "smtp.gmail.com"
    MAIL_TLS: bool = True
    MAIL_SSL: bool = False
    BREVO_API_KEY: str = ""


    # Lab
    LAB_UPI_VPA: str = "akritidc@upi"
    LAB_NAME: str = "PATHLAB"
    LAB_ADDRESS: str = "NEAR, PUSHPANJALI MOTORS, PIRPAINDI ROAD, GODDA 814133 JHARKHAND"
    LAB_PHONE: str = "9876543210"
    LAB_GSTIN: str = ""

    # --- LLM / AI Copilot Settings ---
    LLM_PROVIDER: str = "groq"  # "groq", "nvidia", "openai", "custom"
    LLM_API_KEY: str = ""
    LLM_BASE_URL: str = ""
    LLM_MODEL: str = ""
    LLM_TEMPERATURE: float = 0.6
    LLM_TOP_P: float = 0.95
    LLM_MAX_TOKENS: int = 600

    # Global Distributed AI Admission Controller (Mandatory 100 req / rolling 60s)
    AI_GLOBAL_LIMIT_PER_WINDOW: int = 100
    AI_GLOBAL_WINDOW_SECONDS: int = 60
    AI_MAX_QUEUE_SIZE: int = 500
    AI_MAX_QUEUE_WAIT_SECONDS: int = 90
    AI_MAX_INFLIGHT: int = 20
    AI_PROVIDER_MAX_INFLIGHT: int = 12
    AI_PER_USER_LIMIT_ADMIN: int = 100
    AI_PER_USER_LIMIT_STAFF: int = 60

    COPILOT_LIMIT_ADMIN: int = 100
    COPILOT_LIMIT_STAFF: int = 60

    GROQ_API_KEY: str = ""
    GROQ_BASE_URL: str = "https://api.groq.com/openai/v1"
    GROQ_MODEL: str = "qwen/qwen3.8-27b"

    NVIDIA_API_KEY: str = ""
    NVIDIA_BASE_URL: str = "https://integrate.api.nvidia.com/v1"
    NVIDIA_MODEL: str = "nvidia/nemotron-3.5-lightning-30b-a3b"

    OPENAI_API_KEY: str = ""
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"

    @property
    def effective_llm_api_key(self) -> str:
        if self.LLM_API_KEY:
            return self.LLM_API_KEY
        provider = (self.LLM_PROVIDER or "").lower()
        if provider == "groq" and self.GROQ_API_KEY:
            return self.GROQ_API_KEY
        if provider == "nvidia" and self.NVIDIA_API_KEY:
            return self.NVIDIA_API_KEY
        if provider == "openai" and self.OPENAI_API_KEY:
            return self.OPENAI_API_KEY
        return self.NVIDIA_API_KEY or self.GROQ_API_KEY or self.OPENAI_API_KEY or ""

    @property
    def effective_llm_base_url(self) -> str:
        if self.LLM_BASE_URL:
            return self.LLM_BASE_URL
        provider = (self.LLM_PROVIDER or "").lower()
        if provider == "groq":
            return self.GROQ_BASE_URL or "https://api.groq.com/openai/v1"
        if provider == "nvidia":
            return self.NVIDIA_BASE_URL or "https://integrate.api.nvidia.com/v1"
        if provider == "openai":
            return self.OPENAI_BASE_URL or "https://api.openai.com/v1"
        if self.NVIDIA_API_KEY:
            return self.NVIDIA_BASE_URL or "https://integrate.api.nvidia.com/v1"
        if self.GROQ_API_KEY:
            return self.GROQ_BASE_URL or "https://api.groq.com/openai/v1"
        return self.OPENAI_BASE_URL or "https://api.openai.com/v1"

    @property
    def effective_llm_model(self) -> str:
        if self.LLM_MODEL:
            return self.LLM_MODEL
        provider = (self.LLM_PROVIDER or "").lower()
        if provider == "groq":
            return self.GROQ_MODEL or "qwen/qwen3.8-27b"
        if provider == "nvidia":
            return self.NVIDIA_MODEL or "nvidia/nemotron-3.5-lightning-30b-a3b"
        if provider == "openai":
            return "gpt-4o-mini"
        if self.NVIDIA_API_KEY:
            return self.NVIDIA_MODEL or "nvidia/nemotron-3.5-lightning-30b-a3b"
        if self.GROQ_API_KEY:
            return self.GROQ_MODEL or "qwen/qwen3.8-27b"
        return "nvidia/nemotron-3.5-lightning-30b-a3b"
    # ---------------------------------

    DISABLE_PGVECTOR: bool = True

    # Seed
    ADMIN_SEED_EMAIL: str = "admin@akritidc.in"
    ADMIN_SEED_TEMP_PASSWORD: str = ""

    # Google reCAPTCHA
    RECAPTCHA_SITE_KEY: str = "6LeIxAcTAAAAAJcZVRqyHh71UMIEGNQ_MXjiZKhI"
    RECAPTCHA_SECRET_KEY: str = "6LeIxAcTAAAAAGG-vFI1TnFTxWGRtAUMuO_FnD4Q"
    ENABLE_RECAPTCHA: bool = False

    # ClamAV Antivirus
    ENABLE_CLAMAV: bool = False
    CLAMAV_HOST: str = "localhost"
    CLAMAV_PORT: int = 3310
    CLAMAV_REQUIRED_IN_PROD: bool = True

    # Trusted Reverse Proxies (CIDR list allowed to supply X-Forwarded-For)
    TRUSTED_PROXY_CIDRS: str = "127.0.0.1/32,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"

    # Environment
    ENVIRONMENT: str = "development"
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    @field_validator("ENVIRONMENT", mode="after")
    @classmethod
    def normalize_environment(cls, v: str) -> str:
        if isinstance(v, str):
            v_clean = v.strip().lower()
            if v_clean in ("prod", "production", "prd"):
                return "production"
            if v_clean in ("dev", "development"):
                return "development"
            if v_clean in ("test", "testing"):
                return "testing"
            if v_clean in ("stage", "staging"):
                return "staging"
            return v_clean
        return v

    # Storage Settings ('s3' for Joy.services S3, or 'local' fallback)
    STORAGE_PROVIDER: str = "s3"

    # S3 Object Storage (joy.services / AWS S3 / MinIO)
    S3_ENDPOINT_URL: str = "https://nz.in.s3.joy.services"
    S3_ACCESS_KEY_ID: str = ""
    S3_SECRET_ACCESS_KEY: str = ""
    S3_BUCKET_NAME: str = "pathlab-reprts"
    S3_REGION_NAME: str = "default"
    S3_SIGNATURE_VERSION: str = "s3v4"
    S3_ADDRESSING_STYLE: str = "path"

    # WhatsApp Integration Service
    WHATSAPP_ENABLED: bool = True
    WHATSAPP_SERVICE_URL: str = "http://127.0.0.1:8005"
    WHATSAPP_SERVICE_PORT: int = 8005
    WHATSAPP_SERVICE_TOKEN: str = ""
    WHATSAPP_SESSION_PATH: str = "WHATSAPP/session"
    WHATSAPP_OTP_EXPIRY_SECONDS: int = 300
    WHATSAPP_OTP_RESEND_COOLDOWN_SECONDS: int = 60
    WHATSAPP_MAX_OTP_ATTEMPTS: int = 3
    WHATSAPP_MESSAGE_TIMEOUT_SECONDS: int = 15
    WHATSAPP_MAX_RETRIES: int = 3

    # Cashfree Payment Gateway (Merchant-Hosted UPI QR)
    CASHFREE_ENV: str = "sandbox"  # sandbox | production
    CASHFREE_CLIENT_ID: str = ""
    CASHFREE_CLIENT_SECRET: str = ""
    CASHFREE_API_VERSION: str = "2025-01-01"
    CASHFREE_ORDER_EXPIRY_MINUTES: int = 30
    CASHFREE_WEBHOOK_URL: str = ""
    ORPHAN_PAYMENT_AUTO_REFUND_ENABLED: bool = True
    ORPHAN_PAYMENT_AUTO_REFUND_HOURS: int = 36
    ORPHAN_PAYMENT_SWEEP_INTERVAL_SECONDS: int = 300
    APP_PUBLIC_BASE_URL: str = "http://localhost:8000"

    @field_validator("ORPHAN_PAYMENT_AUTO_REFUND_HOURS", mode="after")
    @classmethod
    def validate_orphan_refund_hours(cls, v: int) -> int:
        return max(1, int(v or 36))

    @field_validator("ORPHAN_PAYMENT_SWEEP_INTERVAL_SECONDS", mode="after")
    @classmethod
    def validate_orphan_sweep_interval(cls, v: int) -> int:
        return max(30, int(v or 300))

    @field_validator("CASHFREE_ENV", mode="after")
    @classmethod
    def normalize_cashfree_env(cls, v: str) -> str:
        cleaned = (v or "sandbox").strip().lower()
        if cleaned in ("prod", "live", "production"):
            return "production"
        if cleaned in ("sandbox", "test", "uat"):
            return "sandbox"
        raise ValueError("CASHFREE_ENV must be either 'sandbox' or 'production'")

    @model_validator(mode="after")
    def validate_cashfree_mode_consistency(self):
        cid = (self.CASHFREE_CLIENT_ID or "").strip()
        csec = (self.CASHFREE_CLIENT_SECRET or "").strip()
        # Prevent accidental mixing of obvious Cashfree test markers in production mode
        if cid and csec and self.CASHFREE_ENV == "production":
            if cid.upper().startswith("TEST") or "SANDBOX" in cid.upper():
                raise ValueError(
                    "Sandbox Cashfree Client ID cannot be used when CASHFREE_ENV=production."
                )
        return self

    @property
    def cashfree_base_url(self) -> str:
        return "https://api.cashfree.com/pg" if self.CASHFREE_ENV == "production" else "https://sandbox.cashfree.com/pg"

    @property
    def cashfree_configured(self) -> bool:
        cid = (self.CASHFREE_CLIENT_ID or "").strip()
        csec = (self.CASHFREE_CLIENT_SECRET or "").strip()
        placeholders = {"", "your_test_app_id", "your_test_secret_key", "your_cashfree_client_id", "your_cashfree_client_secret"}
        return cid.lower() not in placeholders and csec.lower() not in placeholders

    def require_cashfree_config(self) -> None:
        if not self.cashfree_configured:
            raise ValueError(
                "Cashfree Payment Gateway credentials are not configured. "
                "Set CASHFREE_CLIENT_ID and CASHFREE_CLIENT_SECRET in the root .env file."
            )
        if not (self.CASHFREE_API_VERSION or "").strip():
            raise ValueError("CASHFREE_API_VERSION must be configured (e.g. 2025-01-01).")

    # CORS
    ALLOWED_ORIGINS: str = (
        "http://localhost:8000,"
        "http://127.0.0.1:8000,"
        "http://localhost:3000,"
        "http://127.0.0.1:3000,"
        "http://localhost:3001,"
        "http://127.0.0.1:3001,"
        "https://akritidc.onrender.com,"
        "https://akritidc.in,"
        "https://www.akritidc.in"
    )

    @property
    def cors_origins(self) -> List[str]:
        origins = [o.strip().rstrip("/") for o in self.ALLOWED_ORIGINS.split(",") if o.strip()]
        if self.is_production:
            origins = [
                o for o in origins
                if not any(h in o.lower() for h in ("localhost", "127.0.0.1", "0.0.0.0"))
            ]
        return origins

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT.lower() in ("production", "prod", "prd")

    @property
    def cookie_secure(self) -> bool:
        return self.ENVIRONMENT.lower() in ("production", "prod", "prd", "staging", "stage")

    class Config:
        env_file = ROOT_ENV_FILE
        env_file_encoding = "utf-8"
        extra = "ignore"


settings = Settings()
