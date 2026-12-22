# Copyright Contributors to the Packit project.
# SPDX-License-Identifier: MIT

import logging
import re

from packit.config.aliases import get_branches
from packit.utils import commands

from packit_service import utils
from packit_service.constants import MSG_GET_IN_TOUCH
from packit_service.events import (
    anitya,
    forgejo,
    github,
    gitlab,
    koji,
    pagure,
)
from packit_service.fedora_ci_config import FedoraCIConfig
from packit_service.utils import (
    get_packit_commands_from_comment,
    pr_labels_match_configuration,
)
from packit_service.worker.checker.abstract import ActorChecker, Checker
from packit_service.worker.checker.helper import DistgitAccountsChecker
from packit_service.worker.handlers.mixin import GetProjectToSyncMixin
from packit_service.worker.mixin import (
    GetDistGitPullRequestMixin,
)
from packit_service.worker.reporting import report_in_issue_repository

logger = logging.getLogger(__name__)


class LabelsOnDistgitPR(Checker, GetDistGitPullRequestMixin):
    """Verifies that state of labels on the PR matches the configuration.

    The check passes also if the event is not a `pagure.push.Commit` / `forgejo.push.Commit`,
    or if labels are not defined in the configuration."""

    def pre_check(self) -> bool:
        # TODO: remove Pagure-related code after the dist-git migration
        if self.data.event_type not in (
            forgejo.push.Commit.event_type(),
            pagure.push.Commit.event_type(),
        ) or not (self.job_config.require.label.present or self.job_config.require.label.absent):
            return True

        return pr_labels_match_configuration(
            self.pull_request,
            self.job_config.require.label.present,
            self.job_config.require.label.absent,
        )


class PermissionOnDistgit(Checker, GetDistGitPullRequestMixin):
    """Verifies that author of given event has permissions for the workflow.

    If the check fails for a `forgejo.pr.Comment` or `pagure.pr.Comment` event,
    a notification is posted in the same thread."""

    def pre_check(self) -> bool:
        # TODO: remove Pagure-related code after the dist-git migration
        if self.data.event_type in (
            forgejo.push.Commit.event_type(),
            pagure.push.Commit.event_type(),
            koji.tag.Build.event_type(),
        ) and self.data.git_ref not in (
            configured_branches := get_branches(
                *self.job_config.dist_git_branches,
                default="main",
                with_aliases=True,
            )
        ):
            logger.info(
                f"Skipping build on '{self.data.git_ref}'. "
                f"Koji build configured only for '{configured_branches}'.",
            )
            return False

        # TODO: remove Pagure-related code after the dist-git migration
        if self.data.event_type in (
            forgejo.push.Commit.event_type(),
            pagure.push.Commit.event_type(),
        ):
            if self.pull_request:
                pr_author = self.get_pr_author()
                logger.debug(f"PR author: {pr_author}")
                if not DistgitAccountsChecker(
                    self.project,
                    accounts_list=self.job_config.allowed_pr_authors,
                    account_to_check=pr_author,
                ).check_allowed_accounts():
                    logger.info(
                        f"Push event {self.data.identifier} with corresponding PR created by"
                        f" {pr_author} that is not allowed in project "
                        f"configuration: {self.job_config.allowed_pr_authors}.",
                    )
                    return False
            else:
                logger.debug(
                    "Not able to get the pull request, we are handling direct push.",
                )
                committer = self.data.event_dict["committer"]
                logger.debug(f"Committer: {committer}")
                if not DistgitAccountsChecker(
                    self.project,
                    accounts_list=self.job_config.allowed_committers,
                    account_to_check=committer,
                ).check_allowed_accounts():
                    logger.info(
                        f"Push event {self.data.identifier} done by "
                        f"{committer} that is not allowed in project "
                        f"configuration: {self.job_config.allowed_committers}.",
                    )
                    return False

        # TODO: remove Pagure-related code after the dist-git migration
        elif self.data.event_type in (
            forgejo.pr.Comment.event_type(),
            pagure.pr.Comment.event_type(),
        ):
            comment = self.data.event_dict.get("comment", "")
            commands = get_packit_commands_from_comment(
                comment,
                self.service_config.comment_command_prefix,
            )
            command = commands[0] if commands else ""
            commenter = self.data.actor
            logger.debug(
                f"{'Tagging' if command == 'koji-tag' else 'Triggering'} "
                f"downstream koji build through comment by: {commenter}",
            )
            if not self.is_packager(commenter):
                msg = (
                    f"koji-build {'tagging' if command == 'koji-tag' else 'retriggering'} "
                    f"through comment on PR identifier {self.data.pr_id} "
                    f"and project {self.data.project_url} "
                    f"done by {commenter} who is not a packager."
                )
                logger.info(msg)
                report_in_issue_repository(
                    issue_repository=self.job_config.issue_repository,
                    service_config=self.service_config,
                    title=(
                        f"{'Tagging' if command == 'koji-tag' else 'Re-triggering'} "
                        "downstream koji build through comment in dist-git PR failed"
                    ),
                    message=msg + MSG_GET_IN_TOUCH,
                    comment_to_existing=msg,
                )
                return False

        return True


class PermissionOnDistgitForFedoraCI(Checker, GetDistGitPullRequestMixin):
    """Verifies if user posting a comment with command is a packager."""

    def pre_check(self) -> bool:
        if self.data.event_type in (pagure.pr.Comment.event_type(),):
            comment = self.data.event_dict.get("comment", "")
            commands = get_packit_commands_from_comment(
                comment,
                self.service_config.comment_command_prefix,
            )
            command = commands[0] if commands else ""
            commenter = self.data.actor
            logger.debug(f'Triggering CI through "{command}" comment by: {commenter}')
            if not self.is_packager(commenter):
                msg = (
                    "CI retriggering "
                    f"through comment on PR identifier {self.data.pr_id} "
                    f"and project {self.data.project_url} "
                    f"done by {commenter} who is not a packager."
                )
                logger.info(msg)
                self.pull_request.comment(
                    f"{commenter} is not a packager, retriggering is not allowed."
                )
                return False

        return True


class IsProjectEnabledForELN(Checker):
    """Verify that the project has not opted out of ELN builds and tests"""

    def pre_check(self) -> bool:
        return FedoraCIConfig.get_config().is_eln_enabled(self.project.get_web_url())


class PackageNeedsELNBuildFromRawhide(Checker, GetDistGitPullRequestMixin):
    def pre_check(self) -> bool:
        if (
            self.pull_request.target_branch == "rawhide"
            and self.project.repo in utils.get_eln_packages()
        ):
            repo_url = self.project.get_git_urls().get("git")
            return not commands.run_command(
                ["git", "ls-remote", repo_url, "eln"], output=True
            ).stdout.strip()

        return False


class IsProjectInRpmsNamespace(Checker):
    def pre_check(self) -> bool:
        return self.project.namespace == "rpms"


class IsProjectInTestsNamespace(Checker):
    def pre_check(self) -> bool:
        return self.project.namespace == "tests"


class HasIssueCommenterRetriggeringPermissions(ActorChecker):
    """To be able to retrigger a koji-build the issue commenter should
    have write permission on the project.
    """

    def _pre_check(self) -> bool:
        if self.data.event_type in (
            github.issue.Comment.event_type(),
            gitlab.issue.Comment.event_type(),
        ):
            logger.debug(
                f"Re-triggering downstream koji-build through comment in "
                f"repo {self.project.repo} and issue {self.data.issue_id} "
                f"by {self.actor}.",
            )
            if not self.project.has_write_access(user=self.actor):
                msg = (
                    f"Re-triggering downstream koji-build through comment in "
                    f"repo **{self.project_url}** and issue **{self.data.issue_id}** "
                    f"is not allowed for the user *{self.actor}* "
                    f"which has not write permissions on the project."
                )
                logger.info(msg)
                issue = self.project.get_issue(self.data.issue_id)
                report_in_issue_repository(
                    issue_repository=self.job_config.issue_repository,
                    service_config=self.service_config,
                    title=issue.title,
                    message=msg + MSG_GET_IN_TOUCH,
                    comment_to_existing=msg,
                )

                return False

            return True

        return True


class IsProjectOk(Checker, GetProjectToSyncMixin):
    def pre_check(self) -> bool:
        return self.project_to_sync is not None


class TaggedBuildIsNotABuildOfSelf(Checker):
    """
    Make sure to skip the build if the event that triggered it is a reaction
    to an already completed Koji build of the same package that was tagged
    into a sidetag, to avoid doing the same build over and over again.
    """

    def pre_check(self) -> bool:
        if self.data.event_type in (koji.tag.Build.event_type(),) and (
            self.data.event_dict.get("package_name") == self.job_config.downstream_package_name
        ):
            logger.info("Skipping build triggered by tagging a build of self.")
            return False
        return True


class ValidInformationForPullFromUpstream(Checker, GetDistGitPullRequestMixin):
    """
    Check that package config (with upstream_project_url set) is present
    and that we were able to parse repo namespace, name and the tag name.
    Report in issue repository if not.
    """

    def pre_check(self) -> bool:
        valid = True
        msg_to_report = None
        issue_title = (
            f"Pull from upstream could not be run for update {self.data.event_dict.get('versions')}"
        )

        if self.package_config.upstream_project_url and not (
            self.data.event_dict.get("repo_name") and self.data.event_dict.get("repo_namespace")
        ):
            msg_to_report = (
                "We were not able to parse repo name or repo namespace from the "
                f"upstream_project_url '{self.package_config.upstream_project_url}' "
                f"defined in the config."
            )
            valid = False

        if self.package_config.upstream_project_url and (
            self.data.event_type in (anitya.NewHotness.event_type(),) and not self.data.tag_names
        ):
            msg_to_report = "We were not able to get the upstream tag name(s)."
            valid = False

        # TODO: remove Pagure-related code after the dist-git migration
        if self.data.event_type in (
            forgejo.pr.Comment.event_type(),
            pagure.pr.Comment.event_type(),
        ):
            commenter = self.data.actor
            logger.debug(
                f"Triggering pull-from-upstream through comment by: {commenter}",
            )
            if not self.is_packager(commenter):
                msg_to_report = (
                    f"pull-from-upstream retriggering through comment "
                    f"on PR identifier {self.data.pr_id} "
                    f"and project {self.data.project_url} "
                    f"done by {commenter} who is not a packager."
                )
                issue_title = "Re-triggering pull-from-upstream "
                "through a comment in dist-git PR failed"
                valid = False

        if msg_to_report:
            logger.debug(msg_to_report)
            report_in_issue_repository(
                issue_repository=self.job_config.issue_repository,
                service_config=self.service_config,
                title=issue_title,
                message=msg_to_report,
                comment_to_existing=msg_to_report,
            )

        return valid


class IsUpstreamTagMatchingConfig(Checker):
    """Verifies that the tag is either among configured included tags,
    or not among configured excluded tags.

    If the tag in event is `None`, for example in case of pull-from-upstream
    retriggering, the check passes.
    """

    def pre_check(self) -> bool:
        tag = self.data.tag_name

        # if the tag in event is None (pull-from-upstream retriggering), we will filter
        # only matching tags in the handler directly
        if not tag:
            return True

        if upstream_tag_include := self.job_config.upstream_tag_include:
            matching_include_regex = re.match(upstream_tag_include, tag)
            if not matching_include_regex:
                logger.info(
                    f"Tag {tag} doesn't match the upstream_tag_include {upstream_tag_include} "
                    f"from the config. Skipping the syncing.",
                )
                return False

        if upstream_tag_exclude := self.job_config.upstream_tag_exclude:
            matching_exclude_regex = re.match(upstream_tag_exclude, tag)
            if matching_exclude_regex:
                logger.info(
                    f"Tag {tag} matches the upstream_tag_exclude {upstream_tag_exclude} "
                    f"from the config. Skipping the syncing.",
                )
                return False

        return True
