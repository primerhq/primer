"""Read shape of a secret reference in a credential field.

A field whose whole value is exactly one ``${secret:NAME}`` placeholder is a reference and is
served as that text, unmasked, whatever the field's masking convention. Literal values keep the
mask (the tail-revealing ``ApiKeySecret`` shape on LLM/embedding api_key fields, the bare
ten-asterisk mask everywhere else), and a field that mixes a literal with a placeholder is not a
reference, so it stays masked. A full-replace update that sends the served reference back keeps
the reference, exactly like a mask keeps a stored literal.
"""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from primer.model.channel import SlackChannelProviderConfig
from primer.model.common import SERVING_NON_ADMIN, preserve_masked_secrets
from primer.model.oidc import OidcProvider
from primer.model.provider import (
    AnthropicConfig,
    ObjectStoreProviderType,
    CrossEncoderProvider,
    CrossEncoderProviderType,
    HuggingFaceCrossEncoderConfig,
    Limits,
    PgVectorConfig,
    PgVectorScaleConfig,
    S3ObjectStoreConfig,
)
from primer.model.providers.toolset import (
    HttpConfig,
    OAuthClientCredentials,
    StdioConfig,
)
from primer.model.trigger import WebhookTriggerConfig
from primer.model.web_fetch import (
    ExaFetchConfig,
    FirecrawlFetchConfig,
    JinaFetchConfig,
)
from primer.model.web_search import ExaConfig, FirecrawlConfig, TavilyConfig
from primer.model.workspace import (
    ContainerConnectionRemote,
    K8sConnectionServiceAccountToken,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)
from primer.secret.placeholders import placeholder_name

REF = "${secret:OPENAI_KEY}"
LITERAL = "sk-ant-api-key-1234"
MASK = "**********"


def _dump(model):
    return model.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Served shape: a reference is served as itself, unmasked
# ---------------------------------------------------------------------------


def test_llm_api_key_reference_served_as_itself() -> None:
    config = AnthropicConfig(api_key=SecretStr(REF))
    assert _dump(config)["api_key"] == REF


def test_llm_api_key_literal_keeps_the_tail_mask() -> None:
    config = AnthropicConfig(api_key=SecretStr(LITERAL))
    assert _dump(config)["api_key"] == MASK + LITERAL[-4:]


def test_llm_api_key_mixed_field_keeps_the_tail_mask() -> None:
    mixed = REF + "-suffix"
    config = AnthropicConfig(api_key=SecretStr(mixed))
    served = _dump(config)["api_key"]
    assert served == MASK + mixed[-4:]
    assert served != REF


def test_reference_served_as_itself_when_serving_non_admin() -> None:
    token = SERVING_NON_ADMIN.set(True)
    try:
        config = AnthropicConfig(api_key=SecretStr(REF))
        assert _dump(config)["api_key"] == REF
    finally:
        SERVING_NON_ADMIN.reset(token)


def test_toolset_headers_and_env_references_served_as_themselves() -> None:
    http = HttpConfig(
        url="https://mcp.example",
        headers={
            "Authorization": SecretStr(REF),
            "X-Other": SecretStr(LITERAL),
        },
    )
    dumped = _dump(http)
    assert dumped["headers"]["Authorization"] == REF
    assert dumped["headers"]["X-Other"] == MASK

    stdio = StdioConfig(command=["echo"], env={"API_TOKEN": SecretStr(REF)})
    assert _dump(stdio)["env"]["API_TOKEN"] == REF


def test_toolset_oauth_client_secret_reference_served_as_itself() -> None:
    credentials = OAuthClientCredentials(client_id="cid-1", client_secret=SecretStr(REF))
    assert _dump(credentials)["client_secret"] == REF


def test_workspace_template_and_override_env_references_served_as_themselves() -> None:
    template = WorkspaceTemplate(
        provider_id="wp-1", description="t", env={"KEY": SecretStr(REF), "PLAIN": SecretStr(LITERAL)}
    )
    dumped = _dump(template)
    assert dumped["env"]["KEY"] == REF
    assert dumped["env"]["PLAIN"] == MASK

    overrides = WorkspaceTemplateOverrides(env={"OTHER": SecretStr(REF)})
    assert _dump(overrides)["env"]["OTHER"] == REF


def test_workspace_provider_token_and_tls_key_references_served_as_themselves() -> None:
    k8s = K8sConnectionServiceAccountToken(
        apiserver_url="https://api.example:6443", ca_data="PEM-CA", token=SecretStr(REF)
    )
    assert _dump(k8s)["token"] == REF

    remote = ContainerConnectionRemote(url="tcp://docker:2375", tls_cert="PEM-CERT", tls_key=SecretStr(REF))
    assert _dump(remote)["tls_key"] == REF


def test_channel_provider_token_references_served_as_themselves() -> None:
    config = SlackChannelProviderConfig(
        app_token=SecretStr(REF), bot_token=SecretStr(REF), signing_secret=SecretStr(REF)
    )
    dumped = _dump(config)
    assert dumped["app_token"] == REF
    assert dumped["bot_token"] == REF
    assert dumped["signing_secret"] == REF


def test_other_plain_credential_fields_serve_the_reference_as_itself() -> None:
    cases = [
        (TavilyConfig(api_key=SecretStr(REF)), "api_key"),
        (FirecrawlConfig(api_key=SecretStr(REF)), "api_key"),
        (ExaConfig(api_key=SecretStr(REF)), "api_key"),
        (JinaFetchConfig(api_key=SecretStr(REF)), "api_key"),
        (FirecrawlFetchConfig(api_key=SecretStr(REF)), "api_key"),
        (ExaFetchConfig(api_key=SecretStr(REF)), "api_key"),
        (S3ObjectStoreConfig(bucket="b", access_key=SecretStr(REF), secret_key=SecretStr(REF)), "access_key"),
        (
            S3ObjectStoreConfig(bucket="b", access_key=SecretStr(REF), secret_key=SecretStr(REF)),
            "secret_key",
        ),
        (
            HuggingFaceCrossEncoderConfig(token=SecretStr(REF)),
            "token",
        ),
        (WebhookTriggerConfig(hmac_secret=SecretStr(REF)), "hmac_secret"),
        (PgVectorConfig(hostname="h", database="d", username="u", password=SecretStr(REF)), "password"),
        (PgVectorScaleConfig(hostname="h", database="d", username="u", password=SecretStr(REF)), "password"),
        (
            OidcProvider(
                name="issuer",
                discovery_url="https://issuer.example/.well-known/openid-configuration",
                client_id="cid-1",
                client_secret=SecretStr(REF),
            ),
            "client_secret",
        ),
    ]
    for model, field in cases:
        assert _dump(model)[field] == REF, f"{type(model).__name__}.{field}"


def test_cross_encoder_row_serves_the_reference_through_the_config_union() -> None:
    from primer.model.provider import CrossEncoderModel

    provider = CrossEncoderProvider(
        id="ce-ref-1",
        provider=CrossEncoderProviderType.HUGGINGFACE,
        models=[CrossEncoderModel(name="BAAI/bge-reranker-v2-m3")],
        config=HuggingFaceCrossEncoderConfig(token=SecretStr(REF)),
        limits=Limits(max_concurrency=2),
    )
    dumped = _dump(provider)
    assert dumped["config"]["token"] == REF


def test_object_store_row_serves_the_reference_through_the_config_union() -> None:
    from primer.model.provider import ObjectStoreProvider, ObjectStoreProviderType

    provider = ObjectStoreProvider(
        id="s3-ref-1",
        description="s3",
        provider=ObjectStoreProviderType.S3,
        config=S3ObjectStoreConfig(bucket="b", access_key=SecretStr(REF), secret_key=SecretStr(LITERAL)),
    )
    dumped = _dump(provider)
    assert dumped["config"]["access_key"] == REF
    # The pair keeps the bare, tail-less mask for a literal (the ApiKeySecret
    # tail shape is reserved for LLM/embedding api_key fields).
    assert dumped["config"]["secret_key"] == MASK


# ---------------------------------------------------------------------------
# The whole-value gate. Only an exact reference is served
# unmasked; every near-miss keeps the mask. A whole-value reference is
# byte-exact, so any deviation keeps the mask.
# ---------------------------------------------------------------------------

#: The six near-miss values that must stay masked.
_ADVERSARIAL = [
    ("a trailing space", REF + " "),
    ("two placeholders", "${secret:A}${secret:B}"),
    ("a trailing newline", REF + "\n"),
    # \uff04 is the fullwidth dollar sign, a lookalike of the ASCII $ the gate
    # expects, so it must not fullmatch.
    ("a unicode lookalike", "\uff04{secret:OPENAI_KEY}"),
    ("an empty value", ""),
    ("a value equal to the mask", MASK),
]


def test_only_an_exact_reference_is_served_unmasked() -> None:
    """placeholder_name is the single gate, a fullmatch on an anchored
    ASCII-only regex. It names a secret only for a whole-value
    ${secret:NAME}, and both serializers serve the value as itself only then.
    Every near-miss keeps the mask, so a literal credential can never be
    served unmasked."""
    for label, value in _ADVERSARIAL:
        assert placeholder_name(value) is None, label
        # The plain serializer (_serve_masked_or_reference) serves a
        # non-reference as the bare mask, never the value.
        plain = _dump(TavilyConfig(api_key=SecretStr(value)))["api_key"]
        assert plain == MASK, label
        # The tail serializer (_mask_with_tail) serves a non-reference as a
        # mask (the bare mask or the mask-plus-tail), never the raw value.
        tail = _dump(AnthropicConfig(api_key=SecretStr(value)))["api_key"]
        assert tail.startswith(MASK), label
        assert tail != value, label

    # The positive case. A whole-value reference is named and served as itself.
    assert placeholder_name(REF) == "OPENAI_KEY"
    plain = _dump(TavilyConfig(api_key=SecretStr(REF)))["api_key"]
    assert plain == REF
    tail = _dump(AnthropicConfig(api_key=SecretStr(REF)))["api_key"]
    assert tail == REF


# ---------------------------------------------------------------------------
# Round trip: a reference sent back is kept as the
# reference, and a mask still keeps the stored literal
# ---------------------------------------------------------------------------


def test_update_sending_back_served_reference_keeps_the_reference() -> None:
    existing = AnthropicConfig(api_key=SecretStr(REF))
    incoming = AnthropicConfig(api_key=SecretStr(_dump(existing)["api_key"]))
    preserve_masked_secrets(incoming, existing)
    assert incoming.api_key.get_secret_value() == REF


def test_update_sending_back_bare_mask_of_stored_reference_keeps_the_reference() -> None:
    existing = AnthropicConfig(api_key=SecretStr(REF))
    incoming = AnthropicConfig(api_key=SecretStr(MASK))
    preserve_masked_secrets(incoming, existing)
    assert incoming.api_key.get_secret_value() == REF


def test_update_sending_back_old_tail_mask_of_stored_reference_keeps_the_reference() -> None:
    # The shape a read served before the reference started being shown as itself.
    existing = AnthropicConfig(api_key=SecretStr(REF))
    incoming = AnthropicConfig(api_key=SecretStr(MASK + REF[-4:]))
    preserve_masked_secrets(incoming, existing)
    assert incoming.api_key.get_secret_value() == REF


def test_update_sending_back_literal_mask_keeps_the_literal() -> None:
    existing = AnthropicConfig(api_key=SecretStr(LITERAL))
    incoming = AnthropicConfig(api_key=SecretStr(MASK + LITERAL[-4:]))
    preserve_masked_secrets(incoming, existing)
    assert incoming.api_key.get_secret_value() == LITERAL


def test_update_sending_new_reference_over_stored_literal_stores_the_reference() -> None:
    existing = AnthropicConfig(api_key=SecretStr(LITERAL))
    incoming = AnthropicConfig(api_key=SecretStr(REF))
    preserve_masked_secrets(incoming, existing)
    assert incoming.api_key.get_secret_value() == REF


def test_update_sending_new_literal_over_stored_reference_stores_the_literal() -> None:
    existing = AnthropicConfig(api_key=SecretStr(REF))
    incoming = AnthropicConfig(api_key=SecretStr(LITERAL))
    preserve_masked_secrets(incoming, existing)
    assert incoming.api_key.get_secret_value() == LITERAL


@pytest.mark.parametrize("stored", [REF, LITERAL])
def test_a_search_provider_password_sent_back_as_served_is_kept(stored: str) -> None:
    existing = PgVectorConfig(hostname="h", database="d", username="u", password=SecretStr(stored))
    served = _dump(existing)["password"]
    assert served == (REF if stored == REF else MASK)
    incoming = PgVectorConfig(hostname="h", database="d", username="u", password=SecretStr(served))
    preserve_masked_secrets(incoming, existing)
    assert incoming.password.get_secret_value() == stored


def test_toolset_env_reference_round_trip() -> None:
    existing = StdioConfig(command=["echo"], env={"API_TOKEN": SecretStr(REF)})
    incoming = StdioConfig(command=["echo"], env={"API_TOKEN": SecretStr(REF)})
    preserve_masked_secrets(incoming, existing)
    assert incoming.env["API_TOKEN"].get_secret_value() == REF

    masked = StdioConfig(command=["echo"], env={"API_TOKEN": SecretStr(MASK)})
    preserve_masked_secrets(masked, existing)
    assert masked.env["API_TOKEN"].get_secret_value() == REF


def test_workspace_template_env_reference_round_trip() -> None:
    existing = WorkspaceTemplate(provider_id="wp-1", description="t", env={"KEY": SecretStr(REF)})
    incoming = WorkspaceTemplate(provider_id="wp-1", description="t", env={"KEY": SecretStr(REF)})
    preserve_masked_secrets(incoming, existing)
    assert incoming.env["KEY"].get_secret_value() == REF

    overrides = WorkspaceTemplateOverrides(env={"KEY": SecretStr(MASK)})
    stored = WorkspaceTemplateOverrides(env={"KEY": SecretStr(REF)})
    preserve_masked_secrets(overrides, stored)
    assert overrides.env["KEY"].get_secret_value() == REF
