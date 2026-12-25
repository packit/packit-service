# Copyright Contributors to the Packit project.
# SPDX-License-Identifier: MIT

import json
from datetime import datetime, timezone
from typing import Optional

import packit
import pytest
from celery import Celery
from copr.v3 import Client, CoprAuthException
from copr.v3.proxies.build import BuildProxy
from flexmock import flexmock
from ogr.abstract import GitProject
from ogr.exceptions import GitForgeInternalError, OgrNetworkError
from ogr.services.github import GithubProject
from ogr.services.gitlab import GitlabProject
from packit.api import PackitAPI
from packit.config import (
    CommonPackageConfig,
    JobConfig,
    JobConfigTriggerType,
    JobConfigView,
    JobType,
    PackageConfig,
)
from packit.config.aliases import Distro, get_build_targets
from packit.copr_helper import CoprHelper
from packit.exceptions import (
    PackitCoprProjectException,
    PackitCoprSettingsException,
)

import packit_service
from packit_service.config import ServiceConfig
from packit_service.constants import (
    DASHBOARD_JOBS_TESTING_FARM_PATH,
    DEFAULT_RETRY_LIMIT,
    DEFAULT_RETRY_LIMIT_OUTAGE,
    DOCS_TESTING_FARM,
)
from packit_service.events import (
    github,
    gitlab,
)
from packit_service.events.event_data import EventData
from packit_service.models import (
    BuildStatus,
    CoprBuildGroupModel,
    CoprBuildTargetModel,
    GithubInstallationModel,
    GitProjectModel,
    ProjectEventModel,
    ProjectEventModelType,
    PullRequestModel,
    SRPMBuildModel,
)
from packit_service.worker.celery_task import CeleryTask
from packit_service.worker.checker.copr import IsGitForgeProjectAndEventOk
from packit_service.worker.handlers import CoprBuildHandler
from packit_service.worker.helpers.build.copr.build import (
    BaseBuildJobHelper,
    CoprBuildJobHelper,
)
from packit_service.worker.helpers.build.copr.project_config import (
    CoprProjectConfigResolver,
)
from packit_service.worker.monitoring import Pushgateway
from packit_service.worker.parser import Parser
from packit_service.worker.reporting import (
    BaseCommitStatus,
    StatusReporter,
    StatusReporterGithubChecks,
)
from packit_service.worker.tasks import TaskWithRetry
from tests.spellbook import DATA_DIR

DEFAULT_TARGETS = [
    "fedora-29-x86_64",
    "fedora-30-x86_64",
    "fedora-31-x86_64",
    "fedora-rawhide-x86_64",
]
CACHE_CLEAR = [
    packit.copr_helper.CoprHelper.get_available_chroots,
]

pytestmark = pytest.mark.usefixtures("cache_clear", "mock_get_aliases")
create_table_content = StatusReporterGithubChecks._create_table


@pytest.fixture(scope="module")
def branch_push_event() -> github.push.Commit:
    file_content = (DATA_DIR / "webhooks" / "github" / "push_branch.json").read_text()
    return Parser.parse_github_push_event(json.loads(file_content))


@pytest.fixture(scope="module")
def branch_push_event_gitlab() -> gitlab.push.Commit:
    file_content = (DATA_DIR / "webhooks" / "gitlab" / "push_branch.json").read_text()
    return Parser.parse_gitlab_push_event(json.loads(file_content))


def build_helper(
    event,
    _targets=None,
    owner=None,
    trigger=None,
    jobs=None,
    db_project_event=None,
    selected_job=None,
    project_type: type[GitProject] = GithubProject,
    build_targets_override=None,
    task: Optional[CeleryTask] = None,
    copr_build_group_id: Optional[int] = None,
    pr_config_trusted: bool = True,
) -> CoprBuildJobHelper:
    if jobs and (_targets or owner):
        raise Exception("Only one job description can be used.")

    if not _targets:
        _targets = DEFAULT_TARGETS
    if not owner:
        owner = "nobody"

    jobs = jobs or [
        JobConfig(
            type=JobType.copr_build,
            trigger=trigger or JobConfigTriggerType.pull_request,
            packages={
                "package": CommonPackageConfig(
                    _targets=_targets,
                    owner=owner,
                ),
            },
        ),
    ]

    pkg_conf = PackageConfig(
        jobs=jobs,
        packages={"package": CommonPackageConfig(downstream_package_name="dummy")},
    )
    helper = CoprBuildJobHelper(
        service_config=ServiceConfig.get_service_config(),
        package_config=pkg_conf,
        job_config=selected_job or jobs[0],
        project=project_type(
            repo="the-example-repo",
            service=flexmock(
                instance_url="git.instance.io",
                hostname="git.instance.io",
            ),
            namespace="the/example/namespace",
        ),
        metadata=flexmock(
            pr_id=event.pr_id,
            git_ref=event.git_ref,
            commit_sha=event.commit_sha,
            commit_sha_before=None,
            identifier=event.identifier,
            tag_name=None,
            task_accepted_time=datetime.now(timezone.utc),
            project_url="https://git.instance.io/the/example/namespace/the-example-repo",
        ),
        db_project_event=db_project_event,
        build_targets_override=build_targets_override,
        pushgateway=Pushgateway(),
        celery_task=task,
        copr_build_group_id=copr_build_group_id,
    )
    helper._api = PackitAPI(ServiceConfig(), pkg_conf)
    # PRs from authors with write access (untrusted PRs are covered
    # in test_copr_project_config.py)
    flexmock(CoprProjectConfigResolver).should_receive("is_pr_config_trusted").and_return(
        pr_config_trusted,
    )
    return helper


def test_copr_build_fails_chroot_update(github_pr_event):
    """Verify that comment we post when we fail to update chroots on our projects
    is correct and not the one about permissions"""
    db_project_object = flexmock(
        job_config_trigger_type=JobConfigTriggerType.pull_request,
        id=123,
        project_event_model_type=ProjectEventModelType.pull_request,
    )
    helper = build_helper(
        event=github_pr_event,
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(db_project_object)
        .mock(),
    )
    # enforce that we are reporting on our own Copr project
    helper.job_build.owner = "packit"
    flexmock(CoprHelper).should_receive("get_valid_build_targets").and_return(
        {"f31", "f32"},
    )
    flexmock(CoprHelper).should_receive("create_or_update_copr_project").and_raise(
        PackitCoprSettingsException,
        "Copr project update failed.",
        fields_to_change={
            "chroots": (["f30", "f31"], ["f31", "f32"]),
            "description": ("old", "new"),
        },
    )
    status_reporter = (
        flexmock()
        .should_receive("comment")
        .with_args(
            body="Settings of a Copr project packit/the-example-namespace-the-example-repo-342"
            " need to be updated, but Packit can't do that when there are previous "
            "builds still in progress.\n"
            "You should be able to resolve the problem by recreating this pull request "
            "or running `/packit build` after all builds finished.\n\n"
            "This was the change Packit tried to do:\n"
            "\n"
            "| field | old value | new value |\n"
            "| ----- | --------- | --------- |\n"
            "| chroots | ['f30', 'f31'] | ['f31', 'f32'] |\n"
            "| description | old | new |\n"
            "\n"
            "Diff of chroots:\n"
            "```diff\n"
            "-f30\n"
            "+f32\n"
            "```\n",
        )
        .and_return()
        .mock()
    )

    flexmock(BaseBuildJobHelper).should_receive("status_reporter").and_return(
        status_reporter,
    )
    with pytest.raises(PackitCoprSettingsException):
        helper.create_or_update_copr_project()


@pytest.mark.parametrize(
    "srpm_build_deps",
    [
        pytest.param(
            None,
            id="new_installation",
        ),
        pytest.param(
            [],
            id="explicitly_defined_empty_key",
        ),  # user defines this key (it's None by default)
        pytest.param(
            ["make", "findutils"],
            id="explicitly_defined_key_with_custom_deps",
        ),
    ],
)
def test_run_copr_build_from_source_script(github_pr_event, srpm_build_deps):
    db_project_object = flexmock(
        job_config_trigger_type=JobConfigTriggerType.pull_request,
        id=123,
        project_event_model_type=ProjectEventModelType.pull_request,
        commit_sha="528b803be6f93e19ca4130bf4976f2800a3004c4",
    )
    flexmock(ProjectEventModel).should_receive("get_or_create").with_args(
        type=ProjectEventModelType.pull_request,
        event_id=123,
        commit_sha="528b803be6f93e19ca4130bf4976f2800a3004c4",
    ).and_return(db_project_object)
    helper = build_helper(
        event=github_pr_event,
        db_project_event=flexmock(id=123)
        .should_receive("get_project_event_object")
        .and_return(db_project_object)
        .mock(),
    )
    helper.job_config.srpm_build_deps = srpm_build_deps

    flexmock(GithubInstallationModel).should_receive("get_by_account_login").with_args(
        account_login="packit-service",
    ).and_return(
        flexmock(
            repositories=[flexmock(repo_name="packit")],
        ),
    )
    flexmock(GitProjectModel).should_receive("get_by_id").and_return(
        flexmock(repo_name="packit"),
    )
    flexmock(GithubProject).should_receive("create_check_run").and_return().times(4)
    flexmock(GithubProject).should_receive("get_pr").and_return(
        flexmock(source_project=flexmock(), target_branch="main"),
    )
    flexmock(SRPMBuildModel).should_receive("create_with_new_run").and_return(
        (
            flexmock(status="success", id=1)
            .should_receive("set_copr_build_id")
            .mock()
            .should_receive("set_copr_web_url")
            .mock(),
            flexmock(),
        ),
    )

    build = flexmock(id=1, status=BuildStatus.waiting_for_srpm)
    flexmock(build).should_receive("set_build_id")
    flexmock(build).should_receive("set_web_url")
    group = flexmock(id=1, grouped_targets=4 * [build])
    flexmock(CoprBuildTargetModel).should_receive("create").and_return(build)
    flexmock(CoprBuildGroupModel).should_receive("create").and_return((group, flexmock()))
    flexmock(CoprBuildTargetModel).should_receive("create").and_return(build).times(4)
    flexmock(github.pr.Action).should_receive("db_project_object").and_return(
        flexmock(),
    )

    # copr build
    flexmock(CoprHelper).should_receive("create_or_update_copr_project").and_return(
        None,
    )
    flexmock(helper).should_receive("get_latest_fedora_stable_chroot").and_return(
        "fedora-35-x86_64",
    )

    flexmock(helper).should_call("run_copr_build").once()

    flexmock(Client).should_receive("create_from_config_file").and_return(
        flexmock(
            config={"copr_url": "https://copr.fedorainfracloud.org/"},
            build_proxy=flexmock()
            .should_receive("create_from_custom")
            .and_return(
                flexmock(
                    id=2,
                    projectname="the-project-name",
                    ownername="the-owner",
                ),
            )
            .mock(),
            mock_chroot_proxy=flexmock()
            .should_receive("get_list")
            .and_return(dict.fromkeys(DEFAULT_TARGETS, ""))
            .mock(),
        ),
    )

    flexmock(Celery).should_receive("send_task").once()
    handler = CoprBuildHandler(
        package_config=helper.package_config,
        job_config=helper.job_config,
        event=github_pr_event.get_dict(),
        celery_task=flexmock(),
    )
    handler._copr_build_helper = helper
    assert handler.run()["success"]


@pytest.mark.parametrize(
    "retry_number,interval,delay,retry, exc",
    [
        (0, "1 minute", 60, True, OgrNetworkError("Get PR failed")),
        (1, "2 minutes", 120, True, OgrNetworkError("Get PR failed")),
        (2, None, None, False, OgrNetworkError("Get PR failed")),
        (0, "10 seconds", 10, True, GitForgeInternalError("Get PR failed")),
        (1, "20 seconds", 20, True, GitForgeInternalError("Get PR failed")),
        (2, None, None, False, GitForgeInternalError("Get PR failed")),
    ],
)
def test_run_copr_build_from_source_script_github_outage_retry(
    github_pr_event,
    retry_number,
    interval,
    delay,
    retry,
    exc,
):
    task_mock = flexmock(
        request=flexmock(retries=retry_number, kwargs={}),
        max_retries=DEFAULT_RETRY_LIMIT,
        autoretry_for=TaskWithRetry.autoretry_for,
    )
    task = CeleryTask(task_mock)
    flexmock(task).should_receive("can_retry_for").with_args(exc).and_return(
        isinstance(exc, tuple(TaskWithRetry.autoretry_for))
    )
    helper = build_helper(
        event=github_pr_event,
        db_project_event=flexmock(id=123)
        .should_receive("get_project_event_object")
        .and_return(
            flexmock(
                job_config_trigger_type=JobConfigTriggerType.pull_request,
                id=123,
                project_event_model_type=ProjectEventModelType.pull_request,
                commit_sha="528b803be6f93e19ca4130bf4976f2800a3004c4",
            ),
        )
        .mock(),
        task=task,
        copr_build_group_id=1 if retry_number > 0 else None,
    )
    helper.job_config.srpm_build_deps = ["make", "findutils"]
    flexmock(ProjectEventModel).should_receive("get_or_create").with_args(
        type=ProjectEventModelType.pull_request,
        event_id=123,
        commit_sha="528b803be6f93e19ca4130bf4976f2800a3004c4",
    ).and_return(
        flexmock(
            id=2,
            type=ProjectEventModelType.pull_request,
            commit_sha="528b803be6f93e19ca4130bf4976f2800a3004c4",
        ),
    )
    flexmock(GithubProject).should_receive("get_pr").and_raise(exc)
    srpm_model = flexmock(status="success", id=1)
    flexmock(SRPMBuildModel).should_receive("create_with_new_run").and_return(
        (
            srpm_model,
            flexmock(),
        ),
    )
    flexmock(github.pr.Action).should_receive("db_project_object").and_return(
        flexmock(),
    )

    # copr build
    flexmock(CoprHelper).should_receive("create_or_update_copr_project").and_return(
        None,
    )
    flexmock(helper).should_receive("get_latest_fedora_stable_chroot").and_return(
        "fedora-35-x86_64",
    )
    flexmock(Client).should_receive("create_from_config_file").and_return(
        flexmock(
            config={"copr_url": "https://copr.fedorainfracloud.org/"},
            build_proxy=flexmock()
            .should_receive("create_from_custom")
            .and_return(
                flexmock(
                    id=2,
                    projectname="the-project-name",
                    ownername="the-owner",
                ),
            )
            .mock(),
            mock_chroot_proxy=flexmock()
            .should_receive("get_list")
            .and_return({"bright-future-x86_64": "", "__proxy__": "something"})
            .mock(),
        ),
    )
    build = flexmock(id=1)
    group = flexmock(id=1, grouped_targets=[build])
    if retry_number > 0:
        flexmock(CoprBuildGroupModel).should_receive("get_by_id").and_return(group)
        flexmock(CoprBuildTargetModel).should_receive("create").never()
        flexmock(CoprBuildGroupModel).should_receive("create").never()
        # We set it to pending
        flexmock(build).should_receive("set_status").with_args(
            BuildStatus.waiting_for_srpm,
        )
    else:
        flexmock(CoprBuildGroupModel).should_receive("create").and_return((group, flexmock()))

    if retry:
        flexmock(CeleryTask).should_receive("retry").with_args(
            ex=exc,
            delay=delay,
            max_retries=(DEFAULT_RETRY_LIMIT_OUTAGE if exc.__class__ is OgrNetworkError else None),
        ).once()
        flexmock(StatusReporterGithubChecks).should_receive("set_status").with_args(
            state=BaseCommitStatus.pending,
            description=f"Submit of the build failed due to a Git forge error, the task will be"
            f" retried in {interval}.",
            check_name="rpm-build:bright-future-x86_64",
            url="",
            links_to_external_services=None,
            markdown_content=None,
        ).and_return()
        flexmock(build).should_receive("set_status").with_args(BuildStatus.retry)
    else:
        flexmock(StatusReporterGithubChecks).should_receive("set_status").with_args(
            state=BaseCommitStatus.error,
            description=f"Submit of the build failed: {exc}",
            check_name="rpm-build:bright-future-x86_64",
            url="",
            links_to_external_services=None,
            markdown_content=None,
        ).and_return()
        flexmock(build).should_receive("set_status").with_args(BuildStatus.error)
        srpm_model.should_receive("set_status").with_args(BuildStatus.error)

    assert helper.run_copr_build()["success"] is retry


@pytest.mark.parametrize(
    "project, generic_statuses, sync_test_job_statuses_with_builds",
    [
        (GitlabProject(None, None, None), True, True),
        (GitlabProject(None, None, None), True, False),
        (GithubProject(None, None, None), False, True),
        (GithubProject(None, None, None), False, False),
    ],
)
def test_report_pending_build_and_test_on_build_submission(
    github_pr_event,
    project,
    generic_statuses,
    sync_test_job_statuses_with_builds,
):
    helper = CoprBuildJobHelper(
        package_config=None,
        job_config=flexmock(
            sync_test_job_statuses_with_builds=sync_test_job_statuses_with_builds,
        ),
        service_config=ServiceConfig.get_service_config(),
        project=project,
        metadata=None,
        db_project_event=None,
    )
    helper._srpm_model = flexmock(id=1)
    web_url = "copr-url"
    if generic_statuses:
        flexmock(CoprBuildJobHelper).should_receive("report_status_to_build").with_args(
            description="Job is in progress...",
            state=BaseCommitStatus.running,
            url=web_url,
        ).once()
        flexmock(CoprBuildJobHelper).should_receive(
            "report_status_to_all_test_jobs",
        ).with_args(
            description="Job is in progress...",
            state=(
                BaseCommitStatus.running
                if sync_test_job_statuses_with_builds
                else BaseCommitStatus.pending
            ),
            url=DASHBOARD_JOBS_TESTING_FARM_PATH,
        ).once()
    else:
        flexmock(CoprBuildJobHelper).should_receive("report_status_to_build").with_args(
            description="SRPM build in Copr was submitted...",
            state=BaseCommitStatus.running,
            url="/jobs/srpm/1",
        ).once()
        flexmock(CoprBuildJobHelper).should_receive(
            "report_status_to_all_test_jobs",
        ).with_args(
            description=(
                "SRPM build in Copr was submitted..."
                if sync_test_job_statuses_with_builds
                else "Waiting for RPMs to be built..."
            ),
            state=(
                BaseCommitStatus.running
                if sync_test_job_statuses_with_builds
                else BaseCommitStatus.pending
            ),
            url="/jobs/srpm/1",
        ).once()

    helper.report_running_build_and_test_on_build_submission("copr-url")


@pytest.mark.parametrize(
    "sync_test_job_statuses_with_builds",
    [
        True,
        False,
    ],
)
def test_handle_rpm_build_start(github_pr_event, sync_test_job_statuses_with_builds):
    helper = CoprBuildJobHelper(
        package_config=None,
        job_config=flexmock(
            sync_test_job_statuses_with_builds=sync_test_job_statuses_with_builds,
        ),
        service_config=ServiceConfig.get_service_config(),
        project=GithubProject(None, None, None),
        metadata=None,
        db_project_event=None,
    )
    web_url = "copr-url"
    chroot = "fedora-rawhide-x86_64"
    if sync_test_job_statuses_with_builds:
        flexmock(CoprBuildJobHelper).should_receive(
            "report_status_to_build_for_chroot",
        ).with_args(
            description="Starting RPM build...",
            state=BaseCommitStatus.running,
            url="/jobs/copr/1",
            chroot=chroot,
            markdown_content=None,
            update_feedback_time=None,
        ).once()
        flexmock(CoprBuildJobHelper).should_receive(
            "report_status_to_all_test_jobs_for_chroot",
        ).with_args(
            description="Starting RPM build...",
            state=BaseCommitStatus.running,
            url="/jobs/copr/1",
            chroot=chroot,
            markdown_content=None,
            links_to_external_services=None,
            update_feedback_time=None,
        ).once()
    else:
        flexmock(CoprBuildJobHelper).should_receive(
            "report_status_to_build_for_chroot",
        ).with_args(
            description="Starting RPM build...",
            state=BaseCommitStatus.running,
            url="/jobs/copr/1",
            chroot=chroot,
        ).once()
        flexmock(CoprBuildJobHelper).should_receive(
            "report_status_to_all_test_jobs_for_chroot",
        ).never()

    target = flexmock(id=1, status=BuildStatus.pending, target=chroot)
    target.should_receive("set_build_id").with_args("1").once()
    target.should_receive("set_web_url").with_args(web_url).once()

    flexmock(Celery).should_receive("send_task").once()
    helper.handle_rpm_build_start(flexmock(grouped_targets=[target]), 1, "copr-url")


def test_get_latest_fedora_stable_chroot(github_pr_event):
    flexmock(packit_service.worker.helpers.build.copr.build).should_receive(
        "get_aliases",
    ).and_return({"fedora-stable": [Distro("fedora-34", "f34"), Distro("fedora-35", "f35")]})
    flexmock(CoprHelper).should_receive("get_valid_build_targets").with_args(
        "fedora-35",
    ).and_return({"fedora-35-x86_64"})
    assert build_helper(github_pr_event).get_latest_fedora_stable_chroot() == "fedora-35-x86_64"


@pytest.mark.parametrize(
    "package_config,job_config,result",
    [
        (
            PackageConfig(
                jobs=[
                    JobConfig(
                        type=JobType.copr_build,
                        trigger=JobConfigTriggerType.pull_request,
                        packages={
                            "package": CommonPackageConfig(
                                _targets=["fedora-all"],
                            ),
                        },
                    ),
                    JobConfig(
                        type=JobType.tests,
                        trigger=JobConfigTriggerType.pull_request,
                        packages={"package": CommonPackageConfig()},
                    ),
                ],
                packages={"package": CommonPackageConfig()},
            ),
            JobConfig(
                type=JobType.copr_build,
                trigger=JobConfigTriggerType.pull_request,
                packages={
                    "package": CommonPackageConfig(
                        _targets=["fedora-all"],
                    ),
                },
            ),
            0,
        ),
        (
            PackageConfig(
                jobs=[
                    JobConfig(
                        type=JobType.tests,
                        trigger=JobConfigTriggerType.commit,
                        packages={"package": CommonPackageConfig()},
                    ),
                    JobConfig(
                        type=JobType.copr_build,
                        trigger=JobConfigTriggerType.commit,
                        packages={
                            "package": CommonPackageConfig(
                                _targets=["fedora-all"],
                            ),
                        },
                    ),
                    JobConfig(
                        type=JobType.copr_build,
                        trigger=JobConfigTriggerType.pull_request,
                        packages={
                            "package": CommonPackageConfig(
                                _targets=["fedora-all"],
                            ),
                        },
                    ),
                    JobConfig(
                        type=JobType.tests,
                        trigger=JobConfigTriggerType.pull_request,
                        packages={"package": CommonPackageConfig()},
                    ),
                ],
                packages={"package": CommonPackageConfig()},
            ),
            JobConfig(
                type=JobType.copr_build,
                trigger=JobConfigTriggerType.pull_request,
                packages={
                    "package": CommonPackageConfig(
                        _targets=["fedora-all"],
                    ),
                },
            ),
            2,
        ),
    ],
)
def test_get_job_config_index(package_config, job_config, result):
    assert (
        CoprBuildJobHelper(
            package_config=package_config,
            job_config=job_config,
            service_config=ServiceConfig.get_service_config(),
            project=None,
            metadata=None,
            db_project_event=flexmock()
            .should_receive("get_project_event_object")
            .and_return(flexmock())
            .mock(),
        ).get_job_config_index()
        == result
    )


@pytest.mark.parametrize(
    "is_custom_copr_project,copr_server_raise_exc,buildopts",
    [
        (True, True, {"chroots": [], "enable_net": False}),
        (False, True, {"chroots": [], "enable_net": False}),
        (
            True,
            False,
            {"chroots": [], "enable_net": False, "packit_forge_project": ""},
        ),
        (False, False, {"chroots": [], "enable_net": False}),
    ],
)
def test_submit_copr_build(
    github_pr_event,
    is_custom_copr_project,
    copr_server_raise_exc,
    buildopts,
):
    helper = build_helper(event=github_pr_event)
    flexmock(helper).should_receive("create_or_update_copr_project").and_return("")
    flexmock(helper).should_receive("is_custom_copr_project_defined").and_return(
        is_custom_copr_project,
    )
    flexmock(helper).should_receive("job_project").and_return("")
    flexmock(helper).should_receive("srpm_path").and_return("")
    flexmock(helper).should_receive("forge_project").and_return("")
    flexmock(helper).should_receive("configured_copr_project").and_return("")
    flexmock(CoprHelper).should_receive("get_copr_settings_url").and_return(
        "https://copr.fedorainfracloud.org/coprs//edit/",
    )
    flexmock(helper).should_receive("status_reporter").and_return(
        flexmock()
        .should_receive("comment")
        .with_args(
            body="Your git-forge project is not allowed to use the configured `` Copr project.\n\n"
            "Please, add this git-forge project `` to `Packit allowed forge projects`in the "
            "[Copr project settings]"
            "(https://copr.fedorainfracloud.org/coprs//edit/#packit_forge_projects_allowed). ",
        )
        .mock(),
    )
    if copr_server_raise_exc:
        flexmock(BuildProxy).should_receive("create_from_file").and_raise(
            CoprAuthException(
                "Forge project .... can't build in this Copr via Packit.",
            ),
        )
        with pytest.raises(CoprAuthException):
            helper.submit_copr_build()

    else:
        flexmock(BuildProxy).should_receive("create_from_file").with_args(
            ownername="",
            projectname="",
            path="",
            buildopts=buildopts,
        ).and_return(flexmock(id=0))
        helper.submit_copr_build()


@pytest.mark.parametrize(
    "raw_name,expected_name",
    [
        ("packit-specfile-91-fedora-epel", "packit-specfile-91-fedora-epel"),
        ("packit-specfile-91-fedora+epel", "packit-specfile-91-fedora-epel"),
        ("packit-specfile-my@fancy@branch", "packit-specfile-my-fancy-branch"),
        ("packit-specfile-v23:1", "packit-specfile-v23-1"),
    ],
)
def test_normalise_copr_project_name(raw_name, expected_name):
    assert CoprBuildJobHelper.normalise_copr_project_name(raw_name) == expected_name


def test_default_copr_project_name_for_monorepos(github_pr_event):
    """Verify that comment we post when we fail to update chroots on our projects
    is correct and not the one about permissions"""
    db_project_object = flexmock(
        job_config_trigger_type=JobConfigTriggerType.pull_request,
        id=123,
        project_event_model_type=ProjectEventModelType.pull_request,
    )
    helper = build_helper(
        event=github_pr_event,
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(db_project_object)
        .mock(),
        jobs=[
            JobConfigView(
                JobConfig(
                    type=JobType.copr_build,
                    trigger=JobConfigTriggerType.pull_request,
                    skip_build=False,
                    packages={
                        "package-a": CommonPackageConfig(),
                    },
                ),
                "package-a",
            ),
        ],
    )
    assert helper.default_project_name == "the-example-namespace-the-example-repo-342"


def test_copr_build_invalid_copr_project_name(github_pr_event):
    """Verify that comment we post when we fail to update chroots on our projects
    is correct and not the one about permissions"""
    helper = build_helper(
        event=github_pr_event,
        db_project_event=flexmock()
        .should_receive("get_project_event_object")
        .and_return(
            flexmock(
                job_config_trigger_type=JobConfigTriggerType.pull_request,
                id=123,
                project_event_model_type=ProjectEventModelType.pull_request,
            ),
        )
        .mock(),
    )
    # enforce that we are reporting on our own Copr project
    helper.job_build.owner = "packit"
    flexmock(CoprHelper).should_receive("get_valid_build_targets").and_return(
        {"f31", "f32"},
    )
    flexmock(CoprHelper).should_receive("create_or_update_copr_project").and_raise(
        PackitCoprProjectException(
            "Cannot create a new Copr project (owner=packit-stg project="
            "packit-specfile-91-fedora+epel chroots=['fedora-rawhide-x86_64', "
            "'epel-9-x86_64', 'fedora-36-x86_64', 'fedora-35-x86_64']): name: "
            "Name must contain only letters, digits, underscores, dashes and dots.",
        ),
    )
    expected_body = (
        "We were not able to find or create Copr project "
        "`packit/the-example-namespace-the-example-repo-342` "
        "specified in the config with the following error:\n"
        "```\nCannot create a new Copr project (owner=packit-stg project="
        "packit-specfile-91-fedora+epel chroots=['fedora-rawhide-x86_64', "
        "'epel-9-x86_64', 'fedora-36-x86_64', 'fedora-35-x86_64']): name: "
        "Name must contain only letters, digits, underscores, dashes and dots.\n```\n---\n"
        "Unless the HTTP status code above is >= 500,  please check your configuration for:\n\n"
        "1. typos in owner and project name (groups need to be prefixed with `@`)\n"
        "2. whether the project name doesn't contain not allowed characters (only letters, "
        "digits, underscores, dashes and dots must be used)\n"
        "3. whether the project itself exists (Packit creates projects"
        " only in its own namespace)\n"
        "4. whether Packit is allowed to build in your Copr project\n"
        "5. whether your Copr project/group is not private"
    )
    status_reporter = (
        flexmock().should_receive("comment").with_args(body=expected_body).and_return().mock()
    )

    flexmock(CoprBuildJobHelper).should_receive("status_reporter").and_return(
        status_reporter,
    )
    with pytest.raises(PackitCoprProjectException):
        helper.create_or_update_copr_project()


@pytest.mark.parametrize(
    "jobs,should_pass",
    [
        pytest.param(
            [
                JobConfig(
                    type=JobType.copr_build,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={"package": CommonPackageConfig()},
                ),
                JobConfig(
                    type=JobType.tests,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            use_internal_tf=True,
                        ),
                    },
                ),
            ],
            False,
            id="one_internal_test_job",
        ),
        pytest.param(
            [
                JobConfig(
                    type=JobType.copr_build,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={"package": CommonPackageConfig()},
                ),
                JobConfig(
                    type=JobType.tests,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            identifier="public",
                        ),
                    },
                ),
                JobConfig(
                    type=JobType.tests,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            use_internal_tf=True,
                        ),
                    },
                ),
            ],
            False,
            id="multiple_test_jobs_one_internal",
        ),
        pytest.param(
            [
                JobConfig(
                    type=JobType.copr_build,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={"package": CommonPackageConfig()},
                ),
                JobConfig(
                    type=JobType.tests,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            identifier="public",
                        ),
                    },
                ),
                JobConfig(
                    type=JobType.tests,
                    trigger=JobConfigTriggerType.pull_request,
                    skip_build=True,
                    packages={
                        "package": CommonPackageConfig(
                            use_internal_tf=True,
                        ),
                    },
                ),
            ],
            True,
            id="multiple_test_jobs_one_internal_skip_build",
        ),
        pytest.param(
            [
                JobConfig(
                    type=JobType.copr_build,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={"package": CommonPackageConfig()},
                ),
                JobConfig(
                    type=JobType.tests,
                    trigger=JobConfigTriggerType.pull_request,
                    skip_build=True,
                    packages={
                        "package": CommonPackageConfig(
                            identifier="public",
                        ),
                    },
                ),
                JobConfig(
                    type=JobType.tests,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            use_internal_tf=True,
                        ),
                    },
                ),
            ],
            False,
            id="multiple_test_jobs_one_internal_another_skip_build",
        ),
    ],
)
def test_check_if_actor_can_run_job_and_report(jobs, should_pass):
    package_config = PackageConfig(packages={"package": CommonPackageConfig()})
    package_config.jobs = jobs

    db_project_object = flexmock(
        job_config_trigger_type=JobConfigTriggerType.pull_request,
        id=123,
        project_event_model_type=ProjectEventModelType.pull_request,
    )
    flexmock(ProjectEventModel).should_receive("get_or_create").with_args(
        type=ProjectEventModelType.pull_request,
        event_id=123,
        commit_sha="abcdef",
    ).and_return(
        flexmock().should_receive("get_project_event_object").and_return(db_project_object).mock(),
    )
    flexmock(PullRequestModel).should_receive("get_or_create").and_return(
        db_project_object,
    )

    gh_project = flexmock(namespace="n", repo="r")
    gh_project.should_receive("can_merge_pr").with_args("actor").and_return(False)
    flexmock(EventData).should_receive("get_project").and_return(gh_project)
    flexmock(ServiceConfig).should_receive("get_project").and_return(gh_project)

    flexmock(IsGitForgeProjectAndEventOk).should_receive("pre_check").and_return(True)

    if not should_pass:
        flexmock(CoprBuildJobHelper).should_receive("report_status_to_build").once()

    assert (
        CoprBuildHandler.pre_check(
            package_config,
            jobs[0],
            {
                "event_type": "github.pr.Action",
                "actor": "actor",
                "project_url": "url",
                "commit_sha": "abcdef",
            },
        )
        == should_pass
    )


def test_get_running_jobs_check_rerun_passes_identifier_and_targets(github_pr_event):
    """Check re-run on rpm-build:fedora-rawhide-x86_64 should pass
    identifier and targets={'fedora-rawhide-x86_64'}."""
    helper = build_helper(
        event=github_pr_event,
        build_targets_override={("fedora-rawhide-x86_64", None)},
    )
    helper.metadata.cancel_cutoff_time = flexmock()
    helper.db_project_event = flexmock(
        type="pull_request",
        event_id=42,
    )
    sentinel = [flexmock()]
    flexmock(CoprBuildGroupModel).should_receive("get_running").with_args(
        project_event_type="pull_request",
        event_id=42,
        created_before=helper.metadata.cancel_cutoff_time,
        identifier=None,
        targets={"fedora-rawhide-x86_64"},
    ).and_return(sentinel).once()
    assert list(helper.get_running_jobs()) == sentinel


def test_get_running_jobs_comment_trigger_no_targets(github_pr_event):
    """/packit build should pass identifier and targets=None (cancel all)."""
    helper = build_helper(
        event=github_pr_event,
        build_targets_override=None,
    )
    helper.metadata.cancel_cutoff_time = flexmock()
    helper.db_project_event = flexmock(
        type="pull_request",
        event_id=42,
    )
    sentinel = [flexmock()]
    flexmock(CoprBuildGroupModel).should_receive("get_running").with_args(
        project_event_type="pull_request",
        event_id=42,
        created_before=helper.metadata.cancel_cutoff_time,
        identifier=None,
        targets=None,
    ).and_return(sentinel).once()
    assert list(helper.get_running_jobs()) == sentinel


def test_get_running_jobs_rebuild_failed_passes_targets(github_pr_event):
    """rebuild-failed with multiple failed targets should pass all targets."""
    helper = build_helper(
        event=github_pr_event,
        build_targets_override={
            ("fedora-rawhide-x86_64", None),
            ("fedora-40-x86_64", None),
        },
    )
    helper.metadata.cancel_cutoff_time = flexmock()
    helper.db_project_event = flexmock(
        type="pull_request",
        event_id=42,
    )
    sentinel = [flexmock()]
    flexmock(CoprBuildGroupModel).should_receive("get_running").with_args(
        project_event_type="pull_request",
        event_id=42,
        created_before=helper.metadata.cancel_cutoff_time,
        identifier=None,
        targets={"fedora-rawhide-x86_64", "fedora-40-x86_64"},
    ).and_return(sentinel).once()
    assert list(helper.get_running_jobs()) == sentinel


def test_copr_build_end_skips_already_canceled():
    from packit_service.worker.handlers.copr import CoprBuildEndHandler

    handler = flexmock(
        build=flexmock(status=BuildStatus.canceled),
        copr_event=flexmock(
            build_id="12345",
            chroot="fedora-rawhide-x86_64",
            build=flexmock(status=BuildStatus.canceled),
        ),
    )
    result = CoprBuildEndHandler._run(handler)
    assert result["success"]


def test_copr_build_end_skips_reporting_for_superseded_build():
    from packit_service.worker.handlers.copr import CoprBuildEndHandler

    srpm_build = flexmock(status=BuildStatus.success, url="https://some.url/my.srpm")
    build = flexmock(
        id=1,
        status=BuildStatus.pending,
        target="fedora-rawhide-x86_64",
        task_accepted_time=None,
        web_url="https://copr.url/build/1",
        build_logs_url="https://copr.url/logs/1",
        build_id="12345",
    )
    build.should_receive("get_srpm_build").and_return(srpm_build)
    build.should_receive("set_status").with_args(BuildStatus.failure).once()

    copr_event = flexmock(
        build_id="12345",
        chroot="fedora-rawhide-x86_64",
        status=0,
        timestamp=None,
    )

    copr_build_helper = flexmock()
    copr_build_helper.should_receive("report_status_to_all_for_chroot").never()
    copr_build_helper.should_receive("notify_about_failure_if_configured").never()

    pushgateway = flexmock(
        copr_builds_finished=flexmock(inc=lambda: None),
    )
    pushgateway.should_receive("push").and_return()

    handler = flexmock(
        build=build,
        copr_event=copr_event,
        copr_build_helper=copr_build_helper,
        pushgateway=pushgateway,
    )
    handler.should_receive("set_end_time").once()
    handler.should_receive("set_srpm_url").once()

    flexmock(CoprBuildTargetModel).should_receive("has_newer_run").with_args(build).and_return(
        True,
    ).once()

    result = CoprBuildEndHandler._run(handler)
    assert not result["success"]
    assert result["details"]["msg"] == "RPMs failed to be built."


def _build_helper_with_jobs(github_pr_event, jobs, task=None):
    db_project_object = flexmock(
        job_config_trigger_type=JobConfigTriggerType.pull_request,
        id=123,
        project_event_model_type=ProjectEventModelType.pull_request,
    )
    helper = build_helper(
        event=github_pr_event,
        jobs=jobs,
        db_project_event=flexmock(id=123)
        .should_receive("get_project_event_object")
        .and_return(db_project_object)
        .mock(),
        task=task,
    )
    helper._srpm_model = flexmock(id=1)
    return helper


@pytest.mark.parametrize("sync_test_job_statuses_with_builds", [False, True])
@pytest.mark.parametrize(
    "jobs,expected_test_states,expected_unmatched_checks",
    [
        pytest.param(
            [
                JobConfig(
                    type=JobType.copr_build,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            _targets=["epel-9-x86_64", "epel-10-x86_64"],
                        ),
                    },
                ),
                JobConfig(
                    type=JobType.tests,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            _targets=["rhel-9-x86_64", "rhel-10-x86_64"],
                            use_internal_tf=True,
                        ),
                    },
                ),
            ],
            [],
            {"testing-farm:rhel-9-x86_64", "testing-farm:rhel-10-x86_64"},
            id="complete_mismatch",
        ),
        pytest.param(
            [
                JobConfig(
                    type=JobType.copr_build,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            _targets=["fedora-40-x86_64", "epel-9-x86_64"],
                        ),
                    },
                ),
                JobConfig(
                    type=JobType.tests,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            _targets=["fedora-40-x86_64", "rhel-9-x86_64"],
                        ),
                    },
                ),
            ],
            ["testing-farm:fedora-40-x86_64"],
            {"testing-farm:rhel-9-x86_64"},
            id="partial_mismatch",
        ),
        pytest.param(
            [
                JobConfig(
                    type=JobType.copr_build,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            _targets=["epel-9-x86_64", "epel-10-x86_64"],
                        ),
                    },
                ),
                JobConfig(
                    type=JobType.tests,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            _targets={
                                "epel-9-x86_64": {"distros": ["rhel-9"]},
                                "epel-10-x86_64": {"distros": ["rhel-10"]},
                            },
                            use_internal_tf=True,
                        ),
                    },
                ),
            ],
            ["testing-farm:rhel-10-x86_64", "testing-farm:rhel-9-x86_64"],
            set(),
            id="valid_distros_mapping",
        ),
        pytest.param(
            [
                JobConfig(
                    type=JobType.copr_build,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            identifier="fedora",
                            _targets=["fedora-40-x86_64"],
                        ),
                    },
                ),
                JobConfig(
                    type=JobType.copr_build,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            identifier="epel",
                            _targets=["epel-9-x86_64"],
                        ),
                    },
                ),
                JobConfig(
                    type=JobType.tests,
                    trigger=JobConfigTriggerType.pull_request,
                    packages={
                        "package": CommonPackageConfig(
                            _targets=["fedora-40-x86_64", "epel-9-x86_64"],
                        ),
                    },
                ),
            ],
            ["testing-farm:fedora-40-x86_64"],
            set(),
            id="multiple_copr_build_jobs",
        ),
    ],
)
def test_report_running_build_and_test_on_build_submission_unmatched_targets(
    github_pr_event,
    sync_test_job_statuses_with_builds,
    jobs,
    expected_test_states,
    expected_unmatched_checks,
):
    jobs[0].sync_test_job_statuses_with_builds = sync_test_job_statuses_with_builds
    flexmock(CoprHelper, get_valid_build_targets=get_build_targets)
    helper = _build_helper_with_jobs(github_pr_event, jobs)

    reported = []
    flexmock(StatusReporter).should_receive("report").replace_with(
        lambda **kwargs: reported.append(kwargs),
    )

    helper.report_running_build_and_test_on_build_submission("copr-url")

    build_calls = [
        call
        for call in reported
        if isinstance(call["check_names"], list)
        and all(name.startswith("rpm-build:") for name in call["check_names"])
    ]
    assert len(build_calls) == 1
    assert build_calls[0]["state"] == BaseCommitStatus.running

    test_pending_calls = [
        call
        for call in reported
        if isinstance(call["check_names"], list)
        and all(name.startswith("testing-farm:") for name in call["check_names"])
    ]
    if expected_test_states:
        assert len(test_pending_calls) == 1
        assert test_pending_calls[0]["check_names"] == expected_test_states
        assert test_pending_calls[0]["state"] == (
            BaseCommitStatus.running
            if sync_test_job_statuses_with_builds
            else BaseCommitStatus.pending
        )
    else:
        assert test_pending_calls == []

    unmatched_calls = [call for call in reported if isinstance(call["check_names"], str)]
    assert {call["check_names"] for call in unmatched_calls} == expected_unmatched_checks
    for call in unmatched_calls:
        assert call["state"] == BaseCommitStatus.error
        assert call["url"] == DOCS_TESTING_FARM
        assert "does not match any build chroot." in call["description"]


def test_sync_statuses_with_builds_and_submit_error_keep_unmatched_error(github_pr_event):
    jobs = [
        JobConfig(
            type=JobType.copr_build,
            trigger=JobConfigTriggerType.pull_request,
            packages={
                "package": CommonPackageConfig(
                    _targets=["fedora-40-x86_64"],
                    sync_test_job_statuses_with_builds=True,
                ),
            },
        ),
        JobConfig(
            type=JobType.tests,
            trigger=JobConfigTriggerType.pull_request,
            packages={
                "package": CommonPackageConfig(
                    _targets=["fedora-40-x86_64", "rhel-9-x86_64"],
                ),
            },
        ),
    ]
    flexmock(CoprHelper, get_valid_build_targets=get_build_targets)
    task = flexmock()
    task.should_receive("is_last_try").and_return(True)
    helper = _build_helper_with_jobs(github_pr_event, jobs, task=task)
    helper.pushgateway = flexmock(
        copr_build_not_submitted_time=flexmock(
            labels=lambda **kwargs: flexmock(observe=lambda _: None),
        ),
    )

    reported = []
    flexmock(StatusReporter).should_receive("report").replace_with(
        lambda **kwargs: reported.append(kwargs),
    )

    helper.report_status_to_all(
        description="SRPM build is in progress...",
        state=BaseCommitStatus.running,
        url="/jobs/srpm/1",
    )
    assert [call["check_names"] for call in reported] == [
        ["rpm-build:fedora-40-x86_64"],
        ["testing-farm:fedora-40-x86_64"],
    ]

    reported.clear()
    srpm_model = helper._srpm_model
    srpm_model.should_receive("set_status").with_args(BuildStatus.error).once()
    build_target = flexmock()
    build_target.should_receive("set_status").with_args(BuildStatus.error).once()
    group = flexmock(grouped_targets=[build_target])
    flexmock(packit_service.worker.helpers.build.copr_build.sentry_integration).should_receive(
        "send_to_sentry",
    ).once()

    result = helper.handle_build_submit_error(group, RuntimeError("boom"))
    assert not result["success"]
    assert reported == [
        {
            "description": "Submit of the build failed: boom",
            "state": BaseCommitStatus.error,
            "url": "",
            "check_names": ["rpm-build:fedora-40-x86_64"],
            "markdown_content": None,
            "links_to_external_services": None,
            "update_feedback_time": None,
        },
        {
            "description": "Submit of the build failed: boom",
            "state": BaseCommitStatus.error,
            "url": "",
            "check_names": ["testing-farm:fedora-40-x86_64"],
            "markdown_content": None,
            "links_to_external_services": None,
            "update_feedback_time": None,
        },
        {
            "description": "Test target 'rhel-9-x86_64' does not match any build chroot.",
            "state": BaseCommitStatus.error,
            "url": DOCS_TESTING_FARM,
            "check_names": "testing-farm:rhel-9-x86_64",
            "markdown_content": reported[2]["markdown_content"],
            "links_to_external_services": None,
            "update_feedback_time": None,
        },
    ]
    assert "`fedora-40-x86_64`" in reported[2]["markdown_content"]
