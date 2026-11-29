"""Central application settings. Production defaults fail closed."""
import json
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_NAME: str = "AI Backend"
    ENVIRONMENT: str = "development"
    DEBUG: bool = False

    DATABASE_URL: str
    # Bounded SQLAlchemy pool for constrained external session poolers.
    DATABASE_POOL_SIZE: int = 2
    DATABASE_MAX_OVERFLOW: int = 1
    DATABASE_POOL_TIMEOUT_SECONDS: int = 15
    DATABASE_CONNECT_TIMEOUT_SECONDS: int = 10

    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    AI_API_KEY: str
    # Optional PostHog capture; missing configuration must never block application startup.
    POSTHOG_PROJECT_TOKEN: str = ""
    POSTHOG_HOST: str = "https://us.i.posthog.com"
    AI_API_BASE_URL: str = "https://api.openai.com/v1"
    AI_MODEL: str = "gpt-4o-mini"
    AI_ALLOWED_MODELS: list[str] = []
    AI_PROVIDER: str = "openai"
    # Optional automatic failover when the primary provider times out or is rate-limited.
    AI_FALLBACK_PROVIDER: str = ""
    AI_FALLBACK_API_KEY: str = ""
    AI_FALLBACK_API_BASE_URL: str = ""
    AI_FALLBACK_MODEL: str = ""
    # Optional independent embeddings provider; blank values preserve AI-provider fallback.
    EMBEDDING_PROVIDER: str = ""
    EMBEDDING_API_KEY: str = ""
    EMBEDDING_API_BASE_URL: str = ""
    EMBEDDING_MODEL: str = ""
    EMBEDDING_DIMENSIONS: int = 768
    DAILY_AI_REQUEST_LIMIT: int = 20
    MAX_AI_OUTPUT_TOKENS: int = 1200
    # Maximum time to wait for the next provider chunk while streaming.
    AI_STREAM_IDLE_TIMEOUT_SECONDS: float = 60.0
    # Timeout for a non-streaming AI provider request.
    AI_REQUEST_TIMEOUT_SECONDS: float = 30.0
    # Optional JSON pricing map for admin cost analytics. Keep empty when
    # provider/model prices are not configured.
    AI_PRICING_JSON: str = "{}"
    # Optional current-month AI spend guardrail for admin analytics. 0 disables the budget.
    AI_MONTHLY_BUDGET_USD: float = 0.0

    WEB_SEARCH_TIMEOUT_SECONDS: float = 8.0
    WEB_SEARCH_MAX_RESULTS: int = 5

    # MCP integration is opt-in. No external MCP server is contacted unless enabled
    # and explicitly configured through MCP_SERVERS_JSON.
    MCP_ENABLED: bool = False
    MCP_SERVERS_JSON: str = "[]"
    MCP_MAX_SERVERS: int = 5
    MCP_MAX_TOOLS_PER_SERVER: int = 20
    # Explicit allowlist for Agent tools. MCP tools must also be allowed per server.
    AGENT_ALLOWED_TOOLS_JSON: str = "[\"calculator\",\"python\",\"web_search\",\"analyze_data\",\"create_project_archive\",\"list_project_files\",\"read_project_file\",\"search_project_files\",\"edit_project_file\"]"

    # OAuth / connector foundation. Providers stay disabled until credentials are configured.
    OAUTH_CALLBACK_BASE_URL: str = ""
    OAUTH_STATE_TTL_SECONDS: int = 600
    OAUTH_GOOGLE_CLIENT_ID: str = ""
    OAUTH_GOOGLE_CLIENT_SECRET: str = ""
    OAUTH_MICROSOFT_CLIENT_ID: str = ""
    OAUTH_MICROSOFT_CLIENT_SECRET: str = ""
    OAUTH_MICROSOFT_TENANT: str = "common"
    AGENT_MAX_TOOL_ARGUMENT_CHARS: int = 12_000
    AGENT_MAX_TOOL_ARGUMENT_DEPTH: int = 8

    FRONTEND_URL: str = "http://localhost:5173"
    INITIAL_ADMIN_EMAIL: str | None = None

    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = "noreply@example.com"
    SMTP_USE_TLS: bool = True

    MAX_FAILED_LOGIN_ATTEMPTS: int = 5
    ACCOUNT_LOCKOUT_MINUTES: int = 15
    TOTP_ISSUER_NAME: str = "AI Backend"
    TOTP_ENCRYPTION_KEY: str = ""

    CORS_ORIGINS: list[str] = ["http://localhost:5173"]
    TRUSTED_PROXY_NETWORKS: list[str] = [
        "127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"
    ]

    UPLOAD_DIR: str = "/app/uploads"
    # S3-compatible Object Storage is enabled only when bucket and endpoint are configured.
    S3_BUCKET: str = ""
    S3_ENDPOINT_URL: str = ""
    S3_REGION: str = ""
    S3_ACCESS_KEY_ID: str = ""
    S3_SECRET_ACCESS_KEY: str = ""
    MAX_UPLOAD_SIZE_MB: int = 10
    MAX_FILES_PER_USER: int = 100
    MAX_STORAGE_PER_USER_MB: int = 500

    PAYMENT_PROVIDER: str = "stripe"
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    PAYPAL_CLIENT_ID: str = ""
    PAYPAL_CLIENT_SECRET: str = ""
    PAYPAL_WEBHOOK_ID: str = ""
    PAYPAL_API_BASE: str = "https://api-m.sandbox.paypal.com"
    BILLING_SUCCESS_PATH: str = "/billing/success"
    BILLING_CANCEL_PATH: str = "/billing/cancel"

    REDIS_URL: str = "redis://redis:6379/0"
    CELERY_BROKER_URL: str = "redis://redis:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://redis:6379/1"
    CACHE_TTL_SECONDS: int = 60

    # Preview builds stay disabled unless an explicitly configured isolated builder exists.
    PREVIEW_BUILDER_URL: str = ""
    PREVIEW_BUILDER_TOKEN: str = ""
    PREVIEW_BUILD_TIMEOUT_SECONDS: float = 120.0
    PREVIEW_MAX_FILES: int = 200
    PREVIEW_MAX_TOTAL_CHARS: int = 450_000
    PREVIEW_MAX_ARTIFACT_BYTES: int = 10 * 1024 * 1024
    PREVIEW_TOKEN_TTL_SECONDS: int = 900

    CLINICALTRIALS_BASE_URL: str = "https://clinicaltrials.gov/api/v2"
    RXNORM_BASE_URL: str = "https://rxnav.nlm.nih.gov/REST"
    PUBMED_BASE_URL: str = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    OPENFDA_BASE_URL: str = "https://api.fda.gov"
    NPI_REGISTRY_BASE_URL: str = "https://npiregistry.cms.hhs.gov/api"
    MEDICARE_CARE_COMPARE_BASE_URL: str = "https://data.cms.gov"
    DAILYMED_BASE_URL: str = "https://dailymed.nlm.nih.gov/dailymed/services/v2"
    CMS_OPEN_DATA_BASE_URL: str = "https://data.cms.gov/provider-data/api/1"
    CMS_COVERAGE_BASE_URL: str = "https://api.coverage.cms.gov"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("DATABASE_POOL_SIZE")
    @classmethod
    def validate_database_pool_size(cls, value: int) -> int:
        if value < 1:
            raise ValueError("DATABASE_POOL_SIZE must be at least 1")
        return value

    @field_validator("DATABASE_MAX_OVERFLOW")
    @classmethod
    def validate_database_max_overflow(cls, value: int) -> int:
        if value < 0:
            raise ValueError("DATABASE_MAX_OVERFLOW cannot be negative")
        return value

    @field_validator("DATABASE_POOL_TIMEOUT_SECONDS")
    @classmethod
    def validate_database_pool_timeout(cls, value: int) -> int:
        if value < 1:
            raise ValueError("DATABASE_POOL_TIMEOUT_SECONDS must be at least 1")
        return value

    @field_validator("DATABASE_CONNECT_TIMEOUT_SECONDS")
    @classmethod
    def validate_database_connect_timeout(cls, value: int) -> int:
        if value < 1 or value > 60:
            raise ValueError("DATABASE_CONNECT_TIMEOUT_SECONDS must be between 1 and 60")
        return value

    @field_validator("PREVIEW_BUILD_TIMEOUT_SECONDS")
    @classmethod
    def validate_preview_build_timeout(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("PREVIEW_BUILD_TIMEOUT_SECONDS must be greater than 0")
        return value

    @field_validator("PREVIEW_TOKEN_TTL_SECONDS")
    @classmethod
    def validate_preview_token_ttl(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("PREVIEW_TOKEN_TTL_SECONDS must be greater than 0")
        return value

    @field_validator("PREVIEW_MAX_FILES", "PREVIEW_MAX_TOTAL_CHARS", "PREVIEW_MAX_ARTIFACT_BYTES")
    @classmethod
    def validate_preview_limits(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("Preview security limits must be greater than 0")
        return value

    @field_validator("AI_MONTHLY_BUDGET_USD")
    @classmethod
    def validate_monthly_budget(cls, value: float) -> float:
        if value < 0:
            raise ValueError("AI_MONTHLY_BUDGET_USD cannot be negative")
        return value

    @field_validator("AI_STREAM_IDLE_TIMEOUT_SECONDS")
    @classmethod
    def validate_stream_idle_timeout(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("AI_STREAM_IDLE_TIMEOUT_SECONDS must be greater than 0")
        return value

    @field_validator("AI_REQUEST_TIMEOUT_SECONDS")
    @classmethod
    def validate_ai_request_timeout(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("AI_REQUEST_TIMEOUT_SECONDS must be greater than 0")
        return value

    @field_validator("MCP_SERVERS_JSON", mode="before")
    @classmethod
    def validate_mcp_servers_json(cls, value):
        if value is None or value == "":
            return "[]"
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError("MCP_SERVERS_JSON must be valid JSON") from exc
            if not isinstance(parsed, list):
                raise ValueError("MCP_SERVERS_JSON must be a JSON list")
            return json.dumps(parsed, ensure_ascii=False)
        raise ValueError("MCP_SERVERS_JSON must be a JSON string")

    @field_validator("AGENT_ALLOWED_TOOLS_JSON", mode="before")
    @classmethod
    def validate_agent_allowed_tools_json(cls, value):
        if value is None or value == "":
            return "[]"
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError("AGENT_ALLOWED_TOOLS_JSON must be valid JSON") from exc
            if not isinstance(parsed, list):
                raise ValueError("AGENT_ALLOWED_TOOLS_JSON must be a JSON list")
            normalized = [str(item).strip() for item in parsed if str(item).strip()]
            return json.dumps(normalized, ensure_ascii=False)
        raise ValueError("AGENT_ALLOWED_TOOLS_JSON must be a JSON string")

    @field_validator("AGENT_MAX_TOOL_ARGUMENT_CHARS", "AGENT_MAX_TOOL_ARGUMENT_DEPTH", "MCP_MAX_SERVERS", "MCP_MAX_TOOLS_PER_SERVER")
    @classmethod
    def validate_agent_security_limits(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("Agent security limits must be greater than 0")
        return value

    @field_validator("AI_ALLOWED_MODELS", mode="before")
    @classmethod
    def parse_allowed_models(cls, value):
        if value is None or value == "":
            return []
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, list):
                    return [str(item).strip() for item in parsed if str(item).strip()]
            except json.JSONDecodeError:
                return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors(cls, value):
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError:
                pass
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @model_validator(mode="after")
    def validate_production(self):
        normalized_models = []
        for model in [*self.AI_ALLOWED_MODELS, self.AI_MODEL]:
            value = model.strip()
            if value and value not in normalized_models:
                normalized_models.append(value)
        self.AI_ALLOWED_MODELS = normalized_models

        if self.ENVIRONMENT == "production":
            if self.DEBUG:
                raise ValueError("DEBUG must be false in production")
            if not self.JWT_SECRET_KEY or self.JWT_SECRET_KEY.startswith("change_me"):
                raise ValueError("A strong JWT_SECRET_KEY is required in production")
            if not self.AI_API_KEY or self.AI_API_KEY.startswith("your_"):
                raise ValueError("A real AI_API_KEY is required in production")
            if not self.INITIAL_ADMIN_EMAIL:
                raise ValueError("INITIAL_ADMIN_EMAIL is required in production")
            if not self.SMTP_HOST or not self.SMTP_FROM_EMAIL:
                raise ValueError("SMTP must be configured in production")
            if not self.TOTP_ENCRYPTION_KEY:
                raise ValueError("TOTP_ENCRYPTION_KEY is required in production")
            if (
                (self.OAUTH_GOOGLE_CLIENT_ID or self.OAUTH_MICROSOFT_CLIENT_ID)
                and (
                    not self.OAUTH_CALLBACK_BASE_URL
                    or not self.OAUTH_CALLBACK_BASE_URL.startswith("https://")
                )
            ):
                raise ValueError(
                    "OAUTH_CALLBACK_BASE_URL must be HTTPS when OAuth connectors are configured in production"
                )
            if self.PREVIEW_BUILDER_URL and not self.PREVIEW_BUILDER_URL.startswith("https://"):
                raise ValueError("PREVIEW_BUILDER_URL must use HTTPS in production")
            if self.PREVIEW_BUILDER_URL and not self.PREVIEW_BUILDER_TOKEN:
                raise ValueError("PREVIEW_BUILDER_TOKEN is required when PREVIEW_BUILDER_URL is configured")
            if any("localhost" in origin or "127.0.0.1" in origin for origin in self.CORS_ORIGINS):
                raise ValueError("Production CORS_ORIGINS cannot contain localhost")
        return self


settings = Settings()
