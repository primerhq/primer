//! Admission for the private, single-generation Primer host.
use codex_extension_api::SessionIsolation;
use codex_protocol::error::{CodexErr, Result};
use tokio_util::sync::CancellationToken;
use super::StartThreadOptions;

/// Installed by the host before thread initialization. Public RPC cannot set this marker.
pub(crate) struct PrimerGeneration(pub(crate) CancellationToken);

impl StartThreadOptions {
    pub fn admit_primer_generation(&mut self) -> Result<()> {
        let c = &self.config;
        let requirements = c.config_layer_stack.requirements_toml();
        if !c.ephemeral || !c.primer_subscription_route()
            || self.thread_extension_init.get::<SessionIsolation>()
                .is_none_or(|p| *p != SessionIsolation::Isolated)
            || self.thread_extension_init.get::<codex_extension_api::ToolPolicy>()
                .is_none_or(|p| p.allowed_tools.is_none())
        {
            return Err(CodexErr::InvalidRequest("unadmitted Primer generation".into()));
        }
        // A private step cannot execute an administrator hook or insert instructions
        // outside Primer's transcript. Refuse incompatible requirements before startup.
        if requirements.hooks.as_ref().is_some_and(|hooks| !hooks.is_empty())
            || requirements.additional_developer_instructions.as_deref().is_some_and(|v| !v.is_empty())
            || c.model.as_ref().is_some_and(|model| c.config_layer_stack.requirements()
                .auto_review_required_for_model(model))
            || c.mcp_servers.get().values().any(|server| server.enabled && server.required)
        {
            return Err(CodexErr::InvalidRequest("required native behavior cannot run in a Primer step".into()));
        }
        self.environments = Some(Vec::new());
        self.thread_extension_init.insert(crate::McpServersDisabled);
        self.thread_extension_init.insert(PrimerGeneration(CancellationToken::new()));
        Ok(())
    }

    pub fn primer_generation_cancellation(&self) -> Result<CancellationToken> {
        self.thread_extension_init.get::<PrimerGeneration>()
            .map(|operation| operation.0.clone())
            .ok_or_else(|| CodexErr::InvalidRequest("unadmitted Primer generation".into()))
    }
}
