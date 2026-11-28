//! Account-scoped model discovery and admission for a trusted Primer host.
use std::collections::BTreeSet;
use std::sync::Arc;

use codex_features::Feature;
use codex_login::AuthManager;
use codex_login::CodexAuth;
use codex_model_provider::DEFAULT_CHATGPT_BASE_URL;
use codex_model_provider::ModelCatalogFactory;
use codex_model_provider::ProviderAuthContext;
use codex_model_provider_info::ModelProviderInfo;
use codex_models_manager::manager::ModelCatalogSettings;
use codex_models_manager::manager::RefreshStrategy;
use codex_protocol::config_types::ForcedLoginMethod;
use codex_protocol::error::CodexErr;
use codex_protocol::error::Result;
use codex_protocol::openai_models::ModelVisibility;

use crate::config::Config;

fn refused(reason: &str) -> CodexErr {
    CodexErr::InvalidRequest(reason.to_owned())
}

impl Config {
    /// Check before opening credentials and again on the final managed configuration.
    pub fn primer_subscription_route(&self) -> bool {
        self.model_provider_id == "openai"
            && self.model_provider == ModelProviderInfo::create_openai_provider(None)
            && self.chatgpt_base_url == DEFAULT_CHATGPT_BASE_URL
            && !self.chatgpt_base_url_is_explicit
            && self.model_catalog.is_none()
            && !self.features.enabled(Feature::RuntimeAgentInstances)
    }

    /// Discover before a profile selects a model. The embedding host supplies a dedicated
    /// auth manager and a current administrator grant for this account and membership.
    /// These arguments are host inputs and must never be deserialized from model requests.
    pub async fn primer_live_models(
        &self,
        auth: &Arc<AuthManager>,
        account: &str,
        membership: &str,
        granted_models: &BTreeSet<String>,
    ) -> Result<BTreeSet<String>> {
        if !self.primer_subscription_route() {
            return Err(refused("Unsupported Primer subscription route"));
        }
        let account_error = || refused("Dedicated ChatGPT account binding refused");
        if account.is_empty() || membership.is_empty()
            || !auth.is_login_method_allowed(ForcedLoginMethod::Chatgpt)
            || !workspace_permits(auth.effective_chatgpt_workspaces().as_deref(), account)
        {
            return Err(account_error());
        }
        let Some(login @ CodexAuth::Chatgpt(_)) = auth.auth_cached() else {
            return Err(account_error());
        };
        if login.get_account_id().as_deref() != Some(account)
            || login.get_chatgpt_account_user_id().as_deref() != Some(membership)
            || !auth.account_login_is_current(&login).await.map_err(|_| account_error())?
        {
            return Err(account_error());
        }
        let generation = auth.auth_change_state_for(&login).ok_or_else(account_error)?.generation;
        let provider = ProviderAuthContext {
            credentials: Arc::clone(auth),
            runtime_auth: None,
        }.model_provider(self.model_provider.clone());
        let catalog = ModelCatalogSettings::default().build(provider, None, false);
        let refresh_error = || refused("A fresh authorized provider catalogue is required");
        let updates = catalog.model_catalog_updates().ok_or_else(refresh_error)?;
        // list_models swallows provider errors and may return bundled presets.
        // This fresh manager has no disk cache or earlier successful response.
        let _ = catalog.list_models(RefreshStrategy::Online, self.http_client_factory()).await;
        if !updates.has_changed().map_err(|_| refresh_error())? {
            return Err(refresh_error());
        }
        let live = catalog.refreshed_model_catalog().ok_or_else(refresh_error)?;
        let models = eligible_models(granted_models, live.iter().map(|m| (m.slug.as_str(), m.visibility)));
        if !auth.account_login_is_current(&login).await.map_err(|_| account_error())?
            || auth.auth_change_state_for(&login).ok_or_else(account_error)?.generation != generation
            || catalog.refreshed_model_catalog().is_none_or(|latest| !Arc::ptr_eq(&latest, &live))
        {
            return Err(refresh_error());
        }
        Ok(models)
    }

    /// Re-evaluate the selected model; discovery output is not a reusable grant.
    pub async fn primer_live_model(
        &self,
        auth: &Arc<AuthManager>,
        account: &str,
        membership: &str,
        granted_models: &BTreeSet<String>,
    ) -> Result<String> {
        let selected = self.model.as_ref()
            .filter(|m| granted_models.contains(*m))
            .ok_or_else(|| refused("A granted model must be explicitly selected"))?;
        let live = self.primer_live_models(auth, account, membership, granted_models).await?;
        live.get(selected).cloned().ok_or_else(|| refused("Selected model unavailable"))
    }
}

fn workspace_permits(allowed: Option<&[String]>, account: &str) -> bool {
    allowed.is_none_or(|ids| ids.iter().any(|id| id == account))
}

fn eligible_models<'a>(
    granted: &BTreeSet<String>,
    rows: impl Iterator<Item = (&'a str, ModelVisibility)>,
) -> BTreeSet<String> {
    let mut seen = BTreeSet::new();
    let mut eligible = BTreeSet::new();
    for (slug, visibility) in rows {
        if !granted.contains(slug) || slug.is_empty() || slug.len() > 200
            || !slug.bytes().all(|b| b.is_ascii_graphic())
        {
            continue;
        }
        if !seen.insert(slug) {
            eligible.remove(slug);
        } else if visibility == ModelVisibility::List {
            eligible.insert(slug.to_owned());
        }
    }
    eligible
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn discovery_intersects_current_grant_and_unique_live_visible_models() {
        use ModelVisibility::{Hide, List, None};
        let grant = ["one", "two", "duplicate", "hidden", "absent", "none", "bad id"]
            .map(str::to_owned).into_iter().collect();
        let rows = [
            ("two", List), ("hidden", Hide), ("one", List), ("ungranted", List),
            ("duplicate", List), ("duplicate", Hide), ("duplicate", List),
            ("none", None), ("bad id", List),
        ];
        assert_eq!(eligible_models(&grant, rows.into_iter()), BTreeSet::from(["one".into(), "two".into()]));
        assert!(eligible_models(&grant, std::iter::empty()).is_empty());
        assert!(eligible_models(&BTreeSet::new(), rows.into_iter()).is_empty());
    }

    #[test]
    fn optional_workspace_restriction_only_narrows_bound_account() {
        let permitted = ["other".to_owned(), "bound".to_owned()];
        assert!(workspace_permits(None, "bound"));
        assert!(workspace_permits(Some(&permitted), "bound"));
        assert!(!workspace_permits(Some(&permitted), "different"));
        assert!(!workspace_permits(Some(&[]), "bound"));
    }
}
