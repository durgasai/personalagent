# Personal Agent

A Python CLI that turns natural-language application requirements into a
project containing application code, tests, a Kubernetes Deployment manifest,
dedicated Kubernetes namespace, a NodePort Service, and a GitHub Actions
workflow. The generated workflow runs tests and deploys through a self-hosted
runner with access to your local Kubernetes cluster.

## Requirements

- Python 3.10+
- An OpenAI API key
- Git and the GitHub CLI (`gh`) for publishing and runner setup
- Docker Desktop installed and running, and Kind for the local cluster
- `kubectl` configured for the target local cluster when setting up a runner

Runner setup searches the common macOS Docker CLI locations, including
`~/.docker/bin`, Docker Desktop's bundled binaries, and Homebrew's standard
binary directories. Confirm Docker is running with `docker info` before setup.

## Install

Check which Python command is available and confirm it is version 3.10 or
newer:

```sh
python --version
python3 --version
```

Use the matching command below (`python` or `python3`):

```sh
python -m pip install .
# Or:
python3 -m pip install .
```

The OpenAI connection uses `certifi`'s CA bundle and verifies TLS certificates.
If you use a custom trusted CA, set `SSL_CERT_FILE` to that CA bundle before
running the agent.

Set the API key without putting it in the repository:

```sh
export OPENAI_API_KEY="your-key"
# Optional:
export OPENAI_MODEL="gpt-4o-mini"
```

## Generate an application

```sh
personalagent "Build a small task tracker with a REST API and a browser UI"
```

The default output directory is `generated-app`. Non-empty output directories
are never overwritten. Review the generated source, tests, workflow, and
manifests before publishing.

## Publish a public GitHub repository

Authenticate the GitHub CLI first:

```sh
gh auth login
personalagent "Build a small task tracker" \
  --output ../task-tracker \
  --publish \
  --repo YOUR_GITHUB_NAME/task-tracker
```

The CLI asks for confirmation before creating the public repository. For
non-interactive use, `--confirm-publish` explicitly confirms that action.
When running from inside a Git repository, choose an output path outside it
(for example `../task-tracker`); the CLI rejects publishing a nested project
to prevent creating a repository inside the current one.

## Local Kubernetes deployment

The generated `.github/workflows/deploy.yml` runs tests before deploying on a
self-hosted runner. It builds the app's Docker image on that runner, loads the
image into the selected Kind cluster, applies the dedicated Namespace,
Deployment, and NodePort Service, and waits for the rollout. The deploy job is
restricted to pushes to `main`, so
pull-request code cannot run on the self-hosted runner. The workflow uses a
temporary Docker config for noninteractive public image pulls, avoiding a
locked macOS Keychain.

To generate, publish, and install the runner in one command:

```sh
personalagent "Build a small task tracker with a CRUD REST API and browser UI" \
  --output ../task-tracker \
  --publish \
  --repo YOUR_GITHUB_NAME/task-tracker \
  --setup-cluster \
  --setup-runner
```

The command asks separately before creating the public repository, creating a
dedicated Kind cluster, and registering a runner. The cluster gets a free host
port in the `8080`-`8180` range, a separate kubeconfig under
`~/.kube/personalagent/`, and a generated Kind config in the project. Its
workflow uses that kubeconfig without changing your active kubectl context.
For non-interactive use, explicitly approve all three actions with
`--confirm-publish --confirm-cluster-setup --confirm-security-risk`.
With the complete `--setup-cluster --setup-runner` flow, the CLI waits for the
Actions run for the published commit, then checks the local application URL.
Task-tracker/browser-UI requests must return a successful HTTP response at `/`.

### Automatically set up a runner on macOS

Install and authenticate the GitHub CLI, configure `kubectl` for the target
cluster, and then run:

```sh
gh auth login
personalagent setup-runner --repo YOUR_GITHUB_NAME/REPOSITORY
```

The command downloads the official macOS runner release, verifies its
SHA-256 digest, registers it with the repository, and installs/starts its
macOS service. It checks GitHub authentication and cluster connectivity before
registration. The GitHub account must be allowed to manage runners for that
repository.

Runner setup requires interactive confirmation. You can pass
`--confirm-security-risk` for non-interactive use only when you explicitly
accept that workflow code from the repository will run as your Mac user and may
access files, credentials, and the Kubernetes cluster available to that user.
Keep the machine online for deployments. New generated workflows select the
runner with the `local-k8s` label and require the active `kubectl` context to
be named `kind-<cluster-name>`.

After deployment, the GitHub Actions run summary shows the local URL. The
generated Service uses NodePort `30080`; with `--setup-cluster`, the host port
is selected when the dedicated cluster is created. The workflow checks whether
NodePort `30080` is already assigned before applying the Service; Kubernetes
still rejects concurrent conflicts. A browser on this Mac can open the URL
printed by the CLI and the Actions summary, for example:

```sh
open http://localhost:8081
```

The actual port may differ. This URL is for the Mac running Kind; NodePort
alone does not create a public internet endpoint. LAN access depends on the
host binding and firewall. The workflow discovers the host port mapping and
prints the URL after rollout.

## Test this agent

```sh
python -m unittest discover -s tests -v
# Or:
python3 -m unittest discover -s tests -v
```
