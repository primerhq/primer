//! Responses tool selection shared by HTTP requests and WebSocket response.create.
use serde::Serialize;
use serde::Serializer;
use serde::ser::SerializeStruct;

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub enum ResponsesToolChoice {
    #[default]
    Auto,
    None,
    Required,
    Function { namespace: String, name: String },
}

impl Serialize for ResponsesToolChoice {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Self::Auto => serializer.serialize_str("auto"),
            Self::None => serializer.serialize_str("none"),
            Self::Required => serializer.serialize_str("required"),
            Self::Function { namespace, name } => {
                let mut choice = serializer.serialize_struct("FunctionChoice", 3)?;
                choice.serialize_field("type", "function")?;
                choice.serialize_field("namespace", namespace)?;
                choice.serialize_field("name", name)?;
                choice.end()
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{ResponseCreateWsRequest, ResponsesApiRequest, ResponsesWsRequest};
    use serde_json::{Value, json};

    fn assert_wire_choice(choice: ResponsesToolChoice, expected: Value) {
        let request = ResponsesApiRequest {
            model: "bound-model".into(),
            stream: true,
            service_tier: None,
            input: Vec::new(),
            tools: None,
            tool_choice: choice,
            parallel_tool_calls: false,
            reasoning: None,
            store: false,
            stream_options: None,
            include: Vec::new(),
            prompt_cache_key: None,
            prompt_cache_options: None,
            text: None,
            client_metadata: None,
            access_programs: None,
            request_country: Default::default(),
        };
        let http = serde_json::to_value(&request).unwrap();
        let ws = ResponsesWsRequest::ResponseCreate(ResponseCreateWsRequest::from(&request));
        let ws = serde_json::to_value(ws).unwrap();
        assert_eq!(ws["type"], "response.create");
        assert_eq!(http["tool_choice"], expected);
        assert_eq!(ws["tool_choice"], expected);
    }

    #[test]
    fn http_and_websocket_preserve_default_and_explicit_modes() {
        assert_wire_choice(ResponsesToolChoice::default(), json!("auto"));
        assert_wire_choice(ResponsesToolChoice::None, json!("none"));
        assert_wire_choice(ResponsesToolChoice::Required, json!("required"));
    }

    #[test]
    fn http_and_websocket_preserve_namespaced_function_choice() {
        let name = format!("primer_{}", "b".repeat(48));
        assert_wire_choice(
            ResponsesToolChoice::Function { namespace: "primer".into(), name: name.clone() },
            json!({"type": "function", "namespace": "primer", "name": name}),
        );
    }
}
