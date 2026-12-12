"""Dokploy API integration helpers."""

from dokploy_wizard.dokploy.bootstrap_auth import (
    API_KEY_CREATE_PATH,
    AUTH_SESSION_PATHS,
    AUTH_SIGN_IN_PATHS,
    AUTH_SIGN_UP_PATHS,
    DokployBootstrapAuthClient,
    DokployBootstrapAuthError,
    DokployBootstrapAuthResult,
)
from dokploy_wizard.dokploy.cli_client import (
    DokployCliApiClient,
    make_token_client,
)
from dokploy_wizard.dokploy.client import (
    DokployApiClient,
    DokployApiError,
    DokployComposeRecord,
    DokployComposeSummary,
    DokployCreatedProject,
    DokployDeployResult,
    DokployEnvironmentSummary,
    DokployProjectSummary,
    DokployScheduleRecord,
)
from dokploy_wizard.dokploy.cloudflared import DokployCloudflaredBackend
from dokploy_wizard.dokploy.coder import (
    DokployCoderBackend,
    parse_collaborator_passwords,
    sync_stack_identities,
)
from dokploy_wizard.dokploy.compose_noop import (
    ComposeApplyResult,
    apply_compose_noop_guard,
    load_compose_artifact_hash,
    persist_compose_artifact_hash,
)
from dokploy_wizard.dokploy.docuseal import DokployDocuSealBackend
from dokploy_wizard.dokploy.filex import DokployFilexBackend, LoopbackSigV4Client
from dokploy_wizard.dokploy.gitea import DokployGiteaBackend
from dokploy_wizard.dokploy.headscale import DokployHeadscaleBackend
from dokploy_wizard.dokploy.matrix import DokployMatrixBackend
from dokploy_wizard.dokploy.moodle import DokployMoodleBackend
from dokploy_wizard.dokploy.seaweedfs import DokploySeaweedFsBackend
from dokploy_wizard.dokploy.shared_core import (
    DokploySharedCoreBackend,
    build_litellm_consumer_model_allowlists,
)

__all__ = [
    "DokployApiClient",
    "DokployCliApiClient",
    "DokployApiError",
    "DokployBootstrapAuthClient",
    "DokployBootstrapAuthError",
    "DokployBootstrapAuthResult",
    "ComposeApplyResult",
    "DokployComposeRecord",
    "DokployComposeSummary",
    "DokployCloudflaredBackend",
    "DokployCoderBackend",
    "DokployDocuSealBackend",
    "DokployFilexBackend",
    "DokployGiteaBackend",
    "LoopbackSigV4Client",
    "DokployCreatedProject",
    "DokployDeployResult",
    "DokployHeadscaleBackend",
    "DokployMatrixBackend",
    "DokployMoodleBackend",
    "DokploySeaweedFsBackend",
    "DokployEnvironmentSummary",
    "DokployProjectSummary",
    "DokployScheduleRecord",
    "make_token_client",
    "DokploySharedCoreBackend",
    "build_litellm_consumer_model_allowlists",
    "parse_collaborator_passwords",
    "sync_stack_identities",
    "apply_compose_noop_guard",
    "load_compose_artifact_hash",
    "persist_compose_artifact_hash",
    "API_KEY_CREATE_PATH",
    "AUTH_SESSION_PATHS",
    "AUTH_SIGN_IN_PATHS",
    "AUTH_SIGN_UP_PATHS",
]
