# Copyright Contributors to the Packit project.
# SPDX-License-Identifier: MIT

import logging
import re
import time
from abc import abstractmethod
from pathlib import Path
from typing import Optional, Protocol, Union

from cachetools import TTLCache
from fasjson_client import Client
from fasjson_client.errors import APIError
from ogr.abstract import GitProject, Issue, PullRequest
from packit.api import PackitAPI
from packit.local_project import CALCULATE, LocalProject, LocalProjectBuilder
from packit.utils.repo import RepositoryCache

from packit_service.config import ServiceConfig
from packit_service.constants import (
    FASJSON_URL,
    SANDCASTLE_DG_REPO_DIR,
    SANDCASTLE_LOCAL_PROJECT_DIR,
)
from packit_service.events.event_data import EventData
from packit_service.utils import get_packit_commands_from_comment
from packit_service.worker.helpers.job_helper import BaseJobHelper
from packit_service.worker.reporting import BaseCommitStatus

logger = logging.getLogger(__name__)

# Cache for positive is_packager() lookups so that known packagers
# remain authorized during brief FASJSON outages.
# Keys are FAS usernames, values are True (only positive results cached
# to avoid locking out legitimate packagers due to transient data issues).
# Revocations of packager status are extremely rare, so a long TTL is fine.
_PACKAGER_CACHE: TTLCache = TTLCache(maxsize=256, ttl=8 * 60 * 60)

# Retry configuration for transient FASJSON API errors
_FASJSON_RETRY_COUNT = 3
_FASJSON_RETRY_BACKOFF = 2  # seconds, doubled on each retry


class Config(Protocol):
    data: EventData

    @property
    @abstractmethod
    def project(self) -> Optional[GitProject]: ...

    @property
    @abstractmethod
    def service_config(self) -> Optional[ServiceConfig]: ...

    @property
    @abstractmethod
    def project_url(self) -> str: ...


class ConfigFromEventMixin(Config):
    _project: Optional[GitProject] = None
    _service_config: Optional[ServiceConfig] = None
    data: EventData

    @property
    def service_config(self) -> ServiceConfig:
        if not self._service_config:
            self._service_config = ServiceConfig.get_service_config()
        return self._service_config

    @property
    def project(self) -> Optional[GitProject]:
        if not self._project and self.data.project_url:
            self._project = self.service_config.get_project(url=self.data.project_url)
        return self._project

    @property
    def project_url(self) -> str:
        return self.data.project_url


class ConfigFromUrlMixin(Config):
    _project: Optional[GitProject] = None
    _service_config: Optional[ServiceConfig] = None
    _project_required: bool = True
    _project_url: str
    data: EventData

    @property
    def service_config(self) -> ServiceConfig:
        if not self._service_config:
            self._service_config = ServiceConfig.get_service_config()
        return self._service_config

    @property
    def project(self) -> Optional[GitProject]:
        if not self._project and self.project_url:
            self._project = self.service_config.get_project(
                url=self.project_url,
                required=self._project_required,
            )
        return self._project

    @property
    def project_url(self) -> str:
        return self._project_url


class ConfigFromDistGitUrlMixin(Config):
    _project: Optional[GitProject] = None
    _service_config: Optional[ServiceConfig] = None
    _project_url: str
    data: EventData

    @property
    def service_config(self) -> ServiceConfig:
        if not self._service_config:
            self._service_config = ServiceConfig.get_service_config()
        return self._service_config

    @property
    def project(self) -> Optional[GitProject]:
        if not self._project and self.data.event_dict["dist_git_project_url"]:
            self._project = self.service_config.get_project(url=self.project_url)
        return self._project

    @property
    def project_url(self) -> str:
        return self.data.event_dict["dist_git_project_url"]


class PackitAPIProtocol(Config):
    local_project: Optional[LocalProject] = None

    @property
    @abstractmethod
    def packit_api(self) -> PackitAPI: ...

    @abstractmethod
    def clean_api(self) -> None: ...


class PackitAPIWithDownstreamProtocol(PackitAPIProtocol):
    _packit_api: Optional[PackitAPI] = None

    @abstractmethod
    def is_packager(self, user) -> bool:
        """Check that the given FAS user
        is a packager

        Args:
            user (str) FAS user account name
        Returns:
            true if a packager false otherwise
        """
        ...


class PackitAPIWithDownstreamMixin(PackitAPIWithDownstreamProtocol):
    _packit_api: Optional[PackitAPI] = None

    @property
    def packit_api(self):
        if not self._packit_api:
            self._packit_api = PackitAPI(
                self.service_config,
                self.job_config,
                downstream_local_project=self.local_project,
            )
        return self._packit_api

    def is_packager(self, user):
        """Check whether a FAS user is a packager.

        Uses a TTL cache for successful lookups and retries transient
        FASJSON errors (5xx) with exponential backoff so that brief API
        outages do not silently deny legitimate packagers.

        Args:
            user: FAS username to check.

        Returns:
            True if the user belongs to the ``packager`` group,
            False otherwise.
        """
        cached = _PACKAGER_CACHE.get(user)
        if cached is not None:
            logger.debug(f"Using cached packager status for user {user}.")
            return cached

        self.packit_api.init_kerberos_ticket()
        client = Client(FASJSON_URL)

        try:
            groups = self._fetch_user_groups_with_retries(client, user)
        except APIError as exc:
            logger.warning(
                f"Unable to get groups for user {user} (code={exc.code}): {exc}",
            )
            return False

        is_member = "packager" in [group["groupname"] for group in groups.result]
        if is_member:
            _PACKAGER_CACHE[user] = True
        return is_member

    @staticmethod
    def _fetch_user_groups_with_retries(client: Client, user: str):
        """Attempt to fetch user groups from FASJSON with retries.

        Returns the API response on success.  Raises the last
        ``APIError`` after all retries have been exhausted (or
        immediately for non-transient errors).
        """
        last_error: Optional[APIError] = None
        for attempt in range(_FASJSON_RETRY_COUNT):
            try:
                return client.list_user_groups(username=user)
            except APIError as exc:  # noqa: PERF203
                last_error = exc
                # Retry only on server-side / transient errors (5xx)
                if isinstance(exc.code, int) and exc.code >= 500:
                    delay = _FASJSON_RETRY_BACKOFF * (2**attempt)
                    logger.debug(
                        f"Transient FASJSON error for user {user} "
                        f"(attempt {attempt + 1}/{_FASJSON_RETRY_COUNT}, "
                        f"code={exc.code}): {exc}. "
                        f"Retrying in {delay}s.",
                    )
                    time.sleep(delay)
                    continue
                # Non-transient error (e.g. 404 user not found) —
                # do not retry, raise immediately.
                logger.debug(
                    f"FASJSON API error for user {user} (code={exc.code}): {exc}",
                )
                raise

        raise last_error

    def clean_api(self) -> None:
        """TODO: probably we should clean something even here
        but for now let it do the same as before the refactoring
        """


class PackitAPIWithUpstreamMixin(PackitAPIProtocol):
    _packit_api: Optional[PackitAPI] = None

    @property
    def packit_api(self):
        if not self._packit_api:
            self._packit_api = PackitAPI(
                self.service_config,
                self.job_config,
                upstream_local_project=self.local_project,
                dist_git_clone_path=Path(self.service_config.command_handler_work_dir)
                / SANDCASTLE_DG_REPO_DIR,
                non_git_upstream=self.non_git_upstream,
                # the full config is needed to tell which downstream jobs
                # will run automatically after the created PR is merged
                full_package_config=self.package_config,
            )
        return self._packit_api

    @property
    def non_git_upstream(self):
        return self.check_for_non_git_upstreams and self.job_config.upstream_project_url is None

    def clean_api(self) -> None:
        if self._packit_api:
            self._packit_api.clean()


class GetSyncReleaseTagMixin(PackitAPIWithUpstreamMixin):
    _tags: Optional[list[str]] = None

    def get_version_from_comment(self) -> Optional[str]:
        """
        Extract the --version argument from the PR comment if present.
        The format in the comment should be:
        /packit pull-from-upstream --version 1.2.3
        """
        comment = self.data.event_dict.get("comment")
        if not comment:
            return None

        commands = get_packit_commands_from_comment(
            comment,
            self.service_config.comment_command_prefix,
        )
        args = commands[1:] if len(commands) > 1 else []
        version_keyword = "--version"
        if version_keyword not in args:
            return None

        idx = args.index(version_keyword)
        return args[idx + 1] if idx < len(args) - 1 else None

    @property
    def tags(self) -> list[str]:
        self._tags = self.data.tag_names
        if not self._tags:
            if self.data.tag_name:
                self._tags = [self.data.tag_name]
            elif not self.non_git_upstream:
                # there is no tag information when retriggering pull-from-upstream
                # from dist-git PR, use the version from the comment if provided,
                # otherwise fall back to the last tag
                tag = self.get_version_from_comment() or self.packit_api.up.get_last_tag()
                self._tags = [tag] if tag else []
            else:
                self._tags = []
        return self._tags


class LocalProjectMixin(Config):
    _local_project: Optional[LocalProject] = None

    @property
    def local_project(self) -> LocalProject:
        if not self._local_project:
            builder = LocalProjectBuilder(
                cache=(
                    RepositoryCache(
                        cache_path=self.service_config.repository_cache,
                        add_new=self.service_config.add_repositories_to_repository_cache,
                    )
                    if self.service_config.repository_cache
                    else None
                ),
            )
            working_dir = Path(
                Path(self.service_config.command_handler_work_dir) / SANDCASTLE_LOCAL_PROJECT_DIR,
            )
            kwargs = {
                "repo_name": CALCULATE,
                "full_name": CALCULATE,
                "namespace": CALCULATE,
                "working_dir": working_dir,
                "git_repo": CALCULATE,
            }

            if self.project:
                kwargs["git_project"] = self.project
            else:
                kwargs["git_url"] = self.project_url

            self._local_project = builder.build(**kwargs)

        return self._local_project


class GetDistGitPullRequest(Protocol):
    @property
    @abstractmethod
    def pull_request(self) -> PullRequest: ...

    @abstractmethod
    def get_pr_author(self) -> Optional[str]: ...


class GetDistGitPullRequestMixin(GetDistGitPullRequest):
    _pull_request: Optional[PullRequest] = None

    @property
    def pull_request(self):
        if not self._pull_request and self.data.pr_id is not None:
            logger.debug(
                f"Getting pull request #{self.data.pr_id}"
                f"for repo {self.project.namespace}/{self.project.repo}",
            )
            self._pull_request = self.project.get_pr(self.data.pr_id)
        return self._pull_request

    def get_pr_author(self):
        """Get the login of the author of the PR (if there is any corresponding PR)."""
        return self.pull_request.author if self.pull_request else None


class GetIssue(Protocol):
    @property
    @abstractmethod
    def issue(self) -> Issue: ...


class GetIssueMixin(GetIssue, ConfigFromEventMixin):
    _issue: Optional[Issue] = None

    @property
    def issue(self):
        if not self._issue:
            self._issue = self.project.get_issue(self.data.issue_id)
        return self._issue


class GetPullRequest(Protocol):
    @property
    @abstractmethod
    def pr(self) -> PullRequest: ...


class GetPullRequestMixin(GetPullRequest, ConfigFromEventMixin):
    _pr: Optional[PullRequest] = None

    @property
    def pr(self) -> PullRequest:
        if not self._pr:
            self._pr = self.project.get_pr(self.data.pr_id)
        return self._pr


class GetBranches(Protocol):
    @property
    @abstractmethod
    def branches(self) -> list[str]: ...


class GetBranchesFromIssueMixin(Config, GetBranches):
    @property
    def branches(self) -> list[str]:
        """Get branches names from an issue comment like the following:

        ```
        Packit failed on creating pull-requests in dist-git
            (https://src.fedoraproject.org/rpms/python-teamcity-messages):

        | dist-git branch | error |
        | --------------- | ----- |
        | `f37` | `` |


        You can retrigger the update by adding a comment
            (`/packit propose-downstream`) into this issue.
        ```
        """
        branches = set()
        branch_regex = re.compile(r"\s*\| `(\S+)` \|")
        issue = self.data.project.get_issue(self.data.issue_id)
        for line in issue.description.splitlines():
            if m := branch_regex.match(line):
                branches.add(m[1])
        for comment in issue.get_comments():
            for line in comment.body.splitlines():
                if m := branch_regex.match(line):
                    branches.add(m[1])
        return list(branches)


class GetReporter(Protocol):
    @abstractmethod
    def report(
        self,
        state: BaseCommitStatus,
        description: str,
        url: str = "",
        check_names: Union[str, list, None] = None,
        markdown_content: Optional[str] = None,
    ) -> None: ...


class GetReporterFromJobHelperMixin(Config):
    _job_helper: BaseJobHelper = None

    @property
    def job_helper(self):
        if not self._job_helper:
            self._job_helper = BaseJobHelper(
                self.service_config,
                self.package_config,
                self.project,
                self.data,
                self.data.db_project_event,
                self.job_config,
                None,
            )
        return self._job_helper

    def report(
        self,
        state: BaseCommitStatus,
        description: str,
        url: str = "",
        check_names: Union[str, list, None] = None,
        markdown_content: Optional[str] = None,
    ) -> None:
        self.job_helper._report(state, description, url, check_names, markdown_content)
