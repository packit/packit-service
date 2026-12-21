# Copyright Contributors to the Packit project.
# SPDX-License-Identifier: MIT

import logging
from collections.abc import Iterable
from typing import Callable, Optional

from ogr.abstract import GitProject, PullRequest
from packit.config import JobConfig

logger = logging.getLogger(__name__)


class CoprProjectConfigResolver:
    """
    Resolve the Copr project (owner/name) where the builds are done.

    The configuration of a pull request comes from the PR head, which is
    controlled by the PR author. If the author does not have write access
    to the target repository, the PR code is untrusted and it is always built
    in the default (per-PR) Packit Copr project, even if a custom Copr project
    is configured.

    Why not fall back to the Copr project configured in the target branch?
    Only the Copr project *settings* would then be trusted, but the untrusted
    PR code would still be built and published into the shared custom
    project, which users consume (e.g. via `dnf copr enable`). That is
    a supply-chain risk on its own: anyone opening a PR could publish
    packages there. The per-PR project is isolated: it contains only
    the builds of that PR and nobody relies on it, so the settings from
    the PR head (additional repos, ...) can't harm anybody else either.

    For other events (push, release, ...), and for PRs from authors
    with write access, the configured Copr project is used.
    """

    def __init__(
        self,
        project: GitProject,
        pr_id: Optional[int],
        get_pull_request: Callable[[], PullRequest],
        job_build: Optional[JobConfig],
        jobs_tests: list[JobConfig],
        get_default_owner: Callable[[], Optional[str]],
        get_default_project: Callable[[], Optional[str]],
        admins: Iterable[str] = (),
    ):
        """
        Args:
            project: Target project of the event.
            pr_id: ID of the pull request, None for non-PR events.
            get_pull_request: Returns the pull request object (called lazily,
                only when the trust needs to be checked).
            job_build: Build job from the event config (PR head).
            jobs_tests: Test jobs from the event config (PR head).
            get_default_owner: Returns the Copr owner used when none is configured
                (called lazily).
            get_default_project: Returns the Copr project used when none is configured
                (called lazily).
            admins: Packit admins, their PR configs are trusted.
        """
        self.project = project
        self.pr_id = pr_id
        self._get_pull_request = get_pull_request
        self.job_build = job_build
        self.jobs_tests = jobs_tests
        self._get_default_owner = get_default_owner
        self._get_default_project = get_default_project
        self.admins = set(admins)

        # lazy properties
        self._is_pr_config_trusted: Optional[bool] = None
        self._forces_default_project: Optional[bool] = None

    @property
    def pull_request(self) -> PullRequest:
        return self._get_pull_request()

    @property
    def default_owner(self) -> Optional[str]:
        return self._get_default_owner()

    @property
    def default_project(self) -> Optional[str]:
        return self._get_default_project()

    @property
    def configured_owner(self) -> Optional[str]:
        """
        Copr owner from the event config (first build or test job defining it).
        """
        for job in (self.job_build, *self.jobs_tests):
            if job and job.owner:
                return job.owner
        return None

    @property
    def configured_project(self) -> Optional[str]:
        """
        Copr project from the event config (first build or test job defining it).
        """
        for job in (self.job_build, *self.jobs_tests):
            if job and job.project:
                return job.project
        return None

    @property
    def is_pr_config_trusted(self) -> bool:
        """
        Whether the package config of the event can be trusted to choose
        the Copr project.

        The configuration of a pull request is trusted only if the PR author
        has write access to the target repository (or is a Packit admin).
        """
        if self._is_pr_config_trusted is None:
            if not self.pr_id:
                # Not a pull request (e.g. branch push, release, commit or issue
                # comment): the config is loaded from a ref of the target repository
                # itself (pushed branch, release tag, commented commit), so its content
                # was written by someone with write access, no matter who triggered
                # the event. (Who can trigger it is checked by the allowlist.)
                self._is_pr_config_trusted = True
            else:
                author = self.pull_request.author
                self._is_pr_config_trusted = author in self.admins or self.project.can_merge_pr(
                    author
                )
                logger.debug(
                    f"Package config of PR #{self.pr_id} by {author} "
                    f"trusted: {self._is_pr_config_trusted}",
                )
        return self._is_pr_config_trusted

    @property
    def forces_default_project(self) -> bool:
        """
        Whether the configured custom Copr project is ignored and the default
        (per-PR) Packit Copr project is used because the PR is untrusted.
        """
        if self._forces_default_project is None:
            self._forces_default_project = self._check_forces_default_project()
        return self._forces_default_project

    def _check_forces_default_project(self) -> bool:
        if not self.pr_id:
            # Not a pull request: the config was loaded from a ref of the target
            # repository itself (see is_pr_config_trusted), so the configured
            # Copr project is used as it is.
            return False

        # Any explicitly configured owner/project counts as asking for a custom
        # Copr project (even if it happens to match the default one).
        # Check this first to not call the forge API when not needed.
        if not (self.configured_owner or self.configured_project):
            return False

        if self.is_pr_config_trusted:
            return False

        logger.info(
            f"PR #{self.pr_id} asks for a custom Copr project, but its author "
            f"does not have write access, using the default Copr project.",
        )
        return True

    @property
    def owner(self) -> Optional[str]:
        if self.forces_default_project:
            return self.default_owner
        return self.configured_owner or self.default_owner

    @property
    def project_name(self) -> Optional[str]:
        if self.forces_default_project:
            return self.default_project
        return self.configured_project or self.default_project

    @property
    def ignored_config(self) -> dict[str, tuple]:
        """
        Copr project configuration from the PR head which is not used
        because the PR is untrusted.

        Returns:
            Dictionary of field name -> (value from the PR, used value).
        """
        if not self.forces_default_project:
            return {}

        ignored = {}
        for field, configured_value, used_value in (
            ("owner", self.configured_owner, self.default_owner),
            ("project", self.configured_project, self.default_project),
        ):
            if configured_value and configured_value != used_value:
                ignored[field] = (configured_value, used_value)
        return ignored
