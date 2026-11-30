//! Scoped Linux host executable. Never part of the public Codex command parser.
mod primer_replay;

use primer_replay::{AdmittedTurn, PreparedReplay};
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
use codex_extension_api::{ToolName, ToolPolicy};
use codex_login::{AuthManager, CodexAuth};
use codex_protocol::auth::AuthMode;
use codex_protocol::config_types::ForcedLoginMethod;
use serde::Deserialize;
use tokio::io::{AsyncBufRead, AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin, ChildStdout, Command};
use tokio::time::{Instant, timeout_at};

const INTERPRETER: &str = "/usr/libexec/primer/codex-grant-python";
const FRAME_LIMIT: u64 = 262144;

// An uncertain producer or thread lifetime makes the process unusable for
// another grant. The supervisor must reap it before accepting another operation.
#[derive(Debug)]
struct IncompleteShutdown;

impl std::fmt::Display for IncompleteShutdown {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("generation cleanup could not be confirmed")
    }
}

impl std::error::Error for IncompleteShutdown {}

async fn generate(
    manager: &codex_core::ThreadManager,
    owner: codex_login::AuthOwner,
    turn: AdmittedTurn,
    deadline: Instant,
) -> Result<Vec<u8>> {
    let AdmittedTurn { startup, prompt, tool_ids, choice } = turn;
    let model = startup.config.model.clone().context("missing admitted model")?;
    let admission = startup.primer_generation_cancellation()?;
    let cancel = admission.child_token();
    let created = timeout_at(deadline, manager.start_thread(startup))
        .await.map_err(|_| IncompleteShutdown)??;
    let outcome: Result<_> = async {
        let mut response = {
            let open = created.thread.open_primer_response(&model, owner, prompt, choice.clone(), &cancel);
            tokio::pin!(open);
            match timeout_at(deadline, &mut open).await {
                Ok(response) => response?,
                Err(_) => {
                    cancel.cancel();
                    timeout_at(Instant::now() + Duration::from_secs(5), open)
                        .await.map_err(|_| IncompleteShutdown)??
                }
            }
        };
        let result: Result<_> = {
            let collect = response.collect_verified();
            tokio::pin!(collect);
            match timeout_at(deadline, &mut collect).await {
                Ok(result) => result.map_err(anyhow::Error::from),
                Err(_) => {
                    cancel.cancel();
                    // A completion may already be settling usage. Let the same future
                    // settle it before draining events still queued by the producer.
                    match timeout_at(Instant::now() + Duration::from_secs(5), collect).await {
                        Err(_) => Err(IncompleteShutdown.into()),
                        Ok(_) => Err(anyhow::anyhow!("generation timed out")),
                    }
                }
            }
        };
        response.cancel_and_drain(Instant::now() + Duration::from_secs(5))
            .await.map_err(|_| IncompleteShutdown)?;
        let (id, items, usage) = result?;
        primer_replay::project_output(id, items, usage, &tool_ids, &choice)
    }.await;
    cancel.cancel();
    let close_deadline = Instant::now() + Duration::from_secs(5);
    let joined = matches!(timeout_at(close_deadline, created.thread.shutdown_and_wait()).await, Ok(Ok(())));
    let removed = timeout_at(Instant::now() + Duration::from_secs(5),
        manager.remove_thread_if_matches(&created.thread_id, &created.thread)).await;
    if !joined || !matches!(removed, Ok(Some(_))) { return Err(IncompleteShutdown.into()); }
    let output = outcome?;
    ensure!(!admission.is_cancelled(), "generation configuration changed");
    Ok(output)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Grant {
    home: PathBuf,
    workspace: String,
    membership: String,
    models: BTreeSet<String>,
    #[serde(default)]
    tool_ids: BTreeSet<String>,
}

impl Grant {
    async fn admit_turn(
        &self, config: codex_core::config::Config, auth: &Arc<AuthManager>, replay: PreparedReplay,
    ) -> Result<primer_replay::AdmittedTurn> {
        let model = config.primer_live_model(auth, &self.workspace, &self.membership, &self.models).await?;
        replay.into_turn(config, &model, &self.tool_ceiling())
    }

    fn tool_ceiling(&self) -> ToolPolicy {
        let names = self.tool_ids.iter().map(|id| {
            ToolName::namespaced("primer", primer_replay::alias_for(id))
        }).collect();
        ToolPolicy {
            allowed_tools: Some(names),
            require_managed_sandbox: true,
            require_unified_exec: true,
            expose_additional_permissions: false,
        }
    }
}

enum Operation {
    Models,
    Preflight(String),
    Replay(PreparedReplay),
    Generate(PreparedReplay),
}

async fn owned_manager(
    config: &codex_core::config::Config, auth: &Arc<AuthManager>,
) -> Result<codex_core::ThreadManager> {
    let installation = codex_core::resolve_installation_id(&config.codex_home).await?;
    let models = codex_core::build_startup_models(
        config, Arc::clone(auth), installation,
        Arc::new(codex_models_manager::manager::ModelCatalogSettings::disk(config.codex_home.to_path_buf())),
    );
    let environments = codex_exec_server::EnvironmentManager::without_environments(config.http_client_factory());
    Ok(codex_core::ThreadManager::new(
        config, models, codex_core::CodexAppsToolsCache::default(),
        codex_protocol::protocol::SessionSource::Exec, Arc::new(environments),
        codex_extension_api::empty_extension_registry(),
        Arc::new(codex_home::CodexHomeUserInstructionsProvider::new(config.codex_home.clone())),
        None, codex_core::passthrough_image_store(),
        Arc::new(codex_thread_store::InMemoryThreadStore::default()), None, None, None,
    ))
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

async fn inspect(grant: &Grant, operation: Operation, deadline: Instant, grants: &mut Grants) -> Result<Vec<u8>> {
    ensure!(grant.home.is_absolute() && !grant.workspace.is_empty() && !grant.membership.is_empty());
    let selected = match &operation {
        Operation::Models => None,
        Operation::Preflight(slug) | Operation::Replay(PreparedReplay { model: slug, .. })
            | Operation::Generate(PreparedReplay { model: slug, .. }) => {
            ensure!(grant.models.contains(slug), "model refused");
            Some(slug.clone())
        }
    };
    let (config, auth, bootstrap_auth, login, epoch) = timeout_at(deadline, async {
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
    Ok::<_, anyhow::Error>((config, auth, bootstrap_auth, login, epoch))
    }).await??;
    let result = match operation {
        Operation::Generate(replay) => {
            let mut turn = timeout_at(deadline, grant.admit_turn(config, &auth, replay)).await??;
            turn.startup.admit_primer_generation()?;
            let manager = timeout_at(deadline, owned_manager(&turn.startup.config, &auth)).await??;
            let owner = auth.auth_owner_for(&login).context("admitted login changed")?;
            timeout_at(deadline, grants.check()).await??;
            generate(&manager, owner, turn, deadline).await?
        }
        Operation::Models => {
            let models = timeout_at(deadline, config.primer_live_models(&auth, &grant.workspace, &grant.membership, &grant.models)).await??;
            serde_json::to_vec(&models)?
        }
        Operation::Replay(replay) => {
            timeout_at(deadline, config.primer_live_model(&auth, &grant.workspace, &grant.membership, &grant.models)).await??;
            serde_json::to_vec(&replay.summary())?
        }
        Operation::Preflight(_) => {
            let model = timeout_at(deadline, config.primer_live_model(&auth, &grant.workspace, &grant.membership, &grant.models)).await??;
            let ceiling = ToolPolicy { allowed_tools: Some(vec![]), require_managed_sandbox: true,
                require_unified_exec: true, expose_additional_permissions: false };
            // This operation validates restricted startup options. It does not submit a turn.
            let _options = StartThreadOptions::new_primer_model_step(config, &ceiling, vec![])?;
            serde_json::to_vec(&serde_json::json!({"prepared_model": model}))?
        }
    };
    let current = tokio::time::timeout(Duration::from_secs(5), async {
    Ok::<_, anyhow::Error>(bootstrap_auth.account_login_is_current(&login).await?
        && bootstrap_auth.auth_change_state_for(&login).is_some_and(|state| state.generation == epoch.generation)
        && auth.account_login_is_current(&login).await?)
    }).await??;
    ensure!(current, "login changed during operation");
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
    async fn check(&mut self) -> Result<()> {
        self.input.write_all(b"check\n").await?;
        ensure!(line(&mut self.output, 8).await?.as_slice() == b"ok\n", "grant changed");
        Ok(())
    }

    async fn operation(&mut self, op: Operation) -> Result<Option<Vec<u8>>> {
        let deadline = Instant::now() + Duration::from_secs(60);
        timeout_at(deadline, self.input.write_all(b"begin\n")).await??;
        self.used = true;
        let grant: Grant = serde_json::from_slice(&timeout_at(deadline, line(&mut self.output, FRAME_LIMIT)).await??)?;
        let result = inspect(&grant, op, deadline, self).await;
        tokio::time::timeout(Duration::from_secs(5), async {
        match result {
            Ok(result) => {
                ensure!(result.len() as u64 <= FRAME_LIMIT);
                self.input.write_all(b"confirm\n").await?;
                ensure!(line(&mut self.output, 8).await?.as_slice() == b"ok\n", "grant changed");
                Ok(Some(result))
            }
            Err(error) if error.is::<IncompleteShutdown>() => Err(error),
            Err(_) => {
                self.input.write_all(b"discard\n").await?;
                ensure!(line(&mut self.output, 8).await?.as_slice() == b"dropped\n");
                Ok(None)
            }
        }
        }).await?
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
                match PreparedReplay::operation(&frame) {
                    Ok(op) => op,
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
