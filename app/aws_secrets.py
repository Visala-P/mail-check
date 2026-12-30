"""
aws_secrets.py
--------------
Load application configuration from AWS Secrets Manager or environment
variables (.env / GitHub Secrets).

When USE_AWS_SECRETS is enabled (default), AWS Secrets Manager takes
priority over .env and existing environment variables. When disabled
(USE_AWS_SECRETS=false), existing environment variables and .env values
are used and validated directly.
"""

import io
import json
import logging
import os
import re
import threading

logger = logging.getLogger(__name__)

DEFAULT_SECRET_NAME = "prod/aisub/env"
DEFAULT_REGION = "us-east-1"

SECRET_KEY_ALIASES = {
    "JOBDIVA_CLIENT_ID": "JOBDIVA_CLIENT",
    "CLIENT_ID": "AISUBREVIEW_CLIENT_ID",
    "CLIENT_SECRET": "AISUBREVIEW_CLIENT_SECRET",
    "TENANT_ID": "AISUBREVIEW_TENANT_ID",
    "USER_EMAIL": "AISUBREVIEW_USER_EMAIL",
    "REDIRECT_URI": "AISUBREVIEW_REDIRECT_URI",
}

DEPRECATED_SECRET_NAMES = frozenset({
    "CLIENT_ID",
    "CLIENT_SECRET",
    "TENANT_ID",
    "USER_EMAIL",
    "REDIRECT_URI",
})

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_OFF = {"0", "false", "no", "off"}

_lock = threading.Lock()
_result = None
_aws_secret_keys = set()


class SecretsConfigError(RuntimeError):
    """Configuration could not be loaded or validated."""


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)

    if raw is None or not raw.strip():
        return default

    return raw.strip().lower() not in _OFF


def _read_dotenv() -> None:
    from dotenv import load_dotenv
    load_dotenv()


def _fetch_secret_text(name: str, region: str) -> str:
    where = f"secret '{name}' in {region}"

    try:
        import boto3
        from botocore.config import Config
        from botocore.exceptions import (
            BotoCoreError,
            ClientError,
            ConnectTimeoutError,
            EndpointConnectionError,
            NoCredentialsError,
            PartialCredentialsError,
            ReadTimeoutError,
        )
    except ImportError as exc:
        raise SecretsConfigError(
            "AWS Secrets Manager is enabled but boto3 is not installed. "
            "Run: pip install boto3"
        ) from exc

    try:
        client = boto3.client(
            "secretsmanager",
            region_name=region,
            config=Config(
                connect_timeout=5,
                read_timeout=10,
                retries={
                    "max_attempts": 2,
                    "mode": "standard",
                },
            ),
        )

        response = client.get_secret_value(SecretId=name)

    except (NoCredentialsError, PartialCredentialsError) as exc:
        raise SecretsConfigError(
            f"No usable AWS credentials to read {where}. "
            "Configure AWS credentials or use an IAM role."
        ) from exc

    except ClientError as exc:
        code = exc.response.get("Error", {}).get(
            "Code", "UnknownError"
        )

        hints = {
            "ResourceNotFoundException":
                "Check AWS_SECRET_NAME and AWS_DEFAULT_REGION.",
            "AccessDeniedException":
                "The AWS identity needs secretsmanager:GetSecretValue "
                "and possibly kms:Decrypt.",
            "UnrecognizedClientException":
                "The AWS access key is invalid.",
            "InvalidSignatureException":
                "Check the AWS secret access key and system clock.",
            "ExpiredTokenException":
                "The AWS session token has expired.",
            "DecryptionFailure":
                "The AWS identity needs kms:Decrypt permission.",
            "InvalidRequestException":
                "The secret is scheduled for deletion or is invalid.",
            "ThrottlingException":
                "AWS is throttling requests. Try again shortly.",
        }

        hint = hints.get(code, "See the AWS error code.")

        raise SecretsConfigError(
            f"AWS refused to return {where} ({code}): {hint}"
        ) from exc

    except (
        EndpointConnectionError,
        ConnectTimeoutError,
        ReadTimeoutError,
    ) as exc:
        raise SecretsConfigError(
            f"Could not connect to AWS Secrets Manager in {region}."
        ) from exc

    except BotoCoreError as exc:
        raise SecretsConfigError(
            f"Reading {where} failed ({type(exc).__name__})."
        ) from exc

    secret_text = response.get("SecretString")

    if secret_text is None:
        binary = response.get("SecretBinary")

        try:
            secret_text = binary.decode("utf-8") if binary else None
        except (UnicodeDecodeError, AttributeError) as exc:
            raise SecretsConfigError(
                f"{where} contains binary data that is not UTF-8."
            ) from exc

    if not secret_text or not secret_text.strip():
        raise SecretsConfigError(f"{where} is empty.")

    return secret_text


def _parse(secret_text: str, where: str) -> dict:
    try:
        data = json.loads(secret_text)
    except ValueError:
        data = None

    if isinstance(data, dict):
        return data

    if data is not None:
        raise SecretsConfigError(
            f"{where} must contain a JSON object of NAME: value pairs."
        )

    from dotenv import dotenv_values

    pairs = {
        key: value
        for key, value in dotenv_values(
            stream=io.StringIO(secret_text)
        ).items()
        if value is not None
    }

    if pairs:
        return pairs

    raise SecretsConfigError(
        f"{where} is neither a JSON object nor NAME=value lines."
    )


def _env_value(value):
    if value is None:
        return None

    if isinstance(value, bool):
        return "true" if value else "false"

    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"))

    return str(value)


def _effective_secret_values(values: dict) -> dict:
    """Apply aliases to a copy of the configuration values."""

    effective = dict(values)

    for source, target in SECRET_KEY_ALIASES.items():
        if source in values and target not in values:
            effective[target] = values[source]

    return effective


def _validate_required_keys(
    keys, secret_values: dict, source_label: str = "AWS Secrets Manager"
) -> None:
    """Validate that required configuration keys exist and are non-empty."""

    effective = _effective_secret_values(secret_values)

    missing = []

    for key in keys or []:
        value = _env_value(effective.get(key))

        if value is None or not str(value).strip():
            missing.append(key)

    if missing:
        raise SecretsConfigError(
            f"Required configuration missing or empty in {source_label}: "
            f"{', '.join(missing)}"
        )


def apply_to_environment(values: dict) -> dict:
    """Apply secret values to os.environ. Provided values take priority."""

    applied = []
    replaced = []
    skipped = []
    deprecated = []

    for key, raw in values.items():
        value = _env_value(raw)

        if (
            not isinstance(key, str)
            or not _ENV_NAME.match(key)
            or (value is not None and "\x00" in value)
        ):
            skipped.append(str(key)[:60])
            continue

        if value is None:
            continue

        if key in os.environ and os.environ[key] != value:
            replaced.append(key)

        os.environ[key] = value
        applied.append(key)

    direct = set(applied)

    for source, target in SECRET_KEY_ALIASES.items():
        if source in direct and target not in direct:
            if (
                target in os.environ
                and os.environ[target] != os.environ[source]
            ):
                replaced.append(target)

            os.environ[target] = os.environ[source]
            applied.append(target)

            if source in DEPRECATED_SECRET_NAMES:
                deprecated.append(source)

    return {
        "applied": applied,
        "replaced": replaced,
        "skipped": skipped,
        "deprecated": deprecated,
    }


def load_configuration(required_aws_keys=None) -> dict:
    """
    Load .env bootstrap settings, then AWS Secrets Manager (unless
    USE_AWS_SECRETS=false, in which case environment/.env values are used).

    required_aws_keys:
        Keys that must exist with non-empty values in the active secret source.
    """

    global _result, _aws_secret_keys

    with _lock:

        # Configuration may already have been loaded by another module.
        if _result is not None:
            if required_aws_keys:
                source_label = (
                    "environment / .env"
                    if _result.get("source") == "env"
                    else "AWS Secrets Manager"
                )
                _validate_required_keys(
                    required_aws_keys,
                    {
                        key: True
                        for key in _aws_secret_keys
                    },
                    source_label=source_label,
                )

            return _result

        _read_dotenv()

                if not _flag("USE_AWS_SECRETS", True):
            for source, target in SECRET_KEY_ALIASES.items():
                if source in os.environ and target not in os.environ:
                    os.environ[target] = os.environ[source]

            env_snapshot = dict(os.environ)

            _validate_required_keys(
                required_aws_keys,
                env_snapshot,
                source_label="environment / .env",
            )

            effective = _effective_secret_values(env_snapshot)
            _aws_secret_keys = {
                key
                for key, value in effective.items()
                if value is not None and str(value).strip()
            }

            logger.info(
                "Configuration: loaded from environment / .env (USE_AWS_SECRETS=false)."
            )

            _result = {
                "source": "env",
                "secret": None,
                "region": None,
                "loaded": 0,
                "replaced": [],
                "skipped": [],
                "deprecated": [],
            }
            return _result

        name = (os.environ.get("AWS_SECRET_NAME") or "").strip() or DEFAULT_SECRET_NAME
        region = (
            os.environ.get("AWS_DEFAULT_REGION")
            or os.environ.get("AWS_REGION")
            or ""
        ).strip() or DEFAULT_REGION
        where = f"secret '{name}' in {region}"

        try:
            secret_text = _fetch_secret_text(name, region)
            values = _parse(secret_text, where)
        except SecretsConfigError as exc:
            logger.error(f"Error fetching AWS secret: {exc}")
            if required_aws_keys:
                raise SecretsConfigError(
                    f"{exc} Required AWS credentials cannot be obtained."
                ) from exc

            if _flag("AWS_SECRETS_REQUIRED", True):
                raise SecretsConfigError(
                    f"{exc} Application will not start with missing "
                    "configuration. Set USE_AWS_SECRETS=false only "
                    "when AWS is intentionally not required."
                ) from exc

            logger.warning(
                "%s Continuing with .env / environment only.",
                exc,
            )

            _result = {
                "source": ".env (secret unavailable)",
                "secret": name,
                "region": region,
                "loaded": 0,
                "replaced": [],
                "skipped": [],
                "deprecated": [],
            }
            return _result

        # Validate required values BEFORE applying them to os.environ.
        _validate_required_keys(required_aws_keys, values)
        outcome = apply_to_environment(values)

        # Store actual AWS keys for validation on subsequent calls.
        effective = _effective_secret_values(values)
        _aws_secret_keys = {
            key
            for key, value in effective.items()
            if value is not None and str(value).strip()
        }

        if outcome["skipped"]:
            logger.warning(
                "Ignored %d invalid variable name(s): %s",
                len(outcome["skipped"]),
                ", ".join(outcome["skipped"]),
            )

        extra = ""
        if outcome["replaced"]:
            extra = f"; {len(outcome['replaced'])} existing values replaced"

        if outcome["deprecated"]:
            extra += (
                "; rename deprecated AWS secret keys: "
                + ", ".join(
                    f"{key} -> {SECRET_KEY_ALIASES[key]}"
                    for key in outcome["deprecated"]
                )
            )

        logger.info(
            "Configuration: %d variables loaded from AWS Secrets Manager "
            "(%s, %s)%s.",
            len(outcome["applied"]),
            name,
            region,
            extra,
        )

        _result = {
            "source": "aws",
            "secret": name,
            "region": region,
            "loaded": len(outcome["applied"]),
            "replaced": outcome["replaced"],
            "skipped": outcome["skipped"],
            "deprecated": outcome["deprecated"],
        }
        return _result


def reset_for_tests() -> None:
    """Reset cached configuration. Intended for tests only."""
    global _result, _aws_secret_keys
    with _lock:
        _result = None
        _aws_secret_keys = set()
