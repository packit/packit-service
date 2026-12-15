# Copyright Contributors to the Packit project.
# SPDX-License-Identifier: MIT

from __future__ import annotations

import argparse
import itertools
import logging
import os
import tempfile
from argparse import RawTextHelpFormatter
from datetime import datetime, timedelta, timezone
from io import StringIO
from logging import StreamHandler
from pathlib import Path
from re import search
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import requests
from cachetools.func import ttl_cache
from ogr.abstract import PullRequest
from packit.config import JobConfig, PackageConfig, aliases
from packit.config.aliases import Distro
from packit.config.common_package_config import Deployment
from packit.schema import JobConfigSchema, PackageConfigSchema
from packit.utils import PackitFormatter

from packit_service import __version__ as ps_version
from packit_service.constants import (
    COMMENT_MAX_LINE_LENGTH,
    DEFAULT_MAPPING_INTERNAL_TF,
    DEFAULT_MAPPING_TF,
    ELN_EXTRAS_PACKAGE_LIST,
    ELN_PACKAGE_LIST,
)

if TYPE_CHECKING:
    from packit_service.config import ServiceConfig

logger = logging.getLogger(__name__)

LoggingLevel = int


class only_once:
    """
    Use as a function decorator to run function only once.
    """

    def __init__(self, func):
        self.func = func
        self.configured = False

    def __call__(self, *args, **kwargs):
        if self.configured:
            logger.debug(f"Function {self.func.__name__} already called. Skipping.")
            return None

        self.configured = True
        logger.debug(
            f"Function {self.func.__name__} called for the first time with "
            f"args: {args} and kwargs: {kwargs}",
        )
        return self.func(*args, **kwargs)


# wrappers for dumping/loading of configs
def load_package_config(package_config: dict):
    package_config_obj = PackageConfigSchema().load(package_config) if package_config else None
    return PackageConfig.post_load(package_config_obj)


def dump_package_config(package_config: PackageConfig):
    return PackageConfigSchema().dump(package_config) if package_config else None


def load_job_config(job_config: dict):
    return JobConfigSchema().load(job_config) if job_config else None


def dump_job_config(job_config: JobConfig):
    return JobConfigSchema().dump(job_config) if job_config else None


def get_package_nvrs(built_packages: list[dict]) -> list[str]:
    """
    Construct package NVRs for built packages except the SRPM.

    Returns:
        list of nvrs
    """
    packages = []
    for package in built_packages:
        if package["arch"] == "src":
            continue

        epoch = f"{package['epoch']}:" if package["epoch"] else ""

        packages.append(
            f"{package['name']}-{epoch}{package['version']}-{package['release']}.{package['arch']}",
        )
    return packages


def log_package_versions(package_versions: list[tuple[str, str]]):
    """
    It does the actual logging.

    Args:
        package_versions: List of tuples having pkg name and version.
    """
    log_string = "\nPackage Versions:"
    for name, version in package_versions:
        log_string += f"\n* {name} {version}"
    logger.info(log_string)


# https://stackoverflow.com/a/41215655/14294700
def gather_packit_logs_to_buffer(
    logging_level: LoggingLevel,
) -> tuple[StringIO, StreamHandler]:
    """
    Redirect packit logs into buffer with a given logging level to collect them later.

    To collect the buffer, you must use `collect_packit_logs()` later.

    Args:
        logging_level: Logs with this logging level will be collected.

    Returns:
        A tuple of values which you have to pass them to `collect_packit_logs()` function later.

        buffer: A StringIO buffer - storing logs here
        handler: StreamHandler

    """
    buffer = StringIO()
    handler = StreamHandler(buffer)
    packit_logger = logging.getLogger("packit")
    packit_logger.setLevel(logging_level)
    packit_logger.addHandler(handler)
    git_logger = logging.getLogger("git")
    git_logger.setLevel(logging_level)
    git_logger.addHandler(handler)
    handler.setFormatter(PackitFormatter())
    return buffer, handler


def collect_packit_logs(buffer: StringIO, handler: StreamHandler) -> str:
    """
    Collect buffer of packit logs with specific logging level.

    To collect the buffer, you must firstly use `gather_packit_logs_to_buffer()` and pass
    its return values as parameters to this function.

    Args:
        buffer: A StringIO buffer - logs are stored here
        handler: StreamHandler

    Returns:
        String of packit logs.

    """
    packit_logger = logging.getLogger("packit")
    packit_logger.removeHandler(handler)
    git_logger = logging.getLogger("git")
    git_logger.removeHandler(handler)
    buffer.seek(0)
    return buffer.read()


def is_timezone_naive_datetime(datetime_to_check: datetime) -> bool:
    """
    Check whether the given datetime is timezone naive.

    Args:
        datetime_to_check: datetime to check for timezone naiveness

    Returns:
        bool: whether the given datetime is timezone naive
    """
    # https://docs.python.org/3/library/datetime.html#determining-if-an-object-is-aware-or-naive
    return (
        datetime_to_check.tzinfo is None
        or datetime_to_check.tzinfo.utcoffset(datetime_to_check) is None
    )


def get_timezone_aware_datetime(datetime_to_update: datetime) -> datetime:
    """
    Make the datetime object timezone aware (utc) if needed.

    Args:
        datetime_to_update: datetime to check and update

    Result:
        timezone-aware datetime
    """
    if is_timezone_naive_datetime(datetime_to_update):
        return datetime_to_update.replace(tzinfo=timezone.utc)
    return datetime_to_update


def elapsed_seconds(begin: datetime, end: datetime) -> float:
    """
    Make the datetime objects timezone aware (utc) if needed
    and measure time between them in seconds.

    Returns:
        elapsed seconds between begin and end
    """
    begin = get_timezone_aware_datetime(begin)
    end = get_timezone_aware_datetime(end)

    return (end - begin).total_seconds()


def get_packit_commands_from_comment(
    comment: str,
    packit_comment_command_prefix: str,
) -> list[str]:
    comment_parts = comment.strip()

    if not comment_parts:
        logger.debug("Empty comment, nothing to do.")
        return []

    comment_lines = comment_parts.split("\n")

    for line in filter(None, map(str.strip, comment_lines)):
        (packit_mark, *packit_command) = line.split()
        # packit_command[0] has the cmd and other list items are the arguments
        if packit_mark == packit_comment_command_prefix and packit_command:
            return packit_command

    return []


class CommentHelpFormatter(RawTextHelpFormatter):
    """Help message formatter for git comment replies.

    Breaks lines exceeding `COMMENT_MAX_LINE_LENGTH` at comma separators
    inside the formatted help body, wraps the body in a markdown code block,
    and appends any epilog markdown outside the code block.
    """

    def __init__(
        self,
        prog: str,
        indent_increment: int = 2,
        max_help_position: int = 24,
        width: int | None = None,
        max_line_length: int = COMMENT_MAX_LINE_LENGTH,
    ) -> None:
        super().__init__(prog, indent_increment, max_help_position, width)
        self._max_line_length = max_line_length
        self._epilog: str | None = None
        self._has_sections = False

    def start_section(self, heading: str | None) -> None:
        self._has_sections = True
        super().start_section(heading)

    def add_text(self, text: str | None) -> None:
        # Store the parser epilog outside sections so markdown isn't wrapped in ```.
        if self._current_section is self._root_section and self._has_sections and text is not None:
            self._epilog = text
            return
        super().add_text(text)

    @staticmethod
    def format_comment_body(body: str, epilog: str | None = None) -> str:
        """Wrap a help body in a code block and append any markdown epilog."""
        message = f"```\n{body}\n```"
        if epilog is not None:
            message = f"{message}\n{epilog}"
        return message

    def format_help(self) -> str:
        help_text = super().format_help()
        body = break_lines_in_text(
            help_text,
            sep=",",
            max_line_length=self._max_line_length,
        )
        # ArgumentParser.add_subparsers builds subparser prog via add_usage + format_help
        # with no sections; avoid wrapping that internal prog string in code fences.
        if self._has_sections:
            return self.format_comment_body(body, self._epilog)
        return body


class _SubcommandParser(argparse.ArgumentParser):
    # Commands arrive in comments, where `-h` means nothing; without this every
    # command would list it and `/packit help <command>` could never report
    # that a command takes no sub-arguments.
    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("add_help", False)
        kwargs.setdefault("formatter_class", CommentHelpFormatter)
        super().__init__(**kwargs)


def _create_base_parser(
    prog: str | None = None,
    description: str | None = None,
    epilog: str | None = None,
) -> argparse.ArgumentParser:
    return argparse.ArgumentParser(
        prog=prog,
        description=description,
        epilog=epilog,
        formatter_class=CommentHelpFormatter,
        add_help=False,
    )


def get_subcommand_help(parser: argparse.ArgumentParser, command: str) -> str | None:
    """Return the help for one command of a comment parser, e.g. `build`.

    Aliases resolve to the command they stand for. Returns None when the parser
    has no such command, so the caller can fall back to the top-level help.
    """
    subparsers = next(
        (a for a in parser._actions if isinstance(a, argparse._SubParsersAction)),
        None,
    )
    if subparsers is None or command not in subparsers.choices:
        return None

    subparser = subparsers.choices[command]
    if not subparser._actions:
        return CommentHelpFormatter.format_comment_body(
            f"{subparser.prog} has no sub-arguments.",
            parser.epilog,
        )

    if subparser.epilog is None and parser.epilog is not None:
        original_epilog = subparser.epilog
        try:
            subparser.epilog = parser.epilog
            return subparser.format_help()
        finally:
            subparser.epilog = original_epilog

    return subparser.format_help()


def get_comment_parser(
    prog: str | None = None,
    description: str | None = None,
    epilog: str | None = None,
) -> argparse.ArgumentParser:
    parser = _create_base_parser(prog, description, epilog)
    parser.add_argument("--package", help="specific package from monorepo to run job for")

    subparsers = parser.add_subparsers(
        dest="command",
        help="commands available",
        parser_class=_SubcommandParser,
    )
    help_parser = subparsers.add_parser(
        "help",
        help="show this help message",
    )
    help_parser.add_argument(
        "command_arg",
        metavar="command",
        nargs="?",
        help="show the help message of this command",
    )

    build_parser = subparsers.add_parser(
        "copr-build",
        aliases=["build"],
        help="build package(s) in Copr",
    )
    build_parser.add_argument(
        "--commit", help="run Copr build jobs configured with the commit trigger"
    )
    build_parser.add_argument(
        "--release", help="run Copr build jobs configured with the release trigger"
    )
    subparsers.add_parser("rebuild-failed", help="re-build failed builds in Copr")
    subparsers.add_parser(
        "upstream-koji-build",
        help="build package(s) in Koji \n(the latest commit of this PR will be targeted, not HEAD)",
    )

    test_parser = subparsers.add_parser("test", help="run tests in Testing Farm")
    test_parser.add_argument(
        "targets",
        nargs="*",
        help="reference(s) to PR(s) in different repositories containing builds to test \n"
        "(expected format: <namespace>/<repo>#<pr_id>)",
    )
    test_parser.add_argument("--commit", help="run tests configured with the commit trigger")
    test_parser.add_argument("--release", help="run tests configured with the release trigger")
    test_parser.add_argument(
        "--identifier", "--id", "-i", help="identifier of job for which to run tests"
    )
    test_parser.add_argument(
        "--labels",
        type=lambda s: s.split(","),
        help="comma-separated list of labels identifying tests to run",
    )
    test_parser.add_argument("--env", action="append", help="environment variables")

    subparsers.add_parser("retest-failed", help="re-run failed tests in Testing Farm")
    subparsers.add_parser("vm-image-build", help="trigger VM image build")
    subparsers.add_parser("propose-downstream", help="trigger propose-downstream job")

    pull_from_upstream_parser = subparsers.add_parser(
        "pull-from-upstream", help="trigger pull-from-upstream job"
    )
    pull_from_upstream_parser.add_argument(
        "--resolve-bug",
        type=lambda s: s.split(","),
        help="override the referenced resolved bug set by Packit",
    )
    pull_from_upstream_parser.add_argument(
        "--with-pr-config",
        action="store_true",
        help="use the configuration file from this dist-git pull request",
    )
    pull_from_upstream_parser.add_argument(
        "--version",
        help="version to use for the pull-from-upstream job",
    )

    subparsers.add_parser(
        "koji-build",
        help="build package(s) in Koji \n(the latest commit of this PR will be targeted, not HEAD)",
    )

    koji_tag_parser = subparsers.add_parser("koji-tag", help="tag Koji build to the common sidetag")
    koji_tag_parser.add_argument("--all-branches", action="store_true", help="target all branches")

    subparsers.add_parser("create-update", help="trigger Bodhi update job")

    return parser


def get_comment_parser_fedora_ci(
    prog: str | None = None,
    description: str | None = None,
    epilog: str | None = None,
    supported_test_types: list[str] | None = None,
) -> argparse.ArgumentParser:
    parser = _create_base_parser(prog, description, epilog)

    subparsers = parser.add_subparsers(
        dest="command",
        help="commands available",
        parser_class=_SubcommandParser,
    )
    help_parser = subparsers.add_parser(
        "help",
        help="show this help message",
    )
    help_parser.add_argument(
        "command_arg",
        metavar="command",
        nargs="?",
        help="show the help message of this command",
    )

    test_parser = subparsers.add_parser("test", help="run tests in Testing Farm")
    test_parser.add_argument(
        "test_identifier",
        nargs="?",
        choices=supported_test_types,
        help="specific type of tests to run",
    )

    test_parser.add_argument(
        "--target",
        dest="check_target",
        nargs="?",
        choices=["eln", "rawhide"],
        help="target for which to trigger tests",
    )

    scratch_build_parser = subparsers.add_parser("scratch-build", help="build package in Koji")
    scratch_build_parser.add_argument(
        "--target",
        dest="check_target",
        nargs="?",
        choices=["eln", "rawhide"],
        help="target for which to trigger a scratch build in Koji",
    )

    return parser


def get_koji_task_id_and_url_from_stdout(stdout: str) -> tuple[int | None, str | None]:
    task_id, task_url = None, None

    task_id_match = search(pattern=r"Created task: (\d+)", string=stdout)
    if task_id_match:
        task_id = int(task_id_match.group(1))

    task_url_match = search(
        pattern=r"(https://.+/koji/taskinfo\?taskID=\d+)",
        string=stdout,
    )
    if task_url_match:
        task_url = task_url_match.group(0)

    return task_id, task_url


def pr_labels_match_configuration(
    pull_request: PullRequest | None,
    configured_labels_present: list[str],
    configured_labels_absent: list[str],
) -> bool:
    """
    Do the PR labels match the configuration of the labels?
    """
    if not pull_request:
        logger.debug("No PR to check the labels on.")
        return True

    logger.info(
        f"About to check whether PR labels in PR {pull_request.id} "
        f"match to the labels configuration "
        f"(label.present: {configured_labels_present}, label.absent: {configured_labels_absent})",
    )

    pr_labels = [label.name for label in pull_request.labels]
    logger.info(f"Labels on PR: {pr_labels}")

    return (
        not configured_labels_present
        or any(label in pr_labels for label in configured_labels_present)
    ) and (
        not configured_labels_absent
        or all(label not in pr_labels for label in configured_labels_absent)
    )


def get_user_agent() -> str:
    return (
        os.getenv("PACKIT_USER_AGENT") or f"packit-service/{ps_version or 'dev'} (hello@packit.dev)"
    )


def check_url(url: str) -> bool:
    """
    Verify that URL is valid.

    Args:
        url: URL to be validated

    Returns:
        True if the URL can be parsed, contains both scheme and netloc
    """

    try:
        result = urlparse(url)
        return all([result.scheme, result.netloc])
    except ValueError:
        return False


def check_content_type(content_type: str | None, url: str) -> bool:
    """
    Verify that content_type is text/plain and log failures.

    Args:
        content_type: Value of Content-Type header field
        url: URL of the checked artifact

    Returns:
        True if content type is text/plain
    """
    if not content_type:
        logger.warning("No content-type reported for artifact at %s", url)
        return False

    if "text/plain" not in content_type.lower():
        logger.warning("Artifact: %s is not of allowed text/plain type, but %s", url, content_type)
        return False

    return True


def verify_artifact(url: str) -> bool:
    """
    Verify that URL points to an text/plain artifact that can be downloaded.

    Checks Content-Type in headers using GET request.

    Args:
        url: URL of the artifact to be verified

    Returns:
        True if the artifact satisfies all requirements
    """

    if not check_url(url=url):
        logger.warning("Invalid URL for build artifact: %s", url)
        return False
    try:
        with requests.get(
            url=url,
            headers={"User-Agent": get_user_agent()},
            timeout=(10, 30),
            stream=True,
            allow_redirects=True,
        ) as response:
            if response.status_code != 200:
                logger.warning(
                    "Request for artifact: %s failed with: %s", url, response.status_code
                )
                return False
            return check_content_type(response.headers.get("Content-Type"), url)

    except requests.exceptions.RequestException as exc:
        logger.warning(
            "Verification of artifact %s failed with error: %s", url, exc, stack_info=True
        )
        return False


def download_file(url: str, path: Path):
    """
    Download a file from given url to the given path.

    Returns:
        True if the download was successful, False otherwise
    """
    # TODO: use a library to make the downloads more robust (e.g. pycurl),
    # unify with packit code:
    # https://github.com/packit/packit/blob/2e75e6ff4c0cadb55da1c8daf9315e4b0a69e4a8/packit/base_git.py#L566-L583
    try:
        with requests.get(
            url,
            headers={"User-Agent": get_user_agent()},
            # connection and read timout
            timeout=(10, 30),
            stream=True,
        ) as response:
            response.raise_for_status()
            with open(path, "wb") as f:
                for chunk in response.iter_content(chunk_size=8192):
                    f.write(chunk)
    except requests.exceptions.RequestException as e:
        msg = f"Failed to download file from {url}"
        logger.debug(f"{msg}: {e!r}")
        return False

    return True


@ttl_cache(maxsize=1, ttl=timedelta(hours=12).seconds)
def get_eln_packages():
    packages = []
    for url in (ELN_PACKAGE_LIST, ELN_EXTRAS_PACKAGE_LIST):
        with tempfile.NamedTemporaryFile() as tmp:
            if download_file(url, tmp.name):
                packages.extend(Path(tmp.name).read_text().splitlines())
    return packages


def get_default_tf_mapping(internal: bool = False) -> dict[str, str]:
    mapping = DEFAULT_MAPPING_INTERNAL_TF if internal else DEFAULT_MAPPING_TF
    # map branched minor versions of EL 10+ to corresponding composes;
    # dynamic entries are appended after the static entries, preserving the
    # preference for a static target when both map to the same compose
    for alias in aliases.expand_aliases("epel-all"):
        if not isinstance(alias, Distro) or "." not in alias.branch:
            continue
        version = alias.namever.split("-")[1]
        majorver = version.split(".")[0]
        [target] = aliases.get_build_targets(alias.branch)
        mapping[target.rsplit("-", 1)[0]] = (
            f"rhel-{version}-nightly" if internal else f"centos-stream-{majorver}"
        )
    return mapping


def break_lines_in_text(text: str, sep: str, max_line_length: int):
    """
    Break lines inside text into multiple lines based on specified maximum
    line length. Lines are broken at positions where selected separator
    instances are located.

    Args:
        text: Text in which to break lines.
        sep: Separator at which to break lines.
        max_line_length: Maximum lenght of a singular line inside text.

    Returns:
        Text containing lines broken at separators if needed to shorten
        affected lines.
    """
    split_text = []

    for line in text.splitlines():
        if len(line) > max_line_length:
            leading_spaces_amount = sum(1 for _ in itertools.takewhile(str.isspace, line))
            leading_spaces = " " * leading_spaces_amount

            line = line.lstrip()
            parts = line.split(sep)

            new_lines = []
            new_line = parts[0]

            max_line_length_without_whitespaces = max_line_length - leading_spaces_amount

            for part in parts[1:]:
                if (len(new_line) + len(part)) < max_line_length_without_whitespaces:
                    new_line = sep.join([new_line, part])

                else:
                    new_lines.append(new_line + sep)
                    new_line = part

            new_lines.append(new_line)
            formatted_new_lines = [leading_spaces + line + "\n" for line in new_lines]
            line = "".join(formatted_new_lines)

        split_text.append(line)

    return "\n".join(split_text)


def get_check_name_prefix(service_config: ServiceConfig) -> str:
    """Return the prefix for check names based on deployment environment."""
    return "Packit-stg" if service_config.deployment == Deployment.stg else "Packit"
