//! Convert Primer's ordered text and paired tool history to Codex replay items.
use std::collections::{BTreeMap, HashSet};

use anyhow::{Result, ensure};
use codex_protocol::dynamic_tools::DynamicToolFunctionSpec;
use codex_protocol::models::ResponseItem;
use serde::de::{DeserializeOwned, MapAccess, SeqAccess, Visitor};
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::Value;

// serde_json::Value otherwise silently replaces duplicate members of a free-form schema
// or tool-arguments object. Match the ordinary Primer request decoder at both boundaries.
struct UniqueJson;

impl<'de> Deserialize<'de> for UniqueJson {
    fn deserialize<D: Deserializer<'de>>(d: D) -> std::result::Result<Self, D::Error> {
        struct Check;
        impl<'de> Visitor<'de> for Check {
            type Value = UniqueJson;
            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("JSON with unique object members")
            }
            fn visit_unit<E>(self) -> std::result::Result<UniqueJson, E> { Ok(UniqueJson) }
            fn visit_bool<E>(self, _: bool) -> std::result::Result<UniqueJson, E> { Ok(UniqueJson) }
            fn visit_i64<E>(self, _: i64) -> std::result::Result<UniqueJson, E> { Ok(UniqueJson) }
            fn visit_u64<E>(self, _: u64) -> std::result::Result<UniqueJson, E> { Ok(UniqueJson) }
            fn visit_f64<E>(self, _: f64) -> std::result::Result<UniqueJson, E> { Ok(UniqueJson) }
            fn visit_str<E>(self, _: &str) -> std::result::Result<UniqueJson, E> { Ok(UniqueJson) }
            fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> std::result::Result<UniqueJson, A::Error> {
                while seq.next_element::<UniqueJson>()?.is_some() {}
                Ok(UniqueJson)
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> std::result::Result<UniqueJson, A::Error> {
                let mut keys = HashSet::new();
                while let Some(key) = map.next_key::<String>()? {
                    if !keys.insert(key) {
                        return Err(serde::de::Error::custom("duplicate object member"));
                    }
                    map.next_value::<UniqueJson>()?;
                }
                Ok(UniqueJson)
            }
        }
        d.deserialize_any(Check)
    }
}

fn strict_json<T: DeserializeOwned>(bytes: &[u8]) -> Result<T> {
    serde_json::from_slice::<UniqueJson>(bytes)?;
    Ok(serde_json::from_slice(bytes)?)
}

fn present<'de, D: Deserializer<'de>, T: Deserialize<'de>>(d: D) -> std::result::Result<Option<T>, D::Error> {
    T::deserialize(d).map(Some)
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum HistoryItem {
    Message { role: Role, content: Vec<TextPart> },
    FunctionCall { call_id: String, namespace: String, name: String, arguments: String },
    FunctionCallOutput { call_id: String, output: String },
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
enum Role { Developer, User, Assistant }

#[derive(Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum TextPart {
    InputText { text: String },
    OutputText { text: String },
}

fn is_alias(name: &str) -> bool {
    name.strip_prefix("primer_").is_some_and(|suffix| {
        suffix.len() == 48 && suffix.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}

fn replay(items: Vec<HistoryItem>) -> Result<Vec<ResponseItem>> {
    let mut history = Vec::with_capacity(items.len());
    let mut seen = HashSet::new();
    let mut pending = HashSet::new();
    for item in items {
        match &item {
            HistoryItem::Message { role, content } => {
                ensure!(!content.is_empty() && content.iter().all(|part| {
                    matches!(role, Role::Assistant) == matches!(part, TextPart::OutputText { .. })
                }), "invalid text role");
            }
            HistoryItem::FunctionCall { call_id, namespace, name, arguments } => {
                // Old calls can refer to a function that the current caller no longer grants.
                ensure!(namespace == "primer" && is_alias(name), "invalid historical function");
                ensure!(!call_id.is_empty() && seen.insert(call_id.clone()), "duplicate or empty call id");
                ensure!(strict_json::<Value>(arguments.as_bytes())?.is_object(), "invalid call arguments");
                pending.insert(call_id.clone());
            }
            HistoryItem::FunctionCallOutput { call_id, .. } => {
                ensure!(pending.remove(call_id), "unpaired tool output");
            }
        }
        history.push(serde_json::from_value(serde_json::to_value(item)?)?);
    }
    ensure!(pending.is_empty(), "unanswered tool call");
    Ok(history)
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum ToolGroup {
    Namespace { name: String, tools: Vec<ToolDeclaration> },
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum ToolDeclaration {
    Function { name: String, description: String, parameters: serde_json::Map<String, Value> },
}

pub(super) fn alias_for(tool_id: &str) -> String {
    use sha2::{Digest, Sha256};
    let digest = format!("{:x}", Sha256::digest(tool_id.as_bytes()));
    format!("primer_{}", &digest[..48])
}

fn current_tools(
    aliases: Vec<(String, String)>,
    mut groups: Vec<ToolGroup>,
) -> Result<CurrentTools> {
    ensure!(groups.len() <= 1, "invalid tool inventory");
    let mut ids = BTreeMap::new();
    for (alias, tool_id) in aliases {
        ensure!(!tool_id.is_empty() && alias == alias_for(&tool_id), "unbound tool alias");
        ensure!(ids.insert(alias, tool_id).is_none(), "duplicate tool binding");
    }
    let mut declared = HashSet::with_capacity(ids.len());
    let mut specs = Vec::with_capacity(ids.len());
    if let Some(ToolGroup::Namespace { name, tools }) = groups.pop() {
        ensure!(name == "primer" && tools.len() == ids.len(), "unmatched tool inventory");
        for ToolDeclaration::Function { name, description, parameters } in tools {
            ensure!(ids.contains_key(&name) && declared.insert(name.clone()), "undeclared or duplicate alias");
            specs.push(DynamicToolFunctionSpec {
                name,
                description,
                input_schema: Value::Object(parameters),
                defer_loading: false,
            });
        }
    }
    ensure!(ids.len() == declared.len(), "missing declaration");
    Ok(CurrentTools { specs, ids })
}

struct CurrentTools {
    specs: Vec<DynamicToolFunctionSpec>,
    ids: BTreeMap<String, String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct StepParams { request: WireRequest, aliases: Vec<(String, String)> }

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct GenerateFrame { generate: StepParams }

#[derive(Deserialize)]
#[serde(untagged)]
enum PrivateFrame { Generate(GenerateFrame), Replay(StepParams) }

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct WireRequest {
    model: String,
    input: Vec<HistoryItem>,
    tools: Vec<ToolGroup>,
    store: bool,
    stream: bool,
    tool_choice: ToolChoice,
    #[serde(default, deserialize_with = "present")]
    reasoning: Option<Reasoning>,
    #[serde(default, deserialize_with = "present")]
    text: Option<OutputText>,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum ToolChoice { Mode(ChoiceMode), Named(NamedChoice) }

#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
enum ChoiceMode { Auto, Required, None }

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum NamedChoice { Function { namespace: String, name: String } }

impl From<ToolChoice> for codex_api::ResponsesToolChoice {
    fn from(choice: ToolChoice) -> Self {
        match choice {
            ToolChoice::Mode(ChoiceMode::Auto) => Self::Auto,
            ToolChoice::Mode(ChoiceMode::None) => Self::None,
            ToolChoice::Mode(ChoiceMode::Required) => Self::Required,
            ToolChoice::Named(NamedChoice::Function { namespace, name }) => Self::Function { namespace, name },
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Reasoning { effort: codex_protocol::openai_models::ReasoningEffort }

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct OutputText { format: OutputFormat }

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum OutputFormat {
    JsonSchema { name: String, strict: bool, schema: serde_json::Map<String, Value> },
}

pub(super) struct PreparedReplay {
    pub(super) model: String,
    history: Vec<ResponseItem>,
    tools: CurrentTools,
    choice: ToolChoice,
    effort: Option<codex_protocol::openai_models::ReasoningEffort>,
    schema: Option<serde_json::Map<String, Value>>,
}

/// An admitted, one-step request. The consumer owns the isolated startup
/// options and the complete ordered input until the sampling operation ends.
pub(super) struct AdmittedTurn {
    pub(super) startup: codex_core::StartThreadOptions,
    pub(super) prompt: codex_core::Prompt,
    pub(super) tool_ids: BTreeMap<String, String>,
    pub(super) choice: codex_api::ResponsesToolChoice,
}

pub(super) fn project_output(
    id: String, items: Vec<ResponseItem>, usage: Option<codex_protocol::protocol::TokenUsage>,
    tools: &BTreeMap<String, String>, choice: &codex_api::ResponsesToolChoice,
) -> Result<Vec<u8>> {
    use codex_api::ResponsesToolChoice;
    use codex_protocol::models::{ContentItem, ReasoningItemReasoningSummary};
    use serde_json::json;

    let mut output = Vec::with_capacity(items.len());
    let mut calls = HashSet::new();
    for item in items {
        output.push(match item {
            ResponseItem::Message { id: Some(id), role, content, .. } if role == "assistant" => {
                let mut parts = Vec::with_capacity(content.len());
                for part in content {
                    let ContentItem::OutputText { text, .. } = part else { anyhow::bail!("unsupported message content"); };
                    parts.push(json!({"type": "output_text", "text": text}));
                }
                json!({"type": "message", "id": &*id, "role": role, "content": parts})
            }
            ResponseItem::Reasoning { id: Some(id), summary, .. } => {
                let parts: Vec<_> = summary.into_iter().map(|part| {
                    let ReasoningItemReasoningSummary::SummaryText { text } = part;
                    json!({"type": "summary_text", "text": text})
                }).collect();
                json!({"type": "reasoning", "id": &*id, "summary": parts})
            }
            ResponseItem::FunctionCall { id: Some(id), call_id, namespace: Some(namespace),
                name, arguments, status, .. } => {
                ensure!(namespace == "primer" && tools.contains_key(&name)
                    && !call_id.is_empty() && calls.insert(call_id.clone())
                    && status.as_deref().is_none_or(|s| s == "completed"), "invalid function call");
                match choice {
                    ResponsesToolChoice::None => anyhow::bail!("unexpected function call"),
                    ResponsesToolChoice::Function { namespace: ns, name: selected } => {
                        ensure!(ns == &namespace && selected == &name, "wrong function selected");
                    }
                    _ => {}
                }
                strict_json::<serde_json::Map<String, Value>>(arguments.as_bytes())?;
                json!({"type": "function_call", "id": &*id, "call_id": call_id,
                    "namespace": namespace, "name": name, "arguments": arguments})
            }
            _ => anyhow::bail!("unsupported response item"),
        });
    }
    ensure!(!calls.is_empty() || matches!(choice, ResponsesToolChoice::Auto | ResponsesToolChoice::None),
        "missing required function call");
    let usage = usage.map(|u| json!({"input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
        "input_tokens_details": {"cached_tokens": u.cached_input_tokens},
        "output_tokens_details": {"reasoning_tokens": u.reasoning_output_tokens}}));
    Ok(serde_json::to_vec(&json!({"id": id, "status": "completed", "output": output, "usage": usage}))?)
}

impl PreparedReplay {
    pub(super) fn into_turn(
        self,
        mut config: codex_core::config::Config,
        admitted_model: &str,
        ceiling: &codex_extension_api::ToolPolicy,
    ) -> Result<AdmittedTurn> {
        ensure!(self.model == admitted_model && config.model.as_deref() == Some(admitted_model),
            "admitted model changed");
        if let Some(effort) = self.effort {
            config.model_reasoning_effort = Some(effort);
        }
        let startup = codex_core::StartThreadOptions::new_primer_model_step(
            config, ceiling, self.tools.specs,
        )?;
        let prompt = startup.primer_sampling_prompt(self.history, self.schema.map(Value::Object))?;
        Ok(AdmittedTurn { startup, prompt, tool_ids: self.tools.ids, choice: self.choice.into() })
    }

    pub(super) fn operation(frame: &[u8]) -> Result<super::Operation> {
        match strict_json::<PrivateFrame>(frame)? {
            PrivateFrame::Generate(frame) => Ok(super::Operation::Generate(Self::prepare(frame.generate)?)),
            PrivateFrame::Replay(params) => Ok(super::Operation::Replay(Self::prepare(params)?)),
        }
    }

    #[cfg(test)]
    fn decode(frame: &[u8]) -> Result<Self> {
        Self::prepare(strict_json(frame)?)
    }

    fn prepare(StepParams { request, aliases }: StepParams) -> Result<Self> {
        ensure!(!request.store && request.stream, "expected a stateless streaming request");
        ensure!(!request.model.is_empty() && request.model.len() <= 200
            && request.model.bytes().all(|b| b.is_ascii_graphic()), "invalid model");
        let tools = current_tools(aliases, request.tools)?;
        match &request.tool_choice {
            ToolChoice::Mode(ChoiceMode::Required) => ensure!(!tools.ids.is_empty(), "no required tool"),
            ToolChoice::Named(NamedChoice::Function { namespace, name }) => {
                ensure!(namespace == "primer" && tools.ids.contains_key(name), "unavailable named choice");
            }
            ToolChoice::Mode(_) => {}
        }
        let effort = request.reasoning.map(|r| r.effort);
        ensure!(effort.as_ref().is_none_or(|e| !e.as_str().trim().is_empty()), "invalid effort");
        let schema = match request.text {
            Some(OutputText { format: OutputFormat::JsonSchema { name, strict, schema } }) => {
                ensure!(name == "primer_output" && strict, "invalid output format");
                Some(schema)
            }
            None => None,
        };
        Ok(Self {
            model: request.model, history: replay(request.input)?, tools, choice: request.tool_choice,
            effort, schema,
        })
    }

    // Safe preflight returns only shape and option flags; it never discloses the transcript.
    pub(super) fn summary(&self) -> Value {
        let choice = match &self.choice {
            ToolChoice::Mode(ChoiceMode::Auto) => "auto",
            ToolChoice::Mode(ChoiceMode::Required) => "required",
            ToolChoice::Mode(ChoiceMode::None) => "none",
            ToolChoice::Named(_) => "named",
        };
        serde_json::json!({
            "prepared_model": self.model, "history_items": self.history.len(),
            "declared_tools": self.tools.specs.len(), "tool_choice": choice,
            "reasoning_effort": self.effort, "structured_output": self.schema.is_some(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const FIXTURE: &[u8] = include_bytes!("testdata/primer-step.json");

    fn fixture() -> Value { serde_json::from_slice(FIXTURE).unwrap() }

    #[test]
    fn only_explicit_generate_frame_submits_prepared_replay() {
        use crate::Operation;
        assert!(matches!(PreparedReplay::operation(FIXTURE).unwrap(), Operation::Replay(_)));
        let frame = json!({"generate": fixture()});
        let bytes = serde_json::to_vec(&frame).unwrap();
        let Operation::Generate(step) = PreparedReplay::operation(&bytes).unwrap() else {
            panic!("explicit generation was not admitted")
        };
        assert_eq!(step.summary(), PreparedReplay::decode(FIXTURE).unwrap().summary());
        assert_eq!(serde_json::to_value(&step.history).unwrap(), frame["generate"]["request"]["input"]);
        for invalid in [
            json!({"generate": fixture(), "request": fixture()["request"]}),
            json!({"generate": {"request": fixture()["request"]}}),
        ] {
            assert!(PreparedReplay::operation(&serde_json::to_vec(&invalid).unwrap()).is_err());
        }
    }

    #[test]
    fn projects_only_granted_calls_and_public_summary_content() {
        use codex_api::ResponsesToolChoice;
        let step = PreparedReplay::decode(FIXTURE).unwrap();
        let alias = step.tools.ids.keys().next().unwrap();
        let call = json!({"type":"function_call","id":"fc_1","call_id":"call_1",
            "namespace":"primer","name":alias,"arguments":"{}","status":"completed",
            "encrypted_content":"private call metadata"});
        let reasoning = json!({"type":"reasoning","id":"rs_1","summary":[
            {"type":"summary_text","text":"public summary"}],"encrypted_content":"private reasoning"});
        let items = serde_json::from_value(json!([reasoning, call])).unwrap();
        let choice = ResponsesToolChoice::Function { namespace: "primer".into(), name: alias.clone() };
        let bytes = project_output("resp_1".into(), items, None, &step.tools.ids, &choice).unwrap();
        let response: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(response["id"], "resp_1");
        assert_eq!(response["output"][0], json!({"type":"reasoning","id":"rs_1",
            "summary":[{"type":"summary_text","text":"public summary"}]}));
        assert_eq!(response["output"][1], json!({"type":"function_call","id":"fc_1",
            "call_id":"call_1","namespace":"primer","name":alias,"arguments":"{}"}));
        let mut unknown = call.clone();
        unknown["name"] = json!("unknown");
        for invalid in [
            json!([call, call]),
            json!([unknown]),
        ] {
            let items = serde_json::from_value(invalid).unwrap();
            assert!(project_output("resp_1".into(), items, None, &step.tools.ids, &choice).is_err());
        }
        assert!(project_output("resp_1".into(), vec![], None, &step.tools.ids, &choice).is_err());
    }

    fn refuses(value: &Value) {
        assert!(PreparedReplay::decode(&serde_json::to_vec(value).unwrap()).is_err());
    }

    #[test]
    fn preserves_ordered_typed_history_without_reactivating_retired_tools() {
        let expected = fixture();
        let replay = PreparedReplay::decode(FIXTURE).unwrap();
        let alias = expected["aliases"][0][0].as_str().unwrap();
        assert_eq!(replay.model, "bound-model");
        assert_eq!(serde_json::to_value(&replay.history).unwrap(), expected["request"]["input"]);
        assert_eq!(replay.tools.ids, BTreeMap::from([(alias.to_owned(), "abc".to_owned())]));
        let [spec] = replay.tools.specs.as_slice() else { panic!("expected only the current tool") };
        assert_eq!(spec.name, alias);
        assert_eq!(spec.description, "Current action");
        assert_eq!(spec.input_schema, json!({"type":"object","properties":{}}));
        assert!(!spec.defer_loading);
        assert!(matches!(&replay.choice, ToolChoice::Named(NamedChoice::Function { name, .. }) if name == alias));
        assert_eq!(replay.effort.as_ref().unwrap().as_str(), "low");
        assert_eq!(serde_json::to_value(&replay.schema).unwrap(), json!({"type":"object"}));
    }

    #[test]
    fn rejects_unpaired_calls_wrong_roles_and_native_items() {
        let change = |index: usize, field: &str, value: Value| {
            let mut data = fixture();
            data["request"]["input"][index][field] = value;
            refuses(&data);
        };
        change(4, "call_id", json!("old"));
        change(5, "call_id", json!("unknown"));
        change(6, "call_id", json!("new"));
        change(2, "role", json!("developer"));
        change(3, "namespace", json!("other"));
        change(3, "type", json!("local_shell_call"));
        change(3, "arguments", json!("{\"x\":1,\"x\":2}"));
        let mut data = fixture();
        data["request"]["input"].as_array_mut().unwrap().pop();
        refuses(&data);
        let mut data = fixture();
        data["request"]["input"].as_array_mut().unwrap().swap(4, 5);
        refuses(&data);
    }

    #[test]
    fn accepts_129_bound_declarations_in_one_frame() {
        let mut data = fixture();
        let mut pairs = Vec::new();
        let mut declarations = Vec::new();
        for i in 0..129 {
            let id = format!("tool_{i}");
            let alias = alias_for(&id);
            pairs.push(json!([alias, id]));
            declarations.push(json!({
                "type": "function", "name": alias, "description": "",
                "parameters": {"type": "object"}
            }));
        }
        data["aliases"] = Value::Array(pairs);
        data["request"]["tools"][0]["tools"] = Value::Array(declarations);
        data["request"]["tool_choice"] = json!("auto");

        let bytes = serde_json::to_vec(&data).unwrap();
        let replay = PreparedReplay::decode(&bytes).unwrap();
        assert_eq!(replay.tools.specs.len(), 129);
        assert_eq!(replay.tools.ids.len(), 129);
        for (i, spec) in replay.tools.specs.iter().enumerate() {
            assert_eq!(replay.tools.ids[&spec.name], format!("tool_{i}"));
        }
    }

    #[test]
    fn requires_exact_digest_bindings_and_current_named_choice() {
        let mut data = fixture();
        data["aliases"][0][1] = json!("different tool ID");
        refuses(&data);
        let mut data = fixture();
        data["aliases"] = json!([]);
        refuses(&data);
        let mut data = fixture();
        data["request"]["tools"] = json!([]);
        refuses(&data);
        let mut data = fixture();
        let pair = data["aliases"][0].clone();
        data["aliases"].as_array_mut().unwrap().push(pair);
        refuses(&data);
        let mut data = fixture();
        let retired = data["request"]["input"][3]["name"].clone();
        data["request"]["tool_choice"]["name"] = retired.clone();
        refuses(&data);
        let mut data = fixture();
        data["request"]["tools"][0]["tools"][0]["name"] = retired;
        refuses(&data);
        let mut data = fixture();
        data["request"]["tools"][0]["name"] = json!("other");
        refuses(&data);
    }
}
