"""Command-line entry point."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .generator import AgentError, generate_project
from .repository import publish_repository, write_project


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="personalagent",
        description="Generate an application and its self-hosted Kubernetes deployment workflow.",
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
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.publish and not args.repo:
        parser.error("--repo OWNER/NAME is required with --publish.")
    if args.confirm_publish and not args.publish:
        parser.error("--confirm-publish requires --publish.")
    if args.publish and not args.confirm_publish and not sys.stdin.isatty():
        parser.error("Use --confirm-publish for non-interactive public repository creation.")

    try:
        files = generate_project(args.requirements, args.model)
        project = write_project(args.output, files)
        print(f"Generated {len(files)} files in {project}")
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
            publish_repository(project, args.repo)
            print(f"Published https://github.com/{args.repo}")
        else:
            print("Review the generated project, then rerun with --publish --repo OWNER/NAME to publish.")
        return 0
    except AgentError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
