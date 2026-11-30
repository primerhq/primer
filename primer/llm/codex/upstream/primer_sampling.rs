//! Build the actual Core sampling prompt from the inventory admitted at startup.
use codex_extension_api::{SessionIsolation, ToolName, ToolPolicy};
use codex_protocol::dynamic_tools::{DynamicToolNamespaceTool, DynamicToolSpec};
use codex_protocol::error::{CodexErr, CodexErrorDetails, Result};
use codex_protocol::models::{BaseInstructions, ResponseItem};
use codex_tools::{ResponsesApiNamespace, ResponsesApiNamespaceTool, ToolSpec, dynamic_tool_to_responses_api_tool};
use serde_json::Value;

use std::sync::Arc;
use codex_hooks::SamplingKind;
use codex_login::AuthOwner;
use crate::hook_runtime::sampling::SamplingRequest;
use crate::responses_metadata::CodexResponsesRequestKind;
use crate::client_common::{SamplingEvent, SamplingStream, SamplingUsage};
use crate::session::{RequestEffortUsage, TokenUsageContext};
use crate::session::session::Session;
use crate::session::step_context::StepContext;
use tokio::time::{Instant, timeout_at};
use tokio_util::sync::CancellationToken;
use crate::{CodexThread, ResponseEvent, StartThreadOptions};
use crate::Prompt;

impl StartThreadOptions {
    pub fn primer_sampling_prompt(&self, input: Vec<ResponseItem>, schema: Option<Value>) -> Result<Prompt> {
        let refused = || CodexErr::InvalidRequest("Primer sampling inventory refused".into());
        if !self.config.ephemeral || !self.thread_extension_init.get::<SessionIsolation>()
            .is_some_and(|isolation| *isolation == SessionIsolation::Isolated) {
            return Err(refused());
        }
        let policy = self.thread_extension_init.get::<ToolPolicy>().ok_or_else(refused)?;
        let allowed = policy.allowed_tools.as_ref().ok_or_else(refused)?;
        let mut tools = Vec::new();
        match self.dynamic_tools.as_slice() {
            [] if allowed.is_empty() => {}
            [DynamicToolSpec::Namespace(ns)] if ns.name == "primer" && ns.tools.len() == allowed.len() => {
                let mut functions = Vec::with_capacity(ns.tools.len());
                for (entry, admitted) in ns.tools.iter().zip(allowed) {
                    let DynamicToolNamespaceTool::Function(function) = entry;
                    if *admitted != ToolName::namespaced("primer", function.name.clone()) || function.defer_loading {
                        return Err(refused());
                    }
                    let mut spec = dynamic_tool_to_responses_api_tool(function).map_err(|_| refused())?;
                    // Match Core's directly exposed dynamic tools. Refuse a schema the
                    // pinned formatter cannot represent without changing its meaning.
                    spec.defer_loading = None;
                    let wire = serde_json::to_value(&spec).map_err(|_| refused())?;
                    if wire.get("parameters") != Some(&function.input_schema) {
                        return Err(refused());
                    }
                    functions.push(ResponsesApiNamespaceTool::Function(spec));
                }
                tools.push(ToolSpec::Namespace(ResponsesApiNamespace {
                    name: ns.name.clone(), description: ns.description.clone(), tools: functions,
                }));
            }
            _ => return Err(refused()),
        }
        Ok(Prompt {
            input,
            tools: tools.into(),
            // Primer already supplied its instructions in the ordered developer items.
            base_instructions: BaseInstructions { text: String::new(), provenance: None },
            output_schema: schema,
            ..Prompt::default()
        })
    }
}

/// One request and its native accounting context, retained until the mapper closes.
pub struct PrimerSamplingResponse {
    stream: SamplingStream,
    session: Arc<Session>,
    step: Arc<StepContext>,
    owner: CancellationToken,
}

#[derive(Debug, thiserror::Error)]
pub enum PrimerDrainError {
    #[error("Primer response settlement failed")]
    Settlement(#[source] CodexErr),
    #[error("Primer response shutdown timed out")]
    Timeout { #[source] first_error: Option<CodexErr> },
}

async fn drain_settlements<F>(
    events: &mut tokio::sync::mpsc::Receiver<SamplingEvent>,
    deadline: Instant,
    mut settle: impl FnMut(SamplingEvent) -> F,
) -> std::result::Result<(), PrimerDrainError>
where
    F: std::future::Future<Output = Result<ResponseEvent>>,
{
    let mut first_error = None;
    let drained = timeout_at(deadline, async {
        while let Some(item) = events.recv().await {
            if let Err(error) = settle(item).await {
                first_error.get_or_insert(error);
            }
        }
    }).await;
    match (drained, first_error) {
        (Ok(()), None) => Ok(()),
        (Ok(()), Some(error)) => Err(PrimerDrainError::Settlement(error)),
        (Err(_), first_error) => Err(PrimerDrainError::Timeout { first_error }),
    }
}

impl PrimerSamplingResponse {
    async fn settle(session: &Session, step: &StepContext, item: SamplingEvent) -> Result<ResponseEvent> {
        let SamplingEvent { event, hook_output } = item;
        match &event {
            Ok(ResponseEvent::Completed { response_id, token_usage, .. }) => {
                session.record_response_token_usage(
                    &step.turn, response_id, token_usage.as_ref(),
                ).await;
                session.record_token_usage_info(
                    &step.turn,
                    &step.settings,
                    SamplingUsage { provider: token_usage.clone(), charge: hook_output },
                    TokenUsageContext::SpendingOnly,
                ).await?;
            }
            Err(error) => {
                if let CodexErrorDetails::ResponseIncomplete(incomplete) = error.details() {
                    session.record_incomplete_response_usage(
                        &step.turn, &step.settings, incomplete, hook_output,
                    ).await;
                }
            }
            _ => {}
        }
        event
    }

    /// EOF is transport closure. The host must verify its own terminal evidence.
    pub async fn next_event(&mut self) -> Result<Option<ResponseEvent>> {
        let item = tokio::select! {
            biased;
            () = self.owner.cancelled() => return Err(CodexErr::TurnAborted),
            item = self.stream.rx_event.recv() => item,
        };
        let result = match item {
            Some(item) => Some(Self::settle(&self.session, &self.step, item).await?),
            None => None,
        };
        if self.owner.is_cancelled() { return Err(CodexErr::TurnAborted); }
        Ok(result)
    }

    /// Stop polling upstream and drain events the producer already owns, including
    /// settlement. The host must also join its thread before delivering any result.
    pub async fn cancel_and_drain(mut self, deadline: Instant) -> std::result::Result<(), PrimerDrainError> {
        self.owner.cancel();
        self.stream.consumer_dropped.cancel();
        let session = &self.session;
        let step = &self.step;
        drain_settlements(&mut self.stream.rx_event, deadline, |item| {
            Self::settle(session, step, item)
        }).await
    }
}

impl CodexThread {
    /// Open exactly one generation on the admitted ephemeral thread. The host owns
    /// this stream and the thread until it has collected the result and shut down.
    pub async fn open_primer_response(
        &self, model: &str, owner: AuthOwner, mut prompt: Prompt, choice: codex_api::ResponsesToolChoice,
        cancel: &CancellationToken,
    ) -> Result<PrimerSamplingResponse> {
        if cancel.is_cancelled() { return Err(CodexErr::TurnAborted); }
        let refused = || CodexErr::InvalidRequest("Primer generation refused".into());
        let session = &self.session;
        if !self.thread_extension_data().get::<SessionIsolation>()
            .is_some_and(|isolation| *isolation == SessionIsolation::Isolated)
            || session.services.model_client.auth_owner().as_ref() != Some(&owner) || !owner.is_current() {
            return Err(refused());
        }
        let policy = self.thread_extension_data().get::<ToolPolicy>().ok_or_else(refused)?;
        let allowed = policy.allowed_tools.as_ref().ok_or_else(refused)?;
        let names = match prompt.tools.as_ref() {
            [] => Vec::new(),
            [ToolSpec::Namespace(ns)] if ns.name == "primer" => ns.tools.iter().map(|tool| {
                match tool {
                    ResponsesApiNamespaceTool::Function(f) => Ok(ToolName::namespaced("primer", f.name.clone())),
                    _ => Err(refused()),
                }
            }).collect::<Result<Vec<_>>>()?,
            _ => return Err(refused()),
        };
        if names != *allowed { return Err(refused()); }
        let turn = session.new_default_turn().await;
        if !turn.config.ephemeral || !turn.config.primer_subscription_route() {
            return Err(refused());
        }
        let step = session.capture_step_context(Arc::clone(&turn), cancel).await?;
        if step.settings.model_info.slug != model { return Err(refused()); }
        prompt.cyber_access_program = turn.cyber_access_program;
        let prompt = Arc::new(prompt);
        let metadata = session.responses_metadata(&step, CodexResponsesRequestKind::Turn).await;
        let trace = session.services.rollout_thread_trace.inference_trace_context(
            &turn.sub_id, model, &turn.provider.info().name,
        );
        let sampling = super::SamplingOptions {
            reasoning_effort: session.reasoning_effort_for_request(&step.settings, RequestEffortUsage::Sampling).await,
            reasoning_summary: step.settings.reasoning_summary,
            service_tier: step.settings.service_tier.clone(),
        };
        let scoped = session.services.model_client.new_session_with_tool_choice(choice);
        // The native HTTP executor pins the expected auth owner on every attempt,
        // including recovery. Keep its budget, access-program and contributor checks.
        let executor = super::ResponsesHttpExecutor::new(&scoped.client);
        let send = executor.stream_responses_http(&scoped.turn_state, Some(owner),
            scoped.client.event_sender.as_ref(), &prompt, &step.settings.model_info,
            &step.session_telemetry, sampling, &metadata, &trace);
        let mut request = SamplingRequest::new(SamplingKind::Sampling);
        let stream = tokio::select! {
            biased;
            () = cancel.cancelled() => return Err(CodexErr::TurnAborted),
            opened = request.open(session, &step, model, cancel, send) => opened?,
        };
        Ok(PrimerSamplingResponse {
            stream, session: Arc::clone(session), step, owner: cancel.clone(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::future::ready;
    use std::time::Duration;
    use tokio::sync::mpsc;

    #[tokio::test]
    async fn drain_settles_later_events_and_returns_first_error() {
        let (tx, mut rx) = mpsc::channel(3);
        for label in ["first", "second", "last"] {
            tx.try_send(Ok(ResponseEvent::OutputTextDelta(label.into())).into()).unwrap();
        }
        drop(tx);

        let mut settled = Vec::new();
        let result = drain_settlements(&mut rx, Instant::now() + Duration::from_secs(5), |item| {
            let Ok(ResponseEvent::OutputTextDelta(label)) = item.event else {
                panic!("unexpected sampling event");
            };
            settled.push(label.clone());
            ready(match label.as_str() {
                "first" | "second" => Err(CodexErr::Stream(label)),
                _ => Ok(ResponseEvent::OutputTextDelta(label)),
            })
        }).await;

        assert_eq!(settled, ["first", "second", "last"]);
        let Err(PrimerDrainError::Settlement(error)) = result else {
            panic!("expected a settlement failure after producer closure");
        };
        assert!(matches!(error.details(), CodexErrorDetails::Stream(message) if message == "first"));
    }

    #[tokio::test]
    async fn drain_times_out_with_prior_error_while_sender_remains_open() {
        let (tx, mut rx) = mpsc::channel(1);
        tx.try_send(Ok(ResponseEvent::Created { response_id: Some("response".into()) }).into()).unwrap();
        let deadline = Instant::now() + Duration::from_millis(25);
        let drain = drain_settlements(&mut rx, deadline, |item| {
            assert!(matches!(item.event, Ok(ResponseEvent::Created { .. })));
            ready(Err(CodexErr::Stream("accounting failed".into())))
        });
        let result = tokio::time::timeout(Duration::from_secs(5), drain)
            .await.expect("shutdown must finish at its deadline even with a live sender");

        let Err(PrimerDrainError::Timeout { first_error: Some(error) }) = result else {
            panic!("expected a timeout retaining the earlier failure");
        };
        assert!(matches!(error.details(), CodexErrorDetails::Stream(message) if message == "accounting failed"));
        assert!(Instant::now() >= deadline);
        drop(tx);
    }
}
