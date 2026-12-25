# Copyright Contributors to the Packit project.
# SPDX-License-Identifier: MIT

"""
Code from PRs of authors without write access to the target repository
is always built in the default (per-PR) Packit Copr project,
never in a custom Copr project.
"""

from typing import Optional

import pytest
from flexmock import flexmock
from packit.config import (
    CommonPackageConfig,
    JobConfig,
    JobConfigTriggerType,
    JobType,
    PackageConfig,
)

from packit_service.config import ServiceConfig
from packit_service.events import github
from packit_service.models import ProjectEventModelType
from packit_service.worker.checker.copr import IsGitForgeProjectAndEventOk
from packit_service.worker.helpers.build.copr.build import CoprBuildJobHelper
from packit_service.worker.helpers.build.copr.project_config import (
    CoprProjectConfigResolver,
)
from packit_service.worker.reporting import DuplicateCheckMode

DEFAULT_OWNER = "packit"
DEFAULT_PROJECT = "github.com-the-namespace-the-repo-1"
EVIL_REPO = "https://attacker.example/repo/"


def make_copr_build_job_config(trigger=JobConfigTriggerType.pull_request, **kwargs) -> JobConfig:
    return JobConfig(
        type=JobType.copr_build,
        trigger=trigger,
        packages={"package": CommonPackageConfig(**kwargs)},
    )


def make_tests_job_config(**kwargs) -> JobConfig:
    return JobConfig(
        type=JobType.tests,
        trigger=JobConfigTriggerType.pull_request,
        packages={"package": CommonPackageConfig(**kwargs)},
    )


def mock_project(author: str, can_merge: bool, pr_id: Optional[int] = 1):
    project = flexmock(
        namespace="the-namespace",
        repo="the-repo",
        service=flexmock(instance_url="https://github.com"),
        default_branch="main",
    )
    project.should_receive("get_pr").with_args(pr_id).and_return(
        flexmock(author=author, target_branch="main"),
    )
    project.should_receive("can_merge_pr").with_args(author).and_return(can_merge)
    return project


def create_resolver(
    job_build: Optional[JobConfig] = None,
    jobs_tests: Optional[list[JobConfig]] = None,
    can_merge: bool = False,
    author: str = "external-contributor",
    pr_id: Optional[int] = 1,
    admins: Optional[list[str]] = None,
) -> CoprProjectConfigResolver:
    project = mock_project(author, can_merge, pr_id)
    return CoprProjectConfigResolver(
        project=project,
        pr_id=pr_id,
        get_pull_request=lambda: project.get_pr(pr_id),
        job_build=job_build,
        jobs_tests=jobs_tests or [],
        get_default_owner=lambda: DEFAULT_OWNER,
        get_default_project=lambda: DEFAULT_PROJECT,
        admins=admins or [],
    )


def test_untrusted_pr_is_built_in_default_project():
    """The attack from the report: build into an allowed custom project."""
    resolver = create_resolver(
        job_build=make_copr_build_job_config(owner="rhcontainerbot", project="podman-next"),
    )

    assert not resolver.is_pr_config_trusted
    assert resolver.forces_default_project
    assert resolver.owner == DEFAULT_OWNER
    assert resolver.project_name == DEFAULT_PROJECT
    assert resolver.ignored_config == {
        "owner": ("rhcontainerbot", DEFAULT_OWNER),
        "project": ("podman-next", DEFAULT_PROJECT),
    }


@pytest.mark.parametrize(
    "owner,project,ignored",
    [
        pytest.param(
            "the-owner",
            None,
            {"owner": ("the-owner", DEFAULT_OWNER)},
            id="custom-owner-only",
        ),
        pytest.param(
            None,
            "the-project",
            {"project": ("the-project", DEFAULT_PROJECT)},
            id="custom-project-only",
        ),
        pytest.param(
            DEFAULT_OWNER,
            "other-packit-project",
            {"project": ("other-packit-project", DEFAULT_PROJECT)},
            id="explicit-default-owner-and-other-project",
        ),
    ],
)
def test_untrusted_pr_partially_custom_project(owner, project, ignored):
    resolver = create_resolver(
        job_build=make_copr_build_job_config(owner=owner, project=project),
    )

    assert resolver.forces_default_project
    assert resolver.owner == DEFAULT_OWNER
    assert resolver.project_name == DEFAULT_PROJECT
    assert resolver.ignored_config == ignored


def test_untrusted_pr_custom_project_from_tests_job():
    resolver = create_resolver(
        job_build=make_copr_build_job_config(),
        jobs_tests=[make_tests_job_config(owner="the-owner", project="the-project")],
    )

    assert resolver.forces_default_project
    assert resolver.owner == DEFAULT_OWNER
    assert resolver.project_name == DEFAULT_PROJECT


@pytest.mark.parametrize(
    "can_merge,admins",
    [
        pytest.param(True, None, id="author-with-write-access"),
        pytest.param(False, ["external-contributor"], id="packit-admin"),
    ],
)
def test_trusted_pr_uses_configured_project(can_merge, admins):
    resolver = create_resolver(
        job_build=make_copr_build_job_config(owner="the-owner", project="the-project"),
        can_merge=can_merge,
        admins=admins,
    )

    assert resolver.is_pr_config_trusted
    assert not resolver.forces_default_project
    assert resolver.owner == "the-owner"
    assert resolver.project_name == "the-project"
    assert resolver.ignored_config == {}


def test_trusted_pr_custom_project_from_tests_job():
    resolver = create_resolver(
        job_build=make_copr_build_job_config(),
        jobs_tests=[make_tests_job_config(owner="the-owner", project="the-project")],
        can_merge=True,
    )

    assert resolver.owner == "the-owner"
    assert resolver.project_name == "the-project"


def test_pr_with_default_project_does_not_check_permissions():
    resolver = create_resolver(job_build=make_copr_build_job_config())
    resolver.project.should_receive("get_pr").never()
    resolver.project.should_receive("can_merge_pr").never()

    assert not resolver.forces_default_project
    assert resolver.owner == DEFAULT_OWNER
    assert resolver.project_name == DEFAULT_PROJECT


def test_non_pr_event_does_not_check_permissions():
    resolver = create_resolver(
        job_build=make_copr_build_job_config(
            trigger=JobConfigTriggerType.commit,
            owner="the-owner",
            project="the-project",
        ),
        pr_id=None,
    )
    resolver.project.should_receive("get_pr").never()
    resolver.project.should_receive("can_merge_pr").never()

    assert resolver.is_pr_config_trusted
    assert not resolver.forces_default_project
    assert resolver.owner == "the-owner"
    assert resolver.project_name == "the-project"


def test_trust_is_checked_once():
    resolver = create_resolver(
        job_build=make_copr_build_job_config(owner="the-owner", project="the-project"),
    )
    resolver.project.should_receive("can_merge_pr").and_return(False).once()

    assert resolver.owner == DEFAULT_OWNER
    assert resolver.project_name == DEFAULT_PROJECT
    assert resolver.ignored_config


# CoprBuildJobHelper uses the resolved Copr project


def create_helper(job_build: JobConfig, can_merge: bool = False) -> CoprBuildJobHelper:
    helper = CoprBuildJobHelper(
        service_config=ServiceConfig(),
        package_config=PackageConfig(
            jobs=[job_build],
            packages={"package": CommonPackageConfig()},
        ),
        job_config=job_build,
        project=mock_project(author="external-contributor", can_merge=can_merge),
        metadata=flexmock(pr_id=1, identifier="1", tag_name=None),
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(
            flexmock(
                job_config_trigger_type=JobConfigTriggerType.pull_request,
                project_event_model_type=ProjectEventModelType.pull_request,
            ),
        )
        .mock(),
    )
    helper._api = flexmock(
        copr_helper=flexmock(copr_client=flexmock(config={"username": DEFAULT_OWNER})),
    )
    return helper


def test_helper_untrusted_pr_create_or_update_default_project():
    """No custom project is touched; the PR settings only affect
    its own default (per-PR) project."""
    helper = create_helper(
        make_copr_build_job_config(
            owner="rhcontainerbot",
            project="podman-next",
            additional_repos=[EVIL_REPO],
            runtime_dependencies=[EVIL_REPO],
            _targets=["fedora-rawhide-x86_64"],
        ),
    )
    helper.api.copr_helper.should_receive("get_valid_build_targets").and_return(
        {"fedora-rawhide-x86_64"},
    )
    helper.api.copr_helper.should_receive("create_or_update_copr_project").with_args(
        project=DEFAULT_PROJECT,
        chroots=["fedora-rawhide-x86_64"],
        owner=DEFAULT_OWNER,
        description=None,
        instructions=None,
        list_on_homepage=None,
        preserve_project=None,
        additional_repos=[EVIL_REPO],
        runtime_dependencies=[EVIL_REPO],
        bootstrap=object,
        request_admin_if_needed=True,
        targets_dict={"fedora-rawhide-x86_64": {}},
        module_hotfixes=None,
    ).once()

    assert not helper.is_custom_copr_project_defined()
    assert helper.configured_copr_project == f"{DEFAULT_OWNER}/{DEFAULT_PROJECT}"
    assert helper.create_or_update_copr_project() == DEFAULT_OWNER


def test_helper_trusted_pr_uses_custom_project():
    helper = create_helper(
        make_copr_build_job_config(owner="rhcontainerbot", project="podman-next"),
        can_merge=True,
    )

    assert helper.is_custom_copr_project_defined()
    assert helper.configured_copr_project == "rhcontainerbot/podman-next"


def test_helper_report_untrusted_pr_custom_copr_project_ignored():
    helper = create_helper(
        make_copr_build_job_config(owner="rhcontainerbot", project="podman-next"),
    )

    def check_comment(body, duplicate_check):
        assert duplicate_check == DuplicateCheckMode.check_all_comments
        assert "`external-contributor`" in body
        assert f"| `owner` | `rhcontainerbot` | `{DEFAULT_OWNER}` |" in body
        assert f"| `project` | `podman-next` | `{DEFAULT_PROJECT}` |" in body

    # set the cached reporter instead of mocking the property: class-level
    # property mocks can leak between tests
    helper._status_reporter = (
        flexmock().should_receive("comment").replace_with(check_comment).once().mock()
    )

    helper.report_untrusted_pr_custom_copr_project_ignored()


def test_helper_report_untrusted_pr_nothing_ignored():
    helper = create_helper(
        make_copr_build_job_config(owner="rhcontainerbot", project="podman-next"),
        can_merge=True,
    )
    helper._status_reporter = flexmock().should_receive("comment").never().mock()

    helper.report_untrusted_pr_custom_copr_project_ignored()


@pytest.mark.parametrize("custom_project_allowed", [True, False])
def test_is_git_forge_project_and_event_ok_reports_ignored_project(custom_project_allowed):
    copr_build_helper = (
        flexmock(job_build=flexmock(), job_tests_all=[])
        .should_receive("report_untrusted_pr_custom_copr_project_ignored")
        .once()
        .mock()
    )
    copr_build_helper.should_receive("is_custom_copr_project_defined").and_return(True)
    copr_build_helper.should_receive("check_if_custom_copr_can_be_used_and_report").and_return(
        custom_project_allowed,
    )
    checker = IsGitForgeProjectAndEventOk(
        package_config=flexmock(),
        job_config=flexmock(),
        event={"event_type": github.pr.Action.event_type(), "pr_id": 1},
    )
    checker._copr_build_helper = copr_build_helper

    assert checker.pre_check() is custom_project_allowed
