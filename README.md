# Personal Agent

A Python CLI that turns natural-language application requirements into a
project containing application code, tests, a Kubernetes Deployment manifest,
and a GitHub Actions workflow. The generated workflow runs tests and deploys
through a self-hosted runner with access to your local Kubernetes cluster.

## Requirements

- Python 3.10+
- An OpenAI API key
- Git and the GitHub CLI (`gh`) for publishing
- A self-hosted GitHub Actions runner with `kubectl` configured for the target
  local cluster

## Install

```sh
python -m pip install .
```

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
  --output task-tracker \
  --publish \
  --repo YOUR_GITHUB_NAME/task-tracker
```

The CLI asks for confirmation before creating the public repository. For
non-interactive use, `--confirm-publish` explicitly confirms that action.

## Local Kubernetes deployment

The generated `.github/workflows/deploy.yml` runs tests before deploying on a
self-hosted runner. Register a runner for the generated repository and ensure
it has `kubectl` installed and its kubeconfig points to your local cluster.
The deployment workflow can only reach that cluster if the runner has network
access to it. Review and adapt the generated Kubernetes manifest and workflow
to your cluster's image registry, namespace, and application-specific needs.

## Test this agent

```sh
python -m unittest discover -s tests -v
```
