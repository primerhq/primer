//! Scoped Linux host executable. Never part of the public Codex command parser.
mod primer_replay;

use primer_replay::PreparedReplay;
use std::collections::BTreeSet;
use std::ffi::OsStr;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::{ExitCode, Stdio};
use std::sync::Arc;
use std::time::Duration;

use anyhow::{Context, Result, ensure};
use codex_app_server::in_process::EmbeddedNetworkPolicy;
use codex_cloud_config::managed_config_bundle_loader;
use codex_core::StartThreadOptions;
use codex_core::config::{ConfigBuilder, ConfigOverrides, LoaderOverrides};
use codex_extension_api::ToolPolicy;
use codex_login::{AuthManager, CodexAuth};
use codex_protocol::auth::AuthMode;
use codex_protocol::config_types::ForcedLoginMethod;
use serde::Deserialize;
use tokio::io::{AsyncBufRead, AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin, ChildStdout, Command};

const INTERPRETER: &str = "/usr/libexec/primer/codex-grant-python";
const FRAME_LIMIT: u64 = 262144;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Grant {
    home: PathBuf,
    workspace: String,
    membership: String,
    models: BTreeSet<String>,
}

enum Operation {
    Models,
    Preflight(String),
    Replay(PreparedReplay),
}

fn operation(args: &[String]) -> Result<Operation> {
    match args {
        [command] if command == "models" => Ok(Operation::Models),
        [command, slug] if command == "preflight" && !slug.is_empty() && slug.len() <= 200
            && slug.bytes().all(|c| c.is_ascii_graphic()) => Ok(Operation::Preflight(slug.clone())),
        _ => anyhow::bail!("unsupported operation"),
    }
}

fn grant_process() -> Result<Child> {
    // The installed interpreter and its site-packages are provisioned by root. The
    // caller cannot select the executable, Python module, trust root or CODEX_HOME.
    let path = Path::new(INTERPRETER);
    for component in path.ancestors() {
        let m = std::fs::symlink_metadata(component)?;
        ensure!(m.uid() == 0 && m.mode() & 0o022 == 0, "grant helper provenance refused");
        ensure!(if component == path { m.is_file() && m.nlink() == 1 } else { m.is_dir() },
                "grant helper path refused");
    }
    Ok(Command::new(path).args(["-I", "-m", "primer.llm.codex.broker.cli_grant"])
        .env_clear().env("HOME", "/var/empty").env("PATH", "/usr/bin:/bin").current_dir("/")
        .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null())
        .kill_on_drop(true).spawn()?)
}

fn settings(home: &Path, model: Option<String>) -> ConfigBuilder {
    ConfigBuilder::default().codex_home(home.to_owned()).strict_config(true)
        .without_project_context().harness_overrides(ConfigOverrides {
            cwd: Some(PathBuf::from("/")), ephemeral: Some(true), model, ..Default::default()
        })
}

async fn inspect(grant: &Grant, operation: Operation) -> Result<Vec<u8>> {
    ensure!(grant.home.is_absolute() && !grant.workspace.is_empty() && !grant.membership.is_empty());
    let selected = match &operation {
        Operation::Models => None,
        Operation::Preflight(slug) | Operation::Replay(PreparedReplay { model: slug, .. }) => {
            ensure!(grant.models.contains(slug), "model refused");
            Some(slug.clone())
        }
    };
    let network = EmbeddedNetworkPolicy::load(&LoaderOverrides::default()).await;
    let mut bootstrap = settings(&grant.home, None).build().await?;
    network.activate(&mut bootstrap);
    ensure!(bootstrap.primer_subscription_route(), "bootstrap routing refused");
    let bootstrap_auth_config = network.bind_bootstrap_auth(bootstrap.auth_config());
    bootstrap_auth_config.validate()?;
    let bootstrap_auth = AuthManager::shared_from_auth_config_with_auth_modes(
        bootstrap_auth_config, false, vec![AuthMode::Chatgpt],
    ).await?;
    let Some(login @ CodexAuth::Chatgpt(_)) = bootstrap_auth.auth_cached() else {
        anyhow::bail!("dedicated login required");
    };
    ensure!(bootstrap_auth.is_login_method_allowed(ForcedLoginMethod::Chatgpt)
        && bootstrap_auth.effective_chatgpt_workspaces().is_none_or(|ids| ids.contains(&grant.workspace))
        && login.get_account_id().as_deref() == Some(grant.workspace.as_str())
        && login.get_chatgpt_account_user_id().as_deref() == Some(grant.membership.as_str())
        && bootstrap_auth.account_login_is_current(&login).await?, "bootstrap account refused");
    let epoch = bootstrap_auth.auth_change_state_for(&login).context("bootstrap account changed")?;
    let cloud = managed_config_bundle_loader(
        Arc::clone(&bootstrap_auth), bootstrap.chatgpt_base_url.clone(), grant.home.clone(),
        bootstrap.http_client_factory(), bootstrap.config_layer_stack.requirements_toml(),
    );
    let mut config = settings(&grant.home, selected).cloud_config_bundle(cloud).build().await?;
    network.activate(&mut config);
    ensure!(config.primer_subscription_route() && bootstrap_auth.account_login_is_current(&login).await?,
            "managed routing or account changed");
    let effective_auth_config = config.auth_config();
    effective_auth_config.validate()?;
    let auth = AuthManager::shared_from_auth_config_with_auth_modes(
        effective_auth_config, false, vec![AuthMode::Chatgpt],
    ).await?;
    ensure!(auth.account_login_is_current(&login).await?, "managed login differs from bootstrap login");
    let result = match operation {
        Operation::Models => {
            let models = config.primer_live_models(&auth, &grant.workspace, &grant.membership, &grant.models).await?;
            serde_json::to_vec(&models)?
        }
        Operation::Replay(replay) => {
            config.primer_live_model(&auth, &grant.workspace, &grant.membership, &grant.models).await?;
            serde_json::to_vec(&replay.summary())?
        }
        Operation::Preflight(_) => {
            let model = config.primer_live_model(&auth, &grant.workspace, &grant.membership, &grant.models).await?;
            let ceiling = ToolPolicy { allowed_tools: Some(vec![]), require_managed_sandbox: true,
                require_unified_exec: true, expose_additional_permissions: false };
            // This operation validates restricted startup options. It does not submit a turn.
            let _options = StartThreadOptions::new_primer_model_step(config, &ceiling, vec![])?;
            serde_json::to_vec(&serde_json::json!({"prepared_model": model}))?
        }
    };
    ensure!(bootstrap_auth.account_login_is_current(&login).await?
        && bootstrap_auth.auth_change_state_for(&login).is_some_and(|state| state.generation == epoch.generation)
        && auth.account_login_is_current(&login).await?, "login changed during operation");
    Ok(result)
}

async fn line<R: AsyncBufRead + Unpin>(reader: &mut R, limit: u64) -> Result<Vec<u8>> {
    let mut frame = Vec::new();
    reader.take(limit + 1).read_until(b'\n', &mut frame).await?;
    ensure!(frame.len() as u64 <= limit && (frame.is_empty() || frame.last() == Some(&b'\n')));
    Ok(frame)
}

struct Grants {
    input: ChildStdin,
    output: BufReader<ChildStdout>,
    used: bool,
}

impl Grants {
    async fn exchange(&mut self, op: Operation) -> Result<Option<Vec<u8>>> {
        self.input.write_all(b"begin\n").await?;
        self.used = true;
        let grant: Grant = serde_json::from_slice(&line(&mut self.output, FRAME_LIMIT).await?)?;
        match inspect(&grant, op).await {
            Ok(result) => {
                ensure!(result.len() as u64 <= FRAME_LIMIT);
                self.input.write_all(b"confirm\n").await?;
                ensure!(line(&mut self.output, 8).await?.as_slice() == b"ok\n", "grant changed");
                Ok(Some(result))
            }
            Err(_) => {
                self.input.write_all(b"discard\n").await?;
                ensure!(line(&mut self.output, 8).await?.as_slice() == b"dropped\n");
                Ok(None)
            }
        }
    }

    async fn operation(&mut self, op: Operation) -> Result<Option<Vec<u8>>> {
        tokio::time::timeout(Duration::from_secs(60), self.exchange(op)).await?
    }

    async fn close(self, child: &mut Child) -> Result<()> {
        let Self { mut input, output, used } = self;
        if used {
            input.write_all(b"close\n").await?;
        }
        drop(input);
        let mut terminal = Vec::new();
        output.take(8).read_to_end(&mut terminal).await?;
        let status = child.wait().await?;
        if used {
            ensure!(terminal.as_slice() == b"closed\n" && status.success(), "grant owner cleanup failed");
        } else {
            // The helper never opens its store before the first begin.
            ensure!(terminal.is_empty() && status.code() == Some(1));
        }
        Ok(())
    }
}

async fn session(child: &mut Child, args: &[String]) -> Result<Option<Vec<u8>>> {
    let mut grants = Grants {
        input: child.stdin.take().context("grant input unavailable")?,
        output: BufReader::new(child.stdout.take().context("grant output unavailable")?),
        used: false,
    };
    let single = if args.len() == 1 && args[0] == "serve" {
        let mut requests = BufReader::new(tokio::io::stdin());
        let mut replies = tokio::io::stdout();
        loop {
            let frame = line(&mut requests, 1_048_576).await?;
            if frame.is_empty() {
                break;
            }
            let op = if frame.iter().find(|byte| !byte.is_ascii_whitespace()) == Some(&b'{') {
                match PreparedReplay::decode(&frame) {
                    Ok(replay) => Operation::Replay(replay),
                    Err(_) => {
                        replies.write_all(b"{\"error\":\"refused\"}\n").await?;
                        replies.flush().await?;
                        continue;
                    }
                }
            } else {
                ensure!(frame.len() <= 2048, "command too long");
                let args: Vec<String> = serde_json::from_slice(&frame)?;
                operation(&args)?
            };
            let reply = grants.operation(op).await?;
            replies.write_all(reply.as_deref().unwrap_or(br#"{"error":"refused"}"#)).await?;
            replies.write_all(b"\n").await?;
            replies.flush().await?;
        }
        None
    } else {
        Some(grants.operation(operation(args)?).await?)
    };
    tokio::time::timeout(Duration::from_secs(5), grants.close(child)).await??;
    match single {
        Some(result) => Ok(Some(result.context("request refused")?)),
        None => Ok(None),
    }
}

async fn run() -> Result<Option<Vec<u8>>> {
    let args: Vec<String> = std::env::args_os().skip(1)
        .map(|arg| arg.into_string().map_err(|_| anyhow::anyhow!("invalid argument")))
        .collect::<Result<_>>()?;
    if !(args.len() == 1 && args[0] == "serve") {
        operation(&args)?;
    }
    ensure!(std::env::var_os("HOME").as_deref() == Some(OsStr::new("/var/empty")));
    ensure!(std::env::vars_os().all(|(k, v)| k == "HOME" || (k == "PATH" && v == "/usr/bin:/bin")));
    let mut child = grant_process()?;
    let result = session(&mut child, &args).await;
    if result.is_err() && child.try_wait()?.is_none() {
        child.start_kill()?;
        tokio::time::timeout(Duration::from_secs(5), child.wait()).await??;
    }
    result
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> ExitCode {
    use std::io::Write;
    match run().await {
        Ok(Some(mut value)) => {
            value.push(b'\n');
            if std::io::stdout().lock().write_all(&value).is_ok() {
                return ExitCode::SUCCESS;
            }
        }
        Ok(None) => return ExitCode::SUCCESS,
        Err(_) => eprintln!("Primer CLI host request refused"),
    }
    ExitCode::FAILURE
}
