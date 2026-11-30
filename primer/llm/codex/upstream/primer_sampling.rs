//! Build the actual Core sampling prompt from the inventory admitted at startup.
use codex_extension_api::{SessionIsolation, ToolName, ToolPolicy};
use codex_protocol::dynamic_tools::{DynamicToolNamespaceTool, DynamicToolSpec};
use codex_protocol::error::{CodexErr, CodexErrorDetails, Result};
use codex_protocol::models::{BaseInstructions, ResponseItem};
use codex_tools::{ResponsesApiNamespace, ResponsesApiNamespaceTool, ToolSpec, dynamic_tool_to_responses_api_tool};
use serde_json::Value;

use std::sync::Arc;
use std::collections::{BTreeMap, BTreeSet};
use std::sync::Mutex;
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

// Core's Completed event retains usage and the response ID. Capture independent
// output evidence before the SSE decoder projects that frame onto the Core event.
#[derive(Default)]
pub(super) struct TerminalEvidence(Mutex<WireOutput>);

#[derive(Default)]
struct WireOutput {
    bytes: usize,
    refused: bool,
    response_id: Option<String>,
    metadata_response_id: Option<String>,
    added: BTreeMap<String, u64>,
    indices: BTreeSet<u64>,
    done: BTreeSet<String>,
    calls: BTreeMap<String, Value>,
    terminal: Option<Vec<ResponseItem>>,
}

impl WireOutput {
    fn record(&mut self, data: &str) {
        if !self.refused && self.observe(data).is_none() { self.refused = true; }
    }

    fn take_verified(
        &mut self, response_id: &str,
        done: &mut BTreeMap<codex_protocol::ResponseItemId, ResponseItem>,
    ) -> Option<Vec<ResponseItem>> {
        if self.refused || self.response_id.as_deref() != Some(response_id) { return None; }
        let witnessed = self.terminal.take()?;
        if done.len() != witnessed.len() { return None; }
        let mut verified = Vec::with_capacity(witnessed.len());
        for original in witnessed {
            let item = done.remove(original.id()?)?;
            if original != item { return None; }
            verified.push(item);
        }
        Some(verified)
    }

    fn observe(&mut self, data: &str) -> Option<()> {
        self.bytes = self.bytes.checked_add(data.len())?;
        if data.len() > 1_048_576 || self.bytes > 8_388_608 || self.terminal.is_some() {
            return None;
        }
        let frame: Value = serde_json::from_str(data).ok()?;
        let kind = frame.get("type")?.as_str()?;
        // HTTP metadata may precede response.created. Core handles the typed
        // notifications; no metadata payload becomes model output.
        if matches!(kind, "response.metadata" | "codex.response.metadata") {
            if let Some(value) = frame.get("response_id") {
                let id = value.as_str()?;
                let known = self.response_id.as_ref().or(self.metadata_response_id.as_ref());
                if id.is_empty() || known.is_some_and(|known| known != id) { return None; }
                self.metadata_response_id = Some(id.to_owned());
            }
            return Some(());
        }
        if kind == "response.created" {
            let id = frame.pointer("/response/id")?.as_str()?;
            if id.is_empty() || self.response_id.is_some()
                || self.metadata_response_id.as_deref().is_some_and(|known| known != id) {
                return None;
            }
            self.response_id = Some(id.to_owned());
            return Some(());
        }
        let id = self.response_id.as_deref()?;
        if frame.get("response_id").is_some_and(|v| v.as_str() != Some(id)) { return None; }
        match kind {
            "response.output_item.added" | "response.output_item.done" => {
                let item = frame.get("item")?;
                let item_id = item.get("id")?.as_str()?;
                let index = frame.get("output_index")?.as_u64()?;
                let ty = item.get("type")?.as_str()?;
                if item_id.is_empty() || !matches!(ty, "function_call" | "message" | "reasoning") {
                    return None;
                }
                if kind == "response.output_item.added" {
                    if !self.indices.insert(index) || self.added.insert(item_id.into(), index).is_some() {
                        return None;
                    }
                } else {
                    if self.added.get(item_id) != Some(&index) || !self.done.insert(item_id.into()) {
                        return None;
                    }
                    if ty == "function_call" {
                        let call_id = item.get("call_id")?.as_str()?;
                        if call_id.is_empty() || self.calls.insert(call_id.into(), item.clone()).is_some() {
                            return None;
                        }
                    }
                }
            }
            "response.completed" => {
                let response = frame.get("response")?;
                if response.get("id")?.as_str()? != id || response.get("status")?.as_str()? != "completed" {
                    return None;
                }
                let output = response.get("output")?.as_array()?;
                if output.len() != self.done.len() || self.added.len() != self.done.len() {
                    return None;
                }
                let mut typed = Vec::with_capacity(output.len());
                for (index, item) in output.iter().enumerate() {
                    let item_id = item.get("id")?.as_str()?;
                    if self.added.get(item_id).copied() != Some(index as u64) { return None; }
                    match item.get("type")?.as_str()? {
                        "message" | "reasoning" => {}
                        "function_call" => {
                            let call_id = item.get("call_id")?.as_str()?;
                            if self.calls.remove(call_id).as_ref() != Some(item) { return None; }
                        }
                        _ => return None,
                    }
                    typed.push(serde_json::from_value(item.clone()).ok()?);
                }
                if !self.calls.is_empty() { return None; }
                self.terminal = Some(typed);
            }
            "response.in_progress" | "response.output_text.delta" | "response.output_text.done"
            | "response.function_call_arguments.delta" | "response.function_call_arguments.done"
            | "response.content_part.added" | "response.content_part.done"
            | "response.reasoning_text.delta"
            | "response.reasoning_summary_text.delta" | "response.reasoning_summary_text.done"
            | "response.reasoning_summary_part.added" | "response.reasoning_summary_part.done" => {}
            _ => return None,
        }
        Some(())
    }
}

struct ObservedSse {
    native: Arc<dyn super::SseTelemetry>,
    evidence: Arc<TerminalEvidence>,
}

pub(super) fn observe_terminal(
    native: Arc<dyn super::SseTelemetry>, evidence: Arc<TerminalEvidence>,
) -> Arc<dyn super::SseTelemetry> {
    Arc::new(ObservedSse { native, evidence })
}

impl super::SseTelemetry for ObservedSse {
    fn on_sse_poll(
        &self,
        result: &std::result::Result<
            Option<std::result::Result<super::Event, super::EventStreamError<super::TransportError>>>,
            tokio::time::error::Elapsed,
        >,
        duration: std::time::Duration,
    ) {
        self.native.on_sse_poll(result, duration);
        if let Ok(Some(Ok(event))) = result {
            let mut state = self.evidence.0.lock().unwrap_or_else(|e| e.into_inner());
            state.record(&event.data);
        }
    }
}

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
    evidence: Arc<TerminalEvidence>,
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
    /// Collect settled Core items. Only return output when the original provider
    /// terminal independently attests the same items and the producer has closed.
    pub async fn collect_verified(&mut self) -> Result<(String, Vec<ResponseItem>, Option<codex_protocol::protocol::TokenUsage>)> {
        let refused = || CodexErr::Stream("Primer output verification failed".into());
        let mut done = BTreeMap::new();
        let mut terminal = None;
        while let Some(event) = self.next_event().await? {
            if terminal.is_some() || self.evidence.0.lock().map_err(|_| refused())?.refused {
                return Err(refused());
            }
            match event {
                ResponseEvent::OutputItemDone(item) => {
                    let id = item.id().cloned().ok_or_else(refused)?;
                    if done.insert(id, item).is_some() { return Err(refused()); }
                }
                ResponseEvent::Completed { response_id, token_usage, .. } => {
                    let mut wire = self.evidence.0.lock().map_err(|_| refused())?;
                    let verified = wire.take_verified(&response_id, &mut done).ok_or_else(refused)?;
                    terminal = Some((response_id, verified, token_usage));
                }
                ResponseEvent::Created { .. } | ResponseEvent::OutputItemAdded(_)
                | ResponseEvent::OutputTextDelta(_) | ResponseEvent::ToolCallInputDelta { .. }
                | ResponseEvent::ReasoningSummaryDelta { .. } | ResponseEvent::ReasoningSummaryDone { .. }
                | ResponseEvent::ReasoningContentDelta { .. } | ResponseEvent::ReasoningSummaryPartAdded { .. }
                | ResponseEvent::ServerReasoningIncluded(_) | ResponseEvent::RateLimits(_) => {}
                ResponseEvent::ModelsEtag(etag) => {
                    self.session.services.models_manager.refresh_if_new_etag(
                        etag, self.step.turn.config.http_client_factory(),
                    ).await;
                }
                ResponseEvent::ServerModel(model) if model == self.step.settings.model_info.slug => {}
                _ => return Err(refused()),
            }
        }
        terminal.ok_or_else(refused)
    }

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
    async fn next_event(&mut self) -> Result<Option<ResponseEvent>> {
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
        let evidence = Arc::new(TerminalEvidence::default());
        let mut executor = super::ResponsesHttpExecutor::new(&scoped.client);
        executor.primer_evidence = Some(Arc::clone(&evidence));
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
            stream, session: Arc::clone(session), step, owner: cancel.clone(), evidence,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::future::ready;
    use std::time::Duration;
    use tokio::sync::mpsc;

    fn tool_response() -> (WireOutput, Value) {
        let mut wire = WireOutput::default();
        let call = json!({"type":"function_call","id":"fc_1","call_id":"call_1",
            "namespace":"primer","name":"primer_read","arguments":"{}","status":"completed"});
        let mut added = call.clone();
        added["status"] = json!("in_progress");
        added["arguments"] = json!("");
        for frame in [
            json!({"type":"response.metadata","headers":{"x-codex-turn-state":"opaque"}}),
            json!({"type":"codex.response.metadata","response_id":"r"}),
            json!({"type":"response.created","response":{"id":"r"}}),
            json!({"type":"response.reasoning_text.delta","response_id":"r","content_index":0,"delta":"x"}),
            json!({"type":"response.output_item.added","output_index":0,"item":added}),
            json!({"type":"response.output_item.done","output_index":0,"item":call}),
        ] {
            wire.record(&frame.to_string());
        }
        assert!(!wire.refused);
        (wire, call)
    }

    fn completed(output: Value) -> Value {
        json!({"type":"response.completed","response":{"id":"r","status":"completed","output":output}})
    }

    fn core_item(value: Value) -> BTreeMap<codex_protocol::ResponseItemId, ResponseItem> {
        let item: ResponseItem = serde_json::from_value(value).unwrap();
        BTreeMap::from([(item.id().unwrap().clone(), item)])
    }

    #[test]
    fn metadata_before_created_and_matching_terminal_release_only_settled_output() {
        let (mut wire, call) = tool_response();
        let mut settled = core_item(call.clone());
        let expected = settled.values().next().unwrap().clone();
        assert!(wire.take_verified("r", &mut settled).is_none());
        wire.record(&completed(json!([call])).to_string());
        assert_eq!(wire.take_verified("r", &mut settled), Some(vec![expected]));
        assert!(wire.take_verified("r", &mut settled).is_none());
    }

    #[test]
    fn rejects_changed_or_omitted_calls_in_provider_or_settled_output() {
        let (mut wire, call) = tool_response();
        let mut changed = call.clone();
        changed["arguments"] = json!("{\"changed\":true}");
        for output in [json!([changed]), json!([]), json!([call, call])] {
            let (mut candidate, _) = tool_response();
            candidate.record(&completed(output).to_string());
            assert!(candidate.refused);
            assert!(candidate.take_verified("r", &mut core_item(call.clone())).is_none());
        }
        wire.record(&completed(json!([call])).to_string());
        assert!(!wire.refused);
        assert!(wire.take_verified("r", &mut core_item(changed)).is_none());
    }

    #[test]
    fn malformed_or_cross_response_terminal_cannot_be_repaired_by_a_later_frame() {
        let (mut metadata, _) = tool_response();
        metadata.record(r#"{"type":"response.metadata","response_id":"another"}"#);
        assert!(metadata.refused);
        for bad in [
            r#"{"type":"response.completed","response":{"id":"r","status":"completed"}}"#,
            r#"{"type":"response.completed","response":{"id":"another","status":"completed","output":[]}}"#,
            r#"{"type":"response.completed","response":{"id":"r","status":"incomplete","output":[]}}"#,
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[{"type":"local_shell_call","id":"fc_1"}]}}"#,
        ] {
            let (mut wire, call) = tool_response();
            wire.record(bad);
            wire.record(&completed(json!([call])).to_string());
            assert!(wire.refused);
            assert!(wire.take_verified("r", &mut core_item(call)).is_none());
        }
    }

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
