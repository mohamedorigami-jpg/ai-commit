"""CLI entry point for ai-commit."""

import sys
import os
import click

from . import __version__, git, llm
from . import config as cfgmod


@click.group(invoke_without_command=True)
@click.version_option(version=__version__, prog_name="ai-commit")
@click.option("--install-hook", is_flag=True, help="Install as git prepare-commit-msg hook")
@click.option("--setup", is_flag=True, help="Run interactive setup")
@click.option("--stage/--no-stage", default=True, help="Auto-stage all changes before diffing")
@click.option("--amend", is_flag=True, help="Regenerate last commit message")
@click.option("--write", "hook_msg_file", default=None, flag_value="AUTO", help="Write generated message (for git hooks). Pass --write=PATH, or set AI_COMMIT_HOOK_FILE env in the hook script.")
@click.option("--style", default=None, help="Override commit style (conventional, imperative, short, detailed)")
@click.option("--yes", "-y", "auto_yes", is_flag=True, default=False, help="Skip confirmation prompts")
@click.option("--num", "-n", "num_suggestions", default=1, show_default=True, type=click.IntRange(1, 5), help="Generate N message candidates and pick one")
@click.pass_context
def main(ctx, install_hook, setup, stage, amend, hook_msg_file, style, auto_yes, num_suggestions):
    """ai-commit: Write good git commit messages with any AI provider."""
    if ctx.invoked_subcommand is not None:
        return

    # Quick commands
    if setup:
        cfgmod.interactive_setup()
        return

    if install_hook:
        if not git.is_git_repo():
            click.echo("Not in a git repo.", err=True)
            sys.exit(1)
        hook_path = git.install_hook()
        click.echo(f"Hook installed: {hook_path}")
        return

    if amend:
        _do_amend(style, auto_yes, num_suggestions)
        return

    if hook_msg_file:
        # Called as hook: write message to COMMIT_EDITMSG file
        # If flag_value was "AUTO" (bare --write), look at git's env var
        path = hook_msg_file
        if path == "AUTO":
            path = os.environ.get("AI_COMMIT_HOOK_FILE", "")
        _do_hook(path)
        return

    _do_commit(stage, style, auto_yes, num_suggestions)


def _pick_message(messages: list[str], num_suggestions: int, auto_yes: bool = False) -> str:
    """Show numbered candidates and let the user pick. Returns chosen message."""
    if num_suggestions <= 1 or auto_yes:
        return messages[0]

    click.echo("")
    for i, msg in enumerate(messages, start=1):
        click.echo(f"[{i}] {msg}")
    click.echo("")

    choice = click.prompt("Pick a message", type=click.IntRange(1, len(messages)), default=1, show_default=False)
    return messages[choice - 1]


def _do_commit(stage: bool, style_override: str | None, auto_yes: bool = False, num_suggestions: int = 1):
    """Generate and create a commit."""
    if not git.is_git_repo():
        click.echo("Error: Not in a git repo.", err=True)
        sys.exit(1)

    if stage:
        git.stage_all()

    diff = git.get_staged_diff()
    if not diff.strip():
        # Try unstaged
        diff = git.get_full_diff()
        if not diff.strip():
            click.echo("No changes to commit.")
            sys.exit(1)
        click.echo("No staged changes. Committing all changes.", err=True)

    cfg = cfgmod.load()
    style = style_override or cfg.get("style", "conventional")

    click.echo(f"Generating {num_suggestions} commit message candidate{'s' if num_suggestions > 1 else ''}...", err=True)
    try:
        messages = llm.generate_commit_messages(diff, style=style, n=num_suggestions)
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    message = _pick_message(messages, num_suggestions, auto_yes)
    click.echo(f"\n--- Generated message ---\n{message}\n")

    if not auto_yes and not click.confirm("Create this commit?", default=True):
        click.echo("Aborted.")
        return

    if git.create_commit(message):
        click.echo("Commit created.")
    else:
        click.echo("Commit failed.", err=True)
        sys.exit(1)


def _do_amend(style_override: str | None, auto_yes: bool = False, num_suggestions: int = 1):
    """Regenerate last commit message."""
    if not git.is_git_repo():
        click.echo("Error: Not in a git repo.", err=True)
        sys.exit(1)

    # Get diff since previous commit
    diff = git._git(["diff", "HEAD~1", "HEAD"])
    if not diff.strip():
        click.echo("No diff found for last commit.")
        sys.exit(1)

    cfg = cfgmod.load()
    style = style_override or cfg.get("style", "conventional")

    click.echo(f"Generating {num_suggestions} amended message candidate{'s' if num_suggestions > 1 else ''}...", err=True)
    try:
        messages = llm.generate_commit_messages(diff, style=style, n=num_suggestions)
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    message = _pick_message(messages, num_suggestions, auto_yes)
    click.echo(f"\n--- Generated message ---\n{message}\n")

    if not auto_yes and not click.confirm("Amend last commit with this message?", default=True):
        click.echo("Aborted.")
        return

    import tempfile, os, subprocess
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, prefix="ai-commit-") as f:
        f.write(message)
        f.flush()
        result = subprocess.run(["git", "commit", "--amend", "-F", f.name], capture_output=True, text=True, timeout=30)
    os.unlink(f.name)

    if result.returncode == 0:
        click.echo("Commit amended.")
    else:
        click.echo(f"Amend failed: {result.stderr.strip()}", err=True)
        sys.exit(1)


def _do_hook(commit_msg_file: str):
    """Called from prepare-commit-msg hook. Writes generated message to the file."""
    if not git.is_git_repo():
        return  # hook should not fail silently

    diff = git.get_staged_diff()
    if not diff.strip():
        return  # no diff, nothing to generate

    cfg = cfgmod.load()
    try:
        message = llm.generate_commit_message(diff, style=cfg.get("style", "conventional"))
    except Exception:
        return  # hook must not block the user

    # Only write if the file is empty (no user-written message yet)
    try:
        with open(commit_msg_file) as f:
            existing = f.read().strip()
        if existing:
            return  # user already wrote something
    except OSError:
        return

    try:
        with open(commit_msg_file, "w") as f:
            f.write(message + "\n")
    except OSError:
        pass


@main.command()
def config():
    """Show current config."""
    cfg = cfgmod.load()
    import json
    click.echo(json.dumps(cfg, indent=2))
