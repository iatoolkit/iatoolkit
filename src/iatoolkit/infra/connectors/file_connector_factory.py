import json
import os
from typing import Dict
from iatoolkit.common.interfaces.secret_provider import SecretProvider
from iatoolkit.infra.connectors.file_connector import FileConnector
from iatoolkit.infra.connectors.local_file_connector import LocalFileConnector
from iatoolkit.infra.connectors.s3_connector import S3Connector
from iatoolkit.infra.connectors.google_cloud_storage_connector import GoogleCloudStorageConnector
from iatoolkit.infra.connectors.google_drive_connector import GoogleDriveConnector


# One bucket for every S3 connector of this installation, whatever each
# company's configuration names. A staging copy of the platform sets it so its
# tenants (which share short names with production) never read, write or
# delete production objects; production leaves it unset (BL-036).
S3_BUCKET_OVERRIDE_ENV = "IAT_S3_BUCKET_OVERRIDE"


class FileConnectorFactory:
    @staticmethod
    def _resolve_json_secret(
        secret_provider: SecretProvider | None,
        company_short_name: str | None,
        key_name: str | None,
    ) -> dict | None:
        raw_value = FileConnectorFactory._resolve_secret_value(
            secret_provider,
            company_short_name,
            key_name,
        )
        if not raw_value:
            return None

        if isinstance(raw_value, dict):
            return raw_value

        try:
            return json.loads(raw_value)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"Secret '{key_name}' does not contain a valid JSON service account payload"
            ) from exc

    @staticmethod
    def _resolve_secret_value(
        secret_provider: SecretProvider | None,
        company_short_name: str | None,
        key_name: str | None,
        default: str | None = None,
    ) -> str | None:
        normalized = (key_name or "").strip()
        if not normalized:
            return default

        if secret_provider and company_short_name:
            return secret_provider.get_secret(company_short_name, normalized, default=default)

        return os.getenv(normalized, default)

    @staticmethod
    def create(
        config: Dict,
        company_short_name: str | None = None,
        secret_provider: SecretProvider | None = None,
    ) -> FileConnector:
        """
        Crea un conector basado en un diccionario de configuración.
        Permite pasar credenciales explícitas en 'auth' o 'service_account_path',
        o dejar que el conector use sus defaults.
        """
        connector_type = config.get('type')

        if connector_type == 'local':
            return LocalFileConnector(config['path'])

        elif connector_type == 's3':
            # Resolve credentials in a single place for the whole toolkit.
            auth = config.get('auth', {})
            if not auth:
                auth_env = config.get('auth_env') or {}
                a_env = auth_env.get('aws_access_key_id_secret_ref') or auth_env.get('aws_access_key_id_env')
                s_env = auth_env.get('aws_secret_access_key_secret_ref') or auth_env.get('aws_secret_access_key_env')
                r_env = auth_env.get('aws_region_secret_ref') or auth_env.get('aws_region_env')

                access_key = FileConnectorFactory._resolve_secret_value(
                    secret_provider,
                    company_short_name,
                    a_env,
                ) if a_env else None
                secret_key = FileConnectorFactory._resolve_secret_value(
                    secret_provider,
                    company_short_name,
                    s_env,
                ) if s_env else None
                region = FileConnectorFactory._resolve_secret_value(
                    secret_provider,
                    company_short_name,
                    r_env,
                ) if r_env else None

                if access_key and secret_key:
                    auth = {
                        'aws_access_key_id': access_key,
                        'aws_secret_access_key': secret_key,
                        'region_name': region or FileConnectorFactory._resolve_secret_value(
                            secret_provider,
                            company_short_name,
                            'AWS_REGION',
                            default='us-east-1',
                        )
                    }
                else:
                    # Fall back to the standard AWS_* env vars (or empty to enable default chain).
                    auth = {
                        'aws_access_key_id': FileConnectorFactory._resolve_secret_value(
                            secret_provider,
                            company_short_name,
                            'AWS_ACCESS_KEY_ID',
                        ),
                        'aws_secret_access_key': FileConnectorFactory._resolve_secret_value(
                            secret_provider,
                            company_short_name,
                            'AWS_SECRET_ACCESS_KEY',
                        ),
                        'region_name': FileConnectorFactory._resolve_secret_value(
                            secret_provider,
                            company_short_name,
                            'AWS_REGION',
                            default='us-east-1',
                        )
                    }

            return S3Connector(
                bucket=os.getenv(S3_BUCKET_OVERRIDE_ENV, '').strip() or config['bucket'],
                prefix=config.get('prefix', ''),
                folder=config.get('folder', ''),
                auth=auth
            )

        elif connector_type == 'gdrive':
            service_account_info = FileConnectorFactory._resolve_json_secret(
                secret_provider,
                company_short_name,
                config.get('service_account_secret_ref'),
            )
            return GoogleDriveConnector(
                folder_id=config['folder_id'],
                service_account_path=config.get('service_account', 'service_account.json'),
                service_account_info=service_account_info,
            )

        elif connector_type in ['gcs', 'google_cloud_storage']:
            service_account_info = FileConnectorFactory._resolve_json_secret(
                secret_provider,
                company_short_name,
                config.get('service_account_secret_ref'),
            )
            return GoogleCloudStorageConnector(
                bucket_name=config['bucket'],
                service_account_path=config.get('service_account_path', 'service_account.json'),
                service_account_info=service_account_info,
            )

        else:
            raise ValueError(f"Unknown connector type: {connector_type}")
