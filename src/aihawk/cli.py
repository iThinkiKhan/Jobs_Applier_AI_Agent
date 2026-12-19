"""aihawk [your resume]: one command, the rest happens on the screen it opens."""

from __future__ import annotations

import asyncio
import io
import json
import sys
from pathlib import Path

import click
from openai import APIConnectionError, APIStatusError

from aihawk import __version__
from aihawk.config import ConfigError, default_home, load_config
from aihawk.database import DatabaseError
from aihawk.plugins import PluginError


@click.command()
@click.version_option(__version__)
@click.option("--workspace", type=click.Path(file_okay=False, path_type=Path), help="Use this AIHawk workspace folder.")
@click.option("--local", is_flag=True, help="Require a local inference URL in the workspace settings.")
@click.option("--compare-resume", multiple=True, type=click.Path(exists=True, dir_okay=False, path_type=Path), help="Score a résumé for the combined report. Repeat for each résumé.")
@click.option("--from-results", type=click.Path(exists=True, dir_okay=False, path_type=Path), help="Consolidate an existing comparison's results.json without rescoring.")
@click.option("--report", type=click.Path(dir_okay=False, path_type=Path), help="Write a combined Markdown report.")
@click.option("--validate-applications", is_flag=True, help="Dry run the browser engine with local inference against a synthetic local form.")
@click.option("--job-search", is_flag=True, help="Run the broad U.S. search with the three approved résumés and send configured Discord alerts.")
@click.option("--job-query", default="", help="With --job-search, restrict to local or remote and optional title words.")
@click.option("--configure-discord", is_flag=True, help="Save an incoming Discord webhook using a hidden terminal prompt.")
@click.option("--configure-discord-bot", "configure_bot", is_flag=True, help="Save a Discord bot token using a hidden terminal prompt.")
@click.option("--discord-bot", is_flag=True, help="Take searches and apply or skip replies from the private Discord channel until stopped.")
@click.option("--apply-job", metavar="KEY", help="Process one approved job from the queue, in the workspace's application mode.")
@click.option("--trial", is_flag=True, help="Force --apply-job to run without sending.")
@click.argument("resume", required=False, type=click.Path(exists=True, dir_okay=False, path_type=Path))
def main(resume: Path | None, workspace: Path | None, local: bool, compare_resume: tuple[Path, ...], from_results: Path | None, report: Path | None,
         validate_applications: bool, job_search: bool, configure_discord: bool, configure_bot: bool,
         discord_bot: bool, apply_job: str | None, job_query: str, trial: bool) -> None:
    """Give it your resume, get the jobs that fit, select them and apply."""
    workspace = (workspace or default_home()).resolve()
    if local and not load_config(workspace).local_base_url:
        raise ConfigError(f"set local_base_url in {workspace / 'aihawk.yaml'}")
    if trial and not apply_job:
        raise click.UsageError('--trial requires --apply-job.')
    if job_query and not job_search:
        raise click.UsageError('--job-query requires --job-search.')
    if configure_bot or discord_bot or apply_job:
        others = (job_search, configure_discord, validate_applications, resume, compare_resume, from_results, report)
        if sum(map(bool, (configure_bot, discord_bot, apply_job, *others))) != 1:
            raise click.UsageError('--configure-discord-bot, --discord-bot and --apply-job each run on their own.')
        if configure_bot:
            from aihawk.discord_bot import configure

            if not sys.stdin.isatty():
                raise ConfigError('Open an interactive terminal to configure the bot with a hidden prompt.')
            asyncio.run(configure(workspace, click.prompt('Discord bot token', hide_input=True), click.echo))
        elif discord_bot:
            from aihawk.discord_bot import serve

            asyncio.run(serve(workspace, Path.cwd()))
        else:
            asyncio.run(_apply_one(workspace, apply_job or '', trial))
        return
    if job_search or configure_discord:
        if validate_applications or resume or compare_resume or from_results or (configure_discord and (job_search or report)):
            raise click.UsageError('Use --job-search with an optional --report, or run --configure-discord on its own.')
        if configure_discord:
            from aihawk.discord_alerts import save_webhook

            if not sys.stdin.isatty():
                raise ConfigError('Open an interactive terminal to configure Discord with a hidden prompt.')
            save_webhook(workspace, click.prompt('Discord webhook URL', hide_input=True))
            click.echo('Saved the webhook. The next job search will send new 5/5 matches.')
        else:
            from aihawk.job_search import run_search

            asyncio.run(run_search(workspace, report.resolve() if report else None, click.echo, job_query))
        return
    if validate_applications:
        if report or resume or compare_resume or from_results:
            raise click.UsageError('--validate-applications runs on its own.')
        from aihawk.application_queue import validate_applications as validate
        from aihawk.session import Session

        async def dry_browser() -> None:
            session = Session(workspace)
            try:
                await validate(session)
            finally:
                await session.close_inference()
                session.close()

        try:
            asyncio.run(dry_browser())
        except TimeoutError as error:
            raise ConfigError('The local browser dry run timed out.') from error
        except APIConnectionError as error:
            raise ConfigError('The browser dry run could not reach the local inference endpoint.') from error
        except APIStatusError as error:
            raise ConfigError(f'The local inference endpoint returned HTTP {error.status_code} during the browser dry run. Check the model and tool-calling configuration.') from error
        click.echo('Local browser dry run passed. The synthetic form received no submission.')
        return
    if report or compare_resume or from_results:
        if not report or resume or bool(compare_resume) == bool(from_results):
            raise click.UsageError("Use --report with repeated --compare-resume options or with --from-results.")
        from aihawk.report import compare, rebuild

        if from_results:
            try:
                count = rebuild(workspace, from_results.resolve(), report.resolve())
            except (json.JSONDecodeError, KeyError, TypeError) as error:
                raise ConfigError(f"Invalid saved results: {from_results}") from error
        else:
            count = asyncio.run(compare(workspace, tuple(path.resolve() for path in compare_resume), report.resolve(), click.echo))
        click.echo(f"Wrote {count} postings to {report.resolve()}")
        return
    # Imported here: the interface takes a moment to load, and --help should not wait for it.
    from aihawk.tui import AIHawk

    AIHawk(workspace, resume.resolve() if resume else None).run()


async def _apply_one(workspace: Path, key: str, trial: bool = False) -> None:
    from aihawk.application_queue import run_approved, wake
    from aihawk.session import Session

    session = Session(workspace)
    try:
        await wake(session, click.echo)
        await run_approved(session, click.echo, key, force_trial=trial)
    finally:
        await session.close_inference()
        session.close()


def run() -> None:
    # A Windows console's code page cannot print every company's name.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        main()
    except (ConfigError, DatabaseError, PluginError) as error:
        raise SystemExit(f"aihawk: {error}") from error
