"""Command-line entry point."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .generator import AgentError, generate_project
from .repository import publish_repository, validate_publish_destination, write_project
from .runner import setup_runner


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="personalagent",
        description="Generate an application and its self-hosted Kubernetes deployment workflow.",
        epilog="To install a local Kubernetes runner, use: personalagent setup-runner --repo OWNER/NAME",
    )
    parser.add_argument("requirements", help="Natural-language application requirements.")
    parser.add_argument("--output", type=Path, default=Path("generated-app"))
    parser.add_argument("--model", help="OpenAI model (defaults to OPENAI_MODEL or gpt-4o-mini).")
    parser.add_argument("--publish", action="store_true", help="Offer to create and push a public GitHub repository.")
    parser.add_argument("--repo", help="GitHub OWNER/NAME; required with --publish.")
    parser.add_argument(
        "--confirm-publish",
        action="store_true",
        help="Skip the publication prompt (explicitly confirms public repository creation).",
    )
    parser.add_argument(
        "--setup-runner",
        action="store_true",
        help="After publishing, register and start a local Kubernetes runner for the repository.",
    )
    parser.add_argument(
        "--confirm-security-risk",
        action="store_true",
        help="Explicitly approve running this repository's workflow code on this Mac.",
    )
    return parser


def build_runner_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="personalagent setup-runner",
        description="Install and register a self-hosted runner on this Mac for local Kubernetes deployments.",
    )
    parser.add_argument("--repo", required=True, help="GitHub OWNER/NAME.")
    parser.add_argument("--install-dir", type=Path, help="Runner install parent directory.")
    parser.add_argument(
        "--confirm-security-risk",
        action="store_true",
        help="Explicitly approve running this repository's workflow code on this Mac.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "setup-runner":
        return _setup_runner(arguments[1:])

    parser = build_parser()
    args = parser.parse_args(arguments)
    if args.publish and not args.repo:
        parser.error("--repo OWNER/NAME is required with --publish.")
    if args.confirm_publish and not args.publish:
        parser.error("--confirm-publish requires --publish.")
    if args.setup_runner and not args.publish:
        parser.error("--setup-runner requires --publish.")
    if args.confirm_security_risk and not args.setup_runner:
        parser.error("--confirm-security-risk requires --setup-runner.")
    if args.publish and not args.confirm_publish and not sys.stdin.isatty():
        parser.error("Use --confirm-publish for non-interactive public repository creation.")
    if args.setup_runner and not args.confirm_security_risk and not sys.stdin.isatty():
        parser.error("Use --confirm-security-risk for non-interactive runner setup.")

    try:
        output = validate_publish_destination(args.output) if args.publish else args.output
        files = generate_project(args.requirements, args.model)
        project = write_project(output, files)
        print(f"Generated {len(files)} files in {project}")
        runner_setup_approved = False
        if args.publish:
            print(f"Ready to create public repository {args.repo} and push the generated files.")
            if not args.confirm_publish:
                try:
                    answer = input("Continue? [y/N] ").strip().lower()
                except EOFError:
                    answer = ""
                if answer not in {"y", "yes"}:
                    print("Publication cancelled; generated files were kept locally.")
                    return 0
            if args.setup_runner:
                _print_runner_security_warning(args.repo)
                runner_setup_approved = args.confirm_security_risk
                if not args.confirm_security_risk:
                    try:
                        answer = input("Continue? [y/N] ").strip().lower()
                    except EOFError:
                        answer = ""
                    runner_setup_approved = answer in {"y", "yes"}
            publish_repository(project, args.repo)
            print(f"Published https://github.com/{args.repo}")
            if runner_setup_approved:
                install_path = setup_runner(args.repo)
                print(f"Self-hosted runner is installed and running at {install_path}")
            elif args.setup_runner:
                print("Runner setup skipped; the deployment workflow will wait for a local runner.")
        else:
            print("Review the generated project, then rerun with --publish --repo OWNER/NAME to publish.")
        return 0
    except AgentError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


def _setup_runner(argv: list[str]) -> int:
    parser = build_runner_parser()
    args = parser.parse_args(argv)
    if not args.confirm_security_risk and not sys.stdin.isatty():
        parser.error(
            "Runner setup requires terminal confirmation, or pass --confirm-security-risk "
            "to explicitly approve it."
        )
    if not args.confirm_security_risk:
        _print_runner_security_warning(args.repo)
        try:
            answer = input("Continue? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in {"y", "yes"}:
            print("Runner setup cancelled.")
            return 0

    try:
        install_path = setup_runner(args.repo, args.install_dir)
        print(f"Self-hosted runner is installed and running at {install_path}")
        return 0
    except AgentError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


def _print_runner_security_warning(repository: str) -> None:
    print(
        f"This will register a self-hosted runner for {repository} on this Mac and start it as a service.\n"
        "Workflows from this repository will run as your user and may access your kubeconfig "
        "and local cluster."
    )


if __name__ == "__main__":
    raise SystemExit(main())
