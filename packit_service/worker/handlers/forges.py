# Copyright Contributors to the Packit project.
# SPDX-License-Identifier: MIT

"""
This file defines classes for job handlers specific for Github hooks
TODO: The build and test handlers are independent and should be moved away.
"""

import logging
from abc import ABC, abstractmethod
from typing import Any, Optional

from ogr.services.forgejo import ForgejoProject
from ogr.services.pagure import PagureProject
from packit.api import PackitAPI
from packit.config import (
    Deployment,
    JobConfig,
)
from packit.config.package_config import PackageConfig

from packit_service.constants import (
    COMMENT_MAX_LINE_LENGTH,
    CONTACTS_URL,
    DOCS_APPROVAL_URL,
    DOCS_URL,
    DOCS_URL_FEDORA_CI,
    HELP_COMMENT_DESCRIPTION,
    HELP_COMMENT_EPILOG,
    HELP_COMMENT_NOTE,
    HELP_COMMENT_PROG,
    HELP_COMMENT_PROG_FEDORA_CI,
    HELP_COMMENT_PROG_FEDORA_CI_STG,
    HELP_COMMENT_PROG_STG,
    HELP_NOTE,
    HELP_NOTE_FEDORA_CI,
    NOTIFICATION_REPO,
)
from packit_service.events import (
    forgejo,
    github,
    gitlab,
    pagure,
)
from packit_service.models import (
    AllowlistModel,
    AllowlistStatus,
    GithubInstallationModel,
)
from packit_service.utils import (
    break_lines_in_text,
    get_comment_parser,
    get_comment_parser_fedora_ci,
    get_packit_commands_from_comment,
    get_subcommand_help,
)
from packit_service.worker.allowlist import Allowlist
from packit_service.worker.checker.abstract import Checker
from packit_service.worker.checker.forges import IsIssueInNotificationRepoChecker
from packit_service.worker.handlers.abstract import (
    JobHandler,
    TaskName,
    reacts_to,
)
from packit_service.worker.helpers.testing_farm import DownstreamTestingFarmJobHelper
from packit_service.worker.mixin import (
    ConfigFromEventMixin,
    GetIssueMixin,
    GetPullRequestMixin,
    PackitAPIWithDownstreamMixin,
)
from packit_service.worker.reporting import create_issue_if_needed
from packit_service.worker.result import TaskResults

logger = logging.getLogger(__name__)


@reacts_to(event=github.installation.Installation)
class GithubAppInstallationHandler(
    JobHandler,
    ConfigFromEventMixin,
    PackitAPIWithDownstreamMixin,
):
    task_name = TaskName.installation

    # https://developer.github.com/v3/activity/events/types/#events-api-payload-28

    def __init__(
        self,
        package_config: PackageConfig,
        job_config: JobConfig,
        event: dict,
    ):
        super().__init__(
            package_config=package_config,
            job_config=job_config,
            event=event,
        )

        self.installation_event = github.installation.Installation.from_event_dict(event)
        self.account_type = self.installation_event.account_type
        self.account_login = self.installation_event.account_login
        self.sender_login = self.installation_event.sender_login
        self._project = self.service_config.get_project(url=NOTIFICATION_REPO)

    def _run(self) -> TaskResults:
        """
        Discover information about organization/user which wants to install packit on his repository
        Try to allowlist automatically if mapping from github username to FAS account can prove a
        match.

        Returns:
            Result of the run task.
        """
        previous_installation = GithubInstallationModel.get_by_account_login(
            self.installation_event.account_login,
        )
        previous_sender_login = (
            previous_installation.sender_login if previous_installation else None
        )

        GithubInstallationModel.create_or_update(event=self.installation_event)
        # try to add user to allowlist
        allowlist = Allowlist(self.service_config)
        namespace = f"github.com/{self.account_login}"
        # if the namespace was not on our allowlist (in any state) or
        # the app was reinstalled by someone else than previously
        # and the namespace was not approved, create an issue in notifications repo
        existing_allowlist_entry = AllowlistModel.get_namespace(namespace)
        if not existing_allowlist_entry or (
            previous_installation is not None
            and not allowlist.is_namespace_or_parent_approved(namespace)
            and previous_sender_login != self.sender_login
        ):
            if allowlist.is_github_username_from_fas_account_matching(
                fas_account=self.sender_login,
                sender_login=self.sender_login,
            ):
                AllowlistModel.add_namespace(
                    namespace,
                    AllowlistStatus.approved_automatically.value,
                    self.sender_login,
                )
                msg = f"Account {self.account_login} approved automatically."
                logger.debug(msg)
                return TaskResults(success=True, details={"msg": msg})

            # Create an issue in our repository, so we are notified when someone install the app
            create_issue_if_needed(
                project=self.project,
                title=f"{self.account_type} {self.account_login} needs to be approved.",
                message=(
                    f"Hi @{self.sender_login}, we need to approve you in "
                    f"order to start using Packit-as-a-Service"
                    f"{'-stg' if self.service_config.deployment == Deployment.stg else ''}. "
                    "We are now onboarding Fedora contributors who have a valid "
                    "[Fedora Account System](https://fedoraproject.org/wiki/Account_System) "
                    "account. \n\nHowever, your GitHub username does not match the FAS account "
                    "username or you currently don't have the `GitHub Username` field set in your "
                    "FAS account or your profile is private. "
                    "Please, set the `GitHub Username`"
                    " field in the settings of the FAS account (if you don't have it set already)"
                    f" and provide it in a **comment in this issue** as \n\n"
                    f"```\n{self.service_config.comment_command_prefix} verify-fas "
                    "<my-fas-username>\n``` \n\n(and make sure your profile [is not private]"
                    f"(https://accounts.fedoraproject.org/user/{self.sender_login}/"
                    "settings/profile/#is_private)). "
                    "We automatically check for the match between the `GitHub"
                    " Username` field in the provided FAS account and the Github account that "
                    "triggers the verification and approve you for using our service if they "
                    "match.\n\n"
                    "Here is a link to the settings page:\n"
                    f"https://accounts.fedoraproject.org/user/{self.sender_login}"
                    "/settings/profile/#github (update the FAS account in the URL if needed)."
                    "\n\n"
                    "For more info, please check out the documentation: "
                    f"{DOCS_APPROVAL_URL}"
                ),
                add_packit_prefix=False,
            )
            msg = f"{self.account_type} {self.account_login} needs to be approved manually!"
            AllowlistModel.add_namespace(namespace, AllowlistStatus.waiting.value)
        else:
            msg = f"{self.account_type} {self.account_login} is already on our allowlist."

        logger.info(msg)
        return TaskResults(success=True, details={"msg": msg})


@reacts_to(event=github.issue.Comment)
class GithubFasVerificationHandler(
    JobHandler,
    PackitAPIWithDownstreamMixin,
    GetIssueMixin,
):
    task_name = TaskName.github_fas_verification

    def __init__(
        self,
        package_config: PackageConfig,
        job_config: JobConfig,
        event: dict,
    ):
        super().__init__(
            package_config=package_config,
            job_config=job_config,
            event=event,
        )
        self.sender_login = self.data.actor
        self.comment = self.data.event_dict.get("comment")

    @staticmethod
    def get_checkers() -> tuple[type[Checker], ...]:
        return (IsIssueInNotificationRepoChecker,)

    def _run(self) -> TaskResults:
        """
        Discover information about organization/user which wants to verify the FAS account.
        Allowlist automatically if mapping from github username to FAS account can prove a match.

        Returns:
            TaskResults
        """
        logger.debug(
            f"Going to run verification of FAS account triggered by comment: {self.comment}",
        )
        # e.g. User Bebaabeni needs to be approved.
        _, account_login, _ = self.issue.title.split(maxsplit=2)
        original_sender_login = GithubInstallationModel.get_by_account_login(
            account_login,
        ).sender_login
        logger.debug(f"Original sender login: {original_sender_login}")
        namespace = f"github.com/{account_login}"
        command_parts = get_packit_commands_from_comment(
            self.comment,
            self.service_config.comment_command_prefix,
        )
        # we expect ["verify-fas", "fas-account"]
        if len(command_parts) != 2:
            msg = "Incorrect format of the Packit verification comment command."
            logger.debug(msg)
            self.issue.comment(
                f"{msg} The expected format: `/packit verify-fas my-fas-account`",
            )
            return TaskResults(success=False, details={"msg": msg})

        fas_account = command_parts[1]

        if original_sender_login != self.sender_login:
            msg = (
                "Packit verification comment command not created by the person who "
                "installed the application."
            )
            logger.debug(msg)
            self.issue.comment(msg)
            return TaskResults(success=True, details={"msg": msg})

        return self.verify(namespace=namespace, fas_account=fas_account)

    def verify(self, namespace: str, fas_account: str) -> TaskResults:
        """
        Verify the information about namespace in our allowlist and try
        to match fas_account.
        """
        allowlist = Allowlist(service_config=self.service_config)
        if (
            approved := allowlist.is_namespace_or_parent_approved(namespace)
        ) or allowlist.is_denied(namespace):
            msg = f"Namespace `{namespace}` {'was already approved' if approved else 'is denied'}."
            logger.debug(msg)
            self.issue.comment(msg)
            if approved:
                self.issue.close()
            return TaskResults(success=True, details={"msg": msg})

        if allowlist.is_github_username_from_fas_account_matching(
            fas_account=fas_account,
            sender_login=self.sender_login,
        ):
            msg = (
                f"Namespace `{namespace}` approved successfully using FAS account `{fas_account}`!"
            )
            logger.debug(msg)
            self.issue.comment(msg)
            self.issue.close()

            # store the fas account in the DB for the namespace
            AllowlistModel.add_namespace(
                namespace,
                AllowlistStatus.approved_automatically.value,
                fas_account,
            )

        else:
            logger.debug(
                f"No match between FAS account `{fas_account}` "
                f"and GitHub user `{self.sender_login}` found.",
            )
            msg = (
                f"We were not able to find a match between the GitHub Username field "
                f"in the FAS account `{fas_account}` and GitHub user `{self.sender_login}`. "
                f"Please, check that you have set "
                f"[the field]"
                f"(https://accounts.fedoraproject.org/user/{fas_account}/settings/profile/#github) "
                f"correctly and that your profile [is not private]"
                f"(https://accounts.fedoraproject.org/user/{fas_account}/"
                "settings/profile/#is_private)"
                f" and try again or contact "
                f"[us]({CONTACTS_URL})."
            )
            self.issue.comment(msg)

        return TaskResults(success=True, details={"msg": msg})


class GitCommentHelpHandler(
    ABC,
    JobHandler,
):
    @property
    def packit_api(self) -> PackitAPI: ...

    def clean_api(self) -> None: ...

    def __init__(
        self,
        package_config: Optional[PackageConfig],
        job_config: Optional[JobConfig],
        event: dict,
    ):
        super().__init__(
            package_config=package_config,
            job_config=job_config,
            event=event,
        )
        self.sender_login = self.data.actor
        self.comment = self.data.event_dict.get("comment")

    @abstractmethod
    def add_comment(self, body: str) -> None:
        pass

    def run(self) -> TaskResults:
        if not self.comment:
            msg = (
                "GitCommentHelpHandler was run, but the triggering comment is missing."
                "Won't post a comment in response."
            )
            logger.debug(msg)
            return TaskResults(success=False, details={"msg": msg})

        # Determine parameters based on comment prefix
        comment = self.comment
        kwargs: dict[str, Any] = {}

        if comment.startswith("/packit-ci-stg"):
            prog = HELP_COMMENT_PROG_FEDORA_CI_STG
            parser_func = get_comment_parser_fedora_ci
            epilog_note = self.get_epilog_note_fedora_ci()
            docs_url = DOCS_URL_FEDORA_CI
        elif comment.startswith("/packit-ci"):
            prog = HELP_COMMENT_PROG_FEDORA_CI
            parser_func = get_comment_parser_fedora_ci
            epilog_note = self.get_epilog_note_fedora_ci()
            docs_url = DOCS_URL_FEDORA_CI
        elif comment.startswith("/packit-stg"):
            prog = HELP_COMMENT_PROG_STG
            parser_func = get_comment_parser  # type: ignore[assignment]
            epilog_note = self.get_epilog_note()
            docs_url = DOCS_URL
        else:
            prog = HELP_COMMENT_PROG
            parser_func = get_comment_parser  # type: ignore[assignment]
            epilog_note = self.get_epilog_note()
            docs_url = DOCS_URL

        # `/packit help build` shows the sub-arguments of one command; anything
        # it does not recognise falls back to the full help.
        requested = get_packit_commands_from_comment(comment, prog)
        requested_subcommand = (
            requested[1] if len(requested) > 1 and requested[0] == "help" else None
        )
        # The Fedora CI test types cost an API call, so only look them up when
        # `/packit-ci help test` is the thing that is going to list them.
        if requested_subcommand == "test" and parser_func is get_comment_parser_fedora_ci:
            kwargs["supported_test_types"] = self.get_fedora_ci_tests()

        # Use determined parameters to create parser and epilog
        parser = parser_func(prog=prog, description=HELP_COMMENT_DESCRIPTION, **kwargs)
        epilog = HELP_COMMENT_EPILOG.format(note=epilog_note, docs_url=docs_url)

        help_text = parser.format_help()
        if requested_subcommand:
            help_text = get_subcommand_help(parser, requested_subcommand) or help_text

        # Format and comment help message
        body = break_lines_in_text(help_text, sep=",", max_line_length=COMMENT_MAX_LINE_LENGTH)
        # Put body in code block to retain formatting
        help_message = f"```\n{body}\n```\n{epilog}"
        self.add_comment(body=help_message)

        return TaskResults(success=True, details={"msg": help_message})

    def get_epilog_note(self) -> str:
        return (
            HELP_COMMENT_NOTE.format(note_content=HELP_NOTE)
            if isinstance(self.project, (ForgejoProject, PagureProject))
            else ""
        )

    def get_epilog_note_fedora_ci(self) -> str:
        return HELP_COMMENT_NOTE.format(note_content=HELP_NOTE_FEDORA_CI)

    def get_fedora_ci_tests(self) -> list[str]:
        return DownstreamTestingFarmJobHelper.get_fedora_ci_tests(
            self.service_config,
            self.project,
            self.data,
            filter_specific_tests=False,
        )


@reacts_to(event=forgejo.pr.Comment)
@reacts_to(event=github.pr.Comment)
@reacts_to(event=gitlab.mr.Comment)
@reacts_to(event=pagure.pr.Comment)
class GitPullRequestCommentHelpHandler(GitCommentHelpHandler, GetPullRequestMixin):
    task_name = TaskName.help_pr

    def add_comment(self, body: str) -> None:
        self.pr.comment(body=body)


@reacts_to(event=forgejo.issue.Comment)
@reacts_to(event=github.issue.Comment)
@reacts_to(event=gitlab.issue.Comment)
class GitIssueCommentHelpHandler(GitCommentHelpHandler, GetIssueMixin):
    task_name = TaskName.help_issue

    def add_comment(self, body: str) -> None:
        self.issue.comment(body=body)
